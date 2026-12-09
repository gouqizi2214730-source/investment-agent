"""Concurrent background task registry (pure Python) with cancellation tokens and Qt TaskRunner."""
from __future__ import annotations

import threading
from typing import Any, Callable


class TaskRegistry:
    """Thread-safe registry assigning unique ``job_id``s, cancel tokens, and active job counts.

    Pure Python (no Qt dependency) so concurrency, rapid double-click isolation, active-count
    transitions, and cooperative cancellation can be unit-tested headlessly.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._callbacks: dict[str, tuple[str, Callable[[str, str | None], Any], threading.Event]] = {}

    def register(
        self,
        label: str,
        callback: Callable[[str, str | None], Any],
        cancel_event: threading.Event | None = None,
    ) -> str:
        ev = cancel_event if cancel_event is not None else threading.Event()
        with self._lock:
            self._seq += 1
            job_id = f"{label}#{self._seq}"
            self._callbacks[job_id] = (label, callback, ev)
            return job_id

    def pop(self, job_id: str) -> tuple[str, Callable[[str, str | None], Any]] | None:
        with self._lock:
            entry = self._callbacks.pop(job_id, None)
            if entry is None:
                return None
            return entry[0], entry[1]

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            entry = self._callbacks.get(job_id)
            if entry is None:
                return False
            entry[2].set()
            return True

    def cancel_all(self) -> int:
        with self._lock:
            count = 0
            for _lbl, _cb, ev in self._callbacks.values():
                ev.set()
                count += 1
            return count

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._callbacks)

    @property
    def active_labels(self) -> list[str]:
        with self._lock:
            return [lbl for lbl, _, _ in self._callbacks.values()]


def build_qt_task_classes():
    """Lazily define Qt ``WorkerSignals`` and ``TaskRunner`` only when PySide6 is imported."""
    from PySide6.QtCore import QObject, Signal

    class WorkerSignals(QObject):
        finished = Signal(str, str)
        error = Signal(str, str)
        chunk_signal = Signal(str)
        progress_signal = Signal(int, str)
        source_log_signal = Signal(str)
        update_signal = Signal(dict)
        pipeline_log_signal = Signal(str)
        pipeline_step_signal = Signal(int, dict)
        pipeline_progress_signal = Signal(int, str)

    class TaskRunner:
        """Executes callables in daemon threads with cooperative cancellation and Qt UI dispatch."""

        def __init__(
            self,
            signals: WorkerSignals,
            on_status: Callable[[str, str], None],
            on_active_changed: Callable[[int], None] | None = None,
        ) -> None:
            self.signals = signals
            self._on_status = on_status
            self._on_active_changed = on_active_changed
            self.registry = TaskRegistry()
            self.signals.finished.connect(self._handle_finished)
            self.signals.error.connect(self._handle_error)

        def submit(
            self,
            label: str,
            fn: Callable[[], Any],
            callback: Callable[[str, str | None], Any],
            cancel_event: threading.Event | None = None,
        ) -> str:
            job_id = self.registry.register(label, callback, cancel_event=cancel_event)
            self._on_status(f"● 运行中: {label}", "#38BDF8")
            self._notify_active()

            def _worker() -> None:
                try:
                    res = fn()
                    self.signals.finished.emit(job_id, "" if res is None else str(res))
                except Exception as exc:
                    self.signals.error.emit(job_id, str(exc))

            threading.Thread(target=_worker, daemon=True).start()
            return job_id

        def cancel_all(self) -> int:
            n = self.registry.cancel_all()
            if n > 0:
                self._on_status("● 正在停止运行中的任务...", "#F59E0B")
            return n

        def _notify_active(self) -> None:
            if self._on_active_changed is not None:
                try:
                    self._on_active_changed(self.registry.active_count)
                except Exception:
                    pass

        def _update_idle_status(self, had_error: bool) -> None:
            remaining = self.registry.active_labels
            if remaining:
                self._on_status(f"● 运行中: {remaining[-1]} ({len(remaining)})", "#38BDF8")
            elif had_error:
                self._on_status("● 异常", "#F43F5E")
            else:
                self._on_status("● 就绪", "#10B981")
            self._notify_active()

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
