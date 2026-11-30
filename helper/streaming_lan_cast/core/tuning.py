"""Live Tuning and Strategy Parameters Schema Engine.

Manages strategy-specific parameter declarations, applicability explanations,
site+device tuning persistence, attempts history tracking, and options schema generation
for the browser extension.
"""

import json
import logging
import os
import time
import urllib.parse
from typing import Any, Dict, List, Optional

from ..config import ATTEMPTS_FILE, TUNING_FILE
from ..utils import _redact_url
from .session import DeviceCaps
from .source import Source

logger = logging.getLogger("slc.tuning")


def extract_site_domain(url: str) -> str:
    """Extract registered domain from url for site-specific tuning scoping."""
    if not url:
        return ""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").strip()
        if not host:
            return ""
        import ipaddress
        try:
            ipaddress.ip_address(host)
            return host
        except ValueError:
            pass
        parts = host.lower().split(".")
        if len(parts) >= 2:
            return ".".join(parts[-2:])
        return host.lower()
    except Exception:
        return ""


def tuning_key(site_or_url: str, device_or_profile: str) -> str:
    """Build canonical (site|device) composite key using registered domain and device IP/host."""
    site = extract_site_domain(site_or_url) if "://" in site_or_url else site_or_url.strip().lower()
    dev = device_or_profile.strip()
    return f"{site}|{dev}"


def load_tuning_registry() -> Dict[str, Any]:
    """Load persistent site+device tuning combinations."""
    if not os.path.exists(TUNING_FILE):
        return {}
    try:
        with open(TUNING_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"tuning: error loading {TUNING_FILE}: {e}")
        return {}


def save_tuning_combo(site_or_url: str, device_or_profile: str, combo: Dict[str, Any]) -> None:
    """Save working tuning combination for site + device."""
    key = tuning_key(site_or_url, device_or_profile)
    reg = load_tuning_registry()
    reg[key] = {
        "key": key,
        "site": extract_site_domain(site_or_url) if "://" in site_or_url else site_or_url.strip().lower(),
        "device": device_or_profile.strip(),
        "combo": dict(combo or {}),
    }
    os.makedirs(os.path.dirname(TUNING_FILE), exist_ok=True)
    tmp = TUNING_FILE + f".tmp.{os.getpid()}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(reg, f, indent=2)
        os.replace(tmp, TUNING_FILE)
        logger.info(f"tuning: saved preset for [{key}]: {combo}")
    except Exception as e:
        logger.error(f"tuning: failed to persist {TUNING_FILE}: {e}")
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def get_tuning_combo(site_or_url: str, device_or_profile: str) -> Optional[Dict[str, Any]]:
    """Retrieve saved tuning combination for site + device."""
    key = tuning_key(site_or_url, device_or_profile)
    reg = load_tuning_registry()
    entry = reg.get(key)
    combo = entry.get("combo") if isinstance(entry, dict) else None
    if isinstance(combo, dict):
        strat = combo.get("strategy")
        if strat in ("hls-file", "stitched-mp4"):
            combo["strategy"] = "seekable-file"
            save_tuning_combo(site_or_url, device_or_profile, combo)
        elif strat == "spool":
            combo["strategy"] = "auto"
            save_tuning_combo(site_or_url, device_or_profile, combo)
    return combo


def delete_tuning_combo(site_or_url: str, device_or_profile: str) -> bool:
    """Delete saved tuning combination for site + device."""
    key = tuning_key(site_or_url, device_or_profile)
    reg = load_tuning_registry()
    if key in reg:
        del reg[key]
        tmp = TUNING_FILE + f".tmp.{os.getpid()}"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(reg, f, indent=2)
            os.replace(tmp, TUNING_FILE)
            logger.info(f"tuning: deleted preset for [{key}]")
            return True
        except Exception as e:
            logger.error(f"tuning: failed to update {TUNING_FILE}: {e}")
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    return False


# ---- Attempts History Store -----------------------------------------------------------------------

def load_attempts_registry() -> Dict[str, List[Dict[str, Any]]]:
    """Load persistent attempts history."""
    if not os.path.exists(ATTEMPTS_FILE):
        return {}
    try:
        with open(ATTEMPTS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"tuning: error loading {ATTEMPTS_FILE}: {e}")
        return {}


def record_attempt(site_or_url: str, device_ip: str, session_data: Dict[str, Any]) -> Dict[str, Any]:
    """Append a cast session outcome to persistent attempts history.

    Rules:
    - Keyed by canonical site|device (same key as saved combos).
    - Max 20 attempts per key, max 200 total across all keys.
    - Owner-only 0600 permissions, atomic write.
    - Strictly redacts page URLs; never stores headers, cookies, or signed query tokens.
    """
    key = tuning_key(site_or_url, device_ip)
    page_url = _redact_url(session_data.get("page_url") or site_or_url or "")
    res = session_data.get("result", "unknown")
    ev = session_data.get("evidence", "")
    if res == "starting":
        res = "failed"
        ev = "stopped before playback started"

    att_time = float(session_data.get("started") or 0.0)
    if att_time <= 0:
        att_time = time.time()

    attempt = {
        "time": att_time,
        "page_url": page_url,
        "resolver": session_data.get("adapter", "generic"),
        "strategy": session_data.get("strategy", ""),
        "params": dict(session_data.get("params") or {}),
        "rendition": session_data.get("rendition", ""),
        "forced": bool(session_data.get("forced")),
        "pinned": session_data.get("pinned", ""),
        "pinned_by": session_data.get("pinned_by", ""),
        "result": res,
        "evidence": ev,
        "metrics": dict(session_data.get("metrics") or {}),
    }

    reg = load_attempts_registry()
    attempts_list = reg.setdefault(key, [])
    # Update in place if matching attempt already exists, else insert newest first
    matched = False
    for i, existing in enumerate(attempts_list):
        if abs(existing.get("time", 0.0) - att_time) < 1.0:
            attempts_list[i] = attempt
            matched = True
            break
    if not matched:
        attempts_list.insert(0, attempt)
    reg[key] = attempts_list[:20]

    # Global bound: max 200 total
    total = sum(len(v) for v in reg.values())
    if total > 200:
        for k in list(reg.keys()):
            if len(reg[k]) > 10:
                reg[k] = reg[k][:10]
            if sum(len(v) for v in reg.values()) <= 200:
                break

    os.makedirs(os.path.dirname(ATTEMPTS_FILE), exist_ok=True)
    tmp = f"{ATTEMPTS_FILE}.tmp.{os.getpid()}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(reg, f, indent=2)
        os.replace(tmp, ATTEMPTS_FILE)
        logger.info(f"tuning: recorded attempt for [{key}]: {attempt['result']} ({attempt['evidence']})")
    except Exception as e:
        logger.error(f"tuning: failed to persist {ATTEMPTS_FILE}: {e}")
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

    return attempt


def get_attempts(site_or_url: str, device_ip: str) -> List[Dict[str, Any]]:
    """Retrieve attempts history for site + device."""
    key = tuning_key(site_or_url, device_ip)
    reg = load_attempts_registry()
    return list(reg.get(key) or [])


def build_options_schema(
    source: Optional[Source],
    caps: DeviceCaps,
    current: Dict[str, Any],
    url: str = "",
    device: str = "",
) -> Dict[str, Any]:
    """The /options response: every strategy from the registry with whether it applies to this Source on
    this device (the same accepts() the cast's selector calls), its parameters, alternate sources, and the saved combo."""
    from ..strategies import options as strategy_options

    profile_name = getattr(caps.profile, "name", "") or caps.model or "Default"
    dev_key = device or profile_name
    site_key = extract_site_domain(url or current.get("url", ""))
    saved_combo = get_tuning_combo(site_key, dev_key) if (site_key and dev_key) else None

    strategies_out: List[Dict[str, Any]] = [{
        "id": "auto", "name": "Auto (recommended)", "applies": True, "forceable": False, "params": [],
        "why": "the first strategy below that applies, falling through when one fails to start",
        "requests": "player", "allowed": True, "blocked_why": "",
    }] + strategy_options(source, caps, site=site_key)

    sources_out: List[Dict[str, Any]] = []
    if source is not None:
        all_srcs = [source] + list(source.alternates)
        for idx, s in enumerate(all_srcs):
            sources_out.append({
                "index": idx,
                "resolver": s.resolver,
                "protocol": s.protocol,
                "label": f"{s.resolver or s.protocol}: {s.describe()}",
                "renditions": [r.quality for r in s.renditions],
            })

    return {
        "ok": True,
        "active": bool(current.get("url")),
        "current": current,
        "source": source.describe() if source is not None else "unknown",
        "sources": sources_out,
        "caps": {
            "preset": profile_name,
            "transport": caps.transport or "",
            "hls_fmp4": bool(caps.hls_fmp4),
            "direct_url": bool(caps.direct_url),
            "file_fmp4": bool(caps.file_fmp4),
            "can_dash": bool(caps.can_dash),
            "can_hls": bool(caps.can_hls),
            "max_height": int(caps.max_height or 0),
            "codecs": sorted(caps.vcodecs | caps.acodecs),
        },
        "strategies": strategies_out,
        "transport": {"resume": ["position", "start", "live"]},
        "saved": {
            "key": tuning_key(site_key, dev_key) if (site_key and dev_key) else "",
            "combo": saved_combo,
        },
    }
