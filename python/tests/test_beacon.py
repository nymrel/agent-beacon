"""
Unit tests for Agent Beacon Python engine.
Copyright (c) 2026 Nymrel / JalenBuilds LLC. MIT Licensed.
"""

import os
import json
import sys
import time
import unittest
from io import StringIO
from urllib.request import Request, urlopen

# Add parent directory to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agent_beacon.core import (
    AgentStatus,
    HeartbeatPayload,
    HeartbeatStore,
    Watchdog,
    BeaconEvent,
)
from agent_beacon.notifiers import (
    ConsoleNotifier,
    WebhookNotifier,
)
from agent_beacon.client import BeaconClient, beacon_watch
from agent_beacon.http_url import normalize_http_base_url, require_http_url
from agent_beacon.server import BeaconServer


class TestHeartbeatStore(unittest.TestCase):
    def setUp(self):
        self.store = HeartbeatStore(default_ttl_sec=10.0, default_grace_sec=5.0)

    def test_registration_and_updates(self):
        payload1 = HeartbeatPayload(
            id="py-agent-1",
            name="Python Worker 1",
            tags={"env": "unit-test"},
        )
        record, is_new, prev_status, status_changed = self.store.register_or_update(payload1)
        self.assertTrue(is_new)
        self.assertEqual(record.id, "py-agent-1")
        self.assertEqual(record.name, "Python Worker 1")
        self.assertEqual(record.status, AgentStatus.HEALTHY)
        self.assertEqual(record.total_pings, 1)
        self.assertEqual(record.tags["env"], "unit-test")

        # Update
        payload2 = HeartbeatPayload(
            id="py-agent-1",
            seq=2,
            tags={"step": "eval"},
        )
        record2, is_new2, prev_status2, status_changed2 = self.store.register_or_update(payload2)
        self.assertFalse(is_new2)
        self.assertEqual(record2.total_pings, 2)
        self.assertEqual(record2.seq, 2)
        self.assertEqual(record2.tags["step"], "eval")
        self.assertEqual(record2.tags["env"], "unit-test")

        # Summary
        summary = self.store.get_summary()
        self.assertEqual(summary["total"], 1)
        self.assertEqual(summary["healthy"], 1)
        self.assertEqual(summary["dead"], 0)

    def test_deregistration(self):
        self.store.register_or_update(HeartbeatPayload(id="retire-me"))
        record = self.store.deregister("retire-me", "Task completed")
        self.assertIsNotNone(record)
        self.assertEqual(record.status, AgentStatus.DEREGISTERED)

        summary = self.store.get_summary()
        self.assertEqual(summary["deregistered"], 1)
        self.assertEqual(summary["healthy"], 0)


class TestWatchdog(unittest.TestCase):
    def test_liveness_transitions(self):
        store = HeartbeatStore()
        watchdog = Watchdog(store, check_interval_sec=0.05)

        events = []
        watchdog.add_listener(lambda e: events.append(e))

        payload = HeartbeatPayload(
            id="watch-agent",
            name="Watchdog Test Agent",
            ttl_sec=0.1,
            grace_sec=0.1,
        )
        record = watchdog.record_ping(payload)
        self.assertEqual(record.status, AgentStatus.HEALTHY)
        self.assertEqual(events[0].type, "agent:registered")

        # Simulate TTL expiration (past 0.1s, within 0.2s)
        record.last_ping_at = time.time() - 0.15
        watchdog.check_liveness()
        self.assertEqual(record.status, AgentStatus.DEGRADED)

        # Simulate Dead-man's switch trigger (past 0.2s)
        record.last_ping_at = time.time() - 0.25
        watchdog.check_liveness()
        self.assertEqual(record.status, AgentStatus.DEAD)

        # Revive
        watchdog.record_ping(HeartbeatPayload(id="watch-agent"))
        self.assertEqual(record.status, AgentStatus.HEALTHY)
        recovered = [e for e in events if e.type == "agent:recovered"]
        self.assertTrue(len(recovered) > 0)


    def test_event_snapshots_stay_detached_and_observers_isolated(self):
        store = HeartbeatStore()
        watchdog = Watchdog(store)
        events, notified = [], []

        def mutation(event):
            event.agent.status = AgentStatus.DEAD
            event.agent.tags["zone"] = "mutated"
            event.agent.last_payload.metadata["nested"] = ["mutated"]

        class MutatingNotifier:
            notify = staticmethod(mutation)

        class RecordingNotifier:
            notify = staticmethod(notified.append)

        watchdog.add_listener(mutation).add_listener(events.append)
        watchdog.add_notifier(MutatingNotifier()).add_notifier(RecordingNotifier())
        from datetime import datetime, timezone
        when = datetime(2026, 12, 25, tzinfo=timezone.utc)
        payload = HeartbeatPayload(id="worker", seq=1, ttl_sec=.1, grace_sec=.1,
                                   tags={"zone": "a"}, metrics={"nested": {"progress": 1}}, metadata={"nested": ["one"], "when": when})
        live = watchdog.record_ping(payload)
        payload.metrics["nested"]["progress"] = 999
        payload.metadata["nested"][0] = "caller mutation"
        live.last_ping_at = time.time() - 1
        watchdog.check_liveness()
        watchdog.record_ping(HeartbeatPayload(id="worker", seq=2, tags={"zone": "b"}, metadata={"nested": ["two"]}))
        for observed in (events, notified):
            self.assertEqual([(e.type, e.agent.status.value, e.agent.seq) for e in observed], [
                ("agent:registered", "HEALTHY", 1), ("agent:dead", "DEAD", 1), ("agent:recovered", "HEALTHY", 2)])
            self.assertEqual(observed[1].agent.last_payload.metadata, {"nested": ["one"], "when": when})
            self.assertEqual(observed[1].agent.last_payload.metrics["nested"]["progress"], 1)
            self.assertEqual(observed[1].agent.tags["zone"], "a")
            self.assertEqual(observed[1].agent.history[-1].to_status, AgentStatus.DEAD)
            self.assertEqual(observed[1].agent.consecutive_misses, 1)
            self.assertEqual(observed[2].agent.history[-1].to_status, AgentStatus.HEALTHY)
        self.assertIs(live, store.get("worker"))
        self.assertEqual((live.status, live.seq, live.tags["zone"]), (AgentStatus.HEALTHY, 2, "b"))

    def test_observer_callback_runs_outside_store_lock_and_can_reenter(self):
        import threading
        store = HeartbeatStore()
        watchdog = Watchdog(store)
        observed, thread_finished = [], []

        def competing_heartbeat(event):
            if event.type != "agent:registered":
                return
            worker = threading.Thread(target=lambda: watchdog.record_ping(HeartbeatPayload(id="worker", seq=2, tags={"zone": "b"})))
            worker.start()
            worker.join(timeout=1)
            thread_finished.append(not worker.is_alive())
            event.agent.tags["zone"] = "observer mutation"

        watchdog.add_listener(competing_heartbeat).add_listener(observed.append)
        live = watchdog.record_ping(HeartbeatPayload(id="worker", seq=1, tags={"zone": "a"}))
        self.assertEqual(thread_finished, [True])
        self.assertEqual((observed[0].agent.seq, observed[0].agent.tags["zone"]), (1, "a"))
        self.assertEqual((live.seq, live.tags["zone"]), (2, "b"))
        watchdog.deregister("worker")
        watchdog.record_ping(HeartbeatPayload(id="worker", seq=3))
        self.assertEqual(next(e for e in observed if e.type == "agent:deregistered").agent.status, AgentStatus.DEREGISTERED)

    def test_opaque_metadata_rejected_without_liveness_update(self):
        store = HeartbeatStore()
        watchdog = Watchdog(store)
        events = []
        watchdog.add_listener(events.append)
        live = watchdog.record_ping(HeartbeatPayload(id="worker", seq=1))
        old_time = live.last_ping_at
        cyclic = {}
        cyclic["self"] = cyclic
        for metadata in ({"callback": lambda: None}, cyclic, {"opaque": object()}):
            with self.assertRaisesRegex(ValueError, "plain data"):
                watchdog.record_ping(HeartbeatPayload(id="worker", seq=2, metadata=metadata))
            self.assertEqual((live.seq, live.last_ping_at, live.total_pings, len(events)), (1, old_time, 1, 1))
        with self.assertRaisesRegex(ValueError, "plain data"):
            store.register_or_update(HeartbeatPayload(id="unknown", metadata={"opaque": object()}))
        self.assertIsNone(store.get("unknown"))
        watchdog.record_ping(HeartbeatPayload(id="worker", seq=2, metadata={"nested": [{"progress": 2}]}))
        self.assertEqual(live.seq, 2)


    def test_file_backed_timezone_survives_registration_recovery_and_each_batch_position(self):
        from datetime import datetime
        from io import BytesIO
        from struct import pack
        from zoneinfo import ZoneInfo
        # Synthetic portable TZif v1, UTC, no transition table or system tzdata.
        tzif = b"TZif\x00" + b"\x00" * 15 + pack(">6l", 0, 0, 0, 0, 1, 4) + pack(">lBB", 0, 0, 0) + b"UTC\x00"
        zone = ZoneInfo.from_file(BytesIO(tzif), key="Synthetic/UTC")
        timestamp = datetime(2026, 12, 25, 12, 34, 56, tzinfo=zone)
        for selected in ("a", "b", "c"):
            with self.subTest(selected=selected):
                store = HeartbeatStore()
                watchdog = Watchdog(store)
                seen, notified = [], []
                watchdog.add_listener(seen.append)
                class Receiver:
                    notify = staticmethod(notified.append)
                watchdog.add_notifier(Receiver())
                for worker in ("a", "b", "c"):
                    meta = {"time": timestamp, "nested": ["initial"]} if worker == selected else {}
                    watchdog.record_ping(HeartbeatPayload(id=worker, seq=1, ttl_sec=.1, grace_sec=.1, metadata=meta))
                # Same-status refresh with a supported file-backed timezone.
                watched = watchdog.record_ping(HeartbeatPayload(id=selected, seq=2, ttl_sec=.1, grace_sec=.1, metadata={"time": timestamp, "nested": ["refreshed"]}))
                for worker in ("a", "b", "c"):
                    store.get(worker).last_ping_at = time.time() - 1
                watchdog.check_liveness()
                dead = [e for e in seen if e.type == "agent:dead"]
                self.assertEqual([e.agent_id for e in dead], ["a", "b", "c"])
                self.assertTrue(all(e.agent.status == AgentStatus.DEAD for e in dead))
                self.assertTrue(all(store.get(w).status == AgentStatus.DEAD for w in ("a", "b", "c")))
                selected_event = next(e for e in dead if e.agent_id == selected)
                self.assertEqual(selected_event.agent.last_payload.metadata["time"], timestamp)
                self.assertEqual(selected_event.agent.last_payload.metadata["nested"], ["refreshed"])
                selected_event.agent.last_payload.metadata["nested"].append("observer")
                self.assertEqual(next(e for e in notified if e.type == "agent:dead" and e.agent_id == selected).agent.last_payload.metadata["nested"], ["refreshed"])
                recovered = watchdog.record_ping(HeartbeatPayload(id=selected, seq=3, metadata={"time": timestamp}))
                self.assertIs(watched, recovered)
                self.assertEqual((recovered.status, recovered.seq), (AgentStatus.HEALTHY, 3))
                self.assertEqual(seen[-1].type, "agent:recovered")
                self.assertEqual(seen[-1].agent.last_payload.metadata["time"], timestamp)

    def test_invalid_tag_container_or_values_never_partially_refresh_record(self):
        store = HeartbeatStore()
        watchdog = Watchdog(store)
        events = []
        watchdog.add_listener(events.append)
        live = watchdog.record_ping(HeartbeatPayload(id="worker", seq=1, tags={"zone": "blue"}))
        before = (live.status, live.last_ping_at, live.seq, live.total_pings, dict(live.tags), list(live.history))
        for tags in (["malformed"], {"zone": 7}, None, {1: "blue"}):
            for register in (watchdog.record_ping, lambda payload: store.register_or_update(payload)):
                with self.assertRaises(ValueError):
                    register(HeartbeatPayload(id="worker", seq=2, tags=tags, status="degraded"))
                self.assertEqual((live.status, live.last_ping_at, live.seq, live.total_pings, live.tags, live.history), before)
                self.assertEqual(len(events), 1)
                with self.assertRaises(ValueError):
                    register(HeartbeatPayload(id="missing", tags=tags))
                self.assertIsNone(store.get("missing"))
        watchdog.record_ping(HeartbeatPayload(id="worker", seq=2, tags={"zone": "green"}))
        self.assertEqual((live.seq, live.tags["zone"]), (2, "green"))

    def test_unsupported_direct_corruption_does_not_discard_independent_expiry_events(self):
        store = HeartbeatStore()
        watchdog = Watchdog(store)
        seen = []
        watchdog.add_listener(seen.append)
        for name in ("a", "b", "c"):
            live = watchdog.record_ping(HeartbeatPayload(id=name, seq=1, ttl_sec=.1, grace_sec=.1))
            live.last_ping_at = time.time() - 1
        # Deliberately violate the documented plain-data contract through the
        # exposed live record; expiry must isolate the malformed worker.
        corrupted = store.get("b")
        corrupted.last_payload.metadata["invalid"] = object()
        with self.assertRaisesRegex(ValueError, "plain data"):
            watchdog.check_liveness()
        self.assertEqual([e.agent_id for e in seen if e.type == "agent:dead"], ["a", "c"])
        self.assertEqual((corrupted.status, corrupted.consecutive_misses, len(corrupted.history)), (AgentStatus.HEALTHY, 0, 1))
        self.assertEqual(store.get("a").status, AgentStatus.DEAD)
        self.assertEqual(store.get("c").status, AgentStatus.DEAD)
        self.assertIs(watchdog.record_ping(HeartbeatPayload(id="b", seq=2)), corrupted)
        self.assertEqual(corrupted.seq, 2)


class TestNotifiers(unittest.TestCase):
    def test_console_notifier(self):
        notifier = ConsoleNotifier(audible_bell=False)
        store = HeartbeatStore()
        record, _, _, _ = store.register_or_update(HeartbeatPayload(id="notif-agent", name="Notifier Test"))

        event = BeaconEvent(
            type="agent:dead",
            agent_id="notif-agent",
            timestamp=time.time(),
            agent=record,
            reason="Simulated failure",
        )

        # Capture output
        old_stdout = sys.stdout
        sys.stdout = StringIO()
        try:
            notifier.notify(event)
            output = sys.stdout.getvalue()
            self.assertIn("DEAD", output)
            self.assertIn("notif-agent", output)
        finally:
            sys.stdout = old_stdout


class TestSecurityBoundaries(unittest.TestCase):
    def test_outbound_urls_require_http_without_embedded_credentials(self):
        self.assertEqual(require_http_url("https://example.com/hook"), "https://example.com/hook")
        self.assertEqual(normalize_http_base_url("http://127.0.0.1:8765/"), "http://127.0.0.1:8765")

        for candidate in (
            "file:///tmp/beacon",
            "ftp://example.com/beacon",
            "http:///missing-host",
            "http://user:secret@example.com",
        ):
            with self.subTest(candidate=candidate):
                with self.assertRaises(ValueError):
                    require_http_url(candidate)

        with self.assertRaises(ValueError):
            BeaconClient(beacon_url="file:///tmp/beacon", agent_id="unsafe-client")
        with self.assertRaises(ValueError):
            WebhookNotifier(url="file:///tmp/hook")

    def test_server_defaults_to_loopback(self):
        server = BeaconServer(http_port=0, udp_port=None)
        try:
            self.assertEqual(server.host, "127.0.0.1")
            self.assertEqual(server.http_server.server_address[0], "127.0.0.1")
        finally:
            server.http_server.server_close()


class TestServerAndClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = BeaconServer(host="127.0.0.1", http_port=0, udp_port=0)
        cls.http_port, _ = cls.server.start()
        cls.url = f"http://127.0.0.1:{cls.http_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()

    def test_client_ping_and_done(self):
        client = BeaconClient(
            beacon_url=self.url,
            agent_id="py-client-1",
            name="Py Test Agent",
            interval_sec=0.1,
            tags={"suite": "integration"},
        )
        ok = client.ping(metrics={"step": 1})
        self.assertTrue(ok)

        record = self.server.store.get("py-client-1")
        self.assertIsNotNone(record)
        self.assertEqual(record.name, "Py Test Agent")
        self.assertEqual(record.tags["suite"], "integration")

        done_ok = client.done("Finished")
        self.assertTrue(done_ok)
        self.assertEqual(record.status, AgentStatus.DEREGISTERED)

    def test_context_manager_watch(self):
        with beacon_watch(beacon_url=self.url, agent_id="context-agent", name="Context Worker", interval_sec=0.1) as c:
            c.ping()
            rec = self.server.store.get("context-agent")
            self.assertEqual(rec.status, AgentStatus.HEALTHY)

        rec_after = self.server.store.get("context-agent")
        self.assertEqual(rec_after.status, AgentStatus.DEREGISTERED)

    def test_zero_grace_aliases_and_precedence(self):
        for field in ("graceSec", "grace_sec", "grace"):
            with self.subTest(field=field):
                request = Request(
                    self.url + "/ping",
                    data=json.dumps({"id": "zero-" + field, "ttlSec": 5, field: 0}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                with urlopen(request, timeout=5) as response:
                    self.assertEqual(json.load(response)["agent"]["graceSec"], 0)

        request = Request(
            self.url + "/api/v1/ping",
            data=json.dumps({"id": "zero-precedence", "graceSec": 0, "grace_sec": 4, "grace": 2}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urlopen(request, timeout=5) as response:
            self.assertEqual(json.load(response)["agent"]["graceSec"], 0)


if __name__ == "__main__":
    unittest.main()
