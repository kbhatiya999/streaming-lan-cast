"""stitched-mp4: an fMP4 HLS VOD served as one seekable MP4 file (init + segments, with a sidx), for a
renderer that plays fMP4 files but chokes on fMP4 playlists (4XVR on the Quest)."""

import logging
import urllib.parse

from ..core.profile import WatchPolicy
from ..core.session import MediaSession
from ..drivers.dlna import didl_vod
from ..utils import log
from .base import ParamSpec, Strategy

MAX_PLAYLIST_BYTES = 5 * 1024 * 1024   # a media playlist is KBs; more means the URL is a video file


def _measuring_allowed(ctx) -> bool:
    """Whether [site_allow] lets this cast's site be measured (the page's site, not the CDN host)."""
    from . import extract_site, is_tag_allowed
    page = getattr(ctx.args, "url", "") or ctx.target
    return is_tag_allowed(extract_site(page), "measures")


def peak_bandwidth(src) -> int:
    """The declared peak bitrate (bits/s) every fMP4 rendition carries, else 0. With it, segment sizes
    can be reserved instead of measured (servers/hls_stitch.reserve_and_build)."""
    rs = [r for r in (getattr(src, "renditions", None) or []) if r.url]
    if not rs or not all((r.bandwidth or 0) > 0 for r in rs):
        return 0
    return max(r.bandwidth for r in rs)


class StitchedMp4(Strategy):
    id = "stitched-mp4"
    label = "Stitched MP4 file"
    requests = "measures"
    params = [ParamSpec("index", "enum", "sidx", "Seek index", ["sidx", "none"]),
              ParamSpec("sizes", "enum", "reserve", "Segment sizes", ["reserve", "measure"])]

    def requests_for(self, src):
        # sizes are reserved (from the declared peak, or from segment 0 and the height when none is
        # declared): nothing is measured, the site sees a player
        return "player"

    def accepts(self, src, caps):
        if not caps.file_fmp4:
            return False, "receiver doesn't play fMP4 files"
        if caps.transport == "cast":
            return False, "Cast receivers play fMP4 HLS directly"
        if caps.hls_fmp4:
            return False, "receiver plays fMP4 playlists itself"
        if src is None:
            return True, "fMP4 VOD as one seekable file"
        if src.protocol != "hls" or src.container != "fmp4":
            return False, "needs an fMP4 HLS source"
        if not src.is_vod:
            return False, "needs a VOD, not live"
        return True, "fMP4 VOD as one seekable file"

    def start(self, ctx):
        from ..servers.fetch import FetchClient
        from ..servers.hls_stitch import StitchedSegmentIndex, make_stitched_mp4_server
        from ..servers.manifest import ManifestAST

        from ..servers.fetch import FetchError

        if ctx.src is not None and ctx.src.protocol != "hls":
            # a pin forces this past accepts(); a progressive file has no playlist to stitch
            log(f"{self.id}: source is {ctx.src.protocol}, not an HLS playlist; not starting "
                "(remove the saved pin for this site)", logging.WARNING)
            return None
        client = FetchClient(pacer=ctx.pacer, default_headers=ctx.hmap)
        url = ctx.target

        def playlist(u):
            try:
                return ManifestAST.from_string(
                    client.fetch_bytes(u, timeout=8.0, max_bytes=MAX_PLAYLIST_BYTES).decode("utf-8", "replace"))
            except FetchError as e:
                log(f"{self.id}: {u[:80]} isn't a playlist ({e.reason})", logging.WARNING)
                return None

        ast = playlist(url)
        if ast is None:
            return None
        peak = 0
        if ctx.rendition is not None and (ctx.rendition.bandwidth or 0) > 0 and not ast.is_master:
            peak = int(ctx.rendition.bandwidth)
        if ast.is_master and ast.variants:
            # a stitched file is one rendition: the shared chooser picks it
            from ..media.renditions import choose
            choice = choose(ctx.src, ctx.caps, ctx.quality) if ctx.src.is_master else None
            if choice and choice.rendition:
                url = choice.rendition.url
                peak = int(choice.rendition.bandwidth or 0)
                log(f"media: stitched rendition {choice.describe()}")
            else:
                top = max(ast.variants, key=lambda v: (v.bandwidth or 0, v.height or 0))
                url = urllib.parse.urljoin(url, top.uri)
                peak = int(top.bandwidth or 0)
            ast = playlist(url)
            if ast is None:
                return None
        if not (ast.is_fmp4 and ast.init_map_uri and ast.segments):
            log(f"{self.id}: the playlist isn't fMP4 with segments", logging.WARNING)
            return None
        init_full = urllib.parse.urljoin(url, ast.init_map_uri)
        seg_fulls = [urllib.parse.urljoin(url, seg.uri) for seg in ast.segments]
        log(f"media: synthesizing a stitched MP4 from {len(seg_fulls)} fMP4 segments")
        extinf = [seg.duration for seg in ast.segments]
        index = None
        if self.param(ctx, "sizes") != "measure" and self.param(ctx, "index") == "sidx":
            if not peak and ctx.src is not None:
                peak = peak_bandwidth(ctx.src)
            index = StitchedSegmentIndex.reserve_and_build(init_full, seg_fulls, extinf, peak,
                                                           auth_headers=ctx.hmap, pacer=ctx.pacer)
        if index is None and self.requests_for(ctx.src) == "player" and not _measuring_allowed(ctx):
            log(f"{self.id}: sizes can't be reserved (no declared peak bitrate or durations) and measuring "
                "isn't allowed on this site; not starting", logging.WARNING)
            return None
        if index is None:
            index = StitchedSegmentIndex.probe_and_build(init_full, seg_fulls, auth_headers=ctx.hmap,
                                                         extinf=extinf,
                                                         index=self.param(ctx, "index") == "sidx",
                                                         pacer=ctx.pacer)
        from ..servers import media_path
        mpath = media_path(getattr(ctx.args, "url", ""), ctx.title, "mp4", media_url=ctx.target)
        httpd, local_url = make_stitched_mp4_server(index, bind_ip=ctx.ip, port=ctx.args.port, auth_headers=ctx.hmap, media_url_path=mpath, pacer=ctx.pacer)
        mime = "video/mp4"
        return MediaSession(local_url=local_url, mime_type=mime, title=ctx.title, is_vod=True,
                            duration=float(ast.total_duration() or 0), meta=didl_vod(local_url, ctx.title, mime=mime),
                            httpd=httpd, cleanups=ctx.cleanups, watch_policy=WatchPolicy.RELAXED_SEEKABLE)
