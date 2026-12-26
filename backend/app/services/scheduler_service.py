from __future__ import annotations

import logging
from threading import Event, Thread

from app.core.config import get_settings
from app.services.aniu_service import aniu_service
from app.services.memory_dream_service import memory_dream_service
from app.services.research.news_preparation import news_preparation

logger = logging.getLogger(__name__)


class SchedulerService:
    def __init__(self) -> None:
        self._stop_event = Event()
        self._thread: Thread | None = None
        self._reconcile_thread: Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        news_preparation.start()
        self._thread = Thread(target=self._run_loop, name="aniu-scheduler", daemon=True)
        self._thread.start()
        self._reconcile_thread = Thread(target=self._reconcile_loop, name="aniu-intent-reconcile", daemon=True)
        self._reconcile_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        news_preparation.stop()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
        if self._reconcile_thread and self._reconcile_thread.is_alive():
            self._reconcile_thread.join(timeout=2)

    def _reconcile_loop(self):
        while not self._stop_event.wait(60):
            try:
                aniu_service.reconcile_idle_intents()
            except Exception:
                logger.exception("background read-only intent reconciliation failed")

    def _run_loop(self) -> None:
        poll_seconds = max(5, get_settings().scheduler_poll_seconds)
        while not self._stop_event.is_set():
            try:
                aniu_service.process_due_schedule()
            except Exception as exc:
                logger.exception("scheduler loop error: %s", exc)
            try:
                # 记忆梦境：过了每日整理时间（默认 00:30 上海）触发一次
                memory_dream_service.process_due_dream()
            except Exception as exc:
                logger.exception("dream schedule loop error: %s", exc)
            self._stop_event.wait(poll_seconds)


scheduler_service = SchedulerService()
