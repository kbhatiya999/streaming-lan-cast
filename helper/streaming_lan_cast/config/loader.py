"""Layered configuration loader resolving CLI args, environment variables, and INI files."""

import configparser
import os
import sys
import threading
from typing import Any, Dict, List, Optional

from .models import (
    AppSettings,
    DeviceSettings,
    LoggingSettings,
    NetworkSettings,
    PlaybackSettings,
)
from .paths import slc_home

_LOCK = threading.RLock()
_CACHED_SETTINGS: Optional[AppSettings] = None


def coerce_bool(val: Any, default: bool = False) -> bool:
    """Coerce string/integer inputs into a boolean safely."""
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on", "enable", "enabled"):
        return True
    if s in ("0", "false", "no", "off", "disable", "disabled"):
        return False
    return default


def coerce_int(val: Any, default: int = 0) -> int:
    """Coerce string/numeric inputs into an integer safely."""
    if val is None:
        return default
    try:
        return int(val)
    except (ValueError, TypeError):
        return default


def coerce_float(val: Any, default: float = 0.0) -> float:
    """Coerce string/numeric inputs into a float safely."""
    if val is None:
        return default
    try:
        return float(val)
    except (ValueError, TypeError):
        return default


def load_settings(
    ini_path: Optional[str] = None,
    overrides: Optional[Dict[str, Any]] = None,
    auto_create: bool = True,
) -> AppSettings:
    """Load settings with priority: overrides > environment variables > config.ini > defaults."""
    overrides = overrides or {}

    # Default paths
    token_dir = slc_home()
    default_ini_path = os.path.join(token_dir, "config.ini")
    resolved_ini = ini_path or default_ini_path

    # Auto-generate default config.ini if absent at the standard location
    if auto_create and not os.path.exists(resolved_ini) and (ini_path is None or ini_path == default_ini_path):
        try:
            from ..core.lifecycle import generate_default_config_file
            generate_default_config_file(resolved_ini)
        except Exception:
            pass

    # 1. Start with defaults
    log_level = "INFO"
    log_subs: Dict[str, str] = {}
    log_dir = os.path.join(token_dir, "logs")
    log_max = 10 * 1024 * 1024
    log_backup = 1
    log_console = True

    ctrl_port = 9988
    proxy_port = 8088
    dmr_port = 9197
    bind_host = "127.0.0.1"

    quality = "best"
    live_edge = 2
    threads = 3
    ringbuffer = "8M"
    low_latency = False
    vod_pull_wait = 60
    insecure = False
    max_ahead_s = 180.0
    vpn_only = True
    require_vpn = False
    guess_master_urls = False

    default_tv = ""
    profile = ""
    force_hls = False
    h264_max_height = 1088
    cast_app_id = "C4B6F8FF"
    site_allow: Dict[str, List[str]] = {}

    # 2. Parse config.ini if it exists
    if resolved_ini and os.path.exists(resolved_ini):
        try:
            cp = configparser.ConfigParser()
            cp.read(resolved_ini, encoding="utf-8")

            # [logging]
            if cp.has_section("logging"):
                if cp.has_option("logging", "level"):
                    log_level = cp.get("logging", "level").strip().upper()
                if cp.has_option("logging", "log_dir"):
                    log_dir = cp.get("logging", "log_dir").strip()
                if cp.has_option("logging", "max_bytes"):
                    log_max = coerce_int(cp.get("logging", "max_bytes"), log_max)
                if cp.has_option("logging", "console"):
                    log_console = coerce_bool(cp.get("logging", "console"), log_console)

                # Subsystems in INI
                for k, v in cp.items("logging"):
                    k_clean = k.strip().lower()
                    if k_clean in ("level", "log_dir", "max_bytes", "console"):
                        continue
                    elif k_clean == "subsystems":
                        for part in v.split(","):
                            if ":" in part:
                                s, l = part.split(":", 1)
                                log_subs[s.strip()] = l.strip().upper()
                    else:
                        log_subs[k.strip()] = v.strip().upper()

            # [network]
            if cp.has_section("network"):
                ctrl_port = coerce_int(cp.get("network", "control_port", fallback=ctrl_port), ctrl_port)
                proxy_port = coerce_int(cp.get("network", "proxy_port", fallback=proxy_port), proxy_port)
                dmr_port = coerce_int(cp.get("network", "dmr_port", fallback=dmr_port), dmr_port)
                bind_host = cp.get("network", "bind_host", fallback=bind_host).strip()
                vpn_only = coerce_bool(cp.get("network", "vpn_only", fallback=vpn_only), vpn_only)
                require_vpn = coerce_bool(cp.get("network", "require_vpn", fallback=require_vpn), require_vpn)
                guess_master_urls = coerce_bool(cp.get("network", "guess_master_urls", fallback=guess_master_urls), guess_master_urls)

            # [playback]
            if cp.has_section("playback"):
                quality = cp.get("playback", "quality", fallback=cp.get("playback", "default_quality", fallback=quality)).strip()
                live_edge = coerce_int(cp.get("playback", "live_edge", fallback=live_edge), live_edge)
                threads = coerce_int(cp.get("playback", "threads", fallback=threads), threads)
                ringbuffer = cp.get("playback", "ringbuffer", fallback=ringbuffer).strip()
                low_latency = coerce_bool(cp.get("playback", "low_latency", fallback=low_latency), low_latency)
                vod_pull_wait = coerce_int(cp.get("playback", "vod_pull_wait", fallback=vod_pull_wait), vod_pull_wait)
                insecure = coerce_bool(cp.get("playback", "insecure", fallback=insecure), insecure)
                max_ahead_s = coerce_float(cp.get("playback", "max_ahead_s", fallback=max_ahead_s), max_ahead_s)

            # [device]
            if cp.has_section("device"):
                default_tv = cp.get("device", "tv", fallback=cp.get("device", "default_tv", fallback=default_tv)).strip()
                profile = cp.get("device", "profile", fallback=profile).strip()
                force_hls = coerce_bool(cp.get("device", "force_hls", fallback=force_hls), force_hls)
                h264_max_height = coerce_int(cp.get("device", "h264_max_height", fallback=h264_max_height), h264_max_height)
                cast_app_id = cp.get("device", "cast_app_id", fallback=cast_app_id).strip()

            # [site_allow]
            if cp.has_section("site_allow"):
                for site_key, val in cp.items("site_allow"):
                    site = site_key.strip().lower()
                    if site.startswith("www."):
                        site = site[4:]
                    tags = [t.strip().lower() for t in val.split(",") if t.strip()]
                    valid_tags = []
                    for t in tags:
                        if t == "player":
                            continue
                        if t == "outside-vpn":
                            import logging
                            from ..utils import log
                            log(f"site_allow: outside-vpn cannot be enabled in [site_allow] for {site}; direct-url is governed by vpn_only", logging.WARNING)
                            continue
                        if t not in ("reads-ahead", "measures", "downloads"):
                            import logging
                            from ..utils import log
                            log(f"site_allow: unknown tag '{t}' for {site} ignored", logging.WARNING)
                            continue
                        valid_tags.append(t)
                    site_allow[site] = valid_tags
        except Exception:
            pass

    # 3. Layer environment variables (SLC_*)
    env_log_level = os.environ.get("SLC_LOG_LEVEL")
    if env_log_level:
        log_level = env_log_level.strip().upper()

    env_log_dir = os.environ.get("SLC_LOG_DIR")
    if env_log_dir:
        log_dir = env_log_dir.strip()

    env_log_cfg = os.environ.get("SLC_LOG_CONFIG", "").strip()
    if env_log_cfg:
        for part in env_log_cfg.split(","):
            if ":" in part:
                s, l = part.split(":", 1)
                log_subs[s.strip()] = l.strip().upper()

    if os.environ.get("SLC_CONTROL_PORT"):
        ctrl_port = coerce_int(os.environ.get("SLC_CONTROL_PORT"), ctrl_port)
    if os.environ.get("SLC_PORT"):
        proxy_port = coerce_int(os.environ.get("SLC_PORT"), proxy_port)
    if os.environ.get("SLC_BIND_HOST"):
        bind_host = os.environ.get("SLC_BIND_HOST", "").strip()

    if os.environ.get("SLC_QUALITY"):
        quality = os.environ.get("SLC_QUALITY", "").strip()
    if os.environ.get("SLC_LIVE_EDGE"):
        live_edge = coerce_int(os.environ.get("SLC_LIVE_EDGE"), live_edge)
    if os.environ.get("SLC_THREADS"):
        threads = coerce_int(os.environ.get("SLC_THREADS"), threads)
    if os.environ.get("SLC_RINGBUFFER"):
        ringbuffer = os.environ.get("SLC_RINGBUFFER", "").strip()
    if os.environ.get("SLC_LOW_LATENCY"):
        low_latency = coerce_bool(os.environ.get("SLC_LOW_LATENCY"), low_latency)

    if os.environ.get("SLC_TV"):
        default_tv = os.environ.get("SLC_TV", "").strip()
    if os.environ.get("SLC_PROFILE"):
        profile = os.environ.get("SLC_PROFILE", "").strip()
    if os.environ.get("SLC_FORCE_HLS"):
        force_hls = coerce_bool(os.environ.get("SLC_FORCE_HLS"), force_hls)
    if os.environ.get("SLC_H264_MAXH"):
        h264_max_height = coerce_int(os.environ.get("SLC_H264_MAXH"), h264_max_height)
    if os.environ.get("SLC_CAST_APP_ID"):
        cast_app_id = os.environ.get("SLC_CAST_APP_ID", "").strip()

    # 4. Layer manual overrides (e.g. from CLI parser)
    if "logging.level" in overrides:
        log_level = str(overrides["logging.level"]).strip().upper()
    if "logging.log_dir" in overrides:
        log_dir = str(overrides["logging.log_dir"]).strip()
    if "network.control_port" in overrides:
        ctrl_port = coerce_int(overrides["network.control_port"], ctrl_port)
    if "network.proxy_port" in overrides:
        proxy_port = coerce_int(overrides["network.proxy_port"], proxy_port)
    if "playback.quality" in overrides:
        quality = str(overrides["playback.quality"]).strip()
    if "playback.live_edge" in overrides:
        live_edge = coerce_int(overrides["playback.live_edge"], live_edge)
    if "playback.low_latency" in overrides:
        low_latency = coerce_bool(overrides["playback.low_latency"], low_latency)
    if "device.profile" in overrides:
        profile = str(overrides["device.profile"]).strip()
    if "device.force_hls" in overrides:
        force_hls = coerce_bool(overrides["device.force_hls"], force_hls)
    if "device.default_tv" in overrides:
        default_tv = str(overrides["device.default_tv"]).strip()

    if "site_allow" in overrides:
        site_allow = dict(overrides["site_allow"])

    logging_settings = LoggingSettings(
        level=log_level,
        subsystems=log_subs,
        log_dir=log_dir,
        max_bytes=log_max,
        backup_count=log_backup,
        console=log_console,
    )
    network_settings = NetworkSettings(
        control_port=ctrl_port,
        proxy_port=proxy_port,
        dmr_port=dmr_port,
        bind_host=bind_host,
        vpn_only=vpn_only,
        require_vpn=require_vpn,
        guess_master_urls=guess_master_urls,
    )
    playback_settings = PlaybackSettings(
        default_quality=quality,
        live_edge=live_edge,
        threads=threads,
        ringbuffer=ringbuffer,
        low_latency=low_latency,
        vod_pull_wait=vod_pull_wait,
        insecure=insecure,
        max_ahead_s=max_ahead_s,
    )
    device_settings = DeviceSettings(
        default_tv=default_tv,
        profile=profile,
        force_hls=force_hls,
        h264_max_height=h264_max_height,
        cast_app_id=cast_app_id,
    )

    return AppSettings(
        logging=logging_settings,
        network=network_settings,
        playback=playback_settings,
        device=device_settings,
        site_allow=site_allow,
        token_dir=token_dir,
        config_file=resolved_ini,
        token_file=os.path.join(token_dir, "token"),
        frozen=getattr(sys, "frozen", False),
    )


def get_settings(ini_path: Optional[str] = None, reload: bool = False) -> AppSettings:
    """Retrieve or initialize the cached AppSettings singleton."""
    global _CACHED_SETTINGS
    with _LOCK:
        if _CACHED_SETTINGS is None or reload or (ini_path and ini_path != _CACHED_SETTINGS.config_file):
            _CACHED_SETTINGS = load_settings(ini_path=ini_path)
        return _CACHED_SETTINGS


def reload_settings(
    ini_path: Optional[str] = None,
    overrides: Optional[Dict[str, Any]] = None,
) -> AppSettings:
    """Force re-reading of settings with optional overrides."""
    global _CACHED_SETTINGS
    with _LOCK:
        _CACHED_SETTINGS = load_settings(ini_path=ini_path, overrides=overrides)
        return _CACHED_SETTINGS


def update_site_allow_config(config_path: str, site: str, tag: str, remove: bool = False) -> None:
    """Update [site_allow] in config.ini while preserving comments and formatting byte-identically."""
    site = site.strip().lower()
    if site.startswith("www."):
        site = site[4:]
    tag = tag.strip().lower()
    if not remove and tag == "outside-vpn":
        raise ValueError("outside-vpn cannot be added to site_allow")

    if not os.path.exists(config_path):
        from ..core.lifecycle import generate_default_config_file
        generate_default_config_file(config_path)

    with open(config_path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    section_idx = -1
    for i, line in enumerate(lines):
        if line.strip().lower() == "[site_allow]":
            section_idx = i
            break

    if section_idx == -1:
        if remove:
            return
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append("\n[site_allow]\n")
        section_idx = len(lines) - 1

    end_idx = len(lines)
    for i in range(section_idx + 1, len(lines)):
        stripped = lines[i].strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            end_idx = i
            break

    site_line_idx = -1
    existing_tags = []
    for i in range(section_idx + 1, end_idx):
        line = lines[i]
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", ";")):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            k_clean = k.strip().lower()
            if k_clean.startswith("www."):
                k_clean = k_clean[4:]
            if k_clean == site:
                site_line_idx = i
                existing_tags = [t.strip().lower() for t in v.split(",") if t.strip()]
                break

    if remove:
        if site_line_idx != -1:
            if tag:
                existing_tags = [t for t in existing_tags if t != tag]
            else:
                existing_tags = []
            if existing_tags:
                lines[site_line_idx] = f"{site} = {', '.join(existing_tags)}\n"
            else:
                del lines[site_line_idx]
    else:
        if site_line_idx != -1:
            if tag and tag not in existing_tags:
                existing_tags.append(tag)
            lines[site_line_idx] = f"{site} = {', '.join(existing_tags)}\n"
        else:
            lines.insert(end_idx, f"{site} = {tag}\n")

    tmp_path = config_path + f".tmp.{os.getpid()}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.writelines(lines)
    os.replace(tmp_path, config_path)

