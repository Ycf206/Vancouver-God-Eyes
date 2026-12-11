"""Shared atomic file-writing helpers that preserve host-readable permissions."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from typing import Any


def _resolve_host_owner(start_dir: str) -> tuple[int, int] | None:
    """Find the first non-root UID/GID walking up from `start_dir` (up to 3 levels)."""
    cur = os.path.abspath(start_dir)
    for _ in range(4):
        try:
            st = os.stat(cur)
            if st.st_uid != 0 or st.st_gid != 0:
                return (st.st_uid, st.st_gid)
        except OSError:
            pass
        parent = os.path.dirname(cur)
        if not parent or parent == cur:
            break
        cur = parent
    return None


def apply_host_file_permissions(
    file_path: str,
    dir_path: str | None = None,
    mode: int = 0o644,
) -> None:
    """
    Override tempfile.mkstemp()'s 0600 restriction and, when running as root inside a
    container bind-mount, align ownership to the host directory owner so non-root
    host processes (e.g. ubuntu during CI/CD deploys) retain read/write access.
    """
    try:
        os.chmod(file_path, mode)
    except OSError:
        pass

    geteuid = getattr(os, "geteuid", None)
    chown = getattr(os, "chown", None)
    if geteuid is not None and chown is not None and geteuid() == 0:
        parent = dir_path or os.path.dirname(os.path.abspath(file_path))
        owner = _resolve_host_owner(parent)
        if owner is not None:
            try:
                chown(file_path, owner[0], owner[1])
            except OSError:
                pass


def atomic_write_json(
    path: str,
    payload: Any,
    *,
    indent: int | None = 2,
    separators: tuple[str, str] | None = None,
    prefix: str = ".tmp_",
    suffix: str = ".json",
    mode: int = 0o644,
    fsync: bool = False,
) -> None:
    """Atomically write JSON to `path` with explicit permissions and host UID/GID."""
    abs_path = os.path.abspath(path)
    dir_name = os.path.dirname(abs_path)
    os.makedirs(dir_name, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, prefix=prefix, suffix=suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if separators is not None:
                json.dump(payload, f, ensure_ascii=False, separators=separators)
            else:
                json.dump(payload, f, ensure_ascii=False, indent=indent)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        apply_host_file_permissions(tmp_path, dir_name, mode=mode)
        os.replace(tmp_path, abs_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def atomic_write_lines(
    path: str,
    lines: list[str],
    *,
    prefix: str = ".tmp_",
    suffix: str = ".txt",
    mode: int = 0o644,
) -> None:
    """Atomically write text lines to `path` with explicit permissions and host UID/GID."""
    abs_path = os.path.abspath(path)
    dir_name = os.path.dirname(abs_path)
    os.makedirs(dir_name, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, prefix=prefix, suffix=suffix)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(lines)
        apply_host_file_permissions(tmp_path, dir_name, mode=mode)
        os.replace(tmp_path, abs_path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


_JSON_TS_KEYS = (
    "updated_at",
    "last_updated",
    "timestamp",
    "fetched_at",
    "generated_at",
    "lastUpdated",
    "checked_at",
    "updatedDate",
)

_JSON_STR_TS_RE = re.compile(
    r'"(?:updated_at|last_updated|timestamp|fetched_at|generated_at|lastUpdated|checked_at)"\s*:\s*"([^"]+)"'
)
_JSON_NUM_TS_RE = re.compile(
    r'"(?:updatedDate|timestamp)"\s*:\s*(\d+(?:\.\d+)?)'
)


def parse_timestamp_to_epoch(val: Any) -> float | None:
    """Parse ISO-8601 string or Unix epoch (s/ms) to float UTC seconds."""
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        num = float(val)
        if num > 1e12:  # epoch milliseconds
            num /= 1000.0
        if 946684800.0 <= num <= 4102444800.0:  # 2000..2100
            return num
        return None
    s = str(val).strip()
    if not s:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return parse_timestamp_to_epoch(float(s))
    # Handle "YYYY-MM-DD HH:MM(:SS) UTC"
    s_clean = re.sub(r"\s+UTC$", "Z", s, flags=re.IGNORECASE)
    if s_clean.endswith("Z"):
        s_clean = s_clean[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s_clean)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s_clean[:19], fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except Exception:
            continue
    return None


def get_json_data_timestamp(
    file_path: str | None = None,
    data: dict[str, Any] | None = None,
) -> float | None:
    """
    Return the true data freshness epoch of a cached JSON/GeoJSON file.
    Prefers the embedded JSON timestamp (`updated_at`, `last_updated`, `updatedDate`, etc.)
    so fresh `git clone` / `git checkout` file mtimes cannot falsely mark stale caches as fresh.
    Falls back to filesystem mtime only if no embedded timestamp is present.
    """
    if isinstance(data, dict):
        for k in _JSON_TS_KEYS:
            if k in data:
                ts = parse_timestamp_to_epoch(data.get(k))
                if ts is not None:
                    return ts

    if file_path and os.path.exists(file_path):
        try:
            size = os.path.getsize(file_path)
            with open(file_path, "rb") as f:
                head = f.read(4096).decode("utf-8", errors="ignore")
                tail = ""
                if size > 4096:
                    f.seek(max(0, size - 4096))
                    tail = f.read(4096).decode("utf-8", errors="ignore")
            for chunk in (head, tail):
                if not chunk:
                    continue
                m = _JSON_STR_TS_RE.search(chunk)
                if m:
                    ts = parse_timestamp_to_epoch(m.group(1))
                    if ts is not None:
                        return ts
                m_num = _JSON_NUM_TS_RE.search(chunk)
                if m_num:
                    ts = parse_timestamp_to_epoch(float(m_num.group(1)))
                    if ts is not None:
                        return ts
        except OSError:
            pass
        try:
            return os.path.getmtime(file_path)
        except OSError:
            return None
    return None
