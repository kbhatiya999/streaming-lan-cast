"""CandidatePool: Manages prioritized media candidates, ladder rungs, probing, and deobfuscation."""

import json
import logging
import re
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

from ..core.source import Rendition, Source
from ..media.probe import playlist_fetcher, probe as probe_source
from ..media.renditions import choose
from ..sites.base import SitePlugin
from ..sites.registry import SiteRegistry
from ..utils import log
from ..utils.network import normalize_media_url

_PREVIEW_RE = re.compile(r"preview|trailer|teaser|sample|\bfree_|heatmap", re.IGNORECASE)
_SLUG_STOP_WORDS = frozenset({
    "video", "videos", "watch", "embed", "movie", "film", "original",
    "free", "porn", "full", "the", "and", "for", "from", "with", "into",
})


def _extract_slug_tokens(page_url: str) -> List[str]:
    """Extract meaningful lowercase slug tokens from a page URL's pathname."""
    if not page_url:
        return []
    try:
        path = urllib.parse.urlparse(page_url).path or ""
    except Exception:
        return []
    if re.search(r"\.(mp4|m3u8|mpd|webm|ts)$", path.lower()):
        return []
    segments = [s for s in path.split("/") if s]
    if not segments:
        return []
    # Pick the most descriptive segment (longest non-numeric segment)
    best_seg = ""
    for seg in reversed(segments):
        cleaned = re.sub(r"\.[a-z0-9]{2,5}$", "", seg.lower())
        if re.fullmatch(r"[0-9a-f-]+", cleaned) and len(cleaned) >= 8:
            continue
        if len(cleaned) > len(best_seg):
            best_seg = cleaned
    if not best_seg:
        return []
    tokens = [
        tok for tok in re.split(r"[-_\s]+", best_seg)
        if len(tok) >= 3 and not tok.isdigit() and tok not in _SLUG_STOP_WORDS
    ]
    return tokens


def filter_candidate_urls(urls: List[str], page_url: str = "") -> List[str]:
    """Filter out preview/trailer URLs and unrelated slug URLs when canonical matches exist."""
    if not urls:
        return []
    deduped: List[str] = []
    for u in urls:
        if isinstance(u, str) and u and u not in deduped:
            deduped.append(u)

    non_preview = [u for u in deduped if not _PREVIEW_RE.search(u)]
    pool = non_preview if non_preview else deduped

    slug_tokens = _extract_slug_tokens(page_url)
    if len(slug_tokens) >= 2 and non_preview:
        min_matches = 2
        slug_matched = []
        for u in pool:
            u_low = u.lower()
            matches = sum(1 for tok in slug_tokens if tok in u_low)
            if matches >= min_matches:
                slug_matched.append(u)
        if slug_matched:
            return slug_matched

    return pool


def _parse_total_bytes(headers: Any) -> int:
    """Parse total byte length from Content-Range or Content-Length headers."""
    if not headers:
        return 0
    cr = headers.get("Content-Range") or headers.get("content-range") or ""
    if cr:
        m = re.search(r"/\s*(\d+)", str(cr))
        if m:
            try:
                return int(m.group(1))
            except ValueError:
                pass
    cl = headers.get("Content-Length") or headers.get("content-length") or ""
    if cl:
        try:
            return int(str(cl).strip())
        except ValueError:
            pass
    return 0


class CandidatePool:
    """Manages prioritized media candidate URLs, ladder ranking, probe verification, and deobfuscation."""

    def __init__(
        self,
        site_plugin: Optional[SitePlugin] = None,
        headers: Optional[Dict[str, str]] = None,
        page_url: str = "",
    ):
        self.plugin = site_plugin or SiteRegistry.resolve("")
        self.headers = dict(headers or {})
        self.page_url = page_url or ""
        self.candidates: List[str] = []
        self.picked_url: str = ""
        self.ladder: Dict[int, str] = {}

    def add_ladder(self, raw_ladder: Any, dev_caps: Any, quality: str = "best") -> Optional[str]:
        """Decodes raw ladder JSON or dict {height: url}, ranks using choose(), and queues candidates."""
        if not raw_ladder:
            return None
        lad = {}
        if isinstance(raw_ladder, str):
            try:
                lad = json.loads(raw_ladder)
            except Exception:
                lad = {}
        elif isinstance(raw_ladder, dict):
            lad = raw_ladder

        parsed_ladder = {}
        for k, v in lad.items():
            try:
                h = int(k)
                u = normalize_media_url(v)
                if isinstance(u, str) and u.startswith(("http://", "https://")):
                    parsed_ladder[h] = u
            except (ValueError, TypeError):
                continue
        if parsed_ladder:
            allowed = set(filter_candidate_urls(list(parsed_ladder.values()), self.page_url))
            parsed_ladder = {h: u for h, u in parsed_ladder.items() if u in allowed}
        self.ladder = parsed_ladder
        if not self.ladder:
            return None

        page_src = Source(
            renditions=[
                Rendition(url=u, height=h, id=f"{h}p")
                for h, u in sorted(self.ladder.items(), reverse=True)
            ]
        )
        pc = choose(page_src, dev_caps, quality)
        if pc.rendition:
            self.picked_url = pc.rendition.url
            log(f"candidates: page ladder {sorted(self.ladder, reverse=True)} -> {pc.describe()}")
            if self.picked_url not in self.candidates:
                self.candidates.append(self.picked_url)

        # Append remaining ladder rungs in descending quality
        for h, u in sorted(self.ladder.items(), reverse=True):
            if u not in self.candidates:
                self.candidates.append(u)

        return self.picked_url

    def add_candidates(self, urls: Any) -> None:
        """Appends URLs to candidate pool in priority order without duplicates."""
        if not urls:
            return
        if isinstance(urls, str):
            try:
                parsed = json.loads(urls)
                if isinstance(parsed, list):
                    urls = parsed
                else:
                    urls = [urls]
            except Exception:
                urls = [urls]
        if not isinstance(urls, (list, tuple)):
            urls = [urls]

        for item in urls:
            u = normalize_media_url(item) if isinstance(item, str) else ""
            if u and u.startswith(("http://", "https://")) and u not in self.candidates:
                self.candidates.append(u)
        self.candidates = filter_candidate_urls(self.candidates, self.page_url)

    def resolve_best_playable(
        self,
        fetcher: Any = None,
        probe_media: bool = False,
    ) -> Tuple[str, Optional[Source], bool]:
        """Probes candidates, deobfuscating URLs when needed, and returns (chosen_url, Source, from_page).

        1. Tests HTTP accessibility (status 200/206).
        2. Applies SitePlugin.deobfuscate_url() if direct probe fails.
        3. Probes the winning candidate into a Source object.
        """
        if not self.candidates:
            return "", None, False

        pf = fetcher or playlist_fetcher()
        verified_pool: List[str] = []
        cand_sizes: Dict[str, int] = {}
        chosen_url = ""

        def _is_direct_file(url_str: str) -> bool:
            base = url_str.split("?")[0].lower()
            return not base.endswith((".m3u8", ".mpd"))

        def _is_accessible_media(resp_obj, url_str: str) -> bool:
            if resp_obj is None or resp_obj.status_code not in (200, 206):
                return False
            hdrs = getattr(resp_obj, "headers", None) or {}
            ct = (hdrs.get("Content-Type") or hdrs.get("content-type") or "").lower()
            is_html_seg = url_str.split("?")[0].lower().endswith(".html")
            if "text/html" in ct and not is_html_seg:
                return False
            if hasattr(resp_obj, "read") and not is_html_seg:
                try:
                    head = resp_obj.read(128) or b""
                    if head.lstrip()[:15].lower().startswith((b"<!doctype", b"<html")):
                        return False
                except Exception:
                    pass
            return True

        for cand_u in self.candidates:
            try:
                resp = pf.fetch(cand_u, headers=self.headers, range_header="bytes=0-100", timeout=3)
                if _is_accessible_media(resp, cand_u):
                    if _is_direct_file(cand_u):
                        sz = _parse_total_bytes(getattr(resp, "headers", None))
                        if sz > 0:
                            cand_sizes[cand_u] = sz
                    resp.close()
                    verified_pool.append(cand_u)
                    if not chosen_url:
                        chosen_url = cand_u
                    continue
                if resp is not None:
                    resp.close()
            except Exception as e_pf:
                log(f"candidates: probe candidate {cand_u[:50]} error: {e_pf}", logging.DEBUG)

            # Try site plugin deobfuscation if direct request failed (e.g. AstalaVR)
            deob_u = self.plugin.deobfuscate_url(cand_u)
            if deob_u and deob_u != cand_u:
                try:
                    resp2 = pf.fetch(deob_u, headers=self.headers, range_header="bytes=0-100", timeout=3)
                    if _is_accessible_media(resp2, deob_u):
                        if _is_direct_file(deob_u):
                            sz2 = _parse_total_bytes(getattr(resp2, "headers", None))
                            if sz2 > 0:
                                cand_sizes[deob_u] = sz2
                        resp2.close()
                        log(f"candidates: candidate deobfuscated: {deob_u[:50]} (HTTP {resp2.status_code})")
                        verified_pool.append(deob_u)
                        if not chosen_url:
                            chosen_url = deob_u
                        continue
                    if resp2 is not None:
                        resp2.close()
                except Exception as e_deob:
                    log(f"candidates: probe deobfuscated candidate error: {e_deob}", logging.DEBUG)

            log(f"candidates: candidate {cand_u[:50]} not accessible; skipping", logging.DEBUG)

        if verified_pool:
            chosen_url = chosen_url or verified_pool[0]
            if len(cand_sizes) > 1 and chosen_url in cand_sizes:
                max_size = max(cand_sizes.values())
                chosen_size = cand_sizes[chosen_url]
                if max_size >= 1_000_000_000 and chosen_size < 400_000_000 and chosen_size < 0.25 * max_size:
                    log(
                        f"candidates: rejecting small teaser {chosen_url[:80]} "
                        f"({chosen_size} bytes) in favor of full-size candidate (max {max_size} bytes)"
                    )
                    non_teasers = [
                        u for u in verified_pool
                        if cand_sizes.get(u, 0) >= 400_000_000 or cand_sizes.get(u, 0) >= 0.25 * max_size
                    ]
                    if non_teasers:
                        chosen_url = non_teasers[0]
                    else:
                        chosen_url = max(cand_sizes, key=lambda u: cand_sizes[u])
                    verified_pool = [u for u in verified_pool if u == chosen_url or cand_sizes.get(u, 0) >= 400_000_000 or u not in cand_sizes]
        elif self.candidates:
            chosen_url = self.candidates[0]

        src = None
        from_page = False
        if chosen_url:
            is_hls = ".m3u8" in chosen_url.split("?")[0].lower()
            probe_urls = [chosen_url]
            if is_hls:
                for u in verified_pool:
                    if u != chosen_url and ".m3u8" in u.split("?")[0].lower():
                        probe_urls.append(u)
            cand = probe_source(probe_urls, self.headers, probe_media=(probe_media or is_hls))
            if cand.url and cand.castable:
                src, from_page = cand, True

        if src is None and verified_pool:
            src = probe_source(verified_pool, self.headers)

        if src is None and self.candidates:
            src = probe_source(self.candidates, self.headers)

        return chosen_url, src, from_page
