"""Site plugin for Kick (kick.com)."""

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional

from ..core.source import Source
from ..utils import log
from .base import SitePlugin

_KICK_LIVE: Dict[str, bool] = {}
_KICK_REC: Dict[str, tuple] = {}
_REC_INF: Dict[str, str] = {}


class KickPlugin(SitePlugin):
    id: str = "kick"
    domains: List[str] = ["kick.com"]

    def resolve_live_or_recording(self, page_url: str, quality: str = "") -> Dict[str, Any]:
        """Queries Kick API for running channel livestream and recorded VOD playlist."""
        from ..servers.hls_proxy import _cf_get, _parse_master_variants
        m = re.match(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_.-]+)", page_url or "")
        if not m:
            return {"live": None, "rec": ""}
        slug = m.group(1)
        hit = _KICK_REC.get(slug)
        if hit and time.time() - hit[1] < 60:
            return {"live": _KICK_LIVE.get(slug), "rec": hit[0]}

        rec = ""
        live_id = None
        try:
            st, body = _cf_get(f"https://kick.com/api/v2/channels/{slug}")
            if st == 200:
                live_id = (json.loads(body).get("livestream") or {}).get("id")
                _KICK_LIVE[slug] = bool(live_id)

            uuid = ""
            if live_id:
                st, body = _cf_get(f"https://kick.com/api/v1/channels/{slug}")
                for ls in (json.loads(body).get("previous_livestreams") or []) if st == 200 else []:
                    if ls.get("id") == live_id:
                        uuid = (ls.get("video") or {}).get("uuid") or ""
                        break
            if uuid:
                st, body = _cf_get(f"https://kick.com/api/v1/video/{uuid}")
                master = json.loads(body).get("source") if st == 200 else ""
                if master:
                    st, text = _cf_get(master)
                    variants = _parse_master_variants(master, text) if st == 200 else []
                    if variants:
                        want = re.match(r"(\d+)", quality or "")
                        pick = next((v for v in variants if want and int(v.get("height") or 0) == int(want.group(1))), None)
                        pick = pick or variants[0]
                        rec = pick["url"]
                        _REC_INF[rec] = pick.get("inf", "")
                        log(f"recording: kick keeps one of this broadcast ({pick['quality']} of {len(variants)} offered)")
            if not rec:
                log("recording: kick keeps none of this broadcast" + ("" if live_id else " (not live)"))
        except Exception as e:
            log(f"recording: kick lookup failed: {type(e).__name__}: {str(e)[:60]}")
        _KICK_REC[slug] = (rec, time.time())
        return {"live": _KICK_LIVE.get(slug), "rec": rec}

    def resolve_source(
        self,
        url: str,
        headers: Dict[str, str],
        caps: Any,
        quality: str = "best",
        extra: Optional[Dict[str, Any]] = None,
    ) -> Optional[List[Source]]:
        from ..resolvers.kick import KickResolver
        return KickResolver.resolve(url, hmap=headers, caps=caps, quality=quality, extra=extra)

    def extract_metadata(self, page_url: str) -> Dict[str, Any]:
        """Extracts Kick channel live session title, category, username and avatar."""
        m = re.match(r"https?://(?:www\.)?kick\.com/([A-Za-z0-9_.-]+)/?$", page_url or "")
        if not m:
            return {}
        from ..servers.hls_proxy import _cf_get
        try:
            st, body = _cf_get(f"https://kick.com/api/v2/channels/{m.group(1)}")
            j = json.loads(body) if st == 200 else {}
            ls, user = j.get("livestream") or {}, j.get("user") or {}
            title = ls.get("session_title") or ""
            cat = ((ls.get("categories") or [{}])[0] or {}).get("name") or ""
            sub = " · ".join(x for x in (user.get("username") or m.group(1), cat) if x)
            img = user.get("profile_pic") or ""
            return {"title": title, "sub": sub, "img": img}
        except Exception:
            return {}
