"""Lightweight DLNA/UPnP MediaServer for in-headset VR playback (4XVR).

Exposes a dynamic UPnP ContentDirectoryService (CDS) containing the active Video Queue.
When 4XVR browses this MediaServer in its 'Network' tab, it loads all queued items into
its internal playlist, enabling native in-headset < (Previous) and > (Next) controller buttons.
"""

import email.utils
import hashlib
import html
import http.server
import json
import logging
import os
import re
import select
import socket
import struct
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from ..config import DLNA_VOD_CF, PLAYLIST_FILE, QUEUE_CACHE_FILE
from ..core.playlist import parse_hls_manifest_segments
from ..media.probe import strip_picture
from . import hls_direct_ts
from ..servers.fetch import FetchClient, NullPacer
from .combined_ts import CombinedByteStream
from .hls_file import pick_variant
from .mp4_hls_slicer import Mp4HlsSlicer, slice_grid
from .queue_quality import quality_of
from .same_video import same_video
from .segment_cache import SegmentCache
from ..utils.network import extract_page_media_sources, lan_ip, normalize_media_url
from ..utils import log

UPNP_MEDIA_SERVER_DEVICE = "urn:schemas-upnp-org:device:MediaServer:1"
UPNP_CDS_SERVICE = "urn:schemas-upnp-org:service:ContentDirectory:1"
UPNP_CMS_SERVICE = "urn:schemas-upnp-org:service:ConnectionManager:1"
SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900
SERVER_UUID = "uuid:550e8400-e29b-41d4-a716-446655440001"

_ACTIVE_MEDIA_SERVER: Optional["DlnaMediaServer"] = None
_SERVER_LOCK = threading.Lock()


def _format_didl_duration(seconds: float) -> str:
    sec = max(0, int(seconds or 0))
    h = sec // 3600
    m = (sec % 3600) // 60
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}"


def _is_hls_url(url: str) -> bool:
    return ".m3u8" in (url or "").split("?", 1)[0].lower()


def _didl_mime(it: Dict[str, Any]) -> str:
    # an HLS item is handed to the renderer as one MPEG-TS stream
    return "video/mp2t" if _is_hls_url(it.get("media") or it.get("url") or "") else "video/mp4"


def _didl_title(it: Dict[str, Any], idx: int) -> str:
    # quality first: headsets cut long titles off at the end
    q = quality_of(it)
    title = it.get("title") or f"Video {idx + 1}"
    return f"[{q}] {title}" if q else title


def get_queue_items() -> List[Dict[str, Any]]:
    """Retrieve active queue items from PLAYLIST_FILE or QUEUE_CACHE_FILE."""
    res_items = []
    # 1. Check PLAYLIST_FILE (populated when casting a queue)
    if os.path.exists(PLAYLIST_FILE):
        try:
            with open(PLAYLIST_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            items = data.get("items")
            if isinstance(items, list) and items:
                res_items = items
        except Exception:
            pass

    # 2. Check QUEUE_CACHE_FILE (synced from extension popup)
    if not res_items and os.path.exists(QUEUE_CACHE_FILE):
        try:
            with open(QUEUE_CACHE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            items = data if isinstance(data, list) else data.get("items")
            if isinstance(items, list) and items:
                res_items = items
        except Exception:
            pass

    for it in res_items:
        if it.get("media"):
            it["media"] = normalize_media_url(it["media"])
            if "astalavr" in it["media"]:
                try:
                    from ..media.deobfuscate import deobfuscate_astala_url
                    it["media"] = deobfuscate_astala_url(it["media"])
                except Exception:
                    pass
        if it.get("url"):
            it["url"] = normalize_media_url(it["url"])

    return res_items


def save_queue_items(items: List[Dict[str, Any]], mode: str = "") -> None:
    """Save queue items to QUEUE_CACHE_FILE so the MediaServer serves them."""
    try:
        clean_items = []
        for it in items:
            c = dict(it)
            if c.get("media"):
                c["media"] = normalize_media_url(c["media"])
            if c.get("url"):
                c["url"] = normalize_media_url(c["url"])
            clean_items.append(c)

        os.makedirs(os.path.dirname(QUEUE_CACHE_FILE), exist_ok=True)
        cur_mode = mode
        if not cur_mode and os.path.exists(QUEUE_CACHE_FILE):
            try:
                with open(QUEUE_CACHE_FILE, "r", encoding="utf-8") as f_prev:
                    pdata = json.load(f_prev)
                    if isinstance(pdata, dict):
                        cur_mode = pdata.get("mode", "playlist")
            except Exception:
                pass
        with open(QUEUE_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"items": clean_items, "mode": cur_mode or "playlist"}, f)
    except Exception as e:
        log(f"media_server: failed to cache queue: {e}", logging.WARNING)


DEVICE_DESC_TEMPLATE = """<?xml version="1.0" encoding="utf-8"?>
<root xmlns="urn:schemas-upnp-org:device-1-0" xmlns:dlna="urn:schemas-dlna-org:device-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <URLBase>http://{host_ip}:{port}/</URLBase>
  <device>
    <deviceType>{device_type}</deviceType>
    <friendlyName>Streaming LAN Cast (Queue)</friendlyName>
    <manufacturer>Streaming LAN Cast</manufacturer>
    <manufacturerURL>https://github.com/fabriziosantidev/streaming-lan-cast</manufacturerURL>
    <modelDescription>Streaming LAN Cast DLNA Video Queue</modelDescription>
    <modelName>MediaServer</modelName>
    <modelNumber>1.0</modelNumber>
    <UDN>{udn}</UDN>
    <dlna:X_DLNADOC>DMS-1.50</dlna:X_DLNADOC>
    <serviceList>
      <service>
        <serviceType>{cds_type}</serviceType>
        <serviceId>urn:upnp-org:serviceId:ContentDirectory</serviceId>
        <SCPDURL>/cds.xml</SCPDURL>
        <controlURL>/cds/action</controlURL>
        <eventSubURL>/cds/event</eventSubURL>
      </service>
      <service>
        <serviceType>{cms_type}</serviceType>
        <serviceId>urn:upnp-org:serviceId:ConnectionManager</serviceId>
        <SCPDURL>/cm.xml</SCPDURL>
        <controlURL>/cm/action</controlURL>
        <eventSubURL>/cm/event</eventSubURL>
      </service>
    </serviceList>
  </device>
</root>
"""

CDS_SCPD_XML = """<?xml version="1.0" encoding="utf-8"?>
<scpd xmlns="urn:schemas-upnp-org:service-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <actionList>
    <action>
      <name>GetSystemUpdateID</name>
      <argumentList>
        <argument><name>Id</name><direction>out</direction><relatedStateVariable>SystemUpdateID</relatedStateVariable></argument>
      </argumentList>
    </action>
    <action>
      <name>GetSortCapabilities</name>
      <argumentList>
        <argument><name>SortCaps</name><direction>out</direction><relatedStateVariable>SortCapabilities</relatedStateVariable></argument>
      </argumentList>
    </action>
    <action>
      <name>GetSearchCapabilities</name>
      <argumentList>
        <argument><name>SearchCaps</name><direction>out</direction><relatedStateVariable>SearchCapabilities</relatedStateVariable></argument>
      </argumentList>
    </action>
    <action>
      <name>Browse</name>
      <argumentList>
        <argument><name>ObjectID</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_ObjectID</relatedStateVariable></argument>
        <argument><name>BrowseFlag</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_BrowseFlag</relatedStateVariable></argument>
        <argument><name>Filter</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Filter</relatedStateVariable></argument>
        <argument><name>StartingIndex</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Index</relatedStateVariable></argument>
        <argument><name>RequestedCount</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
        <argument><name>SortCriteria</name><direction>in</direction><relatedStateVariable>A_ARG_TYPE_SortCriteria</relatedStateVariable></argument>
        <argument><name>Result</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Result</relatedStateVariable></argument>
        <argument><name>NumberReturned</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
        <argument><name>TotalMatches</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_Count</relatedStateVariable></argument>
        <argument><name>UpdateID</name><direction>out</direction><relatedStateVariable>A_ARG_TYPE_UpdateID</relatedStateVariable></argument>
      </argumentList>
    </action>
  </actionList>
  <serviceStateTable>
    <stateVariable sendEvents="no"><name>SystemUpdateID</name><dataType>ui4</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>SortCapabilities</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>SearchCapabilities</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_ObjectID</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_BrowseFlag</name><dataType>string</dataType><allowedValueList><allowedValue>BrowseMetadata</allowedValue><allowedValue>BrowseDirectChildren</allowedValue></allowedValueList></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Filter</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Index</name><dataType>ui4</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Count</name><dataType>ui4</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_SortCriteria</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_Result</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>A_ARG_TYPE_UpdateID</name><dataType>ui4</dataType></stateVariable>
  </serviceStateTable>
</scpd>
"""

CMS_SCPD_XML = """<?xml version="1.0" encoding="utf-8"?>
<scpd xmlns="urn:schemas-upnp-org:service-1-0">
  <specVersion><major>1</major><minor>0</minor></specVersion>
  <actionList>
    <action>
      <name>GetProtocolInfo</name>
      <argumentList>
        <argument><name>Source</name><direction>out</direction><relatedStateVariable>SourceProtocolInfo</relatedStateVariable></argument>
        <argument><name>Sink</name><direction>out</direction><relatedStateVariable>SinkProtocolInfo</relatedStateVariable></argument>
      </argumentList>
    </action>
    <action>
      <name>GetCurrentConnectionIDs</name>
      <argumentList>
        <argument><name>ConnectionIDs</name><direction>out</direction><relatedStateVariable>CurrentConnectionIDs</relatedStateVariable></argument>
      </argumentList>
    </action>
  </actionList>
  <serviceStateTable>
    <stateVariable sendEvents="no"><name>SourceProtocolInfo</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>SinkProtocolInfo</name><dataType>string</dataType></stateVariable>
    <stateVariable sendEvents="no"><name>CurrentConnectionIDs</name><dataType>string</dataType></stateVariable>
  </serviceStateTable>
</scpd>
"""


class MediaServerHandler(http.server.BaseHTTPRequestHandler):
    """HTTP & SOAP Request handler for DLNA MediaServer ContentDirectory."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        # Quiet standard HTTP logging
        pass

    def _log_req(self):
        rng = self.headers.get("Range")
        ua = (self.headers.get("User-Agent") or "")[:40]
        log(f"media_server: {self.command} {self.path} range={rng} from={self.client_address[0]} ua={ua}", logging.INFO)

    def _cors_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, HEAD, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")

    def do_OPTIONS(self):
        self.send_response(200)
        self._cors_headers()
        self.end_headers()

    def do_GET(self):
        self._log_req()
        clean_path = self.path.split("?", 1)[0]
        if clean_path in ("/desc.xml", "/description.xml"):
            self._serve_desc()
        elif clean_path == "/cds.xml":
            self._serve_xml(CDS_SCPD_XML)
        elif clean_path == "/cm.xml":
            self._serve_xml(CMS_SCPD_XML)
        elif clean_path in ("/queue/combined.ts", "/media/combined.ts"):
            self._serve_combined_ts(head_only=False)
        elif clean_path.startswith("/playlist/") and clean_path.endswith("/combined.ts"):
            self._serve_saved_playlist_combined_ts(clean_path, head_only=False)
        elif clean_path in ("/queue/combined.m3u8", "/media/combined.m3u8"):
            self._serve_combined_m3u8(head_only=False)
        elif clean_path.startswith("/playlist/") and clean_path.endswith("/combined.m3u8"):
            self._serve_saved_playlist_combined_m3u8(clean_path, head_only=False)
        elif re.match(r"^/(?:media|playlist/[^/]+)/\d+/index-[0-9a-f]+\.m3u8$", clean_path):
            self._serve_item_m3u8(clean_path)
        elif re.match(r"^/playlist/[^/]+/\d+/(?:seg/\d+\.ts|hseg/\d+\.ts|hkey)$", clean_path):
            self._serve_saved_playlist_segment(clean_path, head_only=False)
        elif re.match(r"^/media/\d+/(?:seg/\d+\.ts|hseg/\d+\.ts|hkey)$", clean_path):
            self._serve_queue_segment(clean_path, head_only=False)
        elif clean_path.startswith("/playlist/"):
            self._serve_saved_playlist_media(clean_path, head_only=False)
        elif clean_path.startswith("/media/"):
            self._serve_media(clean_path, head_only=False)
        else:
            self.send_error(404, "Not Found")

    def do_HEAD(self):
        self._log_req()
        clean_path = self.path.split("?", 1)[0]
        if clean_path in ("/desc.xml", "/description.xml"):
            self._serve_desc(head_only=True)
        elif clean_path in ("/queue/combined.ts", "/media/combined.ts"):
            self._serve_combined_ts(head_only=True)
        elif clean_path.startswith("/playlist/") and clean_path.endswith("/combined.ts"):
            self._serve_saved_playlist_combined_ts(clean_path, head_only=True)
        elif clean_path in ("/queue/combined.m3u8", "/media/combined.m3u8"):
            self._serve_combined_m3u8(head_only=True)
        elif clean_path.startswith("/playlist/") and clean_path.endswith("/combined.m3u8"):
            self._serve_saved_playlist_combined_m3u8(clean_path, head_only=True)
        elif re.match(r"^/playlist/[^/]+/\d+/(?:seg/\d+\.ts|hseg/\d+\.ts|hkey)$", clean_path):
            self._serve_saved_playlist_segment(clean_path, head_only=True)
        elif re.match(r"^/media/\d+/(?:seg/\d+\.ts|hseg/\d+\.ts|hkey)$", clean_path):
            self._serve_queue_segment(clean_path, head_only=True)
        elif clean_path.startswith("/playlist/"):
            self._serve_saved_playlist_media(clean_path, head_only=True)
        elif clean_path.startswith("/media/"):
            self._serve_media(clean_path, head_only=True)
        else:
            self.send_error(404, "Not Found")

    def do_POST(self):
        clean_path = self.path.split("?", 1)[0]
        if clean_path == "/cds/action":
            self._handle_cds_soap()
        elif clean_path == "/cm/action":
            self._handle_cm_soap()
        else:
            self.send_error(404, "Not Found")

    def _serve_xml(self, xml_text: str, head_only: bool = False, is_soap: bool = False):
        body = xml_text.strip().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", 'text/xml; charset="utf-8"')
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if is_soap:
            self.send_header("EXT", "")
        self._cors_headers()
        self.end_headers()
        if not head_only:
            self.wfile.write(body)

    def _get_slicer(self) -> Mp4HlsSlicer:
        slicer = getattr(self.server, "mp4_slicer", None)
        if slicer is None:
            slicer = Mp4HlsSlicer()
            self.server.mp4_slicer = slicer
        return slicer

    def _get_hls_caches(self):
        cache = getattr(self.server, "_hls_item_cache", None)
        if cache is None:
            cache = {}
            self.server._hls_item_cache = cache
        seg_cache = getattr(self.server, "_hls_seg_cache", None)
        if seg_cache is None:
            seg_cache = SegmentCache(max_segments=24)
            self.server._hls_seg_cache = seg_cache
        return cache, seg_cache

    def _item_source_info(self, it: Dict[str, Any]) -> Tuple[str, str, Dict[str, str]]:
        raw_media = normalize_media_url(it.get("media") or it.get("url") or "")
        page_url = normalize_media_url(it.get("url") or "")
        hdrs = dict(it.get("headers") or {})
        hdrs.setdefault("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
        if page_url and not any(k.lower() == "referer" for k in hdrs):
            hdrs["Referer"] = page_url
        return raw_media, page_url, hdrs

    def _make_item_refresh_fn(self, it: Dict[str, Any]):
        page_url = normalize_media_url(it.get("url") or "")
        hdrs = dict(it.get("headers") or {})
        saved = normalize_media_url(it.get("media") or "")
        saved_dur = float(it.get("duration") or 0.0)
        if not page_url.startswith(("http://", "https://")):
            return None

        def _refresh(expired_url: str) -> Optional[Tuple[str, Dict[str, str]]]:
            try:
                cands = extract_page_media_sources(page_url, default_headers=hdrs)
                if not cands:
                    return None
                merged_hdrs = dict(hdrs)
                from ..media.candidates import filter_preview_candidates, is_preview_candidate
                cands = filter_preview_candidates(cands)
                fresh = next((u for u in cands if not is_preview_candidate(u)
                              and same_video(u, saved, saved_dur, merged_hdrs, self._get_slicer())), "")
                if fresh and fresh != expired_url:
                    it["media"] = fresh
                    it["headers"] = merged_hdrs
                    return fresh, merged_hdrs
            except Exception as e:
                log(f"media_server: URL refresh error: {e}", logging.DEBUG)
            return None

        return _refresh

    def _resolve_hls_subsegments(self, it_url: str, hdrs: Dict[str, str]):
        hls_cache, _ = self._get_hls_caches()
        cached = hls_cache.get(it_url)
        if cached is not None:
            return cached
        client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=hdrs)
        asked = it_url
        try:
            resp = client.fetch(it_url, headers=hdrs, timeout=10)
            text = resp.read().decode("utf-8", "replace")
            resp.close()
            if resp.status_code not in (200, 206) or "#EXTM3U" not in text[:512]:
                return "", []            # an expired link answers with an error page, not a playlist
            if "#EXT-X-STREAM-INF" in text and "#EXTINF" not in text:
                var_url = pick_variant(text, it_url)
                if var_url:
                    r2 = client.fetch(var_url, headers=hdrs, timeout=10)
                    text = r2.read().decode("utf-8", "replace")
                    r2.close()
                    it_url = var_url
            init_url, segs = parse_hls_manifest_segments(text, it_url)
            res = (init_url, segs)
            if segs:
                hls_cache[asked] = res
            return res
        except Exception as e:
            log(f"media_server: failed to resolve HLS sub-manifest {it_url[:60]}: {e}", logging.DEBUG)
            return "", []

    def _ts_source_info(self, items: List[Dict[str, Any]], prefix_for_idx):
        """What ffmpeg reads for each item. An HLS item is read from this server, whose segments are
        fetched with the site's headers and unwrapped; ffmpeg can't open the site's own playlist then."""
        base = f"http://{self.server.host_ip}:{self.server.port}"
        local = {}
        for i, it in enumerate(items):
            media = self._item_source_info(it)[0]
            if _is_hls_url(media):
                tag = hashlib.sha1(media.split("?", 1)[0].encode("utf-8")).hexdigest()[:8]
                local[id(it)] = f"{base}{prefix_for_idx(i)}/index-{tag}.m3u8"

        def _info(it):
            media, page, hdrs = self._item_source_info(it)
            if id(it) in local:
                return local[id(it)], page, {}
            return media, page, hdrs

        return _info

    def _serve_item_m3u8(self, clean_path: str):
        """One queued HLS item as a playlist of this server's own segments."""
        prefix = clean_path.rsplit("/", 1)[0]
        m = re.match(r"^/(?:media|playlist/([^/]+))/(\d+)$", prefix)
        if m.group(1):
            from ..core.playlists import get_playlist
            items = (get_playlist(urllib.parse.unquote(m.group(1))) or {}).get("items") or []
        else:
            items = get_queue_items()
        idx = int(m.group(2))
        if idx >= len(items):
            self.send_error(404, "Item not found")
            return
        self._write_combined_m3u8(
            [items[idx]],
            media_prefix_for_idx=lambda _: prefix,
            file_url_for_idx=lambda _: f"{prefix}/stream.mp4",
        )

    def _serve_item_direct(self, item: Dict[str, Any], url: str, head_only: bool) -> bool:
        """The fast path: pass the site's TS segments through. False if this item can't be served so."""
        hdrs = self._item_source_info(item)[2]
        init_url, segs = self._resolve_hls_subsegments(url, hdrs)
        if init_url or not hls_direct_ts.plain_ts(segs):
            return False
        # the same link can start answering with a short preview once a session ends
        want = float(item.get("duration") or 0.0)
        if want > 0 and abs(sum(float(s.duration or 0.0) for s in segs) - want) > max(5.0, want * 0.02):
            log("media_server: the saved link now holds a different video; not playing it", logging.WARNING)
            self.send_error(502, "Saved link now holds a different video")
            return True
        client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=hdrs)
        if hls_direct_ts.serve(self, segs, client, self._get_hls_caches()[1], head_only):
            return True
        self._get_hls_caches()[0].pop(url, None)      # the segment links may have expired
        return False

    def _serve_item_ts(self, items: List[Dict[str, Any]], idx: int, prefix: str, head_only: bool):
        # one stream object for single items: starting another item ends the previous one's ffmpeg
        stream = getattr(self.server, "item_ts", None)
        if stream is None:
            stream = self.server.item_ts = CombinedByteStream(self._get_slicer())
        item = items[idx]
        stream.handle_http(self, [item], self._ts_source_info([item], lambda _: prefix), head_only=head_only)

    def _get_combined_ts(self) -> CombinedByteStream:
        cts = getattr(self.server, "combined_ts", None)
        if cts is None:
            cts = CombinedByteStream(self._get_slicer())
            self.server.combined_ts = cts
        return cts

    def _serve_combined_ts(self, head_only: bool = False):
        items = get_queue_items()
        if not items:
            self.send_error(404, "Queue is empty")
            return
        self._get_combined_ts().handle_http(
            self,
            items,
            self._ts_source_info(items, lambda i: f"/media/{i}"),
            refresh_factory=self._make_item_refresh_fn,
            head_only=head_only,
        )

    def _serve_saved_playlist_combined_ts(self, clean_path: str, head_only: bool = False):
        m = re.match(r"^/playlist/([^/]+)/combined\.ts$", clean_path)
        if not m:
            self.send_error(404, "Invalid playlist path")
            return
        pid = urllib.parse.unquote(m.group(1))
        from ..core.playlists import get_playlist
        pl = get_playlist(pid)
        items = (pl or {}).get("items") or []
        if not pl or not items:
            self.send_error(404, "Playlist not found or empty")
            return
        self._get_combined_ts().handle_http(
            self,
            items,
            self._ts_source_info(items, lambda i: f"/playlist/{urllib.parse.quote(pid, safe='')}/{i}"),
            refresh_factory=self._make_item_refresh_fn,
            head_only=head_only,
        )

    def _serve_combined_m3u8(self, head_only: bool = False):
        items = get_queue_items()
        self._write_combined_m3u8(
            items,
            media_prefix_for_idx=lambda idx: f"/media/{idx}",
            file_url_for_idx=lambda idx: f"/media/{idx}/stream.mp4",
            head_only=head_only,
        )

    def _serve_saved_playlist_combined_m3u8(self, clean_path: str, head_only: bool = False):
        m = re.match(r"^/playlist/([^/]+)/combined\.m3u8$", clean_path)
        if not m:
            self.send_error(404, "Invalid playlist path")
            return
        pid = urllib.parse.unquote(m.group(1))
        from ..core.playlists import get_playlist
        pl = get_playlist(pid)
        if not pl:
            self.send_error(404, "Playlist not found")
            return
        q_pid = urllib.parse.quote(pid, safe="")
        self._write_combined_m3u8(
            pl.get("items") or [],
            media_prefix_for_idx=lambda idx: f"/playlist/{q_pid}/{idx}",
            file_url_for_idx=lambda idx: f"/playlist/{q_pid}/{idx}/stream.mp4",
            head_only=head_only,
        )

    def _write_combined_m3u8(self, items: List[Dict[str, Any]], media_prefix_for_idx, file_url_for_idx, head_only: bool = False):
        host_ip = self.server.host_ip
        port = self.server.port
        slicer = self._get_slicer()

        body_lines: List[str] = []
        target_dur = 6
        last_enc = "NONE"
        total_segs = 0
        total_dur = 0.0

        for idx, it in enumerate(items):
            if idx > 0:
                body_lines.append("#EXT-X-DISCONTINUITY")
            dur = float(it.get("duration") or 0.0)
            media_url, _, hdrs = self._item_source_info(it)
            clean_title = (it.get("title") or f"Video {idx + 1}").replace("\n", " ").replace(",", " ")
            prefix = media_prefix_for_idx(idx)
            is_hls = bool(media_url and ".m3u8" in media_url.split("?", 1)[0].lower())

            if is_hls:
                init_url, hls_segs = self._resolve_hls_subsegments(media_url, hdrs)
                if hls_segs and not init_url:
                    enc_seg = next((s for s in hls_segs if s.method == "AES-128" and s.key_url), None)
                    if enc_seg:
                        body_lines.append(f'#EXT-X-KEY:METHOD=AES-128,URI="http://{host_ip}:{port}{prefix}/hkey"')
                        last_enc = "AES-128"
                    elif last_enc != "NONE":
                        body_lines.append("#EXT-X-KEY:METHOD=NONE")
                        last_enc = "NONE"
                    for s_i, seg in enumerate(hls_segs):
                        sd = max(0.1, float(seg.duration or 0.0))
                        target_dur = max(target_dur, int(sd) + 1)
                        total_dur += sd
                        if s_i == 0:
                            body_lines.append(f"#EXTINF:{sd:.3f},{clean_title}")
                        else:
                            body_lines.append(f"#EXTINF:{sd:.3f},")
                        body_lines.append(f"http://{host_ip}:{port}{prefix}/hseg/{s_i}.ts")
                        total_segs += 1
                    continue

            if last_enc != "NONE":
                body_lines.append("#EXT-X-KEY:METHOD=NONE")
                last_enc = "NONE"

            if dur <= 0 and media_url:
                dur = slicer.probe_duration(media_url, headers=hdrs, refresh_fn=self._make_item_refresh_fn(it))
            if dur > 0:
                slices = slice_grid(dur)
                target_dur = max(target_dur, 16)
                total_dur += dur
                for k, _, _, s_dur in slices:
                    if k == 0:
                        body_lines.append(f"#EXTINF:{s_dur:.3f},{clean_title}")
                    else:
                        body_lines.append(f"#EXTINF:{s_dur:.3f},")
                    body_lines.append(f"http://{host_ip}:{port}{prefix}/seg/{k}.ts")
                    total_segs += 1
            else:
                body_lines.append(f"#EXTINF:{dur:.3f},{clean_title}")
                body_lines.append(f"http://{host_ip}:{port}{file_url_for_idx(idx)}")
                total_segs += 1

        header_lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{target_dur}",
            "#EXT-X-MEDIA-SEQUENCE:0",
            "#EXT-X-PLAYLIST-TYPE:VOD",
        ]
        body = ("\n".join(header_lines + body_lines + ["#EXT-X-ENDLIST"]) + "\n").encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/vnd.apple.mpegurl")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self._cors_headers()
        self.end_headers()
        if not head_only:
            self.wfile.write(body)
        log(f"media_server: served combined.m3u8 ({len(items)} items, {total_segs} segs, {total_dur:.1f}s) to {self.client_address[0]}", logging.INFO)

    def _serve_desc(self, head_only: bool = False):
        desc = DEVICE_DESC_TEMPLATE.format(
            device_type=UPNP_MEDIA_SERVER_DEVICE,
            udn=SERVER_UUID,
            cds_type=UPNP_CDS_SERVICE,
            cms_type=UPNP_CMS_SERVICE,
            host_ip=self.server.host_ip,
            port=self.server.port,
        )
        self._serve_xml(desc, head_only=head_only)

    def _handle_cm_soap(self):
        soap_action = self.headers.get("SOAPACTION", "")
        if "GetProtocolInfo" in soap_action:
            resp = (
                '<u:GetProtocolInfoResponse xmlns:u="urn:schemas-upnp-org:service:ConnectionManager:1">'
                "<Source>http-get:*:video/mp4:*,http-get:*:video/*:*,http-get:*:audio/*:*</Source>"
                "<Sink></Sink>"
                "</u:GetProtocolInfoResponse>"
            )
        else:
            resp = (
                '<u:GetCurrentConnectionIDsResponse xmlns:u="urn:schemas-upnp-org:service:ConnectionManager:1">'
                "<ConnectionIDs>0</ConnectionIDs>"
                "</u:GetCurrentConnectionIDsResponse>"
            )
        self._wrap_soap(resp)

    def _handle_cds_soap(self):
        content_len = int(self.headers.get("Content-Length", 0))
        soap_body = self.rfile.read(content_len).decode("utf-8", "replace") if content_len > 0 else ""
        soap_action = self.headers.get("SOAPACTION", "")

        if "GetSystemUpdateID" in soap_action or "GetSystemUpdateID" in soap_body:
            resp = (
                '<u:GetSystemUpdateIDResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
                "<Id>1</Id>"
                "</u:GetSystemUpdateIDResponse>"
            )
            self._wrap_soap(resp)
            return

        if "GetSortCapabilities" in soap_action or "GetSortCapabilities" in soap_body:
            resp = (
                '<u:GetSortCapabilitiesResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
                "<SortCaps></SortCaps>"
                "</u:GetSortCapabilitiesResponse>"
            )
            self._wrap_soap(resp)
            return

        if "GetSearchCapabilities" in soap_action or "GetSearchCapabilities" in soap_body:
            resp = (
                '<u:GetSearchCapabilitiesResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
                "<SearchCaps></SearchCaps>"
                "</u:GetSearchCapabilitiesResponse>"
            )
            self._wrap_soap(resp)
            return

        # Handle Browse
        obj_id_m = re.search(r"<ObjectID>(.*?)</ObjectID>", soap_body)
        browse_flag_m = re.search(r"<BrowseFlag>(.*?)</BrowseFlag>", soap_body)
        obj_id = obj_id_m.group(1).strip() if obj_id_m else "0"
        browse_flag = browse_flag_m.group(1).strip() if browse_flag_m else "BrowseDirectChildren"

        items = get_queue_items()
        host_ip = self.server.host_ip
        port = self.server.port

        queue_mode = "playlist"
        if os.path.exists(PLAYLIST_FILE):
            try:
                with open(PLAYLIST_FILE, "r", encoding="utf-8") as pf:
                    queue_mode = json.load(pf).get("mode", "playlist")
            except Exception:
                pass
        if queue_mode == "playlist" and os.path.exists(QUEUE_CACHE_FILE):
            try:
                with open(QUEUE_CACHE_FILE, "r", encoding="utf-8") as qf:
                    qd = json.load(qf)
                    if isinstance(qd, dict) and "mode" in qd:
                        queue_mode = qd["mode"]
            except Exception:
                pass

        from ..core.playlists import get_playlist, list_playlists
        saved_playlists = list_playlists()

        didl_items = []
        if browse_flag == "BrowseMetadata":
            if obj_id in ("0", "-1", "root"):
                didl_items.append(
                    '<container id="0" parentID="-1" restricted="1">'
                    "<dc:title>Streaming LAN Cast</dc:title>"
                    "<upnp:class>object.container.storageFolder</upnp:class>"
                    "</container>"
                )
            elif obj_id == "queue":
                didl_items.append(
                    '<container id="queue" parentID="0" restricted="1">'
                    f"<dc:title>Active Video Queue ({len(items)})</dc:title>"
                    "<upnp:class>object.container.storageFolder</upnp:class>"
                    "</container>"
                )
            elif obj_id == "playlists":
                didl_items.append(
                    '<container id="playlists" parentID="0" restricted="1">'
                    f"<dc:title>Saved Playlists ({len(saved_playlists)})</dc:title>"
                    "<upnp:class>object.container.storageFolder</upnp:class>"
                    "</container>"
                )
            elif obj_id.startswith("pl_"):
                pl = get_playlist(obj_id[3:])
                if pl:
                    didl_items.append(
                        f'<container id="{html.escape(obj_id)}" parentID="playlists" restricted="1">'
                        f"<dc:title>{html.escape(pl['name'])} ({pl['item_count']})</dc:title>"
                        "<upnp:class>object.container.storageFolder</upnp:class>"
                        "</container>"
                    )
            elif obj_id.startswith("plitem_"):
                parts = obj_id.split("_")
                if len(parts) >= 3 and parts[-1].isdigit():
                    idx = int(parts[-1])
                    pid = "_".join(parts[1:-1])
                    pl = get_playlist(pid)
                    pl_items = (pl or {}).get("items") or []
                    if 0 <= idx < len(pl_items):
                        it = pl_items[idx]
                        title = html.escape(_didl_title(it, idx))
                        dur = _format_didl_duration(float(it.get("duration") or 0.0))
                        ep_id = urllib.parse.quote(pid, safe="")
                        didl_items.append(
                            f'<item id="{html.escape(obj_id)}" parentID="pl_{html.escape(pid)}" restricted="1">'
                            f"<dc:title>{idx + 1}. {title}</dc:title>"
                            f"<upnp:class>object.item.videoItem</upnp:class>"
                            f'<res protocolInfo="http-get:*:{_didl_mime(it)}:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000" duration="{dur}">http://{host_ip}:{port}/playlist/{ep_id}/{idx}/stream.mp4</res>'
                            f"</item>"
                        )
            elif obj_id == "item_combined":
                tot_dur = sum(float(x.get("duration") or 0.0) for x in items)
                tot_str = _format_didl_duration(tot_dur)
                didl_items.append(
                    f'<item id="item_combined" parentID="queue" restricted="1">'
                    f"<dc:title>🔗 0. All Videos Combined (Append Mode)</dc:title>"
                    f"<upnp:class>object.item.videoItem</upnp:class>"
                    f'<res protocolInfo="http-get:*:video/mp2t:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000" duration="{tot_str}">http://{host_ip}:{port}/queue/combined.ts</res>'
                    f"</item>"
                )
            elif obj_id.startswith("item_") or (obj_id.isdigit() and obj_id != "0"):
                try:
                    idx = int(obj_id.split("_", 1)[1]) if "_" in obj_id else int(obj_id)
                    if 0 <= idx < len(items):
                        it = items[idx]
                        title = html.escape(_didl_title(it, idx))
                        dur = _format_didl_duration(float(it.get("duration") or 0.0))
                        didl_items.append(
                            f'<item id="item_{idx}" parentID="queue" restricted="1">'
                            f"<dc:title>{idx + 1}. {title}</dc:title>"
                            f"<upnp:class>object.item.videoItem</upnp:class>"
                            f'<res protocolInfo="http-get:*:{_didl_mime(it)}:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000" duration="{dur}">http://{host_ip}:{port}/media/{idx}/stream.mp4</res>'
                            f"</item>"
                        )
                except Exception:
                    pass
        else:  # BrowseDirectChildren
            if obj_id in ("0", "-1", "root"):
                # Root folder: provide "Active Video Queue" container AND direct video items
                didl_items.append(
                    '<container id="queue" parentID="0" restricted="1" searchable="0">'
                    f"<dc:title>Active Video Queue ({len(items)} videos)</dc:title>"
                    "<upnp:class>object.container.storageFolder</upnp:class>"
                    "</container>"
                )
                if saved_playlists:
                    didl_items.append(
                        '<container id="playlists" parentID="0" restricted="1" searchable="0">'
                        f"<dc:title>Saved Playlists ({len(saved_playlists)})</dc:title>"
                        "<upnp:class>object.container.storageFolder</upnp:class>"
                        "</container>"
                    )
                if queue_mode == "append" and len(items) > 1:
                    tot_dur = sum(float(x.get("duration") or 0.0) for x in items)
                    tot_str = _format_didl_duration(tot_dur)
                    didl_items.append(
                        f'<item id="item_combined" parentID="0" restricted="1">'
                        f"<dc:title>🔗 0. All Videos Combined (Append Mode)</dc:title>"
                        f"<upnp:class>object.item.videoItem</upnp:class>"
                        f'<res protocolInfo="http-get:*:video/mp2t:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000" duration="{tot_str}">http://{host_ip}:{port}/queue/combined.ts</res>'
                        f"</item>"
                    )
                for idx, it in enumerate(items):
                    title = html.escape(_didl_title(it, idx))
                    dur = _format_didl_duration(float(it.get("duration") or 0.0))
                    didl_items.append(
                        f'<item id="item_{idx}" parentID="0" restricted="1">'
                        f"<dc:title>{idx + 1}. {title}</dc:title>"
                        f"<upnp:class>object.item.videoItem</upnp:class>"
                        f'<res protocolInfo="http-get:*:{_didl_mime(it)}:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000" duration="{dur}">http://{host_ip}:{port}/media/{idx}/stream.mp4</res>'
                        f"</item>"
                    )
            elif obj_id == "playlists":
                for pl in saved_playlists:
                    didl_items.append(
                        f'<container id="pl_{html.escape(pl["id"])}" parentID="playlists" restricted="1" searchable="0">'
                        f"<dc:title>{html.escape(pl['name'])} ({pl['item_count']} videos)</dc:title>"
                        "<upnp:class>object.container.storageFolder</upnp:class>"
                        "</container>"
                    )
            elif obj_id.startswith("pl_"):
                pid = obj_id[3:]
                pl = get_playlist(pid)
                if pl:
                    pl_items = pl.get("items") or []
                    ep_id = urllib.parse.quote(pid, safe="")
                    if pl.get("mode") == "append" and len(pl_items) > 1:
                        tot_dur = sum(float(x.get("duration") or 0.0) for x in pl_items)
                        tot_str = _format_didl_duration(tot_dur)
                        didl_items.append(
                            f'<item id="plcombined_{html.escape(pid)}" parentID="{html.escape(obj_id)}" restricted="1">'
                            f"<dc:title>🔗 0. All Videos Combined (Append Mode)</dc:title>"
                            f"<upnp:class>object.item.videoItem</upnp:class>"
                            f'<res protocolInfo="http-get:*:video/mp2t:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000" duration="{tot_str}">http://{host_ip}:{port}/playlist/{ep_id}/combined.ts</res>'
                            f"</item>"
                        )
                    for idx, it in enumerate(pl_items):
                        title = html.escape(_didl_title(it, idx))
                        dur = _format_didl_duration(float(it.get("duration") or 0.0))
                        didl_items.append(
                            f'<item id="plitem_{html.escape(pid)}_{idx}" parentID="{html.escape(obj_id)}" restricted="1">'
                            f"<dc:title>{idx + 1}. {title}</dc:title>"
                            f"<upnp:class>object.item.videoItem</upnp:class>"
                            f'<res protocolInfo="http-get:*:{_didl_mime(it)}:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000" duration="{dur}">http://{host_ip}:{port}/playlist/{ep_id}/{idx}/stream.mp4</res>'
                            f"</item>"
                        )
            elif obj_id == "queue":
                if queue_mode == "append" and len(items) > 1:
                    tot_dur = sum(float(x.get("duration") or 0.0) for x in items)
                    tot_str = _format_didl_duration(tot_dur)
                    didl_items.append(
                        f'<item id="item_combined" parentID="queue" restricted="1">'
                        f"<dc:title>🔗 0. All Videos Combined (Append Mode)</dc:title>"
                        f"<upnp:class>object.item.videoItem</upnp:class>"
                        f'<res protocolInfo="http-get:*:video/mp2t:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000" duration="{tot_str}">http://{host_ip}:{port}/queue/combined.ts</res>'
                        f"</item>"
                    )
                for idx, it in enumerate(items):
                    title = html.escape(_didl_title(it, idx))
                    dur = _format_didl_duration(float(it.get("duration") or 0.0))
                    didl_items.append(
                        f'<item id="item_{idx}" parentID="queue" restricted="1">'
                        f"<dc:title>{idx + 1}. {title}</dc:title>"
                        f"<upnp:class>object.item.videoItem</upnp:class>"
                        f'<res protocolInfo="http-get:*:{_didl_mime(it)}:DLNA.ORG_OP=01;DLNA.ORG_CI=0;DLNA.ORG_FLAGS=01700000000000000000000000000000" duration="{dur}">http://{host_ip}:{port}/media/{idx}/stream.mp4</res>'
                        f"</item>"
                    )

        raw_didl = (
            '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" '
            'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            + "".join(didl_items)
            + "</DIDL-Lite>"
        )

        escaped_didl = html.escape(raw_didl)
        num_returned = len(didl_items)
        resp = (
            '<u:BrowseResponse xmlns:u="urn:schemas-upnp-org:service:ContentDirectory:1">'
            f"<Result>{escaped_didl}</Result>"
            f"<NumberReturned>{num_returned}</NumberReturned>"
            f"<TotalMatches>{num_returned}</TotalMatches>"
            f"<UpdateID>1</UpdateID>"
            f"</u:BrowseResponse>"
        )
        self._wrap_soap(resp)

    def _wrap_soap(self, inner_xml: str):
        envelope = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            f"<s:Body>{inner_xml}</s:Body>"
            "</s:Envelope>"
        )
        self._serve_xml(envelope, is_soap=True)

    def _serve_queue_segment(self, clean_path: str, head_only: bool = False):
        m = re.match(r"^/media/(\d+)/(seg|hseg|hkey)(?:/(\d+)\.ts)?$", clean_path)
        if not m:
            self.send_error(404, "Invalid segment path")
            return
        idx = int(m.group(1))
        kind = m.group(2)
        seg_idx = int(m.group(3)) if m.group(3) is not None else 0
        items = get_queue_items()
        if idx < 0 or idx >= len(items):
            self.send_error(404, "Queue item not found")
            return
        tl_offset = sum(max(0.0, float(items[i].get("duration") or 0.0)) for i in range(idx))
        self._dispatch_item_segment(items[idx], f"q:{idx}", kind, seg_idx, head_only=head_only, timeline_offset=tl_offset)

    def _serve_saved_playlist_segment(self, clean_path: str, head_only: bool = False):
        m = re.match(r"^/playlist/([^/]+)/(\d+)/(seg|hseg|hkey)(?:/(\d+)\.ts)?$", clean_path)
        if not m:
            self.send_error(404, "Invalid playlist segment path")
            return
        pid = urllib.parse.unquote(m.group(1))
        idx = int(m.group(2))
        kind = m.group(3)
        seg_idx = int(m.group(4)) if m.group(4) is not None else 0
        from ..core.playlists import get_playlist
        pl = get_playlist(pid)
        items = (pl or {}).get("items") or []
        if idx < 0 or idx >= len(items):
            self.send_error(404, "Playlist item not found")
            return
        tl_offset = sum(max(0.0, float(items[i].get("duration") or 0.0)) for i in range(idx))
        self._dispatch_item_segment(items[idx], f"pl:{pid}:{idx}", kind, seg_idx, head_only=head_only, timeline_offset=tl_offset)

    def _dispatch_item_segment(self, it: Dict[str, Any], item_key: str, kind: str, seg_idx: int, head_only: bool = False, timeline_offset: float = 0.0):
        media_url, _, hdrs = self._item_source_info(it)
        if not media_url:
            self.send_error(404, "Item media missing")
            return
        req_range = self.headers.get("Range")

        if kind == "seg":
            slicer = self._get_slicer()
            dur = float(it.get("duration") or 0.0)
            st, hdrs_list, data = slicer.get_segment(
                item_key=f"{item_key}:{media_url.split('?', 1)[0]}",
                url=media_url,
                seg_idx=seg_idx,
                duration=dur,
                headers=hdrs,
                refresh_fn=self._make_item_refresh_fn(it),
                range_header=req_range,
                timeline_offset=timeline_offset,
            )
            self.send_response(st)
            for hk, hv in hdrs_list:
                self.send_header(hk, hv)
            self._cors_headers()
            self.end_headers()
            if not head_only and data:
                self.wfile.write(data)
            return

        # HLS item sub-segment / key proxy
        _, hls_segs = self._resolve_hls_subsegments(media_url, hdrs)
        if not hls_segs:
            self.send_error(404, "HLS manifest unavailable")
            return
        _, seg_cache = self._get_hls_caches()
        client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=hdrs)
        if kind == "hkey":
            enc_seg = next((s for s in hls_segs if s.key_url), None)
            if not enc_seg:
                self.send_error(404, "Key missing")
                return
            resp = client.fetch(enc_seg.key_url, headers=hdrs, timeout=10)
            key_bytes = resp.read()
            resp.close()
            self.send_response(resp.status_code)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(key_bytes)))
            self._cors_headers()
            self.end_headers()
            if not head_only:
                self.wfile.write(key_bytes)
            return

        if seg_idx < 0 or seg_idx >= len(hls_segs):
            self.send_error(404, "Segment index out of range")
            return
        target_seg = hls_segs[seg_idx]
        try:
            def _fetch_bytes(u: str) -> bytes:
                r = client.fetch(u, headers=hdrs, timeout=15)
                try:
                    return strip_picture(r.read())
                finally:
                    r.close()

            from .mp4_hls_slicer import format_range_response
            seg_data = seg_cache.get_or_fetch(target_seg.url, _fetch_bytes)
            st, hdrs_list, body_bytes = format_range_response(seg_data, req_range)
            self.send_response(st)
            for hk, hv in hdrs_list:
                self.send_header(hk, hv)
            self._cors_headers()
            self.end_headers()
            if not head_only and body_bytes:
                self.wfile.write(body_bytes)
        except Exception as e:
            log(f"media_server: HLS subseg error {item_key}/{seg_idx}: {e}", logging.WARNING)
            self.send_error(502, "Upstream HLS error")

    def _serve_saved_playlist_media(self, path: str, head_only: bool = False):
        m = re.match(r"^/playlist/([^/]+)/(\d+)/", path)
        if not m:
            self.send_error(404, "Invalid playlist media path")
            return
        pid = urllib.parse.unquote(m.group(1))
        idx = int(m.group(2))
        from ..core.playlists import get_playlist
        pl = get_playlist(pid)
        items = (pl or {}).get("items") or []
        if idx < 0 or idx >= len(items):
            self.send_error(404, "Playlist item not found")
            return
        prefix = f"/playlist/{m.group(1)}/{idx}"
        self._serve_media_item(items, idx, head_only=head_only, persist_queue=False, prefix=prefix)

    def _serve_media(self, path: str, head_only: bool = False):
        """Stream a queued video over HTTP with DLNA streaming headers & Range support."""
        m = re.match(r"^/media/(\d+)/", path)
        if not m:
            self.send_error(404, "Invalid media path")
            return

        idx = int(m.group(1))
        items = get_queue_items()
        if idx < 0 or idx >= len(items):
            self.send_error(404, "Queue item not found")
            return
        self._serve_media_item(items, idx, head_only=head_only, persist_queue=True, prefix=f"/media/{idx}")

    def _serve_media_item(self, items: List[Dict[str, Any]], idx: int, head_only: bool = False, persist_queue: bool = True,
                          prefix: str = ""):
        item = items[idx]
        media_url = normalize_media_url(item.get("media") or item.get("url") or "")
        if not media_url:
            self.send_error(404, "No media URL for item")
            return

        if prefix and _is_hls_url(media_url) and self._serve_item_direct(item, media_url, head_only):
            return

        headers = dict(item.get("headers") or {})
        if not any(k.lower() == "referer" for k in headers):
            import urllib.parse
            parts = urllib.parse.urlsplit(media_url)
            host = parts.netloc
            if "astalavr" in host:
                headers["Referer"] = "https://astalavr.com/"
                headers["Origin"] = "https://astalavr.com"
            else:
                headers["Referer"] = f"{parts.scheme}://{host}/"
                headers["Origin"] = f"{parts.scheme}://{host}"
        if not any(k.lower() == "user-agent" for k in headers):
            headers["User-Agent"] = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36"

        range_hdr = self.headers.get("Range")
        # CDNs like AstalaVR reject requests without a Range header with 403 Forbidden.
        # Ensure we always supply a valid Range upstream.
        upstream_range = range_hdr
        if not upstream_range:
            upstream_range = "bytes=0-0" if head_only else "bytes=0-"
        elif head_only and upstream_range.endswith("-"):
            prefix = upstream_range.rstrip("-")
            upstream_range = f"{prefix}-{prefix.split('=')[-1]}"

        # Collect candidate media URLs to try in priority order
        candidates = []
        if media_url:
            candidates.append(media_url)
        for u in (item.get("medias") or []):
            u_norm = normalize_media_url(u)
            if u_norm and u_norm not in candidates:
                candidates.append(u_norm)
        # Deobfuscate AstalaVR candidate URLs
        for cand_u in list(candidates):
            if "astalavr" in cand_u:
                try:
                    from ..media.deobfuscate import deobfuscate_astala_url
                    deob_u = deobfuscate_astala_url(cand_u)
                    if deob_u and deob_u not in candidates:
                        candidates.insert(0, deob_u)
                except Exception:
                    pass
        # If media_url has quality indicator (e.g. 2048P), synthesize alternate quality rungs as fallbacks
        for alt_q in ("1440P", "1080P", "720P", "2048P", "2160P"):
            for base_u in list(candidates):
                if re.search(r"\b(2048P|2160P|1440P|1080P|720P)\b", base_u, re.I):
                    syn = re.sub(r"\b(2048P|2160P|1440P|1080P|720P)\b", alt_q, base_u, flags=re.I)
                    if syn not in candidates:
                        candidates.append(syn)

        client = FetchClient(pacer=NullPacer(max_bytes=0), default_headers=headers)
        resp = None
        chosen_url = None
        last_err = "No candidates"
        saved_dur = float(item.get("duration") or 0.0)
        candidates.sort(key=lambda u: (u != media_url, u.split("?", 1)[0].rsplit("/", 1)[-1]
                                       != media_url.split("?", 1)[0].rsplit("/", 1)[-1]))
        for cand in candidates:
            if not same_video(cand, media_url, saved_dur, headers, self._get_slicer()):
                last_err = "the saved link no longer works and no alternative is the same video"
                continue
            try:
                r = client.fetch(cand, timeout=12.0, range_header=upstream_range)
                status = r.status_code
                ct = r.headers.get("Content-Type", "")
                if status in (200, 206) and not ("text/html" in ct.lower() and not cand.endswith(".html")):
                    resp = r
                    chosen_url = cand
                    break
                else:
                    r.close()
                    last_err = f"HTTP {status} {ct}"
            except Exception as e:
                last_err = str(e)

        if resp is None:
            # Fallback: dynamically fetch parent page HTML to discover ladder sources
            page_url = item.get("url")
            if page_url and page_url.startswith("http") and not re.search(r'\.(?:mp4|m3u8|webm)(?:\?|$)', page_url, re.I):
                log(f"media_server: initial candidates failed ({last_err}), scraping parent page {page_url} for ladder fallbacks", logging.INFO)
                discovered = extract_page_media_sources(page_url, default_headers=headers)
                for cand in discovered:
                    if cand in candidates or not same_video(cand, media_url, saved_dur, headers, self._get_slicer()):
                        continue
                    try:
                        r = client.fetch(cand, timeout=12.0, range_header=upstream_range)
                        status = r.status_code
                        ct = r.headers.get("Content-Type", "")
                        if status in (200, 206) and not ("text/html" in ct.lower() and not cand.endswith(".html")):
                            resp = r
                            chosen_url = cand
                            item["medias"] = discovered
                            try:
                                items[idx]["medias"] = discovered
                                if persist_queue:
                                    save_queue_items(items)
                            except Exception:
                                pass
                            break
                        else:
                            r.close()
                            last_err = f"HTTP {status} {ct}"
                    except Exception as e:
                        last_err = str(e)

        if resp is None:
            log(f"media_server: all upstream candidates rejected for item #{idx + 1} ({last_err})", logging.WARNING)
            self.send_error(502, f"Upstream rejected media request: {last_err}")
            return

        if chosen_url and chosen_url != media_url:
            log(f"media_server: upstream fallback from {media_url} to working rendition {chosen_url} for item #{idx + 1}", logging.INFO)
            item["media"] = chosen_url
            try:
                items[idx]["media"] = chosen_url
                if persist_queue:
                    save_queue_items(items)
            except Exception:
                pass

        # A renderer given the site's playlist would fetch the segments itself, without the headers
        # and with any picture still in front of them. Serve it one MPEG-TS stream instead.
        if prefix and _is_hls_url(chosen_url):
            if self._serve_item_direct(item, chosen_url, head_only):
                resp.close()
                return
            init_url, segs = self._resolve_hls_subsegments(chosen_url, self._item_source_info(item)[2])
            if segs and not init_url:
                resp.close()
                self._serve_item_ts(items, idx, prefix, head_only)
                return

        try:

            # Extract range length and total length from Content-Range (e.g. bytes 0-0/2233785818)
            cr = resp.headers.get("Content-Range", "")
            cr_match = re.search(r"bytes\s+(\d+)-(\d+)/(\d+)$", cr)
            if cr_match:
                range_len = int(cr_match.group(2)) - int(cr_match.group(1)) + 1
                total_len = cr_match.group(3)
            else:
                tot_m = re.search(r"/(\d+)$", cr)
                total_len = tot_m.group(1) if tot_m else ""
                range_len = None

            if range_hdr:
                self.send_response(206)
                if cr:
                    self.send_header("Content-Range", cr)
                if range_len is not None:
                    self.send_header("Content-Length", str(range_len))
                elif "Content-Length" in resp.headers:
                    self.send_header("Content-Length", resp.headers["Content-Length"])
            else:
                self.send_response(200)
                if total_len:
                    self.send_header("Content-Length", total_len)
                elif "Content-Length" in resp.headers:
                    self.send_header("Content-Length", resp.headers["Content-Length"])

            self.send_header("Content-Type", resp.headers.get("Content-Type", "video/mp4"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("transferMode.dlna.org", "Streaming")
            self.send_header("contentFeatures.dlna.org", DLNA_VOD_CF)

            self._cors_headers()
            self.end_headers()

            if head_only:
                return

            chunk_size = 65536
            while True:
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            resp.close()


class MediaHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class DlnaMediaServer:
    """Manages the DLNA MediaServer HTTP server and background SSDP announcer thread."""

    def __init__(self, host_ip: str, port: int = 43905):
        self.host_ip = host_ip
        self.port = port
        self.httpd: Optional[MediaHTTPServer] = None
        self.ssdp_socks: List[socket.socket] = []
        self._stop_event = threading.Event()
        self._threads: List[threading.Thread] = []
        self._serving = False
        self.mp4_slicer = Mp4HlsSlicer()
        self.combined_ts = CombinedByteStream(self.mp4_slicer)
        self._hls_item_cache: Dict[str, Any] = {}
        self._hls_seg_cache = SegmentCache(max_segments=24)

    def _serve_http(self):
        self._serving = True
        try:
            self.httpd.serve_forever()
        finally:
            self._serving = False

    def start(self):
        # 1. Bind HTTP Server
        server_address = ("0.0.0.0", self.port)
        self.httpd = MediaHTTPServer(server_address, MediaServerHandler)
        self.httpd.host_ip = self.host_ip
        self.httpd.port = self.port
        self.httpd.mp4_slicer = self.mp4_slicer
        self.httpd.combined_ts = self.combined_ts
        self.httpd._hls_item_cache = self._hls_item_cache
        self.httpd._hls_seg_cache = self._hls_seg_cache

        t_http = threading.Thread(target=self._serve_http, daemon=True, name="DlnaMediaServerHTTP")
        t_http.start()
        self._threads.append(t_http)
        log(f"media_server: DLNA MediaServer running at http://{self.host_ip}:{self.port}/desc.xml", logging.INFO)

        # 2. Start SSDP Announcer / Responder
        t_ssdp = threading.Thread(target=self._ssdp_loop, daemon=True, name="DlnaMediaServerSSDP")
        t_ssdp.start()
        self._threads.append(t_ssdp)

    def stop(self):
        self._stop_event.set()
        self._send_byebye()
        try:
            self.combined_ts.close()
        except Exception:
            pass
        try:
            self.mp4_slicer.close()
        except Exception:
            pass
        if self.httpd:
            try:
                if self._serving:
                    self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:
                pass
        for s in self.ssdp_socks:
            try:
                s.close()
            except Exception:
                pass
        self.ssdp_socks.clear()
        log("media_server: stopped cleanly", logging.INFO)

    def _build_notify(self, nts: str, nt: str) -> bytes:
        date_str = email.utils.formatdate(usegmt=True)
        loc = f"http://{self.host_ip}:{self.port}/desc.xml"
        usn = SERVER_UUID if nt == SERVER_UUID else f"{SERVER_UUID}::{nt}"
        msg = (
            f"NOTIFY * HTTP/1.1\r\n"
            f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
            f"CACHE-CONTROL: max-age=1800\r\n"
            f"DATE: {date_str}\r\n"
            f"LOCATION: {loc}\r\n"
            f"NT: {nt}\r\n"
            f"NTS: {nts}\r\n"
            f"SERVER: macOS/14.0 UPnP/1.0 StreamingLanCast/1.0\r\n"
            f"USN: {usn}\r\n"
            f"\r\n"
        )
        return msg.encode("ascii")

    def _build_reply(self, st: str) -> bytes:
        date_str = email.utils.formatdate(usegmt=True)
        loc = f"http://{self.host_ip}:{self.port}/desc.xml"
        usn = SERVER_UUID if st == SERVER_UUID else f"{SERVER_UUID}::{st}"
        msg = (
            f"HTTP/1.1 200 OK\r\n"
            f"CACHE-CONTROL: max-age=1800\r\n"
            f"DATE: {date_str}\r\n"
            f"EXT:\r\n"
            f"LOCATION: {loc}\r\n"
            f"SERVER: macOS/14.0 UPnP/1.0 StreamingLanCast/1.0\r\n"
            f"ST: {st}\r\n"
            f"USN: {usn}\r\n"
            f"\r\n"
        )
        return msg.encode("ascii")

    def _send_alive(self):
        targets = [
            "upnp:rootdevice",
            SERVER_UUID,
            UPNP_MEDIA_SERVER_DEVICE,
            UPNP_CDS_SERVICE,
            UPNP_CMS_SERVICE,
        ]
        dests = [(SSDP_ADDR, SSDP_PORT)]
        renderers_file = os.path.expanduser("~/.streaming-lan-cast/dlna-renderers.json")
        if os.path.exists(renderers_file):
            try:
                with open(renderers_file, "r", encoding="utf-8") as f:
                    rdata = json.load(f)
                for rip in rdata.keys():
                    if rip and not rip.startswith("127.") and rip != self.host_ip:
                        dests.append((rip, SSDP_PORT))
            except Exception:
                pass

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
                if self.host_ip and not self.host_ip.startswith("127."):
                    try:
                        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.host_ip))
                    except Exception:
                        pass
                for dest in dests:
                    for t in targets:
                        try:
                            s.sendto(self._build_notify("ssdp:alive", t), dest)
                        except Exception:
                            pass
        except Exception as e:
            log(f"media_server: SSDP alive broadcast error: {e}", logging.DEBUG)

    def _send_byebye(self):
        targets = [
            "upnp:rootdevice",
            SERVER_UUID,
            UPNP_MEDIA_SERVER_DEVICE,
            UPNP_CDS_SERVICE,
            UPNP_CMS_SERVICE,
        ]
        dests = [(SSDP_ADDR, SSDP_PORT)]
        renderers_file = os.path.expanduser("~/.streaming-lan-cast/dlna-renderers.json")
        if os.path.exists(renderers_file):
            try:
                with open(renderers_file, "r", encoding="utf-8") as f:
                    rdata = json.load(f)
                for rip in rdata.keys():
                    if rip and not rip.startswith("127.") and rip != self.host_ip:
                        dests.append((rip, SSDP_PORT))
            except Exception:
                pass

        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
                if self.host_ip and not self.host_ip.startswith("127."):
                    try:
                        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.host_ip))
                    except Exception:
                        pass
                for dest in dests:
                    for t in targets:
                        try:
                            s.sendto(self._build_notify("ssdp:byebye", t), dest)
                        except Exception:
                            pass
        except Exception:
            pass

    def _ssdp_loop(self):
        """Listen for M-SEARCH broadcasts (multicast + unicast) and respond to MediaServer queries."""
        socks: List[socket.socket] = []
        sock_uni: Optional[socket.socket] = None

        # 1. Multicast listener on INADDR_ANY:1900
        try:
            s_mcast = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s_mcast.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s_mcast.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except AttributeError:
                pass
            s_mcast.bind(("", SSDP_PORT))
            if self.host_ip and not self.host_ip.startswith("127."):
                try:
                    s_mcast.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(self.host_ip))
                except Exception:
                    pass
                mreq = socket.inet_aton(SSDP_ADDR) + socket.inet_aton(self.host_ip)
            else:
                mreq = struct.pack("4sl", socket.inet_aton(SSDP_ADDR), socket.INADDR_ANY)
            s_mcast.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
            socks.append(s_mcast)
        except Exception as e:
            log(f"media_server: failed to bind multicast SSDP listener: {e}", logging.WARNING)

        # 2. Unicast listener on host_ip:1900 (crucial on macOS for direct unicast queries)
        if self.host_ip and not self.host_ip.startswith("127."):
            try:
                s_uni = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
                s_uni.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                try:
                    s_uni.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except AttributeError:
                    pass
                s_uni.bind((self.host_ip, SSDP_PORT))
                socks.append(s_uni)
                sock_uni = s_uni
            except Exception as e:
                log(f"media_server: failed to bind unicast SSDP listener on {self.host_ip}: {e}", logging.DEBUG)

        if not socks:
            log("media_server: no SSDP sockets could be bound", logging.WARNING)
            return

        self.ssdp_socks = socks
        reply_sock = sock_uni or socks[0]
        log(f"media_server: SSDP responder active (listening on {len(socks)} sockets)", logging.INFO)

        # Announce arrival immediately
        self._send_alive()
        last_alive = time.monotonic()

        target_map = {
            "ssdp:all": "ssdp:all",
            "upnp:rootdevice": "upnp:rootdevice",
            SERVER_UUID.lower(): SERVER_UUID,
            UPNP_MEDIA_SERVER_DEVICE.lower(): UPNP_MEDIA_SERVER_DEVICE,
            "urn:schemas-upnp-org:device:mediaserver": UPNP_MEDIA_SERVER_DEVICE,
            UPNP_CDS_SERVICE.lower(): UPNP_CDS_SERVICE,
            "urn:schemas-upnp-org:service:contentdirectory": UPNP_CDS_SERVICE,
            UPNP_CMS_SERVICE.lower(): UPNP_CMS_SERVICE,
            "urn:schemas-upnp-org:service:connectionmanager": UPNP_CMS_SERVICE,
        }
        all_targets = (
            "upnp:rootdevice",
            SERVER_UUID,
            UPNP_MEDIA_SERVER_DEVICE,
            UPNP_CDS_SERVICE,
            UPNP_CMS_SERVICE,
        )

        while not self._stop_event.is_set():
            # Periodic alive notification every 10 seconds
            now = time.monotonic()
            if now - last_alive >= 10.0:
                self._send_alive()
                last_alive = now

            try:
                readable, _, _ = select.select(socks, [], [], 2.0)
            except (OSError, ValueError):
                if self._stop_event.is_set():
                    break
                continue

            for s in readable:
                try:
                    data, addr = s.recvfrom(2048)
                except Exception:
                    continue

                msg = data.decode("utf-8", "replace")
                if "M-SEARCH" not in msg:
                    continue

                st_m = re.search(r"ST:\s*(\S+)", msg, re.IGNORECASE)
                if not st_m:
                    continue

                st = st_m.group(1).strip().strip('"').strip("'")
                st_lower = st.lower()
                if st_lower == "ssdp:all":
                    log(f"media_server: responding to M-SEARCH (ssdp:all) from {addr}", logging.INFO)
                    for target in all_targets:
                        try:
                            reply_sock.sendto(self._build_reply(target), addr)
                        except Exception as e_send:
                            log(f"media_server: SSDP reply error to {addr}: {e_send}", logging.DEBUG)
                elif st_lower in target_map:
                    actual_target = target_map[st_lower]
                    log(f"media_server: responding to M-SEARCH ({actual_target}) from {addr}", logging.INFO)
                    try:
                        reply_sock.sendto(self._build_reply(actual_target), addr)
                    except Exception as e_send:
                        log(f"media_server: SSDP reply error to {addr}: {e_send}", logging.DEBUG)


def start_media_server(host_ip: str = "", port: int = 43905) -> DlnaMediaServer:
    """Start the global DLNA MediaServer singleton."""
    global _ACTIVE_MEDIA_SERVER
    with _SERVER_LOCK:
        if _ACTIVE_MEDIA_SERVER is not None:
            return _ACTIVE_MEDIA_SERVER

        ip = host_ip or lan_ip()
        ms = DlnaMediaServer(host_ip=ip, port=port)
        ms.start()
        _ACTIVE_MEDIA_SERVER = ms
        return ms


def stop_media_server():
    """Stop the global DLNA MediaServer singleton."""
    global _ACTIVE_MEDIA_SERVER
    with _SERVER_LOCK:
        if _ACTIVE_MEDIA_SERVER is not None:
            _ACTIVE_MEDIA_SERVER.stop()
            _ACTIVE_MEDIA_SERVER = None


def is_media_server_running() -> bool:
    with _SERVER_LOCK:
        return _ACTIVE_MEDIA_SERVER is not None and not _ACTIVE_MEDIA_SERVER._stop_event.is_set()


def get_media_server_info() -> Dict[str, Any]:
    items = get_queue_items()
    with _SERVER_LOCK:
        running = _ACTIVE_MEDIA_SERVER is not None and not _ACTIVE_MEDIA_SERVER._stop_event.is_set()
        ip = _ACTIVE_MEDIA_SERVER.host_ip if _ACTIVE_MEDIA_SERVER else lan_ip()
        port = _ACTIVE_MEDIA_SERVER.port if _ACTIVE_MEDIA_SERVER else 43905
    return {
        "ok": True,
        "running": running,
        "host": ip,
        "port": port,
        "url": f"http://{ip}:{port}/desc.xml" if running else "",
        "name": "Streaming LAN Cast (Queue)",
        "count": len(items),
        "items": items,
    }


def refresh_media_server() -> Dict[str, Any]:
    """Re-broadcast SSDP alive and refresh queue items."""
    with _SERVER_LOCK:
        if _ACTIVE_MEDIA_SERVER is not None:
            _ACTIVE_MEDIA_SERVER._send_alive()
    return get_media_server_info()
