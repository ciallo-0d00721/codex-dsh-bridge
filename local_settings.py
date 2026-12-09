"""Validated local tuning; never stores credentials or changes provider/permissions."""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import stat
import uuid

EFFORTS = ("off", "low", "high", "max")
TUNING_KEYS = {"reasoning_effort", "context_compaction_ratio", "context_retention_ratio"}
# Capacity and headroom of the reviewed, pinned adapter (not a live API query).
RUNTIME_CONTEXT_WINDOW = 1_000_000
CONTEXT_HEADROOM = 65_536
DEFAULTS = {"context_compaction_ratio": 0.8, "context_retention_ratio": 0.16}


class SettingsError(ValueError):
    pass


class SettingsConflict(SettingsError):
    pass


def read_private_json(path: Path, limit: int = 262144) -> dict | None:
    """Bounded reads of regular, singly linked state files; no symlink traversal."""
    try:
        if path.is_symlink() or any(parent.is_symlink() for parent in path.parents):
            return None
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
                return None
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            return None
        value = json.loads(raw)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, UnicodeError):
        return None


def validate_tuning(value: dict, settings: dict) -> dict:
    if not isinstance(value, dict) or set(value) - TUNING_KEYS:
        raise SettingsError("Only reasoning and context compaction settings can be edited.")
    result = {"reasoning_effort": settings["reasoning_effort"], **DEFAULTS}
    result.update({key: settings[key] for key in DEFAULTS if key in settings})
    result.update(value)
    if result["reasoning_effort"] not in EFFORTS:
        raise SettingsError("Unsupported reasoning effort.")
    for key in DEFAULTS:
        number = result[key]
        if type(number) not in (int, float) or not math.isfinite(number) or not 0.01 <= number <= 0.95:
            raise SettingsError("Context ratios must be finite numbers between 0.01 and 0.95.")
    capacity = RUNTIME_CONTEXT_WINDOW
    message_budget = capacity - settings["max_output_tokens_per_request"]
    trigger = math.floor(min(capacity * result["context_compaction_ratio"], message_budget - CONTEXT_HEADROOM))
    retention = math.floor(message_budget * result["context_retention_ratio"])
    if result["context_retention_ratio"] >= result["context_compaction_ratio"] or retention >= trigger or trigger <= 0:
        raise SettingsError("Retention must be below both the trigger ratio and the effective compaction threshold.")
    return result


def load_tuning(state: Path, settings: dict) -> tuple[dict, str]:
    path = state / "runtime-settings.json"
    value = read_private_json(path)
    if value is None:
        if path.exists() or path.is_symlink():
            raise SettingsError("Invalid local runtime settings; inspect the private state file.")
        value = {}
    tuning = validate_tuning(value, settings)
    revision = hashlib.sha256(json.dumps(tuning, sort_keys=True).encode()).hexdigest()
    return tuning, revision


def save_tuning(state: Path, base: dict, value: dict, revision: str) -> tuple[dict, str]:
    lock = state / "runtime-settings.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError as exc:
        raise SettingsConflict("Settings are being updated; refresh and retry.") from exc
    os.close(fd)
    temporary = state / f".runtime-settings-{uuid.uuid4().hex}.tmp"
    try:
        _, current_revision = load_tuning(state, base)
        if revision != current_revision:
            raise SettingsConflict("Settings changed in another window; refresh before saving.")
        tuning = validate_tuning(value, base)
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(tuning, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(state / "runtime-settings.json")
        return load_tuning(state, base)
    finally:
        temporary.unlink(missing_ok=True)
        lock.unlink(missing_ok=True)


def context_patch(tuning: dict) -> list[dict]:
    """Public plugin configuration, validated against the pinned runtime."""
    return [{"id": "compaction-basic", "config": {
        "thresholdRatio": tuning["context_compaction_ratio"],
        "retainRatio": tuning["context_retention_ratio"],
    }}]
