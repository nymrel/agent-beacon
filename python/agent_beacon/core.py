"""
agent_beacon.core
~~~~~~~~~~~~~~~~~
Core data structures, in-memory store, and dead-man's switch watchdog for Python.
Copyright (c) 2026 Nymrel / JalenBuilds LLC. MIT Licensed.
"""

from __future__ import annotations
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime, time as datetime_time, timezone
from zoneinfo import ZoneInfo
from enum import Enum
import threading
import time
from typing import Any, Callable, Dict, List, Optional


class AgentStatus(str, Enum):
    HEALTHY = "HEALTHY"
    DEGRADED = "DEGRADED"
    DEAD = "DEAD"
    RECOVERED = "RECOVERED"
    DEREGISTERED = "DEREGISTERED"


@dataclass
class HeartbeatPayload:
    id: str
    name: Optional[str] = None
    ttl_sec: Optional[float] = None
    grace_sec: Optional[float] = None
    seq: Optional[int] = None
    timestamp: Optional[float] = None
    status: str = "ok"
    metrics: Dict[str, Any] = field(default_factory=dict)
    tags: Dict[str, str] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)


def _clone_data(value: Any, active: Optional[set[int]] = None) -> Any:
    """Detach supported values without invoking custom copy/pickle hooks."""
    if type(value) in (type(None), str, int, float, bool):
        return value
    # Exact standard temporal objects and supported timezones are immutable.
    # ZoneInfo.from_file is valid but intentionally not picklable.
    if type(value) is date:
        return value
    if type(value) in (datetime, datetime_time) and (value.tzinfo is None or type(value.tzinfo) in (timezone, ZoneInfo)):
        return value
    if active is None:
        active = set()
    if type(value) not in (dict, list, tuple) or id(value) in active:
        raise ValueError("Heartbeat payload must contain plain data without cycles")
    active.add(id(value))
    try:
        if type(value) is dict:
            if any(type(key) is not str for key in value):
                raise ValueError("Heartbeat payload data keys must be strings")
            return {key: _clone_data(item, active) for key, item in value.items()}
        if type(value) is tuple:
            return tuple(_clone_data(item, active) for item in value)
        return [_clone_data(item, active) for item in value]
    finally:
        active.remove(id(value))


def _clone_tags(tags: Any) -> Dict[str, str]:
    if type(tags) is not dict or any(type(key) is not str or type(value) is not str for key, value in tags.items()):
        raise ValueError("Heartbeat tags must map strings to strings")
    return dict(tags)


def _clone_payload(payload: HeartbeatPayload) -> HeartbeatPayload:
    data = {descriptor.name: _clone_data(getattr(payload, descriptor.name)) for descriptor in fields(HeartbeatPayload)}
    data["tags"] = _clone_tags(data["tags"])
    return HeartbeatPayload(**data)


@dataclass
class StatusTransition:
    timestamp: float
    from_status: AgentStatus
    to_status: AgentStatus
    reason: Optional[str] = None


@dataclass
class AgentRecord:
    id: str
    name: str
    status: AgentStatus
    last_ping_at: float
    first_seen_at: float
    ttl_sec: float
    grace_sec: float
    seq: int
    consecutive_misses: int
    total_pings: int
    last_payload: HeartbeatPayload
    tags: Dict[str, str]
    history: List[StatusTransition] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        now = time.time()
        return {
            "id": self.id,
            "name": self.name,
            "status": self.status.value,
            "lastPingAt": int(self.last_ping_at * 1000),
            "lastPingAgeSec": max(0.0, round(now - self.last_ping_at, 1)),
            "firstSeenAt": int(self.first_seen_at * 1000),
            "ttlSec": self.ttl_sec,
            "graceSec": self.grace_sec,
            "seq": self.seq,
            "consecutiveMisses": self.consecutive_misses,
            "totalPings": self.total_pings,
            "tags": self.tags,
            "history": [
                {
                    "timestamp": int(h.timestamp * 1000),
                    "from": h.from_status.value,
                    "to": h.to_status.value,
                    "reason": h.reason,
                }
                for h in self.history
            ],
        }


@dataclass
class BeaconEvent:
    type: str
    agent_id: str
    timestamp: float
    agent: AgentRecord
    previous_status: Optional[AgentStatus] = None
    reason: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


def _clone_history(history: Any) -> List[StatusTransition]:
    if type(history) is not list or any(
        type(item) is not StatusTransition or type(item.timestamp) not in (int, float) or
        type(item.from_status) is not AgentStatus or type(item.to_status) is not AgentStatus or
        (item.reason is not None and type(item.reason) is not str)
        for item in history
    ):
        raise ValueError("Unsupported live status history")
    return [replace(item) for item in history]


def _snapshot_record(record: AgentRecord) -> AgentRecord:
    if (type(record.id) is not str or type(record.name) is not str or type(record.status) is not AgentStatus or
            any(type(value) not in (int, float) for value in (record.last_ping_at, record.first_seen_at, record.ttl_sec, record.grace_sec)) or
            any(type(value) is not int for value in (record.seq, record.consecutive_misses, record.total_pings))):
        raise ValueError("Unsupported live liveness record fields")
    return replace(record, last_payload=_clone_payload(record.last_payload), tags=_clone_tags(record.tags), history=_clone_history(record.history))


def _snapshot_event(event: BeaconEvent) -> BeaconEvent:
    return replace(event, agent=_snapshot_record(event.agent), metadata=_clone_data(event.metadata))


class HeartbeatStore:
    """In-memory thread-safe storage for agent liveness records."""

    def __init__(self, default_ttl_sec: float = 30.0, default_grace_sec: float = 15.0, history_limit: int = 50):
        self.default_ttl_sec = default_ttl_sec
        self.default_grace_sec = default_grace_sec
        self.history_limit = history_limit
        self._records: Dict[str, AgentRecord] = {}
        self._lock = threading.RLock()

    def _stage_ping(self, payload: HeartbeatPayload) -> tuple[Optional[AgentRecord], AgentRecord, bool, Optional[AgentStatus], bool]:
        """Caller holds the store lock; prepare every field before publishing it."""
        payload = _clone_payload(payload)
        now = time.time()
        agent_id = payload.id.strip()
        if not agent_id:
            raise ValueError("Heartbeat payload missing required non-empty 'id'")
        ttl_sec = payload.ttl_sec if payload.ttl_sec is not None else self.default_ttl_sec
        grace_sec = payload.grace_sec if payload.grace_sec is not None else self.default_grace_sec
        name = payload.name.strip() if payload.name and payload.name.strip() else agent_id
        existing = self._records.get(agent_id)
        target = AgentStatus.DEGRADED if payload.status == "degraded" else AgentStatus.HEALTHY
        if existing is None:
            staged = AgentRecord(
                id=agent_id, name=name, status=target, last_ping_at=now, first_seen_at=now,
                ttl_sec=ttl_sec, grace_sec=grace_sec, seq=payload.seq if payload.seq is not None else 1,
                consecutive_misses=0, total_pings=1, last_payload=payload, tags=_clone_tags(payload.tags),
                history=[StatusTransition(now, AgentStatus.DEREGISTERED, target, "Initial registration")],
            )
            return None, staged, True, None, True
        previous = existing.status
        changed = previous != target
        tags = _clone_tags(existing.tags)
        tags.update(payload.tags)
        history = _clone_history(existing.history)
        if changed:
            history.append(StatusTransition(now, previous, target, "Agent revived" if previous == AgentStatus.DEAD else "Heartbeat received"))
            if len(history) > self.history_limit:
                history.pop(0)
        staged = replace(
            existing, name=name, status=target, last_ping_at=now, ttl_sec=ttl_sec, grace_sec=grace_sec,
            seq=payload.seq if payload.seq is not None else existing.seq + 1, consecutive_misses=0,
            total_pings=existing.total_pings + 1, last_payload=payload, tags=tags, history=history,
        )
        return existing, staged, False, previous, changed

    def _commit_ping(self, existing: Optional[AgentRecord], staged: AgentRecord) -> AgentRecord:
        if existing is None:
            self._records[staged.id] = staged
            return staged
        # Keep the returned record and its live container identities compatible.
        for descriptor in fields(AgentRecord):
            field_name = descriptor.name
            if field_name == "tags":
                existing.tags.clear()
                existing.tags.update(staged.tags)
            elif field_name == "history":
                existing.history[:] = staged.history
            else:
                setattr(existing, field_name, getattr(staged, field_name))
        return existing

    def register_or_update(self, payload: HeartbeatPayload) -> tuple[AgentRecord, bool, Optional[AgentStatus], bool]:
        with self._lock:
            existing, staged, is_new, previous, changed = self._stage_ping(payload)
            # Validate that a complete event snapshot would be possible before
            # changing the live record, even for a direct store registration.
            _snapshot_record(staged)
            return self._commit_ping(existing, staged), is_new, previous, changed

    def _stage_status(self, record: AgentRecord, new_status: AgentStatus, reason: Optional[str], *, increment_miss: bool = False, retirement: bool = False) -> AgentRecord:
        staged = _snapshot_record(record)
        staged.history.append(StatusTransition(time.time(), staged.status, new_status, reason))
        if not retirement and len(staged.history) > self.history_limit:
            staged.history.pop(0)
        staged.status = new_status
        if increment_miss:
            staged.consecutive_misses += 1
        return staged

    @staticmethod
    def _commit_status(record: AgentRecord, staged: AgentRecord) -> AgentRecord:
        record.status = staged.status
        record.consecutive_misses = staged.consecutive_misses
        record.history[:] = staged.history
        return record

    def update_status(self, agent_id: str, new_status: AgentStatus, reason: Optional[str] = None) -> Optional[tuple[AgentRecord, AgentStatus]]:
        with self._lock:
            record = self._records.get(agent_id)
            if not record or record.status == new_status:
                return None
            previous = record.status
            staged = self._stage_status(record, new_status, reason)
            # No observer-visible mutation until the staged snapshot validates.
            _snapshot_record(staged)
            return self._commit_status(record, staged), previous

    def deregister(self, agent_id: str, reason: str = "Gracefully retired") -> Optional[AgentRecord]:
        with self._lock:
            record = self._records.get(agent_id)
            if not record:
                return None
            staged = self._stage_status(record, AgentStatus.DEREGISTERED, reason, retirement=True)
            _snapshot_record(staged)
            return self._commit_status(record, staged)

    def get(self, agent_id: str) -> Optional[AgentRecord]:
        with self._lock:
            return self._records.get(agent_id)

    def list(self) -> List[AgentRecord]:
        with self._lock:
            return list(self._records.values())

    def clear(self) -> None:
        with self._lock:
            self._records.clear()

    def get_summary(self) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            all_records = list(self._records.values())
            healthy = sum(1 for r in all_records if r.status in (AgentStatus.HEALTHY, AgentStatus.RECOVERED))
            degraded = sum(1 for r in all_records if r.status == AgentStatus.DEGRADED)
            dead = sum(1 for r in all_records if r.status == AgentStatus.DEAD)
            deregistered = sum(1 for r in all_records if r.status == AgentStatus.DEREGISTERED)

            return {
                "timestamp": int(now * 1000),
                "total": len(all_records),
                "healthy": healthy,
                "degraded": degraded,
                "dead": dead,
                "deregistered": deregistered,
                "agents": [r.to_dict() for r in all_records],
            }


class Watchdog:
    """Evaluates TTL deadlines and dispatches events to registered listeners/notifiers."""

    def __init__(self, store: HeartbeatStore, check_interval_sec: float = 1.0):
        self.store = store
        self.check_interval_sec = check_interval_sec
        self._notifiers: List[Any] = []
        self._listeners: List[Callable[[BeaconEvent], None]] = []
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def add_notifier(self, notifier: Any) -> Watchdog:
        self._notifiers.append(notifier)
        return self

    def add_listener(self, listener: Callable[[BeaconEvent], None]) -> Watchdog:
        self._listeners.append(listener)
        return self

    def start(self) -> Watchdog:
        if self._running:
            return self
        self._running = True
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> Watchdog:
        self._running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        return self

    def record_ping(self, payload: HeartbeatPayload) -> AgentRecord:
        event: Optional[BeaconEvent] = None
        # Build the detached event before committing the live transition in
        # the same critical section; invoke observers only after unlocking.
        with self.store._lock:
            existing, staged, is_new, prev_status, changed = self.store._stage_ping(payload)
            snapshot = _snapshot_record(staged)
            now = time.time()
            if is_new:
                event = BeaconEvent("agent:registered", staged.id, now, snapshot)
            elif changed:
                if prev_status == AgentStatus.DEAD:
                    event = BeaconEvent("agent:recovered", staged.id, now, snapshot, prev_status,
                                        f"Agent '{staged.name}' resumed heartbeats after dead state")
                elif staged.status == AgentStatus.HEALTHY:
                    event = BeaconEvent("agent:healthy", staged.id, now, snapshot, prev_status)
            record = self.store._commit_ping(existing, staged)
        if event is not None:
            self._emit(event)
        return record

    def deregister(self, agent_id: str, reason: str = "Gracefully retired") -> Optional[AgentRecord]:
        with self.store._lock:
            record = self.store.get(agent_id)
            if not record:
                return None
            staged = self.store._stage_status(record, AgentStatus.DEREGISTERED, reason, retirement=True)
            event = BeaconEvent("agent:deregistered", staged.id, time.time(), _snapshot_record(staged), reason=reason)
            self.store._commit_status(record, staged)
        self._emit(event)
        return record

    def check_liveness(self) -> None:
        events: list[BeaconEvent] = []
        failures: list[Exception] = []
        with self.store._lock:
            now = time.time()
            for record in self.store.list():
                try:
                    if record.status == AgentStatus.DEREGISTERED:
                        continue
                    elapsed = now - record.last_ping_at
                    dead_deadline = record.ttl_sec + record.grace_sec
                    if elapsed > dead_deadline and record.status != AgentStatus.DEAD:
                        staged = self.store._stage_status(record, AgentStatus.DEAD,
                            f"Dead-man's switch triggered: unresponsive for {int(elapsed)}s", increment_miss=True)
                        event = BeaconEvent("agent:dead", staged.id, now, _snapshot_record(staged), record.status,
                                            f"DEAD-MAN'S SWITCH: Agent '{staged.name}' is dead ({int(elapsed)}s without ping)")
                    elif record.status == AgentStatus.HEALTHY and elapsed > record.ttl_sec:
                        staged = self.store._stage_status(record, AgentStatus.DEGRADED,
                            f"Missed TTL ({int(elapsed)}s > {int(record.ttl_sec)}s)")
                        event = BeaconEvent("agent:degraded", staged.id, now, _snapshot_record(staged), record.status,
                                            f"Agent '{staged.name}' is DEGRADED. Last seen {int(elapsed)}s ago")
                    else:
                        continue
                    self.store._commit_status(record, staged)
                    events.append(event)
                except Exception as error:
                    # A corrupt direct live-record mutation is unsupported.
                    # Keep its transition uncommitted and let siblings progress.
                    failures.append(error)
        for event in events:
            self._emit(event)
        if failures:
            if len(failures) == 1:
                raise failures[0]
            raise ExceptionGroup("Independent liveness records could not be checked", failures)

    def _run_loop(self) -> None:
        while self._running:
            try:
                self.check_liveness()
            except Exception:
                pass
            time.sleep(self.check_interval_sec)

    def _emit(self, event: BeaconEvent) -> None:
        for listener in list(self._listeners):
            try:
                listener(_snapshot_event(event))
            except Exception:
                pass

        for notifier in list(self._notifiers):
            try:
                notifier.notify(_snapshot_event(event))
            except Exception:
                pass
