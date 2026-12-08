"""Concurrent background task registry (pure Python) and Qt signal-backed TaskRunner."""
from __future__ import annotations

import threading
from typing import Any, Callable


class TaskRegistry:
    """Thread-safe registry assigning unique ``job_id``s and tracking active background jobs.

    Pure Python (no Qt dependency) so concurrency, rapid double-click isolation, and
    active-count transitions can be unit-tested headlessly.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._callbacks: dict[str, tuple[str, Callable[[str, str | None], Any]]] = {}

    def register(self, label: str, callback: Callable[[str, str | None], Any]) -> str:
        with self._lock:
            self._seq += 1
            job_id = f"{label}#{self._seq}"
            self._callbacks[job_id] = (label, callback)
            return job_id

    def pop(self, job_id: str) -> tuple[str, Callable[[str, str | None], Any]] | None:
        with self._lock:
            return self._callbacks.pop(job_id, None)

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._callbacks)

    @property
    def active_labels(self) -> list[str]:
        with self._lock:
            return [lbl for lbl, _ in self._callbacks.values()]


def build_qt_task_classes():
    """Lazily define Qt ``WorkerSignals`` and ``TaskRunner`` only when PySide6 is imported."""
    from PySide6.QtCore import QObject, Signal

    class WorkerSignals(QObject):
        finished = Signal(str, str)
        error = Signal(str, str)
        chunk_signal = Signal(str)
        progress_signal = Signal(int, str)
        update_signal = Signal(dict)

    class TaskRunner:
        """Executes callables in daemon threads and dispatches results safely onto the Qt UI thread."""

        def __init__(
            self,
            signals: WorkerSignals,
            on_status: Callable[[str, str], None],
        ) -> None:
            self.signals = signals
            self._on_status = on_status
            self.registry = TaskRegistry()
            self.signals.finished.connect(self._handle_finished)
            self.signals.error.connect(self._handle_error)

        def submit(
            self,
            label: str,
            fn: Callable[[], Any],
            callback: Callable[[str, str | None], Any],
        ) -> str:
            job_id = self.registry.register(label, callback)
            self._on_status(f"● 运行中: {label}", "#38BDF8")

            def _worker() -> None:
                try:
                    res = fn()
                    self.signals.finished.emit(job_id, "" if res is None else str(res))
                except Exception as exc:
                    self.signals.error.emit(job_id, str(exc))

            threading.Thread(target=_worker, daemon=True).start()
            return job_id

        def _update_idle_status(self, had_error: bool) -> None:
            remaining = self.registry.active_labels
            if remaining:
                self._on_status(f"● 运行中: {remaining[-1]} ({len(remaining)})", "#38BDF8")
            elif had_error:
                self._on_status("● 异常", "#F43F5E")
            else:
                self._on_status("● 就绪", "#10B981")

        def _handle_finished(self, job_id: str, result: str) -> None:
            entry = self.registry.pop(job_id)
            self._update_idle_status(had_error=False)
            if entry:
                _, cb = entry
                cb(result, None)

        def _handle_error(self, job_id: str, err: str) -> None:
            entry = self.registry.pop(job_id)
            self._update_idle_status(had_error=True)
            if entry:
                _, cb = entry
                cb("", err)

    return WorkerSignals, TaskRunner
