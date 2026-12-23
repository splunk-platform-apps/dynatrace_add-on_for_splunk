"""Independent schedule health; immutable snapshots, no access to collector rows."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from typing import Callable

from dynatrace_entity_telemetry import (
    WATCHDOG_POLL_SECONDS,
    WatchdogSnapshot,
    WatchdogState,
    normalize_entity_type,
    watchdog_actions,
)

STAGES = frozenset(
    (
        "collect",
        "list",
        "descriptor",
        "detail",
        "bulk",
        "decode",
        "detail_wait",
        "serialize",
        "event_create",
        "event_write",
        "drain",
    )
)


class RunWatchdog:
    """The thread reads only a small locked snapshot; logging holds no state lock."""

    def __init__(
        self,
        emit,
        schedule_seconds,
        clock: Callable[[], float] | None = None,
        poll_seconds=WATCHDOG_POLL_SECONDS,
    ):
        self.clock = clock or time.monotonic
        self.started = self.clock()
        self.emit = emit
        self.poll_seconds = poll_seconds
        self._snapshot = WatchdogSnapshot(0, schedule_seconds, "collect", "UNKNOWN", 0, 0, 0)
        self._last_progress = self.started
        self._state = WatchdogState()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._closed = False
        self._thread: threading.Thread | None = None

    def start(self):
        with self._lock:
            if self._thread is not None or self._closed:
                return
            self._thread = threading.Thread(
                target=self._loop, name="dynatrace-scaling-watchdog", daemon=True
            )
            self._thread.start()

    def stage(self, stage, entity_type=None):
        stage = stage if stage in STAGES else "collect"
        entity_type = normalize_entity_type(entity_type)
        with self._lock:
            if self._closed:
                return
            if (stage, entity_type) != (self._snapshot.current_stage, self._snapshot.entity_type):
                self._last_progress = self.clock()
                self._snapshot = replace(
                    self._snapshot, current_stage=stage, entity_type=entity_type
                )

    def advanced(self, requests=0, events=0):
        with self._lock:
            if self._closed:
                return
            self._last_progress = self.clock()
            self._snapshot = replace(
                self._snapshot,
                requests=self._snapshot.requests + requests,
                events_written=self._snapshot.events_written + events,
            )

    def activity(self, active):
        with self._lock:
            if not self._closed:
                self._snapshot = replace(self._snapshot, active_requests=active)

    def check(self, final=False) -> WatchdogSnapshot:
        with self._lock:
            if self._closed:
                return self._snapshot
            now = self.clock()
            snapshot = replace(
                self._snapshot,
                elapsed_seconds=max(0, now - self.started),
                stalled_seconds=max(0, now - self._last_progress),
            )
            actions, self._state = watchdog_actions(snapshot, self._state)
            self._snapshot = snapshot
            self._closed = final
        fields = (
            ("elapsed_seconds", round(snapshot.elapsed_seconds, 3)),
            ("schedule_seconds", snapshot.schedule_seconds),
            ("current_stage", snapshot.current_stage),
            ("entity_type", snapshot.entity_type),
            ("stalled_seconds", round(snapshot.stalled_seconds, 3)),
            ("requests", snapshot.requests),
            ("events_written", snapshot.events_written),
            ("active_requests", snapshot.active_requests),
        )
        for level, event in actions:
            self.emit(level, event, fields)
        return snapshot

    def finish(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
        # Even a short run may cross its interval between timer ticks.
        return self.check(final=True)

    def _loop(self):
        while not self._stop.wait(self.poll_seconds):
            self.check()
