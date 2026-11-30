"""
Media URL deobfuscation for sites using client-side token scrambling (e.g. AstalaVR).
"""
import urllib.parse
from typing import Optional


def is_astala_url(url: Optional[str]) -> bool:
    if not url or not isinstance(url, str):
        return False
    return "astalavr.com" in url


def deobfuscate_astala_url(url: str) -> str:
    """
    Deobfuscates AstalaVR media URLs.
    AstalaVR deliberately swaps two characters in the 'token' parameter in the initial HTML
    as an anti-scraping measure. When the video player initializes on page, it applies:
      acc = 0x5b
      for ch in token:
          if '0' <= ch <= '9':
              acc += int(ch)
      acc = acc ** 4
      swap token[acc % len] and token[(acc + 1) % len]
    Applying this transformation deobfuscates the token so that CDNs return HTTP 200/206 Partial Content.
    """
    if not url or not isinstance(url, str):
        return url
    try:
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        if "token" not in qs or not qs["token"]:
            return url
        raw_token = qs["token"][0]
        arr = list(raw_token)
        acc = 0x5B
        for ch in arr:
            if "0" <= ch <= "9":
                acc = int(ch) + acc
        acc = acc ** 4
        n = len(arr)
        if n < 2:
            return url
        i1 = acc % n
        i2 = (acc + 1) % n
        arr[i1], arr[i2] = arr[i2], arr[i1]
        new_token = "".join(arr)

        query_parts = []
        for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
            if k == "token":
                query_parts.append(f"token={urllib.parse.quote(new_token, safe='-_')}")
            else:
                query_parts.append(f"{urllib.parse.quote(k)}={urllib.parse.quote(v)}")
        new_query = "&".join(query_parts)
        return urllib.parse.urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment)
        )
    except Exception:
        return url
