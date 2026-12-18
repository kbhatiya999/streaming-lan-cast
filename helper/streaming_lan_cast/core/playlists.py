"""Persistent Saved Playlists store, manager, and JSON/M3U8 import/export engine.

Stores multiple named playlists in ``slc_home()/playlists.json`` using atomic
temp-file writes with owner-only ``0600`` permissions so test isolation via
``SLC_HOME`` works dynamically.
"""

from datetime import datetime, timezone
import json
import logging
import math
import os
import re
import threading
import time
import urllib.parse
import uuid
from typing import Any, Dict, List, Optional

from ..config.paths import slc_home
from ..utils.network import normalize_media_url

logger = logging.getLogger("slc.playlists")

PLAYLIST_SCHEMA_VERSION = 1
VALID_MODES = ("append", "playlist")
VALID_COLLISIONS = ("rename", "overwrite", "skip")

# Optional module-level override for unit tests; when None, resolves via slc_home() dynamically.
PLAYLISTS_FILE: Optional[str] = None

_STORE_LOCK = threading.RLock()
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_EXTINF_RE = re.compile(r"^#EXTINF:\s*([-+]?\d+(?:\.\d+)?)(?:\s+[^,]*)?(?:,(.*))?$", re.IGNORECASE)


def get_playlists_file_path(path: Optional[str] = None) -> str:
    """Resolve the active playlists.json file path dynamically."""
    if path:
        return path
    if PLAYLISTS_FILE:
        return PLAYLISTS_FILE
    return os.path.join(slc_home(), "playlists.json")


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    return slug[:48] if slug else "playlist"


def _sanitize_id(raw_id: Any) -> str:
    if raw_id is None:
        return ""
    cleaned = _SAFE_ID_RE.sub("-", str(raw_id).strip()).strip("-_")
    return cleaned[:64]


def _unique_id(desired: str, existing_ids: set) -> str:
    base = _sanitize_id(desired) or f"pl-{uuid.uuid4().hex[:8]}"
    if base not in existing_ids:
        return base
    idx = 2
    while f"{base}-{idx}" in existing_ids:
        idx += 1
    return f"{base}-{idx}"


def _unique_name(desired: str, existing_names: set) -> str:
    base = desired.strip()
    if base.lower() not in existing_names:
        return base
    idx = 2
    while f"{base} ({idx})".lower() in existing_names:
        idx += 1
    return f"{base} ({idx})"


def _normalize_name(name: Any) -> str:
    if not isinstance(name, str):
        name = "" if name is None else str(name)
    cleaned = re.sub(r"[\r\n\x00]+", " ", name).strip()
    if not cleaned:
        raise ValueError("Playlist name must not be empty")
    return cleaned[:120]


def _normalize_mode(mode: Any, default: str = "append") -> str:
    if mode is None:
        return default
    raw = str(mode).strip().lower()
    if not raw:
        return default
    if raw not in VALID_MODES:
        raise ValueError(f"Invalid playlist mode {mode!r}; expected 'append' or 'playlist'")
    return raw


def _is_http_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)
    except Exception:
        return False


def _sanitize_url(value: Any, field_name: str = "url", required: bool = False) -> str:
    if value is None:
        if required:
            raise ValueError(f"{field_name} is required")
        return ""
    s = str(value).strip()
    if not s:
        if required:
            raise ValueError(f"{field_name} is required")
        return ""
    if any(ch in s for ch in ("\r", "\n", "\x00")):
        raise ValueError(f"Invalid control characters in {field_name}")
    if not _is_http_url(s):
        raise ValueError(f"Invalid or unsupported URL scheme in {field_name}: {s!r}")
    norm = normalize_media_url(s)
    if not _is_http_url(norm):
        raise ValueError(f"Invalid URL in {field_name}: {s!r}")
    return norm


def _sanitize_headers(raw: Any) -> Dict[str, str]:
    if not raw:
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:
            return {}
    out: Dict[str, str] = {}
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str) and "=" in entry:
                k, v = entry.split("=", 1)
                raw_k, raw_v = k.strip(), v.strip()
                if raw_k and _HEADER_NAME_RE.match(raw_k):
                    clean_v = re.sub(r"[\r\n\x00]+", "", raw_v)
                    out[raw_k] = clean_v
        return out
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k is None or v is None:
                continue
            ks = str(k).strip()
            if not ks or not _HEADER_NAME_RE.match(ks):
                continue
            vs = re.sub(r"[\r\n\x00]+", "", str(v).strip())
            out[ks] = vs
    return out


def _coerce_duration(val: Any) -> float:
    if val is None or val == "":
        return 0.0
    try:
        d = float(val)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(d) or d < 0:
        return 0.0
    return round(d, 3)


def _coerce_timestamp(val: Any, fallback: float) -> float:
    if isinstance(val, (int, float)) and math.isfinite(val) and val > 0:
        return round(float(val), 3)
    if isinstance(val, str) and val.strip():
        s = val.strip()
        try:
            num = float(s)
            if math.isfinite(num) and num > 0:
                return round(num, 3)
        except ValueError:
            pass
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            return round(dt.timestamp(), 3)
        except ValueError:
            pass
    return round(fallback, 3)


def sanitize_playlist_item(raw: Any, index: int = 0) -> Dict[str, Any]:
    """Validate and normalize a single playlist item dictionary."""
    if isinstance(raw, str):
        raw = {"url": raw, "media": raw}
    if not isinstance(raw, dict):
        raise ValueError(f"Playlist item #{index + 1} must be an object or URL string")

    raw_url = raw.get("url")
    raw_media = raw.get("media") if raw.get("media") is not None else raw.get("media_url")

    url = _sanitize_url(raw_url, field_name=f"items[{index}].url", required=False)
    media = _sanitize_url(raw_media, field_name=f"items[{index}].media", required=False)

    if not url and not media:
        raise ValueError(f"Playlist item #{index + 1} must include a valid http(s) url or media URL")
    if not url:
        url = media
    if not media:
        media = url

    medias: List[str] = []
    raw_medias = raw.get("medias")
    if isinstance(raw_medias, str):
        try:
            raw_medias = json.loads(raw_medias)
        except Exception:
            raw_medias = []
    if isinstance(raw_medias, list):
        for m_idx, cand in enumerate(raw_medias):
            if cand is None or str(cand).strip() == "":
                continue
            norm_cand = _sanitize_url(cand, field_name=f"items[{index}].medias[{m_idx}]", required=False)
            if norm_cand and norm_cand not in medias:
                medias.append(norm_cand)
    if media and media not in medias:
        medias.insert(0, media)

    raw_title = raw.get("title")
    title = re.sub(r"[\r\n\x00]+", " ", str(raw_title)).strip() if raw_title is not None else ""
    if not title:
        try:
            seg = urllib.parse.urlsplit(media or url).path.rstrip("/").split("/")[-1]
            title = urllib.parse.unquote(seg) if seg else ""
        except Exception:
            title = ""
    if not title:
        title = url

    item_id = _sanitize_id(raw.get("id")) or f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}"
    item = {
        "id": item_id,
        "url": url,
        "media": media,
        "medias": medias,
        "title": title[:240],
        "duration": _coerce_duration(raw.get("duration")),
        "headers": _sanitize_headers(raw.get("headers")),
    }
    # the viewer's quality choice and what it was chosen from, so a loaded playlist keeps them
    for key in ("quality", "res"):
        if raw.get(key):
            item[key] = re.sub(r"[\r\n\x00]+", " ", str(raw[key])).strip()[:32]
    if isinstance(raw.get("ladder"), dict):
        ladder = {str(h): str(u) for h, u in raw["ladder"].items()
                  if str(h).isdigit() and _is_http_url(str(u))}
        if ladder:
            item["ladder"] = ladder
    return item


def sanitize_playlist_items(items: Any) -> List[Dict[str, Any]]:
    """Validate and normalize a list of playlist items."""
    if items is None:
        return []
    if isinstance(items, str):
        try:
            items = json.loads(items)
        except Exception as exc:
            raise ValueError(f"Invalid items JSON: {exc}") from exc
    if not isinstance(items, list):
        raise ValueError("items must be a list")
    return [sanitize_playlist_item(it, index=i) for i, it in enumerate(items)]


def _enrich_playlist(pl: Dict[str, Any]) -> Dict[str, Any]:
    items = [dict(it) for it in pl.get("items", [])]
    total_duration = round(sum(_coerce_duration(it.get("duration")) for it in items), 3)
    return {
        "id": pl["id"],
        "name": pl["name"],
        "mode": pl.get("mode", "append"),
        "items": items,
        "item_count": len(items),
        "total_duration": total_duration,
        "created_at": pl["created_at"],
        "updated_at": pl["updated_at"],
    }


class PlaylistStore:
    """Thread-safe persistent manager for saved playlists."""

    def __init__(self, path: Optional[str] = None):
        self._path = path

    @property
    def path(self) -> str:
        return get_playlists_file_path(self._path)

    def _read_all_raw(self) -> List[Dict[str, Any]]:
        fp = self.path
        if not os.path.exists(fp):
            return []
        try:
            with open(fp, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as exc:
            logger.warning("playlists: failed to read %s: %s", fp, exc)
            return []

        raw_list: List[Any] = []
        if isinstance(data, dict) and isinstance(data.get("playlists"), list):
            raw_list = data["playlists"]
        elif isinstance(data, list):
            raw_list = data
        else:
            return []

        now = time.time()
        cleaned: List[Dict[str, Any]] = []
        seen_ids = set()
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            try:
                name = _normalize_name(entry.get("name") or entry.get("id") or "Untitled Playlist")
                mode = _normalize_mode(entry.get("mode"), default="append")
                items = sanitize_playlist_items(entry.get("items") or [])
            except ValueError:
                continue
            pid = _unique_id(entry.get("id") or _slugify(name), seen_ids)
            seen_ids.add(pid)
            created_at = _coerce_timestamp(entry.get("created_at"), now)
            updated_at = _coerce_timestamp(entry.get("updated_at"), created_at)
            cleaned.append({
                "id": pid,
                "name": name,
                "mode": mode,
                "items": items,
                "created_at": created_at,
                "updated_at": updated_at,
            })
        return cleaned

    def _write_all_raw(self, playlists: List[Dict[str, Any]]) -> None:
        fp = self.path
        parent = os.path.dirname(os.path.abspath(fp))
        os.makedirs(parent, mode=0o700, exist_ok=True)
        payload = {
            "version": PLAYLIST_SCHEMA_VERSION,
            "updated_at": round(time.time(), 3),
            "playlists": playlists,
        }
        tmp = f"{fp}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2)
                f.flush()
            os.replace(tmp, fp)
        except Exception:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            raise

    def list_playlists(self) -> List[Dict[str, Any]]:
        with _STORE_LOCK:
            return [_enrich_playlist(pl) for pl in self._read_all_raw()]

    def get_playlist(self, playlist_id: str) -> Optional[Dict[str, Any]]:
        pid = _sanitize_id(playlist_id)
        if not pid:
            return None
        with _STORE_LOCK:
            for pl in self._read_all_raw():
                if pl["id"] == pid:
                    return _enrich_playlist(pl)
        return None

    def create_playlist(
        self,
        name: str,
        items: Any = None,
        mode: str = "append",
        playlist_id: Optional[str] = None,
        overwrite: bool = False,
    ) -> Dict[str, Any]:
        clean_name = _normalize_name(name)
        clean_mode = _normalize_mode(mode, default="append")
        clean_items = sanitize_playlist_items(items)
        now = round(time.time(), 3)

        with _STORE_LOCK:
            playlists = self._read_all_raw()
            existing_ids = {pl["id"] for pl in playlists}
            desired_id = _sanitize_id(playlist_id) if playlist_id else _slugify(clean_name)

            if overwrite and desired_id in existing_ids:
                for idx, pl in enumerate(playlists):
                    if pl["id"] == desired_id:
                        updated = {
                            "id": desired_id,
                            "name": clean_name,
                            "mode": clean_mode,
                            "items": clean_items,
                            "created_at": pl["created_at"],
                            "updated_at": now,
                        }
                        playlists[idx] = updated
                        self._write_all_raw(playlists)
                        return _enrich_playlist(updated)

            pid = _unique_id(desired_id, existing_ids)
            created = {
                "id": pid,
                "name": clean_name,
                "mode": clean_mode,
                "items": clean_items,
                "created_at": now,
                "updated_at": now,
            }
            playlists.append(created)
            self._write_all_raw(playlists)
            return _enrich_playlist(created)

    def update_playlist(
        self,
        playlist_id: str,
        name: Optional[str] = None,
        items: Any = None,
        mode: Optional[str] = None,
    ) -> Dict[str, Any]:
        pid = _sanitize_id(playlist_id)
        if not pid:
            raise KeyError("Playlist not found")
        with _STORE_LOCK:
            playlists = self._read_all_raw()
            for idx, pl in enumerate(playlists):
                if pl["id"] != pid:
                    continue
                new_name = _normalize_name(name) if name is not None else pl["name"]
                new_mode = _normalize_mode(mode, default=pl["mode"]) if mode is not None else pl["mode"]
                new_items = sanitize_playlist_items(items) if items is not None else pl["items"]
                updated = {
                    "id": pl["id"],
                    "name": new_name,
                    "mode": new_mode,
                    "items": new_items,
                    "created_at": pl["created_at"],
                    "updated_at": round(time.time(), 3),
                }
                playlists[idx] = updated
                self._write_all_raw(playlists)
                return _enrich_playlist(updated)
        raise KeyError(f"Playlist '{playlist_id}' not found")

    def rename_playlist(self, playlist_id: str, new_name: str) -> Dict[str, Any]:
        return self.update_playlist(playlist_id, name=new_name)

    def add_items(self, playlist_id: str, items: Any) -> Dict[str, Any]:
        new_items = sanitize_playlist_items(items)
        pid = _sanitize_id(playlist_id)
        with _STORE_LOCK:
            playlists = self._read_all_raw()
            for idx, pl in enumerate(playlists):
                if pl["id"] != pid:
                    continue
                pl["items"] = list(pl["items"]) + new_items
                pl["updated_at"] = round(time.time(), 3)
                playlists[idx] = pl
                self._write_all_raw(playlists)
                return _enrich_playlist(pl)
        raise KeyError(f"Playlist '{playlist_id}' not found")

    def remove_item(self, playlist_id: str, index: int) -> Dict[str, Any]:
        pid = _sanitize_id(playlist_id)
        with _STORE_LOCK:
            playlists = self._read_all_raw()
            for idx, pl in enumerate(playlists):
                if pl["id"] != pid:
                    continue
                items = list(pl["items"])
                if not isinstance(index, int) or index < 0 or index >= len(items):
                    raise IndexError(f"Item index {index} out of range")
                items.pop(index)
                pl["items"] = items
                pl["updated_at"] = round(time.time(), 3)
                playlists[idx] = pl
                self._write_all_raw(playlists)
                return _enrich_playlist(pl)
        raise KeyError(f"Playlist '{playlist_id}' not found")

    def reorder_items(self, playlist_id: str, order: List[int]) -> Dict[str, Any]:
        pid = _sanitize_id(playlist_id)
        with _STORE_LOCK:
            playlists = self._read_all_raw()
            for idx, pl in enumerate(playlists):
                if pl["id"] != pid:
                    continue
                items = list(pl["items"])
                n = len(items)
                if not isinstance(order, list) or len(order) != n or sorted(order) != list(range(n)):
                    raise ValueError(f"order must be a permutation of 0..{n - 1}")
                pl["items"] = [items[i] for i in order]
                pl["updated_at"] = round(time.time(), 3)
                playlists[idx] = pl
                self._write_all_raw(playlists)
                return _enrich_playlist(pl)
        raise KeyError(f"Playlist '{playlist_id}' not found")

    def delete_playlist(self, playlist_id: str) -> bool:
        pid = _sanitize_id(playlist_id)
        if not pid:
            return False
        with _STORE_LOCK:
            playlists = self._read_all_raw()
            remaining = [pl for pl in playlists if pl["id"] != pid]
            if len(remaining) == len(playlists):
                return False
            self._write_all_raw(remaining)
            return True

    def duplicate_playlist(self, playlist_id: str, new_name: Optional[str] = None) -> Dict[str, Any]:
        src = self.get_playlist(playlist_id)
        if not src:
            raise KeyError(f"Playlist '{playlist_id}' not found")
        with _STORE_LOCK:
            existing_names = {pl["name"].lower() for pl in self._read_all_raw()}
        target_name = _normalize_name(new_name) if new_name is not None else _unique_name(f"{src['name']} (Copy)", existing_names)
        return self.create_playlist(
            name=target_name,
            items=src["items"],
            mode=src["mode"],
        )

    def export_json(self, playlist_id: Optional[str] = None) -> Dict[str, Any]:
        with _STORE_LOCK:
            if playlist_id:
                pl = self.get_playlist(playlist_id)
                if not pl:
                    raise KeyError(f"Playlist '{playlist_id}' not found")
                selected = [pl]
            else:
                selected = self.list_playlists()
        return {
            "version": PLAYLIST_SCHEMA_VERSION,
            "exported_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "playlists": selected,
        }

    def export_m3u(self, playlist_id: Optional[str] = None) -> str:
        with _STORE_LOCK:
            if playlist_id:
                pl = self.get_playlist(playlist_id)
                if not pl:
                    raise KeyError(f"Playlist '{playlist_id}' not found")
                selected = [pl]
            else:
                selected = self.list_playlists()

        lines = ["#EXTM3U"]
        if len(selected) == 1:
            clean_pl_name = re.sub(r"[\r\n]+", " ", selected[0]["name"]).strip()
            lines.append(f"#PLAYLIST:{clean_pl_name}")

        multi = len(selected) > 1
        for pl in selected:
            clean_pl_name = re.sub(r"[\r\n]+", " ", pl["name"]).strip()
            for it in pl.get("items", []):
                dur = _coerce_duration(it.get("duration"))
                dur_str = str(int(dur)) if dur == int(dur) else f"{dur:.3f}".rstrip("0").rstrip(".")
                raw_title = it.get("title") or it.get("url") or "Video"
                clean_title = re.sub(r"[\r\n]+", " ", str(raw_title)).replace(",", " ").strip()
                if multi:
                    lines.append(f"#EXTGRP:{clean_pl_name}")
                lines.append(f"#EXTINF:{dur_str},{clean_title}")
                lines.append(it.get("media") or it.get("url") or "")

        return "\n".join(lines) + "\n"

    def import_data(
        self,
        data: Any,
        fmt: str = "auto",
        default_name: str = "Imported Playlist",
        mode: str = "",
        collision: str = "rename",
    ) -> Dict[str, Any]:
        fmt_norm = (fmt or "auto").strip().lower()
        if fmt_norm == "m3u8":
            fmt_norm = "m3u"
        if fmt_norm not in ("auto", "json", "m3u"):
            raise ValueError(f"Unsupported import format: {fmt!r}")

        coll = (collision or "rename").strip().lower()
        if coll not in VALID_COLLISIONS:
            raise ValueError(f"Unsupported collision mode: {collision!r}")

        override_mode = _normalize_mode(mode, default="") if str(mode or "").strip() else ""
        parsed_playlists: List[Dict[str, Any]] = []

        if isinstance(data, (dict, list)):
            if fmt_norm == "m3u":
                raise ValueError("M3U import requires text content")
            parsed_playlists = self._parse_json_payload(data, default_name=default_name, override_mode=override_mode)
        elif isinstance(data, str):
            text = data.lstrip("\ufeff").strip()
            if not text:
                raise ValueError("Import payload is empty")

            detected = fmt_norm
            if detected == "auto":
                if text.startswith("{") or text.startswith("["):
                    detected = "json"
                elif "#EXTM3U" in text.upper() or "#EXTINF:" in text.upper():
                    detected = "m3u"
                else:
                    # Fallback: try JSON first, else M3U URL list
                    try:
                        obj = json.loads(text)
                        parsed_playlists = self._parse_json_payload(obj, default_name=default_name, override_mode=override_mode)
                        detected = "json_done"
                    except ValueError:
                        raise
                    except Exception:
                        detected = "m3u"

            if detected == "json":
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"Malformed JSON playlist payload: {exc}") from exc
                parsed_playlists = self._parse_json_payload(obj, default_name=default_name, override_mode=override_mode)
            elif detected == "m3u":
                parsed_playlists = self._parse_m3u_payload(text, default_name=default_name, override_mode=override_mode or "append")
        else:
            raise ValueError("Import payload must be a JSON object/array or M3U/JSON string")

        if not parsed_playlists:
            raise ValueError("No valid playlists found in import payload")

        imported: List[Dict[str, Any]] = []
        skipped: List[str] = []
        now = round(time.time(), 3)

        with _STORE_LOCK:
            existing = self._read_all_raw()
            by_id = {pl["id"]: idx for idx, pl in enumerate(existing)}
            existing_ids = set(by_id.keys())
            existing_names = {pl["name"].lower() for pl in existing}

            for pl in parsed_playlists:
                desired_id = _sanitize_id(pl.get("id")) or _slugify(pl["name"])
                desired_name = pl["name"]

                if coll == "skip" and (desired_id in existing_ids or desired_name.lower() in existing_names):
                    skipped.append(desired_name)
                    continue

                if coll == "overwrite":
                    target_idx = by_id.get(desired_id)
                    if target_idx is None:
                        for i, ex in enumerate(existing):
                            if ex["name"].lower() == desired_name.lower():
                                target_idx = i
                                desired_id = ex["id"]
                                break
                    if target_idx is not None:
                        prev = existing[target_idx]
                        updated = {
                            "id": prev["id"],
                            "name": desired_name,
                            "mode": pl["mode"],
                            "items": pl["items"],
                            "created_at": prev["created_at"],
                            "updated_at": now,
                        }
                        existing[target_idx] = updated
                        imported.append(_enrich_playlist(updated))
                        continue

                # Default: "rename" (collision-safe unique id and name)
                final_id = _unique_id(desired_id, existing_ids)
                final_name = _unique_name(desired_name, existing_names)
                existing_ids.add(final_id)
                existing_names.add(final_name.lower())
                created = {
                    "id": final_id,
                    "name": final_name,
                    "mode": pl["mode"],
                    "items": pl["items"],
                    "created_at": pl.get("created_at") or now,
                    "updated_at": now,
                }
                existing.append(created)
                by_id[final_id] = len(existing) - 1
                imported.append(_enrich_playlist(created))

            self._write_all_raw(existing)

        return {
            "imported": imported,
            "skipped": skipped,
            "count": len(imported),
        }

    def _parse_json_payload(
        self,
        obj: Any,
        default_name: str,
        override_mode: str = "",
    ) -> List[Dict[str, Any]]:
        if isinstance(obj, dict):
            if "version" in obj:
                ver = obj["version"]
                if not isinstance(ver, int) or ver < 1 or ver > PLAYLIST_SCHEMA_VERSION:
                    raise ValueError(f"Unsupported playlist schema version: {ver!r}")
            if "playlists" in obj:
                raw_list = obj["playlists"]
                if not isinstance(raw_list, list):
                    raise ValueError("'playlists' field must be an array")
            elif "playlist" in obj and isinstance(obj["playlist"], dict):
                raw_list = [obj["playlist"]]
            elif "items" in obj or "name" in obj:
                raw_list = [obj]
            else:
                raise ValueError("JSON object does not contain 'playlists', 'playlist', or playlist fields")
        elif isinstance(obj, list):
            raw_list = obj
        else:
            raise ValueError("JSON import must be a playlist object, array, or bundle")

        if not raw_list:
            raise ValueError("Playlist list in JSON import is empty")

        now = round(time.time(), 3)
        out: List[Dict[str, Any]] = []
        for idx, entry in enumerate(raw_list):
            if not isinstance(entry, dict):
                raise ValueError(f"Playlist entry #{idx + 1} must be an object")
            name = _normalize_name(entry.get("name") or (default_name if len(raw_list) == 1 else f"{default_name} {idx + 1}"))
            mode = override_mode or _normalize_mode(entry.get("mode"), default="append")
            items = sanitize_playlist_items(entry.get("items") or [])
            pid = _sanitize_id(entry.get("id")) or _slugify(name)
            out.append({
                "id": pid,
                "name": name,
                "mode": mode,
                "items": items,
                "created_at": _coerce_timestamp(entry.get("created_at"), now),
                "updated_at": now,
            })
        return out

    def _parse_m3u_payload(
        self,
        text: str,
        default_name: str,
        override_mode: str = "append",
    ) -> List[Dict[str, Any]]:
        explicit_custom_name = default_name and default_name != "Imported Playlist"
        playlist_name = ""
        pending_title = ""
        pending_dur = 0.0
        pending_group = ""

        grouped_items: Dict[str, List[Dict[str, Any]]] = {}
        default_items: List[Dict[str, Any]] = []

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            if line.upper().startswith("#PLAYLIST:"):
                val = line.split(":", 1)[1].strip()
                if val:
                    playlist_name = val
                continue
            if line.upper().startswith("#EXTGRP:"):
                pending_group = line.split(":", 1)[1].strip()
                continue
            if line.upper().startswith("#EXTINF:"):
                m = _EXTINF_RE.match(line)
                if m:
                    try:
                        d = float(m.group(1))
                        pending_dur = round(d, 3) if math.isfinite(d) and d > 0 else 0.0
                    except ValueError:
                        pending_dur = 0.0
                    pending_title = (m.group(2) or "").strip()
                continue
            if line.startswith("#"):
                continue

            # Media URL line
            item = sanitize_playlist_item(
                {
                    "url": line,
                    "media": line,
                    "title": pending_title or None,
                    "duration": pending_dur,
                },
                index=len(default_items) + sum(len(v) for v in grouped_items.values()),
            )
            pending_title = ""
            pending_dur = 0.0

            if pending_group and not explicit_custom_name and not playlist_name:
                grouped_items.setdefault(pending_group, []).append(item)
            else:
                default_items.append(item)

        if grouped_items and not default_items:
            now = round(time.time(), 3)
            return [
                {
                    "id": _slugify(grp),
                    "name": _normalize_name(grp),
                    "mode": override_mode or "append",
                    "items": items,
                    "created_at": now,
                    "updated_at": now,
                }
                for grp, items in grouped_items.items()
            ]

        all_items = default_items
        for items in grouped_items.values():
            all_items.extend(items)

        if not all_items:
            raise ValueError("No valid HTTP(S) media URLs found in M3U playlist")

        final_name = _normalize_name(default_name if explicit_custom_name else (playlist_name or default_name or "Imported Playlist"))
        now = round(time.time(), 3)
        return [{
            "id": _slugify(final_name),
            "name": final_name,
            "mode": override_mode or "append",
            "items": all_items,
            "created_at": now,
            "updated_at": now,
        }]


_DEFAULT_STORE = PlaylistStore()


def list_playlists() -> List[Dict[str, Any]]:
    return _DEFAULT_STORE.list_playlists()


def get_playlist(playlist_id: str) -> Optional[Dict[str, Any]]:
    return _DEFAULT_STORE.get_playlist(playlist_id)


def create_playlist(
    name: str,
    items: Any = None,
    mode: str = "append",
    playlist_id: Optional[str] = None,
    overwrite: bool = False,
) -> Dict[str, Any]:
    return _DEFAULT_STORE.create_playlist(name=name, items=items, mode=mode, playlist_id=playlist_id, overwrite=overwrite)


def update_playlist(
    playlist_id: str,
    name: Optional[str] = None,
    items: Any = None,
    mode: Optional[str] = None,
) -> Dict[str, Any]:
    return _DEFAULT_STORE.update_playlist(playlist_id=playlist_id, name=name, items=items, mode=mode)


def rename_playlist(playlist_id: str, new_name: str) -> Dict[str, Any]:
    return _DEFAULT_STORE.rename_playlist(playlist_id=playlist_id, new_name=new_name)


def add_playlist_items(playlist_id: str, items: Any) -> Dict[str, Any]:
    return _DEFAULT_STORE.add_items(playlist_id=playlist_id, items=items)


def remove_playlist_item(playlist_id: str, index: int) -> Dict[str, Any]:
    return _DEFAULT_STORE.remove_item(playlist_id=playlist_id, index=index)


def reorder_playlist_items(playlist_id: str, order: List[int]) -> Dict[str, Any]:
    return _DEFAULT_STORE.reorder_items(playlist_id=playlist_id, order=order)


def delete_playlist(playlist_id: str) -> bool:
    return _DEFAULT_STORE.delete_playlist(playlist_id=playlist_id)


def duplicate_playlist(playlist_id: str, new_name: Optional[str] = None) -> Dict[str, Any]:
    return _DEFAULT_STORE.duplicate_playlist(playlist_id=playlist_id, new_name=new_name)


def export_playlist_json(playlist_id: Optional[str] = None) -> Dict[str, Any]:
    return _DEFAULT_STORE.export_json(playlist_id=playlist_id)


def export_playlist_m3u(playlist_id: Optional[str] = None) -> str:
    return _DEFAULT_STORE.export_m3u(playlist_id=playlist_id)


def import_playlists(
    data: Any,
    fmt: str = "auto",
    default_name: str = "Imported Playlist",
    mode: str = "",
    collision: str = "rename",
) -> Dict[str, Any]:
    return _DEFAULT_STORE.import_data(data=data, fmt=fmt, default_name=default_name, mode=mode, collision=collision)
