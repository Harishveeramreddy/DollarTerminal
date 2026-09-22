"""In-memory backtest jobs. One job per strategy, last result kept until replaced."""

from __future__ import annotations

import asyncio
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Optional

_lock = threading.Lock()
_jobs: dict[int, "BacktestJob"] = {}
_tasks: set[asyncio.Task[Any]] = set()


def retain_task(task: asyncio.Task[Any]) -> None:
    """Keep a strong ref so the event loop does not drop the backtest worker."""
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


@dataclass
class BacktestJob:
    job_id: str
    strategy_id: int
    user_id: int
    months: int
    starting_cash: float
    state: str = "running"  # running | done | error
    phase: str = "Starting…"
    progress: float = 0.0
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    error: Optional[str] = None
    result: Optional[dict[str, Any]] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def set_progress(self, phase: str, progress: float) -> None:
        with self._lock:
            self.phase = phase
            self.progress = max(0.0, min(100.0, float(progress)))

    def finish(self, result: dict[str, Any]) -> None:
        with self._lock:
            self.result = result
            ok = bool(result.get("ok"))
            self.state = "done" if ok else "error"
            self.error = None if ok else (result.get("error") or "Backtest failed")
            self.phase = "Complete" if ok else "Failed"
            self.progress = 100.0
            self.finished_at = time.time()

    def fail(self, message: str) -> None:
        with self._lock:
            self.state = "error"
            self.error = message
            self.phase = "Failed"
            self.finished_at = time.time()

    def snapshot(self, *, include_result: bool = True) -> dict[str, Any]:
        with self._lock:
            out: dict[str, Any] = {
                "job_id": self.job_id,
                "strategy_id": self.strategy_id,
                "state": self.state,
                "phase": self.phase,
                "progress": round(self.progress, 1),
                "months": self.months,
                "starting_cash": self.starting_cash,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "error": self.error,
            }
            if include_result and self.state in ("done", "error") and self.result is not None:
                out["result"] = self.result
            return out


def get(strategy_id: int, user_id: int) -> Optional[BacktestJob]:
    with _lock:
        job = _jobs.get(int(strategy_id))
    if job is None or job.user_id != int(user_id):
        return None
    return job


def start(
    *,
    strategy_id: int,
    user_id: int,
    months: int,
    starting_cash: float,
) -> BacktestJob:
    existing = get(strategy_id, user_id)
    if existing is not None and existing.state == "running":
        raise JobBusy("A backtest is already running for this strategy")
    job = BacktestJob(
        job_id=uuid.uuid4().hex[:12],
        strategy_id=int(strategy_id),
        user_id=int(user_id),
        months=int(months),
        starting_cash=float(starting_cash),
    )
    with _lock:
        _jobs[int(strategy_id)] = job
    return job


class JobBusy(Exception):
    pass


def json_safe(value: Any) -> Any:
    """Make a backtest payload JSONB-safe (no NaN/Inf, tuples, or numpy types)."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    if hasattr(value, "item"):
        try:
            return json_safe(value.item())
        except Exception:
            return str(value)
    return str(value)
