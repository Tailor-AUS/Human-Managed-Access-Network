"""SQLite WAL Task Continuity Store for pause/resume, audit, and latency tracking.

By default, raw desktop frames are NEVER written to disk (RAM-only ring buffer).
Only structured goals, step intents, action JSON, safety verdicts, and per-stage
latency telemetry are persisted so interrupted tasks can cleanly resume.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator
import uuid


class TaskStatus(str, Enum):
    RUNNING = "running"
    PAUSED = "paused"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    INTERRUPTED_BY_USER = "interrupted_by_user"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True)
class TaskRecord:
    task_id: str
    goal: str
    status: TaskStatus
    source_modality: str
    active_monitor: str | None
    last_window_context: str | None
    resume_notes: str | None
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class StepRecord:
    step_id: int
    task_id: str
    step_index: int
    timestamp: str
    intent: str
    action_json: dict[str, Any]
    policy_verdict: str
    outcome: str
    latency_ms: dict[str, float]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TaskContinuityStore:
    """Thread-safe SQLite store for durable task state and latency histories."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL,
                    source_modality TEXT NOT NULL,
                    active_monitor TEXT,
                    last_window_context TEXT,
                    resume_notes TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS task_steps (
                    step_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
                    step_index INTEGER NOT NULL,
                    timestamp TEXT NOT NULL,
                    intent TEXT NOT NULL,
                    action_json TEXT NOT NULL,
                    policy_verdict TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    latency_ms_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_task_steps_task
                    ON task_steps(task_id, step_index);
                """
            )

    def create_task(
        self,
        goal: str,
        *,
        source_modality: str = "voice",
        active_monitor: str | None = None,
    ) -> TaskRecord:
        task_id = f"task_{uuid.uuid4().hex[:12]}"
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, goal, status, source_modality, active_monitor,
                    last_window_context, resume_notes, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?)
                """,
                (task_id, goal, TaskStatus.RUNNING.value, source_modality, active_monitor, now, now),
            )
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> TaskRecord:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"Task not found: {task_id}")
        return self._row_to_task(row)

    def update_status(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        active_monitor: str | None = None,
        last_window_context: str | None = None,
        resume_notes: str | None = None,
    ) -> TaskRecord:
        current = self.get_task(task_id)
        now = _utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    active_monitor = ?,
                    last_window_context = ?,
                    resume_notes = ?,
                    updated_at = ?
                WHERE task_id = ?
                """,
                (
                    status.value,
                    active_monitor if active_monitor is not None else current.active_monitor,
                    (
                        last_window_context
                        if last_window_context is not None
                        else current.last_window_context
                    ),
                    resume_notes if resume_notes is not None else current.resume_notes,
                    now,
                    task_id,
                ),
            )
        return self.get_task(task_id)

    def record_step(
        self,
        task_id: str,
        *,
        intent: str,
        action_json: dict[str, Any],
        policy_verdict: str,
        outcome: str,
        latency_ms: dict[str, float],
    ) -> StepRecord:
        now = _utc_now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(step_index), 0) AS max_idx FROM task_steps WHERE task_id = ?",
                (task_id,),
            ).fetchone()
            next_idx = int(row["max_idx"]) + 1
            cur = conn.execute(
                """
                INSERT INTO task_steps (
                    task_id, step_index, timestamp, intent, action_json,
                    policy_verdict, outcome, latency_ms_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    next_idx,
                    now,
                    intent,
                    json.dumps(action_json, sort_keys=True),
                    policy_verdict,
                    outcome,
                    json.dumps(latency_ms, sort_keys=True),
                ),
            )
            conn.execute("UPDATE tasks SET updated_at = ? WHERE task_id = ?", (now, task_id))
            step_id = int(cur.lastrowid)

        return StepRecord(
            step_id=step_id,
            task_id=task_id,
            step_index=next_idx,
            timestamp=now,
            intent=intent,
            action_json=action_json,
            policy_verdict=policy_verdict,
            outcome=outcome,
            latency_ms=latency_ms,
        )

    def list_steps(self, task_id: str, limit: int = 50) -> list[StepRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM task_steps
                WHERE task_id = ?
                ORDER BY step_index ASC
                LIMIT ?
                """,
                (task_id, limit),
            ).fetchall()
        return [
            StepRecord(
                step_id=int(r["step_id"]),
                task_id=str(r["task_id"]),
                step_index=int(r["step_index"]),
                timestamp=str(r["timestamp"]),
                intent=str(r["intent"]),
                action_json=json.loads(r["action_json"]),
                policy_verdict=str(r["policy_verdict"]),
                outcome=str(r["outcome"]),
                latency_ms=json.loads(r["latency_ms_json"]),
            )
            for r in rows
        ]

    def latest_resumable_task(self) -> TaskRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM tasks
                WHERE status IN (?, ?, ?)
                ORDER BY updated_at DESC, created_at DESC, rowid DESC
                LIMIT 1
                """,
                (
                    TaskStatus.PAUSED.value,
                    TaskStatus.INTERRUPTED_BY_USER.value,
                    TaskStatus.AWAITING_CONFIRMATION.value,
                ),
            ).fetchone()
        return None if row is None else self._row_to_task(row)

    def list_recent_tasks(self, limit: int = 12) -> list[TaskRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tasks
                ORDER BY updated_at DESC, created_at DESC, rowid DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def recover_orphaned_running_tasks(self, note: str = "Paused after worker restart; ready to resume.") -> int:
        now = _utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = ?, resume_notes = COALESCE(resume_notes, ?), updated_at = ?
                WHERE status = ?
                """,
                (TaskStatus.PAUSED.value, note, now, TaskStatus.RUNNING.value),
            )
            return int(cur.rowcount or 0)

    def build_resume_summary(self, task_id: str, max_recent_steps: int = 6) -> str:
        """Compact text summary for context compaction without replaying stale screenshots."""
        task = self.get_task(task_id)
        steps = self.list_steps(task_id, limit=200)
        tail = steps[-max_recent_steps:]
        lines = [
            f"Task {task.task_id} [{task.status.value}]: {task.goal}",
            f"Monitor={task.active_monitor or 'unknown'} | Window={task.last_window_context or 'unknown'}",
        ]
        if task.resume_notes:
            lines.append(f"Resume notes: {task.resume_notes}")
        for st in tail:
            lines.append(
                f"  Step {st.step_index}: {st.intent} -> {st.policy_verdict}/{st.outcome}"
            )
        return "\n".join(lines)

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> TaskRecord:
        return TaskRecord(
            task_id=str(row["task_id"]),
            goal=str(row["goal"]),
            status=TaskStatus(str(row["status"])),
            source_modality=str(row["source_modality"]),
            active_monitor=row["active_monitor"],
            last_window_context=row["last_window_context"],
            resume_notes=row["resume_notes"],
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )
