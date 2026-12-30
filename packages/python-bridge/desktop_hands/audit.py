"""Append-only SHA-256 hash-chained audit log for .HMAN Desktop Hands.

Writes tamper-evident JSONL records to ``<HMAN_DATA_DIR>/logs/desktop_hands_events.jsonl``.
Privacy invariant: NEVER writes raw screenshots, audio bytes, API keys, or transcripts
from rejected (non-member) Gate 5 utterances.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import threading
from typing import Any

from desktop_hands.config import resolve_hman_data_dir


class DesktopHandsAuditLog:
    """Thread-safe append-only hash-chained audit log."""

    GENESIS_HASH = "0" * 64

    def __init__(self, log_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        self._path = log_path or (resolve_hman_data_dir() / "logs" / "desktop_hands_events.jsonl")
        self._seq = 0
        self._prev_hash = self.GENESIS_HASH
        self._bootstrap_tail()

    @property
    def path(self) -> Path:
        return self._path

    def _bootstrap_tail(self) -> None:
        try:
            if not self._path.is_file():
                return
            last_line = ""
            with self._path.open("r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    s = line.strip()
                    if s:
                        last_line = s
            if last_line:
                rec = json.loads(last_line)
                self._seq = int(rec.get("seq", 0))
                self._prev_hash = str(rec.get("hash") or self.GENESIS_HASH)
        except Exception:
            pass

    def append(self, event: str, *, gate: int | None = None, details: dict[str, Any] | None = None) -> dict[str, Any]:
        """Append one hash-chained event; never raises so audit I/O cannot crash control loops."""
        with self._lock:
            self._seq += 1
            body: dict[str, Any] = {
                "seq": self._seq,
                "ts": datetime.now(timezone.utc).isoformat(),
                "event": event,
                "prev_hash": self._prev_hash,
            }
            if gate is not None:
                body["gate"] = gate
            if details:
                body["details"] = details
            canonical = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
            digest = hashlib.sha256(canonical).hexdigest()
            record = {**body, "hash": digest}
            self._prev_hash = digest
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(record, separators=(",", ":")) + "\n")
            except Exception:
                pass
            return record

    def read_recent(self, limit: int = 30) -> list[dict[str, Any]]:
        try:
            if not self._path.is_file():
                return []
            lines = [ln.strip() for ln in self._path.read_text(encoding="utf-8", errors="ignore").splitlines() if ln.strip()]
            out: list[dict[str, Any]] = []
            for ln in lines[-max(1, limit):]:
                try:
                    out.append(json.loads(ln))
                except Exception:
                    continue
            return out
        except Exception:
            return []

    @classmethod
    def verify_chain(cls, log_path: Path) -> tuple[bool, int, str]:
        """Verify integrity of every record in a hash-chained JSONL file."""
        if not log_path.is_file():
            return True, 0, "empty"
        prev = cls.GENESIS_HASH
        count = 0
        for lineno, raw in enumerate(log_path.read_text(encoding="utf-8").splitlines(), start=1):
            s = raw.strip()
            if not s:
                continue
            rec = json.loads(s)
            if rec.get("prev_hash") != prev:
                return False, count, f"prev_hash mismatch at line {lineno}"
            stored_hash = rec.get("hash")
            body = {k: v for k, v in rec.items() if k != "hash"}
            expected = hashlib.sha256(
                json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            if stored_hash != expected:
                return False, count, f"hash mismatch at line {lineno}"
            prev = str(stored_hash)
            count += 1
        return True, count, "ok"
