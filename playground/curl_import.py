"""Parser for 'Copy as cURL' strings from browser Developer Tools.

Supports:
- Chrome / Chromium (bash & Windows cmd)
- Firefox
- Flags: -H / --header, -b / --cookie (becomes 'Cookie' header),
  -A / --user-agent, -e / --referer, --compressed (ignored), --url
- Quoted headers containing semicolons, equals, colons
"""

import re
import shlex
from typing import Any, Dict


def parse_curl(curl_cmd: str) -> Dict[str, Any]:
    """Parse a browser 'Copy as cURL' command string into url and headers.

    Never logs header contents or raw secrets.
    """
    if not curl_cmd or not isinstance(curl_cmd, str):
        return {"url": "", "headers": {}}

    text = curl_cmd.strip()

    # Normalize line continuations
    # 1. Bash backslash continuations: \ followed by newline
    text = re.sub(r"\\\r?\n", " ", text)
    # 2. Windows cmd caret continuations: ^ followed by newline
    text = re.sub(r"\^\r?\n", " ", text)
    # 3. Windows cmd caret escapes before quotes: ^" -> "
    text = text.replace('^"', '"')
    # 4. Windows cmd caret escapes before special chars: ^& -> &, ^^ -> ^, etc.
    text = re.sub(r"\^([&|<>\^])", r"\1", text)

    try:
        tokens = shlex.split(text, posix=True)
    except Exception:
        # Fallback without posix if syntax error
        tokens = shlex.split(text, posix=False)

    url = ""
    headers: Dict[str, str] = {}

    i = 0
    if tokens and tokens[0].lower() in ("curl", "curl.exe"):
        i = 1

    while i < len(tokens):
        tok = tokens[i]

        if tok in ("-H", "--header") and i + 1 < len(tokens):
            i += 1
            raw_h = tokens[i]
            if ":" in raw_h:
                k, v = raw_h.split(":", 1)
                headers[k.strip()] = v.strip()
        elif tok.startswith("-H") and len(tok) > 2:
            raw_h = tok[2:].lstrip()
            if ":" in raw_h:
                k, v = raw_h.split(":", 1)
                headers[k.strip()] = v.strip()
        elif tok in ("-b", "--cookie") and i + 1 < len(tokens):
            i += 1
            c_val = tokens[i]
            if "Cookie" in headers:
                headers["Cookie"] = headers["Cookie"].rstrip("; ") + "; " + c_val.lstrip("; ")
            else:
                headers["Cookie"] = c_val
        elif tok.startswith("-b") and len(tok) > 2:
            c_val = tok[2:].lstrip()
            if "Cookie" in headers:
                headers["Cookie"] = headers["Cookie"].rstrip("; ") + "; " + c_val.lstrip("; ")
            else:
                headers["Cookie"] = c_val
        elif tok in ("-A", "--user-agent") and i + 1 < len(tokens):
            i += 1
            headers["User-Agent"] = tokens[i]
        elif tok in ("-e", "--referer") and i + 1 < len(tokens):
            i += 1
            headers["Referer"] = tokens[i]
        elif tok == "--url" and i + 1 < len(tokens):
            i += 1
            url = tokens[i]
        elif tok == "--compressed":
            pass
        elif not tok.startswith("-"):
            if not url:
                url = tok

        i += 1

    return {"url": url, "headers": headers}
