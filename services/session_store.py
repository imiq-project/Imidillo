"""
Keeps chat sessions across a restart of the API.

Session state (who is talking, the conversation so far, the places already
pinned on the map) lives in api.py's process memory. A restart — a deploy, a
crash, a reboot — used to end every open conversation: the widget still held
its session id, the server answered "unknown session_id".

This module writes that state to ONE local JSON file and reads it back at
startup. It is a snapshot, not a database:

  * written at most every few seconds, and only when something changed
    (api.py marks the state dirty; a background task flushes it);
  * written atomically (temp file + replace), so a crash mid-write leaves the
    previous snapshot intact;
  * sessions idle longer than the session timeout are dropped on load and
    never written, so the file holds only live conversations;
  * session tokens are stored as SHA-256 hashes, never in the clear.

What ends up on disk is what was already in memory: the conversation text with
e-mail addresses and phone numbers redacted (api.py redacts before storing).
Set SESSION_STORE_PATH to an empty value to keep sessions in memory only.

It does NOT make the app multi-worker: several processes would overwrite each
other's snapshot. One worker remains the rule (see Dockerfile).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_FORMAT_VERSION = 1


def hash_token(token: str) -> str:
    """What is kept (in memory and on disk) instead of a session token."""
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


class SessionStore:
    """Atomic JSON snapshot of the session dictionaries."""

    def __init__(self, path: Optional[str], ttl_seconds: float):
        self.path = os.path.abspath(path) if path else None
        self.ttl = float(ttl_seconds)
        self._write_lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def load(self) -> Dict[str, Dict[str, Any]]:
        """{"last_active", "histories", "tokens", "pinned"} with expired
        sessions removed. Empty dictionaries when there is no usable file."""
        empty = {"last_active": {}, "histories": {}, "tokens": {}, "pinned": {}}
        if not self.path or not os.path.isfile(self.path):
            return empty
        try:
            with open(self.path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError) as e:
            logger.warning("session store: could not read %s (%s); starting empty", self.path, e)
            return empty
        if not isinstance(data, dict) or data.get("version") != _FORMAT_VERSION:
            logger.warning("session store: %s has an unknown format; starting empty", self.path)
            return empty
        now = time.time()
        out = dict(empty)
        last = data.get("last_active") or {}
        tokens = data.get("tokens") or {}
        for sid, ts in last.items():
            # A session needs its token to be usable; an expired one is gone.
            if not isinstance(ts, (int, float)) or now - ts > self.ttl or sid not in tokens:
                continue
            out["last_active"][sid] = float(ts)
            out["tokens"][sid] = tokens[sid]
            if isinstance((data.get("histories") or {}).get(sid), list):
                out["histories"][sid] = data["histories"][sid]
            if isinstance((data.get("pinned") or {}).get(sid), list):
                out["pinned"][sid] = data["pinned"][sid]
        return out

    def save(self, last_active: dict, histories: dict, tokens: dict, pinned: dict) -> bool:
        """Write a snapshot (the caller passes COPIES taken under its lock).
        Returns False on failure; never raises."""
        if not self.path:
            return False
        now = time.time()
        live = {sid for sid, ts in last_active.items() if now - ts <= self.ttl and sid in tokens}
        payload = {
            "version": _FORMAT_VERSION,
            "saved_at": now,
            "last_active": {s: last_active[s] for s in live},
            "tokens": {s: tokens[s] for s in live},
            "histories": {s: histories[s] for s in live if s in histories},
            "pinned": {s: pinned[s] for s in live if s in pinned},
        }
        tmp = self.path + ".tmp"
        try:
            with self._write_lock:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False)
                os.replace(tmp, self.path)
            return True
        except OSError as e:
            logger.warning("session store: could not write %s (%s)", self.path, e)
            return False
