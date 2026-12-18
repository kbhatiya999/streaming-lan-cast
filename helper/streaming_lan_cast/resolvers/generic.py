"""Generic Resolver for sniffed media streams and direct URLs."""

import json
import logging
from typing import Dict, List, Optional

from ..core.session import DeviceCaps
from ..core.source import Source
from ..media.probe import probe
from .base import BaseResolver


class GenericResolver(BaseResolver):
    """Universal resolver: whatever the page sniffed (HLS, DASH, a file), described by the probe."""

    @property
    def name(self) -> str:
        return "generic"

    def can_resolve(self, url: str, hmap: Optional[Dict[str, str]] = None) -> bool:
        # GenericResolver serves as universal fallback
        return bool(url)

    def resolve(
        self,
        url: str,
        hmap: Optional[Dict[str, str]] = None,
        caps: Optional[DeviceCaps] = None,
        quality: Optional[str] = None,
        extra: Optional[Dict] = None,
    ) -> List[Source]:
        extra_dict = dict(extra or {})
        want_pick = quality not in (None, "", "best")
        src = probe([url], hmap, guess=want_pick)
        if not src.castable:
            from ..utils import log
            from ..core.engine import _resolve_hls_url
            log(f"resolver: {url} is not a media URL; trying streamlink")
            hls_url = _resolve_hls_url(url, quality, hmap, caps)
            if hls_url:
                hls_src = probe([hls_url], hmap, guess=False)
                if hls_src.castable or hls_src.reason == "drm":
                    hls_src.resolver = "generic"
                    return [hls_src]
            from ..utils import _ytdlp_cmd, _ytdlp_env
            ytdlp = _ytdlp_cmd()
            if ytdlp:
                import subprocess
                ua = ""
                for k, v in (hmap or {}).items():
                    if k.lower() == "user-agent" and v:
                        ua = str(v)
                        break
                cmd = ytdlp + ["-f", "b[ext=mp4]/b", "-g", "--no-warnings", "--no-playlist"]
                if ua:
                    cmd += ["--user-agent", ua]
                cmd.append(url)
                try:
                    res = subprocess.run(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        env=_ytdlp_env(),
                        timeout=15,
                    )
                    if res.returncode == 0 and res.stdout.strip():
                        y_urls = [u.strip() for u in res.stdout.strip().splitlines() if u.strip().startswith("http")]
                        for yu in y_urls:
                            y_src = probe([yu], hmap, guess=False)
                            if y_src.castable:
                                y_src.resolver = "generic-ytdlp"
                                log(f"resolver: yt-dlp resolved {url[:60]} -> {yu[:80]}", logging.INFO)
                                return [y_src]
                        log(
                            f"resolver: yt-dlp returned {len(y_urls)} non-castable url(s) for {url[:60]}",
                            logging.INFO,
                        )
                    else:
                        err = (res.stderr or res.stdout or "").strip().replace("\n", " ")[:200]
                        log(
                            f"resolver: yt-dlp exit={res.returncode} for {url[:60]}: {err}",
                            logging.INFO,
                        )
                except Exception as e:
                    log(f"resolver: yt-dlp fallback failed for {url[:60]}: {e}", logging.INFO)
            else:
                log("resolver: yt-dlp binary not found", logging.INFO)
            return []
        src.resolver = "generic"

        def _urls(key):
            try:
                return [u for u in json.loads(extra_dict.get(key) or "[]") if isinstance(u, str) and u]
            except Exception:
                return []

        src.dvr_urls = _urls("dvr_media")
        fbs = _urls("fallback_media")
        src.extras = {"fallbacks": fbs, "dvr_urls": src.dvr_urls}
        # other sniffed playlists for the same media: alternates, described as the primary is
        for fb in fbs:
            if fb != url:
                src.alternates.append(Source(protocol=src.protocol, url=fb, timeline=src.timeline,
                                             auth=src.auth, resolver="generic-fallback"))
        return [src]
