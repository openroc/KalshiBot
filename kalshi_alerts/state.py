"""Persistent runtime state (toggles, /set values, pause flag).

Stored as JSON in ``state/runtime_state.json``. Writes are atomic (write to a
temp file, then ``os.replace``) so a crash can never leave a half-written file
behind. Everything in here is merged over ``config.yaml`` at startup, which is
how Telegram changes survive a restart.
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from .utils import deep_merge, get_path, set_path


class RuntimeState:
    """A tiny JSON-backed key/value store for runtime overrides."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.data: Dict[str, Any] = self._read()

    # -- persistence --------------------------------------------------------
    def _read(self) -> Dict[str, Any]:
        if not self.path.exists():
            return {"paused": False, "config": {}}
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except Exception:
            return {"paused": False, "config": {}}
        if not isinstance(data, dict):
            return {"paused": False, "config": {}}
        data.setdefault("paused", False)
        data.setdefault("config", {})
        return data

    def save(self) -> None:
        """Atomically write the state file."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=str(self.path.parent), delete=False, suffix=".tmp"
        )
        try:
            json.dump(self.data, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(handle.name, self.path)
        except Exception:
            handle.close()
            try:
                os.unlink(handle.name)
            except OSError:
                pass
            raise

    # -- pause / resume -----------------------------------------------------
    @property
    def paused(self) -> bool:
        return bool(self.data.get("paused", False))

    def set_paused(self, paused: bool) -> None:
        self.data["paused"] = bool(paused)
        self.save()

    # -- config overrides ---------------------------------------------------
    @property
    def overrides(self) -> Dict[str, Any]:
        return self.data.setdefault("config", {})

    def get(self, path: str, default: Any = None) -> Any:
        return get_path(self.overrides, path, default)

    def set(self, path: str, value: Any) -> None:
        """Set a value inside the override tree and persist it."""
        set_path(self.overrides, path, value)
        self.save()

    def merge_config(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        return deep_merge(raw, self.overrides)

    # -- housekeeping -------------------------------------------------------
    def reset_overrides(self) -> None:
        self.data["config"] = {}
        self.save()


def build_effective_config(raw: Dict[str, Any], state: RuntimeState) -> Dict[str, Any]:
    """Helper used by /status and the app to render the effective settings."""
    return state.merge_config(raw)


def state_file_default() -> Optional[Path]:
    return Path(__file__).resolve().parent.parent / "state" / "runtime_state.json"
