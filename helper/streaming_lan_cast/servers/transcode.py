"""On-the-fly H.264 transcode server for sources with incompatible codecs (e.g. AV1)."""

import http.server
import math
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request

from ..config import NO_WINDOW, _PROXY_STATS
from ..core.pacer import NullPacer, PacerBase
from ..utils import _ffmpeg_bin, _PDEATHSIG, log
from .fetch import FetchClient


def _hls_video_codec(url, hdr_map):
    """Best-effort video codec of an HLS source: 'h264', 'av1', 'hevc', or '' if unknown. Reads a
    master's CODECS attribute, else probes the media playlist's fMP4 init segment (#EXT-X-MAP) for its
    codec box. Used to decide whether to transcode a codec the Cast target can't decode (AV1) to H.264."""
    def _name(s):
        s = s.lower()
        if "av01" in s or "av1c" in s:
            return "av1"
        if "hev1" in s or "hvc1" in s or "hvcc" in s:
            return "hevc"
        if "avc1" in s or "avc3" in s or "avcc" in s:
            return "h264"
        return ""
    client = FetchClient(NullPacer(), default_headers=dict(hdr_map or {}))
    try:
        txt = client.fetch_bytes(url, timeout=10, max_bytes=1000000).decode("utf-8", "replace")
    except Exception:
        return ""
    if "#EXT-X-STREAM-INF" in txt:                       # master: the CODECS attribute names the codec
        m = re.search(r'CODECS="([^"]+)"', txt)
        return _name(m.group(1)) if m else ""
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', txt)      # media playlist: read the fMP4 init's codec box
    if not m:
        return ""
    try:
        init = urllib.parse.urljoin(url, m.group(1))
        head = client.fetch_bytes(init, headers={"Range": "bytes=0-8191"}, timeout=10, max_bytes=8192)
        return _name(head.decode("latin1", "replace"))
    except Exception:
        return ""


def _hls_media_parts(url, hdr_map):
    """Resolve an HLS url to its media playlist and return (init_url, [(start_s, seg_url), ...]) with
    URIs absolute and each segment's cumulative start time (following one master -> variant hop). The
    raw byte fetch works for any segment naming."""
    client = FetchClient(NullPacer(max_bytes=5 * 1024 * 1024), default_headers=dict(hdr_map or {}))
    def _get(u):
        return client.fetch_bytes(u, timeout=15, max_bytes=4000000).decode("utf-8", "replace")
    txt = _get(url)
    if "#EXT-X-STREAM-INF" in txt and "#EXTINF" not in txt:
        for ln in txt.splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#"):
                url = urllib.parse.urljoin(url, ln)
                txt = _get(url)
                break
    init = None
    m = re.search(r'#EXT-X-MAP:URI="([^"]+)"', txt)
    if m:
        init = urllib.parse.urljoin(url, m.group(1))
    segs = []
    t = dur = 0.0
    for ln in txt.splitlines():
        ln = ln.strip()
        md = re.match(r"#EXTINF:([\d.]+)", ln)
        if md:
            dur = float(md.group(1))
        elif ln and not ln.startswith("#"):
            segs.append((t, urllib.parse.urljoin(url, ln)))
            t += dur
    return init, segs


def _start_transcode_h264(url, hdr_map, tmpdir, begin=0, max_height=0, pacer=None):
    """Transcode an HLS source a Cast target can't decode (e.g. AV1) into growing H.264+AAC fMP4 HLS in
    tmpdir, as SEPARATE audio and video renditions (init_v/seg_v_* and init_a/seg_a_*), cut on a 4s
    forced-keyframe cadence so segment numbers map to absolute time. The renditions have to stay
    separate: the source interleaves audio ~10s behind video, so a single muxed output would carry the
    audio a whole source-segment behind. The source is fed to ffmpeg as ONE CONTINUOUS stream over stdin (a
    thread fetches init+segments in order): ffmpeg's own HLS demuxer shifts this source's audio
    timestamps by hundreds of ms across segment boundaries, while the plain file demuxer over the same
    bytes keeps them exact. begin > 0 starts the feed at the source segment containing that time (the
    seek-restart path, so a far seek costs seconds instead of waiting for the encode to reach it); the
    output timestamps then run from 0 with both tracks sharing that segment's start as their zero, and
    the serving side re-times them onto the absolute timeline. Returns (Popen, base_seconds) - base is
    the absolute time of the epoch's zero - or None if unavailable."""
    ff = _ffmpeg_bin()
    if not ff:
        return None
    try:
        init_url, segs = _hls_media_parts(url, hdr_map)
    except Exception as e:
        log(f"transcode: source playlist fetch failed ({type(e).__name__})")
        return None
    if not segs:
        return None
    k0 = 0
    for i, (st, _u) in enumerate(segs):
        if st <= begin:
            k0 = i
        else:
            break
    base = segs[k0][0] if k0 else 0.0
    seg_urls = [u for _st, u in segs[k0:]]
    cmd = [ff, "-nostdin", "-loglevel", "error", "-y",
           "-i", "pipe:0",
           "-map", "0:v:0?", "-map", "0:a:0?",
           *(["-vf", f"scale=-2:'min(ih,{int(max_height)})'"] if max_height else []),   # the receiver's height limit
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
           "-profile:v", "high", "-level:v", "4.0",         # pin the codec so the master's CODECS matches (avc1.640028)
           "-force_key_frames", "expr:gte(t,n_forced*4)",   # a keyframe every 4s -> uniform 4s segments
           "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-ar", "48000",
           "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "event",
           # temp_file: a segment is renamed into place only once whole, so "exists" == "complete".
           # Separate audio/video renditions so each track segments on its own PTS (source audio lags).
           "-hls_flags", "independent_segments+temp_file",
           "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init_%v.mp4",
           "-var_stream_map", "v:0,agroup:au,name:v a:0,agroup:au,name:a,default:yes",
           "-master_pl_name", "master.m3u8",
           "-hls_segment_filename", os.path.join(tmpdir, "seg_%v_%05d.m4s"),
           os.path.join(tmpdir, "stream_%v.m3u8")]
    fflog = open(os.path.join(tmpdir, "ffmpeg.log"), "w")
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=fflog, stderr=subprocess.STDOUT,
                            creationflags=NO_WINDOW, preexec_fn=_PDEATHSIG)
    fflog.close()

    def _feed():
        client = FetchClient(pacer=pacer or NullPacer(), default_headers=dict(hdr_map or {}))
        try:
            items = []
            if init_url:
                items.append((None, init_url))
            for st, su in segs[k0:]:
                items.append((st, su))
            for start_s, u in items:
                data = None
                for _ in range(3):
                    try:
                        data = client.fetch_bytes(u, timeout=30, media_t=start_s)
                        break
                    except Exception:
                        time.sleep(1)
                if data is None:
                    log(f"transcode: source segment fetch failed; stopping the feed "
                        f"({u.rsplit('/', 1)[-1][:40]})")
                    break
                proc.stdin.write(data)
            proc.stdin.close()
        except (BrokenPipeError, ValueError, OSError):
            pass    # the encoder exited (cast torn down); nothing left to feed

    threading.Thread(target=_feed, daemon=True).start()
    return proc, base


def _hls_duration(url, hdr_map):
    """Total duration (seconds) of an HLS VOD, summing the media playlist's #EXTINF (following one
    master -> variant hop). 0 if unknown. Used to declare a transcode's full timeline up front so the
    receiver shows the duration and a seek bar immediately, before the transcode has finished."""
    client = FetchClient(NullPacer(max_bytes=5 * 1024 * 1024), default_headers=dict(hdr_map or {}))
    def _get(u):
        return client.fetch_bytes(u, timeout=10, max_bytes=4000000).decode("utf-8", "replace")
    try:
        txt = _get(url)
        if "#EXT-X-STREAM-INF" in txt and "#EXTINF" not in txt:   # master -> follow the first variant
            for ln in txt.splitlines():
                ln = ln.strip()
                if ln and not ln.startswith("#"):
                    txt = _get(urllib.parse.urljoin(url, ln))
                    break
        return round(sum(float(x) for x in re.findall(r'#EXTINF:([\d.]+)', txt)), 3)
    except Exception:
        return 0


def _make_transcode_server(root, duration, source_url, hdr_map, seg_dur=4, tv="", state=None, pacer=None):
    """Serve an on-the-fly transcode as seekable VOD. The receiver loads /manifest.mpd, a static DASH
    MPD declaring the full duration up front (instant total time + seek bar) with SegmentTemplate
    mapping segment N of each track to [N*seg_dur, (N+1)*seg_dur); DASH is the delivery the receiver's
    player places strictly by the segments' internal timestamps (the same path YouTube VOD uses on it).
    Audio and video are SEPARATE representations so each segments on its own PTS and A/V sync holds
    (the source interleaves audio behind video, so a muxed output would drift). Each segment fetch
    long-polls the encoder's matching output; segments are renamed into place when whole (temp_file),
    so existing == complete. A fetch far outside what the current encode will reach soon relaunches
    the encoder at the source segment containing the target (a new 0-based epoch subdir); epoch
    segments are re-timed onto the absolute timeline as they are served (tfdt/sidx shifted by the
    epoch base), so a far seek starts in seconds instead of waiting for the encode to catch up. The
    equivalent HLS playlists stay served for debugging. Cast target + loopback only."""
    nseg = int(math.ceil(duration / seg_dur)) if duration > 0 else 0
    st = state if state is not None else {}
    st.setdefault("epochs", [{"base": 0.0, "dir": root}])   # oldest -> newest
    st.setdefault("lock", threading.Lock())
    st.setdefault("restarted", 0.0)
    st.setdefault("ts", {})    # per-track fMP4 timescales, read from the root inits

    def _boxes(d, s, e):
        i = s
        while i + 8 <= e:
            sz = int.from_bytes(d[i:i + 4], "big")
            if sz < 8:
                break
            yield d[i + 4:i + 8], i, sz
            i += sz

    def _timescale(kind):
        ts = st["ts"].get(kind)
        if ts:
            return ts
        try:
            d = open(os.path.join(root, f"init_{kind}.mp4"), "rb").read()
            i = d.find(b"mdhd")
            ver = d[i + 4]
            ts = int.from_bytes(d[i + 16:i + 20], "big") if ver == 0 else int.from_bytes(d[i + 24:i + 28], "big")
        except (OSError, ValueError, IndexError):
            ts = 48000 if kind == "a" else 12288
        st["ts"][kind] = ts
        return ts

    def _retime(data, base, tscale):
        # shift a 0-based epoch segment onto the absolute timeline: add the epoch base to the tfdt
        # baseMediaDecodeTime and the sidx earliest_presentation_time (the player places by these)
        if base <= 0:
            return data
        b = bytearray(data)
        off = int(round(base * tscale))
        for typ, i, sz in _boxes(b, 0, len(b)):
            if typ == b"sidx":
                ver = b[i + 8]
                sts = int.from_bytes(b[i + 16:i + 20], "big")
                soff = int(round(base * sts))
                if ver == 0:
                    cur = int.from_bytes(b[i + 20:i + 24], "big")
                    b[i + 20:i + 24] = (cur + soff).to_bytes(4, "big")
                else:
                    cur = int.from_bytes(b[i + 20:i + 28], "big")
                    b[i + 20:i + 28] = (cur + soff).to_bytes(8, "big")
            elif typ == b"moof":
                for _t2, i2, s2 in ((t, o, s) for t, o, s in _boxes(b, i + 8, i + sz) if t == b"traf"):
                    for t3, i3, _s3 in _boxes(b, i2 + 8, i2 + s2):
                        if t3 == b"tfdt":
                            ver = b[i3 + 8]
                            if ver == 0:
                                cur = int.from_bytes(b[i3 + 12:i3 + 16], "big")
                                b[i3 + 12:i3 + 16] = (cur + off).to_bytes(4, "big")
                            else:
                                cur = int.from_bytes(b[i3 + 12:i3 + 20], "big")
                                b[i3 + 12:i3 + 20] = (cur + off).to_bytes(8, "big")
        return bytes(b)

    def _frontier(ep):
        try:
            ns = [int(f[6:11]) for f in os.listdir(ep["dir"])
                  if f.startswith("seg_v_") and f.endswith(".m4s")]
            return max(ns) if ns else -1
        except (OSError, ValueError):
            return -1

    def _maybe_restart(t_abs):
        # the owning epoch won't produce this segment soon: relaunch the encoder right at the source
        # segment containing the target instead of making the receiver wait out the encode
        with st["lock"]:
            ep = st["epochs"][-1]
            proc = st.get("proc")
            alive = proc is not None and proc.poll() is None
            j = int((t_abs - ep["base"]) // seg_dur)
            if alive and 0 <= j <= _frontier(ep) + 12:
                return
            if time.monotonic() - st["restarted"] < 10:    # a fresh epoch needs a few seconds to flow
                return
            nd = os.path.join(root, f"e{int(t_abs)}")
            os.makedirs(nd, exist_ok=True)
            tc = _start_transcode_h264(source_url, hdr_map, nd, begin=t_abs,
                                       max_height=(state or {}).get("max_height", 0),
                                       pacer=pacer)
            if tc:
                try:
                    if alive:
                        proc.terminate()
                except Exception:
                    pass
                st["proc"] = tc[0]
                st["epochs"].append({"base": tc[1], "dir": nd})
                st["restarted"] = time.monotonic()
                log(f"transcode: {int(t_abs)}s is outside the encode frontier -> "
                    f"restarting the encoder there (epoch base {tc[1]:.1f}s)")

    def _mpd():
        return (f'<?xml version="1.0" encoding="utf-8"?>\n'
                f'<MPD xmlns="urn:mpeg:dash:schema:mpd:2011"'
                f' profiles="urn:mpeg:dash:profile:isoff-live:2011" type="static"'
                f' mediaPresentationDuration="PT{duration:.3f}S" minBufferTime="PT{seg_dur}S">\n'
                f' <Period id="0" start="PT0S">\n'
                f'  <AdaptationSet id="0" contentType="video" mimeType="video/mp4" segmentAlignment="true">\n'
                f'   <SegmentTemplate timescale="1" duration="{seg_dur}" startNumber="0"'
                f' initialization="init_v.mp4" media="seg_v_$Number%05d$.m4s"/>\n'
                f'   <Representation id="0" codecs="avc1.640028" bandwidth="3000000"/>\n'
                f'  </AdaptationSet>\n'
                f'  <AdaptationSet id="1" contentType="audio" mimeType="audio/mp4" segmentAlignment="true">\n'
                f'   <SegmentTemplate timescale="1" duration="{seg_dur}" startNumber="0"'
                f' initialization="init_a.mp4" media="seg_a_$Number%05d$.m4s"/>\n'
                f'   <Representation id="1" codecs="mp4a.40.2" bandwidth="160000" audioSamplingRate="48000">\n'
                f'    <AudioChannelConfiguration'
                f' schemeIdUri="urn:mpeg:dash:23003:3:audio_channel_configuration:2011" value="2"/>\n'
                f'   </Representation>\n'
                f'  </AdaptationSet>\n'
                f' </Period>\n'
                f'</MPD>\n').encode()

    def _master():
        # Real master: a video rendition + a default audio group, codecs declared so the receiver inits
        # its H.264/AAC decoders up front. avc1.640028 = H.264 High@4.0 (pinned by ffmpeg's -profile/
        # -level); mp4a.40.2 = AAC-LC.
        return ('#EXTM3U\n#EXT-X-VERSION:7\n'
                '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="au",NAME="audio",DEFAULT=YES,AUTOSELECT=YES,'
                'URI="stream_a.m3u8"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=3200000,CODECS="avc1.640028,mp4a.40.2",AUDIO="au"\n'
                'stream_v.m3u8\n').encode()

    def _playlist(init, seg_prefix):
        out = ["#EXTM3U", "#EXT-X-VERSION:7", f"#EXT-X-TARGETDURATION:{seg_dur + 1}",
               "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-MEDIA-SEQUENCE:0",
               f'#EXT-X-MAP:URI="{init}"']
        for i in range(nseg):
            d = seg_dur if i < nseg - 1 else max(0.1, duration - (nseg - 1) * seg_dur)
            out += [f"#EXTINF:{d:.3f},", f"{seg_prefix}{i:05d}.m4s"]
        out.append("#EXT-X-ENDLIST")
        return ("\n".join(out) + "\n").encode()

    def _read_whole(fpath):
        # a segment counts once its top-level MP4 boxes close exactly at EOF (temp_file makes the rename
        # atomic; the box check also guards against a half-written read)
        try:
            with open(fpath, "rb") as f:
                data = f.read()
        except OSError:
            return None
        i = 0
        while i + 8 <= len(data):
            sz = int.from_bytes(data[i:i + 4], "big")
            if sz < 8 or i + sz > len(data):
                return None
            i += sz
        return data if data and i == len(data) else None

    _dbg = {"pl": False, "seg": False}   # log the first playlist + first segment fetch only

    class _TCHandler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def _cors(self, extra=()):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Cache-Control", "no-store")
            for k, v in extra:
                self.send_header(k, v)

        def _send(self, body, ctype):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self._cors([("Content-Length", str(len(body)))])
            self.end_headers()
            self.wfile.write(body)
            _PROXY_STATS["bytes_served"] += len(body)

        def do_GET(self):
            if self.client_address[0] not in (tv, "127.0.0.1"):
                self.send_error(403)
                return
            p = self.path.split("?", 1)[0]
            m_id = re.match(r"^/[0-9a-f]{8}(/.*)$", p)
            if m_id:
                p = m_id.group(1)
            if p.endswith("manifest.mpd") or p.endswith(".mpd"):
                if not _dbg["pl"]:
                    _dbg["pl"] = True
                    log(f"transcode: receiver fetched the manifest ({nseg} segs, {int(duration)}s) "
                        f"client {self.client_address[0]}")
                self._send(_mpd(), "application/dash+xml")
                return
            if p.endswith("master.m3u8"):
                self._send(_master(), "application/vnd.apple.mpegurl")
                return
            if p.endswith("stream_v.m3u8"):
                self._send(_playlist("init_v.mp4", "seg_v_"), "application/vnd.apple.mpegurl")
                return
            if p.endswith("stream_a.m3u8"):
                self._send(_playlist("init_a.mp4", "seg_a_"), "application/vnd.apple.mpegurl")
                return
            m_init = re.match(r"/(init_[va]\.mp4)$", p)
            m_seg = re.match(r"/seg_([va])_(\d+)\.m4s$", p)
            data = None
            if m_init:
                fpath = os.path.join(root, m_init.group(1))    # fMP4 init (moov), written before seg 0
                deadline = time.monotonic() + 30
                while data is None and time.monotonic() < deadline:
                    data = _read_whole(fpath)
                    if data is None:
                        time.sleep(0.3)
            elif m_seg:
                kind, num = m_seg.group(1), int(m_seg.group(2))
                if num >= nseg + 2:
                    self.send_error(404)
                    return
                t_abs = num * seg_dur
                deadline = time.monotonic() + 40
                base = 0.0
                while time.monotonic() < deadline:    # long-poll the encoder's output
                    with st["lock"]:
                        ep = st["epochs"][0]
                        for e in reversed(st["epochs"]):   # newest epoch covering this time
                            if t_abs >= e["base"] - 0.5:
                                ep = e
                                break
                    j = max(0, int((t_abs - ep["base"]) // seg_dur))
                    fpath = os.path.join(ep["dir"], f"seg_{kind}_{j:05d}.m4s")
                    # hold a segment until the same index of the other track exists too, so the receiver
                    # gets audio and video for a window together (a track appended much later than the
                    # other desyncs some TVs' MSE); a pair the encoder is long past serves solo
                    other = os.path.join(ep["dir"], f"seg_{'a' if kind == 'v' else 'v'}_{j:05d}.m4s")
                    data = _read_whole(fpath)
                    if data is not None:
                        if os.path.exists(other):
                            base = ep["base"]
                            break
                        try:
                            if time.time() - os.path.getmtime(fpath) > 6:
                                base = ep["base"]
                                break
                        except OSError:
                            pass
                        data = None
                    else:
                        _maybe_restart(t_abs)
                    time.sleep(0.25)
                if data is not None and base > 0:
                    data = _retime(data, base, _timescale(kind))
            else:
                self.send_error(404)
                return
            if data is None:
                log(f"transcode: {p} not ready -> 404")
                self.send_error(404)
                return
            if not _dbg["seg"]:
                _dbg["seg"] = True
                log(f"transcode: receiver fetched {p} ({len(data)} bytes)")
            self._send(data, "video/mp4")

    return _TCHandler
