"""Manifest URI rewriter and safe parameter extraction."""

import re
import urllib.parse
from xml.sax.saxutils import escape, unescape
from typing import List


def rewrite_manifest(text: str, base_url: str, proxy_prefix: str = "/p?u=") -> str:
    """Rewrite segment, variant, key, and map URIs to proxy endpoints.

    Guarantees that child resources stay routed through our local proxy without
    corrupting query arguments or base64 token characters.
    """
    out = []
    for ln in text.splitlines():
        s = ln.rstrip("\r")
        if not s.strip():
            out.append(s)
            continue
        if s.startswith("#"):
            # Rewrite URI="..." inside tags (e.g. #EXT-X-KEY, #EXT-X-MAP, #EXT-X-MEDIA)
            m = re.search(r'URI="([^"]+)"', s)
            if m:
                au = urllib.parse.urljoin(base_url, m.group(1))
                s = s[:m.start(1)] + proxy_prefix + urllib.parse.quote(au, safe="") + s[m.end(1):]
            out.append(s)
            continue

        # Media segment or variant playlist URI
        au = urllib.parse.urljoin(base_url, s.strip())
        out.append(proxy_prefix + urllib.parse.quote(au, safe=""))
    return "\n".join(out) + "\n"


def extract_query_param(path: str, key: str) -> List[str]:
    """Extract all values for a query key without replacing '+' with spaces.

    Standard parse_qs corrupts base64 tokens with literal '+' characters.
    This helper extracts raw unquoted parameter values reliably.
    """
    qs = path.split("?", 1)[1] if "?" in path else ""
    return [
        urllib.parse.unquote(kv[len(key) + 1:])
        for kv in qs.split("&")
        if kv.startswith(key + "=")
    ]


def absolutize_mpd(text: str, manifest_url: str) -> str:
    """Ensure relative DASH segment URLs resolve against the source host, not the proxy."""
    m = re.search(r"<MPD\b[^>]*>", text)
    if not m:
        return text
    top_end = text.find("<Period")
    if top_end < 0:
        top_end = len(text)
    top = text[m.end():top_end]
    base_re = re.compile(r"(<BaseURL[^>]*>)([^<]*)(</BaseURL>)")
    tops = [t.strip() for _o, t, _c in base_re.findall(top)]
    if any(t and "://" not in unescape(t) for t in tops):
        def _fix(mo):
            t = unescape(mo.group(2).strip())
            if not t or "://" in t:
                return mo.group(0)
            return mo.group(1) + escape(urllib.parse.urljoin(manifest_url, t)) + mo.group(3)
        return text[:m.end()] + base_re.sub(_fix, top) + text[top_end:]
    if any(tops):
        return text
    return text[:m.end()] + "<BaseURL>" + escape(manifest_url) + "</BaseURL>" + text[m.end():]


def mpd_video_heights(text: str) -> List[int]:
    """Distinct video heights a DASH manifest offers, tallest first."""
    return sorted({int(h) for h in re.findall(r'\bheight="(\d+)"', text)}, reverse=True)


def mpd_filter_height(text: str, height: int) -> str:
    """Filter DASH manifest to representations matching the chosen height."""
    blocks = re.compile(r"<Representation\b[^>]*?/>|<Representation\b.*?</Representation>", re.S)
    hexp = re.compile(r'\bheight="(\d+)"')
    if not any(m and int(m.group(1)) == height for m in (hexp.search(b) for b in blocks.findall(text))):
        return text

    def _keep(mo):
        m = hexp.search(mo.group(0))
        return mo.group(0) if (not m or int(m.group(1)) == height) else ""

    return blocks.sub(_keep, text)
