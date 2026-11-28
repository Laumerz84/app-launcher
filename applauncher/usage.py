"""Local launch-count and last-opened tracking (usage.json next to apps.json)."""
from __future__ import annotations

import datetime as dt
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Optional, Sequence


def usage_path_for(apps_path: str | os.PathLike[str]) -> Path:
    path = Path(apps_path)
    if path.name.lower() == "usage.json":
        return path
    return path.with_name("usage.json")


def is_temp_path(path: Path) -> bool:
    path = Path(path)
    if ".tmp" in {p.lower() for p in path.parts}:
        return True
    try:
        resolved = path.resolve()
        tmp_root = Path(tempfile.gettempdir()).resolve()
        return resolved.is_relative_to(tmp_root)
    except OSError:
        return False


def _read_raw(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_atomic(path: Path, data: dict[str, Any]) -> bool:
    tmp = path.with_name("usage.json.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def load_usage(apps_path: str | os.PathLike[str]) -> dict[str, dict[str, Any]]:
    """Read usage.json and return the 'apps' mapping, or {} if missing/invalid. Never raises."""
    data = _read_raw(usage_path_for(apps_path))
    apps = data.get("apps")
    if not isinstance(apps, dict):
        return {}
    return {k: v for k, v in apps.items() if isinstance(k, str) and isinstance(v, dict)}


def ensure_seen(
    apps_path: str | os.PathLike[str],
    names: Sequence[str],
    *,
    now: Optional[dt.datetime] = None,
    allow_temp: bool = False,
) -> bool:
    """Record first_seen for any names not yet tracked. Returns True only if usage.json was written."""
    target = Path(apps_path)
    if not allow_temp and is_temp_path(target):
        return False
    usage_path = usage_path_for(target)
    doc = _read_raw(usage_path)
    apps = dict(doc.get("apps")) if isinstance(doc.get("apps"), dict) else {}
    ts = (now or dt.datetime.now().astimezone()).isoformat(timespec="seconds")
    changed = False
    for name in names:
        if name and name not in apps:
            apps[name] = {"first_seen": ts, "last_opened": None, "opens": 0}
            changed = True
    if not changed:
        return False
    doc["apps"] = apps
    return _write_atomic(usage_path, doc)


def record_open(
    apps_path: str | os.PathLike[str],
    name: str,
    *,
    now: Optional[dt.datetime] = None,
    allow_temp: bool = False,
) -> bool:
    """Increment opens and update last_opened for one app. Returns True if written."""
    target = Path(apps_path)
    if not allow_temp and is_temp_path(target):
        return False
    usage_path = usage_path_for(target)
    doc = _read_raw(usage_path)
    apps = dict(doc.get("apps")) if isinstance(doc.get("apps"), dict) else {}
    ts = (now or dt.datetime.now().astimezone()).isoformat(timespec="seconds")
    prev = apps.get(name) if isinstance(apps.get(name), dict) else {}
    try:
        prev_opens = int(prev.get("opens") or 0)
    except (TypeError, ValueError):
        prev_opens = 0
    apps[name] = {
        "first_seen": prev.get("first_seen") or ts,
        "last_opened": ts,
        "opens": prev_opens + 1,
    }
    doc["apps"] = apps
    return _write_atomic(usage_path, doc)
