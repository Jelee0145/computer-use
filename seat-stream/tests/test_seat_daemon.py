from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import uuid


TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
SEAT_DIR = os.path.dirname(TESTS_DIR)
if SEAT_DIR not in sys.path:
    sys.path.insert(0, SEAT_DIR)

import seat_daemon as sd

FAKE_UPSTREAM = os.path.join(TESTS_DIR, "fake_anode_mcp.py")
PROXY_SCRIPT = os.path.join(SEAT_DIR, "seat_mcp_server.py")
FAKE_ANODE_EXE = os.path.join(TESTS_DIR, "missing-anode.exe")


def make_args(tmp: str, channel: str) -> argparse.Namespace:
    return argparse.Namespace(
        channel=channel,
        state_dir=tmp,
        anode_exe=FAKE_ANODE_EXE,
        stream_port=18920,
        stream_fps=8,
        stream_quality=75,
        stream_max_width=1280,
        no_stream=True,
        no_float_view=True,
        redact_type=False,
        log_stderr=False,
    )


class MutableStatus:
    def __init__(self, ready: bool = True, session: int = 7) -> None:
        self.ready = ready
        self.session = session

    def __call__(self):
        if self.ready:
            return {
                "state": "ready",
                "session": self.session,
                "uptimeSeconds": 12,
                "loginComplete": True,
                "signInPrompt": False,
                "seat": {"cursor": {"x": 10, "y": 20}},
                "lease": {},
            }
        return {
            "state": "stopped",
            "session": None,
            "uptimeSeconds": 0,
            "loginComplete": False,
            "signInPrompt": False,
            "lease": {},
        }


class FixedStatus:
    def __init__(self, payload):
        self.payload = payload

    def __call__(self):
        return dict(self.payload)


class DaemonHarness:
    def __init__(
        self,
        tmp: str,
        channel: str,
        *,
        status_provider=None,
        with_upstream: bool = True,
        enable_health_monitor: bool = False,
    ) -> None:
        self.tmp = tmp
        self.channel = channel
        upstream_cmd = [sys.executable, FAKE_UPSTREAM] if with_upstream else None
        self.daemon = sd.SeatDaemon(
            make_args(tmp, channel),
            upstream_cmd=upstream_cmd,
            status_provider=status_provider,
            enable_health_monitor=enable_health_monitor,
        )
        self._thread = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self.daemon.serve, name="test-daemon", daemon=True)
        self._thread.start()
        if not self.daemon._startup_done.wait(8.0):
            raise RuntimeError("daemon did not finish startup")
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            client = self.connect("probe", "Probe")
            if client is not None:
                client.close()
                return
            time.sleep(0.05)
        raise RuntimeError("daemon IPC not reachable")

    def connect(self, agent_id: str, agent_name: str):
        return sd.connect_existing_daemon(
            self.tmp,
            self.channel,
            client_id=f"test-{agent_id}",
            agent_id=agent_id,
            agent_name=agent_name,
            timeout=2.0,
        )

    def stop(self) -> None:
        self.daemon.request_shutdown("test_done")
        if self._thread is not None:
            self._thread.join(10.0)


def mcp_call(client: sd.DaemonClient, msg_id, method: str, params=None, timeout: float = 10.0):
    msg = {"jsonrpc": "2.0", "id": msg_id, "method": method}
    if params is not None:
        msg["params"] = params
    client.send_mcp(msg)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            obj = client.read_obj(timeout=max(0.1, deadline - time.monotonic()))
        except TimeoutError:
            continue
        if obj is None:
            raise RuntimeError("daemon IPC closed")
        if obj.get("op") == "mcp" and obj.get("message", {}).get("id") == msg_id:
            return obj["message"]
    raise TimeoutError(f"no response for {method} id={msg_id}")


def tool_call(client: sd.DaemonClient, msg_id, name: str, arguments=None, timeout: float = 10.0):
    resp = mcp_call(
        client,
        msg_id,
        "tools/call",
        {"name": name, "arguments": arguments or {}},
        timeout=timeout,
    )
    result = resp.get("result") or {}
    return result.get("isError"), result.get("structuredContent"), resp


class SeatDaemonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cu-daemon-test-")
        self.channel = "test_" + uuid.uuid4().hex[:10]
        self.harness = None
        self.clients = []
        self._fake_log = os.path.join(self.tmp, "fake-upstream-calls.jsonl")
        os.environ["FAKE_ANODE_LOG"] = self._fake_log

    def tearDown(self) -> None:
        for client in self.clients:
            try:
                client.close()
            except Exception:
                pass
        if self.harness is not None:
            try:
                self.harness.stop()
            except Exception:
                pass
        os.environ.pop("FAKE_ANODE_LOG", None)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _start(self, status_provider=None, with_upstream=True, enable_health_monitor=False):
        self.harness = DaemonHarness(
            self.tmp,
            self.channel,
            status_provider=status_provider,
            with_upstream=with_upstream,
            enable_health_monitor=enable_health_monitor,
        )
        self.harness.start()
        return self.harness

    def _client(self, agent_id="agent-A", agent_name="Agent A"):
        client = self.harness.connect(agent_id, agent_name)
        self.assertIsNotNone(client)
        self.clients.append(client)
        return client

    def _fake_calls(self):
        if not os.path.exists(self._fake_log):
            return []
        with open(self._fake_log, "r", encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]

    def test_single_instance_and_status(self):
        self._start(with_upstream=False)
        a = self._client()
        status = a.control("status")
        self.assertTrue(status.get("ok"))
        self.assertEqual(status.get("daemon", {}).get("running"), True)
        self.assertIsNotNone(status.get("runId"))
        self.assertEqual(status.get("state"), "STOPPED")
        second = sd.SeatDaemon(
            make_args(self.tmp, self.channel),
            upstream_cmd=None,
            status_provider=None,
            enable_health_monitor=False,
        )
        self.assertEqual(second.start_in_process_background(), 1)
        second.shutdown()

    def test_lock_lifecycle_and_old_token_rejected(self):
        self._start(status_provider=MutableStatus(True))
        a = self._client("agent-A", "Agent A")
        b = self._client("agent-B", "Agent B")
        acq_a = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 5000})
        self.assertTrue(acq_a.get("ok"))
        token_a = acq_a["lockToken"]
        epoch_a = acq_a["epoch"]
        self.assertEqual(epoch_a, 1)
        acq_b = b.control("lock.acquire", {"ownerName": "Agent B", "ttlMs": 5000})
        self.assertFalse(acq_b.get("ok"))
        self.assertEqual(acq_b.get("code"), "DESKTOP_LOCKED")
        self.assertEqual(acq_b.get("ownerName"), "Agent A")
        self.assertGreaterEqual(acq_b.get("retryAfterMs"), 200)
        hb_b = b.control("lock.heartbeat", {"lockToken": token_a, "epoch": epoch_a})
        self.assertFalse(hb_b.get("ok"))
        self.assertEqual(hb_b.get("code"), "LOCK_NOT_OWNER")
        hb_a = a.control("lock.heartbeat", {"lockToken": token_a, "epoch": epoch_a})
        self.assertTrue(hb_a.get("ok"))
        rel = a.control("lock.release", {"lockToken": token_a, "epoch": epoch_a})
        self.assertTrue(rel.get("ok"))
        acq_b2 = b.control("lock.acquire", {"ownerName": "Agent B", "ttlMs": 5000})
        self.assertTrue(acq_b2.get("ok"))
        self.assertEqual(acq_b2.get("epoch"), epoch_a + 1)
        is_err, payload, _ = tool_call(
            a, 100, "seat_click", {"x": 1, "y": 2, "lockToken": token_a, "epoch": epoch_a}
        )
        self.assertTrue(is_err)
        self.assertIn(payload.get("code"), ("LOCK_EXPIRED", "LOCK_NOT_OWNER"))
        self.assertEqual(self._fake_calls(), [])

    def test_lock_cannot_transfer_to_same_agent_id_connection(self):
        self._start(status_provider=MutableStatus(True))
        a = self._client("agent-A", "Agent A")
        b = self._client("agent-A", "Agent A reconnect")
        acq = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 5000})
        self.assertTrue(acq.get("ok"), acq)
        token, epoch = acq["lockToken"], acq["epoch"]

        heartbeat = b.control("lock.heartbeat", {"lockToken": token, "epoch": epoch})
        self.assertFalse(heartbeat.get("ok"))
        self.assertEqual(heartbeat.get("code"), "LOCK_NOT_OWNER")
        is_error, payload, _ = tool_call(
            b,
            101,
            "seat_click",
            {"x": 1, "y": 2, "lockToken": token, "epoch": epoch},
        )
        self.assertTrue(is_error)
        self.assertEqual(payload.get("code"), "LOCK_NOT_OWNER")

    def test_disconnect_releases_lock_and_expiry(self):
        self._start(status_provider=MutableStatus(True))
        a = self.harness.connect("agent-A", "Agent A")
        self.assertIsNotNone(a)
        acq = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 5000})
        self.assertTrue(acq.get("ok"))
        a.close()
        b = self._client("agent-B", "Agent B")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            st = b.control("lock.status")
            if not st.get("locked"):
                break
            time.sleep(0.05)
        self.assertFalse(b.control("lock.status").get("locked"))
        acq_b = b.control("lock.acquire", {"ownerName": "Agent B", "ttlMs": 300})
        self.assertTrue(acq_b.get("ok"))
        token_b, epoch_b = acq_b["lockToken"], acq_b["epoch"]
        time.sleep(0.6)
        self.assertFalse(b.control("lock.status").get("locked"))
        hb = b.control("lock.heartbeat", {"lockToken": token_b, "epoch": epoch_b})
        self.assertFalse(hb.get("ok"))
        self.assertEqual(hb.get("code"), "LOCK_EXPIRED")

    def test_mcp_multiplexing_tools_list_and_lock_gating(self):
        self._start(status_provider=MutableStatus(True))
        a = self._client("agent-A", "Agent A")
        b = self._client("agent-B", "Agent B")
        r1 = mcp_call(a, 1, "initialize", {"protocolVersion": "2025-06-18"})
        r2 = mcp_call(b, 1, "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(r1["result"]["serverInfo"]["name"], "cu-seat-mcp")
        self.assertEqual(r2["result"]["serverInfo"]["name"], "cu-seat-mcp")
        self.assertIn("+cu2", r1["result"]["serverInfo"]["version"])
        l1 = mcp_call(a, 2, "tools/list")
        l2 = mcp_call(b, 2, "tools/list")
        for resp in (l1, l2):
            names = {t["name"] for t in resp["result"]["tools"]}
            self.assertIn("cu_desktop_lock", names)
            self.assertIn("cu_preview_status", names)
            click = next(t for t in resp["result"]["tools"] if t["name"] == "seat_click")
            self.assertIn("lockToken", click["inputSchema"]["properties"])
            self.assertIn("epoch", click["inputSchema"]["properties"])

        is_err, payload, _ = tool_call(b, 3, "seat_observe", {"windowId": "w1"})
        self.assertFalse(is_err)
        self.assertEqual(payload.get("tool"), "seat_observe")
        calls_before = len(self._fake_calls())
        is_err, payload, _ = tool_call(b, 4, "seat_click", {"x": 5, "y": 6})
        self.assertTrue(is_err)
        self.assertEqual(payload.get("code"), "LOCK_NOT_OWNER")
        self.assertEqual(len(self._fake_calls()), calls_before)

        is_err, acq, _ = tool_call(a, 5, "cu_desktop_lock", {"action": "acquire", "ownerName": "Agent A", "ttlMs": 5000})
        self.assertFalse(is_err)
        self.assertTrue(acq.get("ok"))
        token, epoch = acq["lockToken"], acq["epoch"]
        is_err, payload, _ = tool_call(
            a, 6, "seat_click", {"x": 11, "y": 22, "lockToken": token, "epoch": epoch}
        )
        self.assertFalse(is_err)
        self.assertEqual(payload.get("tool"), "seat_click")
        self.assertEqual(payload["arguments"], {"x": 11, "y": 22})
        is_err, payload, _ = tool_call(
            b, 7, "seat_click", {"x": 11, "y": 22, "lockToken": token, "epoch": epoch}
        )
        self.assertTrue(is_err)
        self.assertEqual(payload.get("code"), "LOCK_NOT_OWNER")
        is_err, acq_b, _ = tool_call(b, 8, "cu_desktop_lock", {"action": "acquire", "ownerName": "Agent B"})
        self.assertTrue(is_err)
        self.assertEqual(acq_b.get("code"), "DESKTOP_LOCKED")
        is_err, rel, _ = tool_call(a, 9, "cu_desktop_lock", {"action": "release", "lockToken": token, "epoch": epoch})
        self.assertFalse(is_err)
        self.assertFalse(rel.get("locked"))

    def test_disconnect_aborts_inflight_and_releases_lock(self):
        self._start(status_provider=MutableStatus(True))
        a = self.harness.connect("agent-A", "Agent A")
        self.assertIsNotNone(a)
        acq = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 5000})
        token, epoch = acq["lockToken"], acq["epoch"]
        a.send_mcp({
            "jsonrpc": "2.0",
            "id": 42,
            "method": "tools/call",
            "params": {"name": "seat_click", "arguments": {"x": 1, "y": 2, "delayMs": 1500, "lockToken": token, "epoch": epoch}},
        })
        time.sleep(0.2)
        a.close()
        b = self._client("agent-B", "Agent B")
        draining = b.control("lock.acquire", {"ownerName": "Agent B", "ttlMs": 5000})
        self.assertFalse(draining.get("ok"))
        self.assertEqual(draining.get("code"), "DESKTOP_DRAINING")
        deadline = time.monotonic() + 3.0
        acq_b = {"ok": False}
        while time.monotonic() < deadline:
            acq_b = b.control("lock.acquire", {"ownerName": "Agent B", "ttlMs": 5000})
            if acq_b.get("ok"):
                break
            time.sleep(0.05)
        self.assertTrue(acq_b.get("ok"))
        self.assertGreater(acq_b.get("epoch"), epoch)
        self.assertEqual(len(self._fake_calls()), 1)
        time.sleep(1.6)
        self.assertTrue(b.control("lock.status").get("locked"))

    def test_reset_state_machine_blocks_new_locks_and_actions(self):
        self._start(status_provider=MutableStatus(True))
        daemon = self.harness.daemon
        entered = threading.Event()
        release = threading.Event()
        original_stop = daemon._stop_desktop_components

        def slow_stop():
            entered.set()
            release.wait(5.0)
            return {"ok": True, "steps": [{"name": "fake_stop", "ok": True}]}

        daemon._stop_desktop_components = slow_stop
        a = self._client("agent-A", "Agent A")
        b = self._client("agent-B", "Agent B")
        acq = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 30000})
        token, epoch = acq["lockToken"], acq["epoch"]
        result_holder = {}

        def do_reset():
            result_holder["res"] = a.control("reset", {"lockToken": token, "epoch": epoch}, timeout=30.0)

        thread = threading.Thread(target=do_reset)
        thread.start()
        self.assertTrue(entered.wait(3.0))
        lock_blocked = b.control("lock.acquire", {"ownerName": "Agent B"})
        self.assertFalse(lock_blocked.get("ok"))
        self.assertEqual(lock_blocked.get("code"), "DESKTOP_RESETTING")
        is_err, payload, _ = tool_call(b, 11, "seat_click", {"x": 1, "y": 2})
        self.assertTrue(is_err)
        self.assertEqual(payload.get("code"), "DESKTOP_RESETTING")
        release.set()
        thread.join(10.0)
        res = result_holder.get("res", {})
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("state"), "STOPPED")
        steps = res.get("steps", [])
        self.assertTrue(any(s.get("name") == "stop_components" for s in steps))
        self.assertTrue(any(s.get("name") == "clean_paths" for s in steps))
        self.assertEqual(daemon.manifest.state, "CLEAN_SHUTDOWN")
        self.assertFalse(b.control("lock.status").get("locked"))
        acq_b = b.control("lock.acquire", {"ownerName": "Agent B"})
        self.assertTrue(acq_b.get("ok"))
        self.assertGreater(acq_b.get("epoch"), epoch)
        daemon._stop_desktop_components = original_stop

    def test_lock_release_can_explicitly_reset_desktop(self):
        self._start(status_provider=MutableStatus(True))
        a = self._client("agent-A", "Agent A")
        is_error, acquired, _ = tool_call(
            a, 201, "cu_desktop_lock", {"action": "acquire", "ownerName": "Agent A", "ttlMs": 5000}
        )
        self.assertFalse(is_error)
        is_error, result, _ = tool_call(
            a,
            202,
            "cu_desktop_lock",
            {
                "action": "release",
                "lockToken": acquired["lockToken"],
                "epoch": acquired["epoch"],
                "resetDesktop": True,
            },
        )
        self.assertFalse(is_error)
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("state"), "STOPPED")
        self.assertTrue(result.get("reset", {}).get("ok"), result)

    def test_upstream_process_is_attached_to_managed_job(self):
        self._start(status_provider=MutableStatus(True), with_upstream=False)
        daemon = self.harness.daemon
        daemon.upstream = sd.UpstreamManager(daemon, cmd=[sys.executable, FAKE_UPSTREAM])
        with mock.patch.object(daemon, "_assign_managed_process", return_value=True) as assign:
            self.assertTrue(daemon.upstream.start())
            assign.assert_called_once_with(daemon.upstream._proc.pid)
        daemon.upstream.stop()

    def test_reset_closes_managed_job_after_stopping_components(self):
        self._start(status_provider=MutableStatus(True), with_upstream=False)
        daemon = self.harness.daemon
        job = daemon._managed_job
        self.assertIsNotNone(job)
        a = self._client("agent-A", "Agent A")
        lock = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 5000})
        with mock.patch.object(job, "close", wraps=job.close) as close:
            result = a.control("reset", {"lockToken": lock["lockToken"], "epoch": lock["epoch"]}, timeout=30.0)
        self.assertTrue(result.get("ok"), result)
        close.assert_called_once()
        self.assertIsNone(daemon._managed_job)

    def test_saved_credential_ensure_retries_until_ready(self):
        provider = MutableStatus(False)
        self._start(status_provider=provider)
        daemon = self.harness.daemon
        daemon._credential_retry_base_seconds = 0.05
        daemon._credential_retry_max_seconds = 0.05
        daemon._credential_retry_window_seconds = 2.0
        attempts = []
        failure_status = {
            "state": "error",
            "session": None,
            "loginComplete": False,
            "signInPrompt": False,
            "credentialState": "failed",
            "credentialUser": "MicrosoftAccount\\user@example.test",
            "credentialRejected": False,
            "lastError": "Remote Desktop reported disconnect reason 516.",
        }
        ready_status = {
            "state": "ready",
            "session": 7,
            "loginComplete": True,
            "signInPrompt": False,
            "credentialState": "saved",
            "credentialUser": "MicrosoftAccount\\user@example.test",
            "credentialRejected": False,
            "lastError": None,
        }

        def fake_launch(**kwargs):
            attempts.append(kwargs)
            self.assertTrue(kwargs.get("use_saved_credential"))
            self.assertIn("cancel_event", kwargs)
            self.assertEqual(
                set(kwargs),
                {"use_saved_credential", "cancel_event", "ready_wait_seconds"},
            )
            if len(attempts) < 3:
                return {"ok": False, "exitCode": 2, "status": failure_status, "error": "0xC000006D"}
            daemon._status_provider = FixedStatus(
                {**ready_status, "uptimeSeconds": 0, "lease": {}, "viewerVisible": False}
            )
            return {"ok": True, "exitCode": 0, "status": ready_status}

        daemon._run_clean_anode_script = fake_launch
        a = self._client("agent-A", "Agent A")
        acq = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 10000})
        self.assertTrue(acq.get("ok"))
        token, epoch = acq["lockToken"], acq["epoch"]
        result = a.control(
            "ensure",
            {
                "lockToken": token,
                "epoch": epoch,
                "useSavedCredential": True,
                "withStream": False,
                "withFloatView": False,
            },
            timeout=10.0,
        )
        self.assertTrue(result.get("ok"), result)
        self.assertIn(result.get("state"), ("READY", "LOCKED"))
        self.assertEqual(result.get("anode", {}).get("state"), "ready")
        self.assertEqual(result.get("credentialRetry", {}).get("attempts"), 3)
        self.assertEqual(result.get("credentialRetry", {}).get("outcome"), "ready")
        self.assertEqual(result.get("anode", {}).get("credentialState"), "saved")
        self.assertEqual(result.get("anode", {}).get("credentialUser"), "MicrosoftAccount\\user@example.test")
        self.assertEqual(len(attempts), 3)
        dumped = json.dumps(result, ensure_ascii=False)
        self.assertNotIn("password", dumped.lower())
        self.assertNotIn("secret-value", dumped)
        released = a.control("lock.release", {"lockToken": token, "epoch": epoch})
        self.assertTrue(released.get("ok"))
        self.assertEqual(a.control("status").get("state"), "READY")

    def test_saved_credential_ensure_can_be_cancelled_without_lock(self):
        self._start(status_provider=MutableStatus(False))
        daemon = self.harness.daemon
        daemon._credential_retry_window_seconds = 10.0
        entered = threading.Event()

        def fake_launch(**kwargs):
            entered.set()
            cancel_event = kwargs.get("cancel_event")
            cancelled = cancel_event.wait(5.0) if cancel_event is not None else False
            return {
                "ok": False,
                "exitCode": 3 if cancelled else 2,
                "cancelled": cancelled,
                "status": {
                    "state": "connecting",
                    "session": None,
                    "loginComplete": False,
                    "signInPrompt": False,
                    "credentialState": "saved",
                    "credentialUser": "MicrosoftAccount\\user@example.test",
                    "credentialRejected": False,
                    "lastError": None,
                },
                "error": "waiting for the launch window to end",
            }

        daemon._run_clean_anode_script = fake_launch
        a = self._client("agent-A", "Agent A")
        b = self._client("agent-B", "Agent B")
        acq = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 15000})
        self.assertTrue(acq.get("ok"))
        token, epoch = acq["lockToken"], acq["epoch"]
        result_box = {}

        def run_ensure():
            result_box["result"] = a.control(
                "ensure",
                {
                    "lockToken": token,
                    "epoch": epoch,
                    "useSavedCredential": True,
                    "withStream": False,
                    "withFloatView": False,
                },
                timeout=8.0,
            )

        thread = threading.Thread(target=run_ensure)
        thread.start()
        self.assertTrue(entered.wait(3.0))
        started_cancel = time.monotonic()
        cancel = b.control("cancel_ensure")
        self.assertTrue(cancel.get("ok"), cancel)
        self.assertTrue(cancel.get("active"))
        thread.join(4.0)
        self.assertFalse(thread.is_alive())
        result = result_box.get("result") or {}
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("code"), "CANCELLED")
        self.assertLess(time.monotonic() - started_cancel, 2.0)
        status = b.control("status")
        self.assertFalse(status.get("credentialRetry", {}).get("active"))

    def test_saved_credential_ensure_stops_on_rejected_login(self):
        self._start(status_provider=MutableStatus(False))
        daemon = self.harness.daemon
        daemon._credential_retry_base_seconds = 0.05
        daemon._credential_retry_max_seconds = 0.05
        daemon._credential_retry_window_seconds = 2.0
        attempts = []
        failure_status = {
            "state": "error",
            "session": None,
            "loginComplete": False,
            "signInPrompt": False,
            "credentialState": "rejected",
            "credentialUser": "MicrosoftAccount\\user@example.test",
            "credentialRejected": True,
            "lastError": "Windows could not sign the seat in. (disconnect reason 2055)",
        }

        def fake_launch(**kwargs):
            attempts.append(kwargs)
            return {"ok": False, "exitCode": 2, "status": failure_status, "error": failure_status["lastError"]}

        daemon._run_clean_anode_script = fake_launch
        a = self._client("agent-A", "Agent A")
        acq = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 10000})
        self.assertTrue(acq.get("ok"))
        result = a.control(
            "ensure",
            {
                "lockToken": acq["lockToken"],
                "epoch": acq["epoch"],
                "useSavedCredential": True,
                "withStream": False,
                "withFloatView": False,
            },
            timeout=8.0,
        )
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("code"), "AUTH_REQUIRED")
        self.assertFalse(result.get("retryable"))
        self.assertEqual(len(attempts), 1)
        status = a.control("status")
        retry = status.get("credentialRetry", {})
        self.assertEqual(retry.get("attempts"), 1)
        self.assertEqual(retry.get("outcome"), "credential-rejected")
        self.assertIn("account password", result.get("message", "").lower())

    def test_saved_credential_ensure_stops_when_account_locked(self):
        self._start(status_provider=MutableStatus(False))
        daemon = self.harness.daemon
        daemon._credential_retry_window_seconds = 2.0
        attempts = []
        locked_status = {
            "state": "error",
            "session": None,
            "loginComplete": False,
            "signInPrompt": False,
            "credentialState": "locked",
            "credentialUser": "MicrosoftAccount\\user@example.test",
            "credentialRejected": True,
            "lastError": "Windows temporarily locked this account after too many sign-in attempts. (disconnect reason 3335)",
        }

        def fake_launch(**kwargs):
            attempts.append(kwargs)
            return {"ok": False, "exitCode": 2, "status": locked_status, "error": locked_status["lastError"]}

        daemon._run_clean_anode_script = fake_launch
        a = self._client("agent-A", "Agent A")
        acq = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 10000})
        self.assertTrue(acq.get("ok"))
        result = a.control(
            "ensure",
            {
                "lockToken": acq["lockToken"],
                "epoch": acq["epoch"],
                "useSavedCredential": True,
                "withStream": False,
                "withFloatView": False,
            },
            timeout=8.0,
        )
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("code"), "AUTH_REQUIRED")
        self.assertFalse(result.get("retryable"))
        self.assertEqual(len(attempts), 1)
        status = a.control("status")
        retry = status.get("credentialRetry", {})
        self.assertEqual(retry.get("attempts"), 1)
        self.assertEqual(retry.get("outcome"), "account-locked")
        self.assertIn("locked", result.get("message", "").lower())

    def test_cli_stop_cancels_saved_credential_ensure_then_acquires_lock(self):
        self._start(status_provider=MutableStatus(False))
        daemon = self.harness.daemon
        daemon._credential_retry_window_seconds = 10.0
        entered = threading.Event()

        def fake_launch(**kwargs):
            entered.set()
            cancel_event = kwargs.get("cancel_event")
            cancelled = cancel_event.wait(8.0) if cancel_event is not None else False
            return {
                "ok": False,
                "exitCode": 3 if cancelled else 2,
                "cancelled": cancelled,
                "status": {
                    "state": "connecting",
                    "session": None,
                    "loginComplete": False,
                    "signInPrompt": False,
                    "credentialState": "saved",
                    "credentialUser": "MicrosoftAccount\\user@example.test",
                    "credentialRejected": False,
                    "lastError": None,
                },
                "error": "waiting",
            }

        daemon._run_clean_anode_script = fake_launch
        common = [
            "--channel",
            self.channel,
            "--state-dir",
            self.tmp,
            "--anode-exe",
            FAKE_ANODE_EXE,
        ]
        daemon_script = os.path.join(SEAT_DIR, "seat_daemon.py")
        ensure_proc = subprocess.Popen(
            [
                sys.executable,
                daemon_script,
                "ctl",
                "ensure",
                "--use-saved-credential",
                "--no-stream",
                "--no-float-view",
                *common,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            self.assertTrue(entered.wait(5.0))
            stop_proc = subprocess.run(
                [
                    sys.executable,
                    daemon_script,
                    "ctl",
                    "stop-desktop",
                    *common,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=25.0,
            )
            ensure_out, ensure_err = ensure_proc.communicate(timeout=15.0)
            self.assertEqual(stop_proc.returncode, 0, stop_proc.stdout + stop_proc.stderr)
            stop_json = json.loads(stop_proc.stdout)
            self.assertTrue(stop_json.get("ok"), stop_json)
            self.assertEqual(ensure_proc.returncode, 1, ensure_out + ensure_err)
            ensure_json = json.loads(ensure_out)
            self.assertEqual(ensure_json.get("code"), "CANCELLED")
            status = self._client("agent-C", "Agent C").control("status")
            self.assertEqual(status.get("state"), "STOPPED")
            self.assertFalse(status.get("desktopLock", {}).get("locked"))
        finally:
            if ensure_proc.poll() is None:
                ensure_proc.kill()
                ensure_proc.wait(timeout=3.0)
            for stream in (ensure_proc.stdout, ensure_proc.stderr):
                if stream is not None:
                    stream.close()

    def test_saved_credential_timeout_reports_retryable_diagnostics(self):
        self._start(status_provider=MutableStatus(False))
        daemon = self.harness.daemon
        daemon._credential_retry_base_seconds = 0.05
        daemon._credential_retry_max_seconds = 0.05
        daemon._credential_retry_window_seconds = 1.0
        failure_status = {
            "state": "error",
            "session": None,
            "loginComplete": False,
            "signInPrompt": False,
            "credentialState": "failed",
            "credentialUser": "MicrosoftAccount\\user@example.test",
            "credentialRejected": False,
            "lastError": "Remote Desktop reported disconnect reason 516.",
        }

        def fake_launch(**kwargs):
            return {
                "ok": False,
                "exitCode": 2,
                "status": failure_status,
                "error": failure_status["lastError"],
            }

        daemon._run_clean_anode_script = fake_launch
        a = self._client("agent-A", "Agent A")
        acq = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 10000})
        self.assertTrue(acq.get("ok"))
        result = a.control(
            "ensure",
            {
                "lockToken": acq["lockToken"],
                "epoch": acq["epoch"],
                "useSavedCredential": True,
                "withStream": False,
                "withFloatView": False,
            },
            timeout=8.0,
        )
        self.assertFalse(result.get("ok"))
        self.assertEqual(result.get("code"), "DESKTOP_NOT_READY")
        self.assertTrue(result.get("retryable"))
        details = result.get("details") or {}
        self.assertGreaterEqual(details.get("attempts") or 0, 2)
        self.assertEqual(details.get("credentialState"), "failed")
        self.assertEqual(details.get("credentialUser"), "MicrosoftAccount\\user@example.test")
        self.assertFalse(details.get("credentialRejected"))
        self.assertEqual(details.get("lastError"), "Remote Desktop reported disconnect reason 516.")
        status = a.control("status")
        self.assertEqual(status.get("credentialRetry", {}).get("attempts"), details.get("attempts"))
        self.assertNotEqual(status.get("state"), "STOPPED")

    def test_status_exposes_logon_error_credential_fields(self):
        failure = {
            "state": "logon-error",
            "session": None,
            "uptimeSeconds": 0,
            "loginComplete": False,
            "signInPrompt": False,
            "credentialState": "rejected",
            "credentialUser": "MicrosoftAccount\\user@example.test",
            "credentialRejected": True,
            "lastError": "0xC000006D",
            "lease": {},
        }
        self._start(status_provider=FixedStatus(failure))
        a = self._client()
        status = a.control("status")
        self.assertTrue(status.get("ok"))
        self.assertEqual(status.get("state"), "AUTH_REQUIRED")
        self.assertEqual(status.get("anode", {}).get("state"), "logon-error")
        self.assertEqual(status.get("anode", {}).get("credentialState"), "rejected")
        self.assertEqual(status.get("anode", {}).get("credentialUser"), "MicrosoftAccount\\user@example.test")
        self.assertTrue(status.get("anode", {}).get("credentialRejected"))
        self.assertEqual(status.get("anode", {}).get("lastError"), "0xC000006D")
        self.assertEqual(status.get("credential", {}).get("state"), "rejected")
        self.assertFalse(status.get("credentialRetry", {}).get("active"))

    def test_upstream_crash_is_detected_and_restarted(self):
        self._start(status_provider=MutableStatus(True))
        a = self._client("agent-A", "Agent A")
        init = mcp_call(a, 1, "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(init["result"]["serverInfo"]["name"], "cu-seat-mcp")
        daemon = self.harness.daemon
        old = daemon.upstream._proc
        self.assertIsNotNone(old)
        old.kill()
        old.wait(timeout=3.0)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and daemon.upstream.is_running():
            time.sleep(0.05)
        self.assertFalse(daemon.upstream.is_running())
        daemon._check_components()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not daemon.upstream.is_running():
            time.sleep(0.05)
        self.assertTrue(daemon.upstream.is_running())
        init2 = mcp_call(a, 2, "initialize", {"protocolVersion": "2025-06-18"})
        self.assertEqual(init2["result"]["serverInfo"]["name"], "cu-seat-mcp")

    def test_stop_desktop_recycles_upstream_mcp_before_new_session(self):
        provider = MutableStatus(True, session=8)
        self._start(status_provider=provider)
        a = self._client("agent-A", "Agent A")
        daemon = self.harness.daemon
        old_proc = daemon.upstream._proc
        self.assertIsNotNone(old_proc)
        old_pid = old_proc.pid

        with mock.patch.object(
            daemon, "_stop_float_view", return_value={"ok": True}
        ), mock.patch.object(
            daemon, "_stop_stream", return_value={"ok": True}
        ), mock.patch.object(
            daemon, "_run_anode_quit", return_value={"ok": True}
        ):
            stop_result = daemon._stop_desktop_components()

        self.assertTrue(stop_result.get("ok"), stop_result)
        self.assertIsNotNone(old_proc.poll())
        self.assertFalse(daemon.upstream.is_running())
        stop_step = next(
            step for step in stop_result["steps"] if step.get("name") == "stop_upstream_anode_mcp"
        )
        self.assertTrue(stop_step["result"]["ok"])
        self.assertEqual(stop_step["result"]["pid"], old_pid)

        provider.session = 9
        self.assertTrue(daemon._ensure_upstream())
        new_proc = daemon.upstream._proc
        self.assertIsNotNone(new_proc)
        self.assertIsNot(new_proc, old_proc)
        self.assertNotEqual(new_proc.pid, old_pid)
        self.assertTrue(daemon.upstream.is_running())

        acq = a.control("lock.acquire", {"ownerName": "Agent A", "ttlMs": 5000})
        self.assertTrue(acq.get("ok"), acq)
        is_err, payload, _ = tool_call(
            a,
            1001,
            "seat_run",
            {
                "path": "notepad.exe",
                "lockToken": acq["lockToken"],
                "epoch": acq["epoch"],
            },
        )
        self.assertFalse(is_err)
        self.assertEqual(payload.get("tool"), "seat_run")
        self.assertEqual(daemon.get_status()["anode"]["session"], 9)

    def test_stale_upstream_pipe_is_recycled_and_seat_run_retried(self):
        provider = MutableStatus(True, session=9)
        self._start(status_provider=provider)
        daemon = self.harness.daemon
        old_proc = daemon.upstream._proc
        self.assertIsNotNone(old_proc)
        old_pid = old_proc.pid
        original_call_sync = daemon.upstream.call_sync
        calls = []
        stale_response = {
            "jsonrpc": "2.0",
            "id": "__cu_stale__",
            "result": {
                "content": [
                    {
                        "type": "text",
                        "text": "connection lost during 'run': Pipe is broken",
                    }
                ],
                "structuredContent": {
                    "ok": False,
                    "error": "connection lost during 'run': Pipe is broken",
                },
                "isError": True,
            },
        }

        def stale_once(method, params=None, timeout=25.0):
            calls.append(params)
            if len(calls) == 1:
                return stale_response
            return original_call_sync(method, params, timeout=timeout)

        healthy_stream = {
            "alive": True,
            "pid": 424242,
            "port": 18920,
            "sessionId": 9,
            "source": "screen",
            "fps": 8,
        }
        with mock.patch.object(
            daemon.upstream, "call_sync", side_effect=stale_once
        ), mock.patch.object(
            daemon, "_probe_stream", return_value=healthy_stream
        ), mock.patch.object(
            daemon, "_run_anode_quit"
        ) as anode_quit:
            result = daemon._start_stream_via_upstream(9)

        self.assertTrue(result.get("ok"), result)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])
        self.assertIsNotNone(old_proc.poll())
        new_proc = daemon.upstream._proc
        self.assertIsNotNone(new_proc)
        self.assertIsNot(new_proc, old_proc)
        self.assertNotEqual(new_proc.pid, old_pid)
        self.assertTrue(daemon.upstream.is_running())
        anode_quit.assert_not_called()
        self.assertEqual(provider.session, 9)
        self.assertEqual(daemon.get_status()["anode"]["session"], 9)

    def test_proxy_startup_and_disconnect_returns_structured_error(self):
        self._start(status_provider=MutableStatus(True))
        proc = subprocess.Popen(
            [
                sys.executable,
                PROXY_SCRIPT,
                "--channel",
                self.channel,
                "--state-dir",
                self.tmp,
                "--anode-exe",
                FAKE_ANODE_EXE,
                "--no-stream",
                "--no-float-view",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            init = json.loads(line)
            self.assertEqual(init["result"]["serverInfo"]["name"], "cu-seat-mcp")
            proc.stdin.write(json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "cu_preview_status", "arguments": {}},
            }) + "\n")
            proc.stdin.flush()
            status = json.loads(proc.stdout.readline())
            self.assertFalse(status["result"]["isError"])
            self.assertEqual(status["result"]["structuredContent"]["state"], "READY")
            self.harness.daemon.request_shutdown("ipc_test_shutdown")
            self.harness._thread.join(10.0)
            time.sleep(0.2)
            proc.stdin.write(json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "cu_preview_status", "arguments": {}},
            }) + "\n")
            proc.stdin.flush()
            resp = json.loads(proc.stdout.readline())
            self.assertIn("result", resp, resp)
            self.assertTrue(resp["result"]["isError"])
            err = resp["result"]["structuredContent"]
            self.assertEqual(err["code"], "DAEMON_UNAVAILABLE")
            for key in ("message", "state", "retryable", "retryAfterMs", "runId", "epoch"):
                self.assertIn(key, err)
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass
            proc.wait(timeout=8.0)
            if proc.poll() is None:
                proc.kill()
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass

    def test_proxy_exit_does_not_stop_daemon(self):
        self._start(status_provider=MutableStatus(True))
        proc = subprocess.Popen(
            [
                sys.executable,
                PROXY_SCRIPT,
                "--channel",
                self.channel,
                "--state-dir",
                self.tmp,
                "--anode-exe",
                FAKE_ANODE_EXE,
                "--no-stream",
                "--no-float-view",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n")
            proc.stdin.flush()
            self.assertEqual(json.loads(proc.stdout.readline())["result"]["serverInfo"]["name"], "cu-seat-mcp")
            proc.stdin.close()
            proc.wait(timeout=8.0)
            check = self._client("check", "Check")
            status = check.control("status")
            self.assertTrue(status.get("ok"))
            self.assertTrue(status.get("daemon", {}).get("running"))
        finally:
            if proc.poll() is None:
                proc.kill()
            for stream in (proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass


class DesktopLockDrainingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cu-lock-drain-test-")
        self.log = sd.FileLogger(os.path.join(self.tmp, "daemon.log"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_release_waits_for_operation_completion_before_free(self):
        manager = sd.DesktopLockManager(
            os.path.join(self.tmp, "desktop-lock.json"),
            "drain-test",
            self.log,
        )
        owner = mock.Mock(id="conn-a", agent_id="agent-a", pid=123)
        other = mock.Mock(id="conn-b", agent_id="agent-b", pid=456)
        acquired = manager.acquire(owner, "Agent A", ttl_ms=5000)
        self.assertTrue(acquired.get("ok"), acquired)
        operation, error = manager.begin_operation(
            owner,
            acquired["lockToken"],
            acquired["epoch"],
            "seat_click",
            {"x": 1, "y": 2},
        )
        self.assertIsNone(error)
        self.assertIsNotNone(operation)

        released = manager.release(owner, acquired["lockToken"], acquired["epoch"])
        self.assertTrue(released.get("ok"), released)
        self.assertEqual(released.get("state"), "DRAINING")
        blocked = manager.acquire(other, "Agent B", ttl_ms=5000)
        self.assertFalse(blocked.get("ok"))
        self.assertEqual(blocked.get("code"), "DESKTOP_DRAINING")
        self.assertEqual(blocked.get("drainingCount"), 1)

        manager.end_operation(operation.id)
        free = manager.acquire(other, "Agent B", ttl_ms=5000)
        self.assertTrue(free.get("ok"), free)


class ManagedProcessJobTests(unittest.TestCase):
    def test_job_close_terminates_assigned_process(self):
        if os.name != "nt":
            self.skipTest("Windows Job Objects are only available on Windows")
        tmp = tempfile.mkdtemp(prefix="cu-job-test-")
        log = sd.FileLogger(os.path.join(tmp, "job.log"))
        job = sd.ManagedProcessJob("Local\\CuSeatTest_" + uuid.uuid4().hex, log)
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            if not job.assign(proc.pid):
                self.skipTest("process could not be assigned to a Windows Job Object")
            job.close()
            deadline = time.monotonic() + 3.0
            while proc.poll() is None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertIsNotNone(proc.poll(), "Job close did not terminate the assigned process")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3.0)
            job.close()
            shutil.rmtree(tmp, ignore_errors=True)


class ManifestRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cu-manifest-test-")
        self.channel = "mtest_" + uuid.uuid4().hex[:8]
        self.log = sd.FileLogger(os.path.join(self.tmp, "daemon.log"))
        self.paths = sd.build_paths(self.tmp, self.channel)
        self.children = []

    def tearDown(self) -> None:
        for child in self.children:
            if child.poll() is None:
                child.kill()
            try:
                child.wait(timeout=3.0)
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _spawn_child(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.children.append(child)
        return child

    def _new_daemon_for_recovery(self):
        return sd.SeatDaemon(
            make_args(self.tmp, self.channel),
            upstream_cmd=None,
            status_provider=None,
            enable_health_monitor=False,
        )

    def test_startup_recovery_stops_owned_process_and_cleans_paths(self):
        child = self._spawn_child()
        time.sleep(0.15)
        manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        manager.new_run("agent-A", "Agent A")
        entry = manager.register_process("program", child.pid, sys.executable)
        self.assertIsNotNone(entry)
        run_dir = manager.create_managed_dir("tmp")
        with open(os.path.join(run_dir, "scratch.txt"), "w", encoding="utf-8") as f:
            f.write("x")
        manager.register_path(self.paths["stream_state"], "runtime-state")
        with open(self.paths["stream_state"], "w", encoding="utf-8") as f:
            f.write("{}")
        manager.transition("RESETTING", "simulated_crash")

        daemon = self._new_daemon_for_recovery()
        daemon.recover_on_startup()
        self.assertTrue(daemon._last_recovery.get("recovered"), daemon._last_recovery)
        self.assertEqual(daemon.manifest.state, "RECOVERED")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and child.poll() is None:
            time.sleep(0.05)
        self.assertIsNotNone(child.poll())
        self.assertFalse(os.path.exists(run_dir))
        self.assertFalse(os.path.exists(self.paths["stream_state"]))
        daemon.shutdown()

    def test_recovery_pid_reuse_or_mismatch_enters_needs_review_without_cleanup(self):
        child = self._spawn_child()
        time.sleep(0.15)
        manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        manager.new_run("agent-A", "Agent A")
        info = sd._get_process_info(child.pid)
        self.assertTrue(info.get("alive"))
        manager.update(lambda m: m["managedProcesses"].append({
            "role": "program",
            "pid": child.pid,
            "startTimeMs": int(info["startTimeMs"]) + 5000,
            "executable": info["executable"],
            "sessionId": info["sessionId"],
            "userSid": info["userSid"],
        }))
        run_dir = manager.create_managed_dir("tmp")
        daemon = self._new_daemon_for_recovery()
        daemon.recover_on_startup()
        self.assertFalse(daemon._last_recovery.get("recovered"))
        self.assertEqual(daemon._last_recovery.get("state"), "NEEDS_REVIEW")
        self.assertEqual(daemon.manifest.state, "NEEDS_REVIEW")
        self.assertIsNone(child.poll())
        self.assertTrue(os.path.isdir(run_dir))
        daemon.shutdown()

    def test_corrupt_manifest_enters_needs_review_without_overwrite(self):
        with open(self.paths["manifest"], "w", encoding="utf-8") as f:
            f.write("{not valid json")
        daemon = self._new_daemon_for_recovery()
        daemon.recover_on_startup()
        self.assertTrue(daemon._review_mode)
        self.assertIsNotNone(daemon._review_error)
        self.assertEqual(daemon._review_error.get("code"), "RECOVERY_REQUIRES_REVIEW")
        with open(self.paths["manifest"], "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), "{not valid json")
        daemon.shutdown()

    def test_recovery_rejects_unowned_directory(self):
        outside = tempfile.mkdtemp(prefix="cu-unowned-")
        try:
            marker_file = os.path.join(outside, "keep.txt")
            with open(marker_file, "w", encoding="utf-8") as f:
                f.write("keep")
            manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
            manager.new_run("agent-A", "Agent A")
            manager.register_path(outside, "run-dir")
            daemon = self._new_daemon_for_recovery()
            daemon.recover_on_startup()
            self.assertEqual(daemon.manifest.state, "NEEDS_REVIEW")
            self.assertTrue(os.path.exists(marker_file))
            daemon.shutdown()
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    def test_recovery_inspect_abandon_and_resume_close_review_loop(self):
        outside = tempfile.mkdtemp(prefix="cu-review-unowned-")
        try:
            with open(os.path.join(outside, "keep.txt"), "w", encoding="utf-8") as f:
                f.write("keep")
            manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
            manager.new_run("agent-A", "Agent A")
            manager.register_path(outside, "run-dir")
            manager.transition("NEEDS_REVIEW", "test_review")
            daemon = self._new_daemon_for_recovery()
            daemon.manifest.load_for_startup()
            daemon._review_mode = True

            inspected = daemon._handle_recovery("inspect", {})
            self.assertTrue(inspected.get("ok"))
            self.assertFalse(inspected.get("canConfirm"))
            self.assertTrue(inspected.get("uncertain"))

            confirmed = daemon._handle_recovery("confirm", {})
            self.assertFalse(confirmed.get("ok"))
            self.assertEqual(daemon.manifest.state, "NEEDS_REVIEW")

            abandoned = daemon._handle_recovery("abandon", {})
            self.assertTrue(abandoned.get("ok"), abandoned)
            self.assertEqual(daemon.manifest.state, "ABANDONED")
            self.assertTrue(os.path.exists(os.path.join(outside, "keep.txt")))

            resumed = daemon._handle_recovery("resume", {"runId": abandoned["runId"]})
            self.assertTrue(resumed.get("ok"), resumed)
            self.assertEqual(resumed.get("state"), "STOPPED")
            self.assertFalse(daemon._review_mode)
            self.assertNotEqual(resumed.get("runId"), abandoned.get("runId"))
            daemon.shutdown()
        finally:
            shutil.rmtree(outside, ignore_errors=True)

    def test_recovery_confirm_cleans_verified_resources_then_resume(self):
        manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        manager.new_run("agent-A", "Agent A")
        run_dir = manager.create_managed_dir("review-cleanup")
        with open(os.path.join(run_dir, "scratch.txt"), "w", encoding="utf-8") as f:
            f.write("cleanup")
        manager.transition("NEEDS_REVIEW", "test_confirm")
        daemon = self._new_daemon_for_recovery()
        daemon.manifest.load_for_startup()
        daemon._review_mode = True

        inspected = daemon._handle_recovery("inspect", {})
        self.assertTrue(inspected.get("canConfirm"), inspected)
        confirmed = daemon._handle_recovery("confirm", {"runId": inspected["runId"]})
        self.assertTrue(confirmed.get("ok"), confirmed)
        self.assertEqual(confirmed.get("state"), "RECOVERED")
        self.assertFalse(os.path.exists(run_dir))
        resumed = daemon._handle_recovery("resume", {"runId": confirmed["runId"]})
        self.assertTrue(resumed.get("ok"), resumed)
        self.assertFalse(daemon._review_mode)
        daemon.shutdown()

    def test_manifest_sqlite_wal_is_authoritative_over_stale_json(self):
        manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        manager.new_run("agent-A", "Agent A")
        manager.transition("RESETTING", "power_loss_simulation")
        with open(self.paths["manifest"], "w", encoding="utf-8") as f:
            json.dump({"state": "CLEAN_SHUTDOWN", "runId": "stale-json"}, f)

        restored = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        loaded, error = restored.load_for_startup()
        self.assertIsNone(error)
        self.assertEqual(loaded.get("state"), "RESETTING")
        self.assertNotEqual(loaded.get("runId"), "stale-json")
        with sqlite3.connect(manager.db_path) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertGreaterEqual(db.execute("SELECT COUNT(*) FROM manifest_transitions").fetchone()[0], 2)

    def test_manifest_json_mirror_failure_keeps_sqlite_commit(self):
        manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        manager.new_run("agent-A", "Agent A")
        with mock.patch.object(sd, "_atomic_write_json", side_effect=OSError("simulated power loss")):
            manager.transition("CLEANING", "mirror_write_failed")
        restored = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        loaded, error = restored.load_for_startup()
        self.assertIsNone(error)
        self.assertEqual(loaded.get("state"), "CLEANING")

    def test_manifest_transitions_write_durable_audit_log(self):
        manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        manager.new_run("agent-A", "Agent A")
        manager.transition("RESETTING", "audit_test")
        with open(manager.audit_path, "r", encoding="utf-8") as f:
            events = [json.loads(line) for line in f if line.strip()]
        self.assertGreaterEqual(len(events), 2)
        self.assertEqual(events[-1]["fromState"], "RUNNING")
        self.assertEqual(events[-1]["toState"], "RESETTING")
        self.assertEqual(events[-1]["note"], "audit_test")
        self.assertEqual(events[-1]["runId"], manager.run_id)

    def test_corrupt_sqlite_reports_diagnostic_and_backup(self):
        manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        manager.new_run("agent-A", "Agent A")
        manager.transition("RESETTING", "corrupt_test")
        with open(manager.db_path, "wb") as f:
            f.write(b"not a sqlite database")
        restored = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        loaded, error = restored.load_for_startup()
        self.assertIsNone(loaded)
        self.assertEqual(error, "corrupt")
        diagnostic = restored.load_diagnostic
        self.assertEqual(diagnostic.get("kind"), "sqlite_corrupt")
        self.assertEqual(diagnostic.get("backup", {}).get("integrity"), "ok")
        self.assertTrue(diagnostic.get("auditPath"))

    def test_restore_backup_recovers_manifest_without_starting_desktop(self):
        manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        manager.new_run("agent-A", "Agent A")
        manager.transition("NEEDS_REVIEW", "backup_restore_test")
        run_id = manager.run_id
        with open(manager.db_path, "wb") as f:
            f.write(b"corrupt")
        restored = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        loaded, error = restored.restore_backup()
        self.assertIsNone(error)
        self.assertEqual(loaded.get("runId"), run_id)
        self.assertEqual(loaded.get("state"), "NEEDS_REVIEW")

    def test_recovery_restore_backup_action_keeps_review_gate(self):
        manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        manager.new_run("agent-A", "Agent A")
        manager.transition("NEEDS_REVIEW", "tool_restore_test")
        with open(manager.db_path, "wb") as f:
            f.write(b"corrupt")
        daemon = self._new_daemon_for_recovery()
        daemon.manifest.load_for_startup()
        daemon._review_mode = True
        result = daemon._handle_recovery("restore_backup", {})
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("state"), "NEEDS_REVIEW")
        self.assertTrue(daemon._review_mode)
        daemon.shutdown()

    def test_backup_rotation_and_audit_query_interface(self):
        manager = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
        manager.new_run("agent-A", "Agent A")
        for index in range(8):
            manager.transition("STATE_" + str(index), "rotation_" + str(index))
        backups = manager.list_backups()
        self.assertLessEqual(len([b for b in backups if not b.get("latest")]), 5)
        self.assertTrue(any(b.get("latest") for b in backups))
        events = manager.query_audit(limit=3, state="STATE_7")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0].get("note"), "rotation_7")
        daemon = self._new_daemon_for_recovery()
        daemon.manifest.load_for_startup()
        audit = daemon._handle_custom_tool(mock.Mock(), "cu_audit", {"limit": 2})
        self.assertTrue(audit.get("ok"))
        self.assertLessEqual(len(audit.get("events", [])), 2)
        daemon.shutdown()

    def test_abrupt_process_uses_wal_snapshot_after_json_write_interrupted(self):
        signal_path = os.path.join(self.tmp, "transition-committed.signal")
        code = '''
import os, sys, time
sys.path.insert(0, sys.argv[1])
import seat_daemon as sd
tmp, channel, signal_path = sys.argv[2], sys.argv[3], sys.argv[4]
log = sd.FileLogger(os.path.join(tmp, "worker.log"))
manager = sd.ManifestManager(sd.build_paths(tmp, channel)["manifest"], tmp, channel, log)
manager.new_run("worker", "Crash Worker")
original = sd._atomic_write_json
def delayed(path, obj):
    if path == manager.path:
        with open(signal_path, "w", encoding="utf-8") as f:
            f.write("sqlite committed")
        time.sleep(30)
    return original(path, obj)
sd._atomic_write_json = delayed
manager.transition("RESETTING", "abrupt_termination")
'''
        worker = subprocess.Popen([sys.executable, "-c", code, SEAT_DIR, self.tmp, self.channel, signal_path])
        try:
            deadline = time.monotonic() + 10.0
            while not os.path.exists(signal_path) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(os.path.exists(signal_path), "worker did not reach SQLite commit point")
            worker.terminate()
            worker.wait(timeout=5.0)
            restored = sd.ManifestManager(self.paths["manifest"], self.tmp, self.channel, self.log)
            loaded, error = restored.load_for_startup()
            self.assertIsNone(error)
            self.assertEqual(loaded.get("state"), "RESETTING")
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=5.0)


class CleanLauncherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cu-launcher-test-")
        self.daemon = sd.SeatDaemon(
            make_args(self.tmp, "launcher_test"),
            upstream_cmd=None,
            status_provider=None,
            enable_health_monitor=False,
        )

    def tearDown(self) -> None:
        self.daemon.shutdown()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_saved_credential_launch_uses_flag_without_secret_arguments(self):
        captured = []

        class FakeProc:
            returncode = 0

            def poll(self):
                return 0

            def communicate(self, timeout=None):
                return (
                    'LAUNCH_RESULT={"ready":true,"cancelled":false,"error":"","status":{'
                    '"state":"ready","session":7,"loginComplete":true,"signInPrompt":false,'
                    '"credentialState":"saved","credentialUser":"MicrosoftAccount\\\\user@example.test",'
                    '"credentialRejected":false,"lastError":null}}\n',
                    "",
                )

            def terminate(self):
                return None

            def kill(self):
                return None

            def wait(self, timeout=None):
                return 0

        def fake_popen(cmd, **kwargs):
            captured.append(list(cmd))
            return FakeProc()

        event = threading.Event()
        cancel_path = os.path.join(self.tmp, "credential-retry-launcher_test.cancel")
        with open(cancel_path, "w", encoding="utf-8") as f:
            f.write("stale")
        with mock.patch.object(sd.subprocess, "Popen", side_effect=fake_popen):
            result = self.daemon._run_clean_anode_script(
                use_saved_credential=True,
                cancel_event=event,
                ready_wait_seconds=5,
            )
            legacy = self.daemon._run_clean_anode_script(
                use_saved_credential=False,
                cancel_event=event,
                ready_wait_seconds=5,
            )
        self.assertTrue(result.get("ok"), result)
        self.assertEqual(result.get("status", {}).get("credentialState"), "saved")
        self.assertEqual(result.get("status", {}).get("credentialUser"), "MicrosoftAccount\\user@example.test")
        self.assertTrue(legacy.get("ok"), legacy)
        self.assertEqual(len(captured), 2)
        saved_cmd, sign_in_cmd = captured
        self.assertIn("-UseSavedCredential", saved_cmd)
        self.assertIn("-Hidden", saved_cmd)
        self.assertNotIn("-SignIn", saved_cmd)
        self.assertIn("-SignIn", sign_in_cmd)
        self.assertNotIn("-UseSavedCredential", sign_in_cmd)
        lowered = " ".join(saved_cmd).lower()
        self.assertNotIn("password", lowered)
        self.assertNotIn("cleartext", lowered)
        self.assertFalse(os.path.exists(cancel_path))

    def test_cancel_before_launch_does_not_spawn_powershell(self):
        event = threading.Event()
        event.set()
        with mock.patch.object(sd.subprocess, "Popen") as popen:
            result = self.daemon._run_clean_anode_script(
                use_saved_credential=True,
                cancel_event=event,
                ready_wait_seconds=5,
            )
        self.assertFalse(result.get("ok"))
        self.assertTrue(result.get("cancelled"))
        popen.assert_not_called()


class ErrorShapeTests(unittest.TestCase):
    def test_ctl_saved_credential_flag_is_mutually_exclusive_with_sign_in_prompt(self):
        daemon_script = os.path.join(SEAT_DIR, "seat_daemon.py")
        proc = subprocess.run(
            [
                sys.executable,
                daemon_script,
                "ctl",
                "ensure",
                "--allow-sign-in",
                "--use-saved-credential",
                "--no-spawn",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("not allowed with argument", proc.stderr)

    def test_all_error_codes_have_required_fields(self):
        for code in (
            "DESKTOP_NOT_READY",
            "AUTH_REQUIRED",
            "DESKTOP_LOCKED",
            "LOCK_NOT_OWNER",
            "LOCK_EXPIRED",
            "DESKTOP_RESETTING",
            "RECOVERY_REQUIRES_REVIEW",
            "DAEMON_UNAVAILABLE",
            "SESSION_MISMATCH",
            "COMPONENT_START_FAILED",
            "CANCELLED",
        ):
            err = sd.make_error(code, state="STOPPED", run_id="run_x", epoch=1)
            for key in ("code", "message", "state", "retryable", "retryAfterMs", "runId", "epoch"):
                self.assertIn(key, err)
            self.assertFalse(err["ok"])


class FloatViewSupervisorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cu-float-supervisor-test-")
        args = make_args(self.tmp, "float_supervisor")
        args.no_float_view = False
        self.status = FixedStatus({
            "state": "ready",
            "session": 8,
            "uptimeSeconds": 20,
            "loginComplete": True,
            "signInPrompt": False,
            "seat": {"cursor": {"x": 10, "y": 20}},
            "lease": {},
        })
        self.daemon = sd.SeatDaemon(
            args,
            upstream_cmd=None,
            status_provider=self.status,
            enable_health_monitor=False,
        )
        self.daemon.manifest.new_run("test", "Float Supervisor Test")
        self.daemon.enable_float_view = True
        self.daemon._tray_expected = True
        self.exe = os.path.join(SEAT_DIR, "SeatFloatView.exe")

    def tearDown(self) -> None:
        self.daemon.events.close(timeout=0.5)
        self.daemon._executor.shutdown(wait=False)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _float_state(self, pid=4321, visible=False):
        return {
            "pid": pid,
            "hwnd": "0x10AAA",
            "visible": visible,
            "pinned": False,
            "webviewReady": True,
            "leaseActive": False,
            "ownerName": "",
            "showCount": 2,
            "hideCount": 2,
            "x": 10,
            "y": 20,
            "width": 480,
            "height": 296,
            "lastError": "",
        }

    def _process_info(self, pid=4321, start_time_ms=123456):
        return {
            "alive": True,
            "pid": pid,
            "startTimeMs": start_time_ms,
            "executable": self.exe,
            "sessionId": 7,
            "userSid": "S-1-5-21-test",
            "queryError": None,
        }

    def test_invalid_state_file_reuses_cached_healthy_process(self):
        state = self._float_state()
        sd._atomic_write_json(self.daemon.paths["float_state"], state)
        with mock.patch.object(sd, "_get_process_info", return_value=self._process_info()):
            first = self.daemon._probe_float_view()
            self.assertTrue(first.get("alive"), first)
            self.assertEqual(first.get("pid"), 4321)

            with open(self.daemon.paths["float_state"], "w", encoding="utf-8") as f:
                f.write('{"pid":')

            recovered = self.daemon._probe_float_view()

        self.assertTrue(recovered.get("alive"), recovered)
        self.assertEqual(recovered.get("pid"), 4321)
        self.assertTrue(recovered.get("stateFileTransient"))
        self.assertEqual(recovered.get("reason"), "invalid_state_file")
        self.assertTrue(recovered.get("identityVerified"))
        self.assertEqual(recovered.get("identitySource"), "process_verified")
        self.assertEqual(recovered.get("hwnd"), "0x10AAA")

    def test_duplicate_instance_start_failure_is_treated_as_reused_ready_view(self):
        self.daemon._float_was_alive = True

        def fake_start_script(script, script_args, timeout):
            sd._atomic_write_json(self.daemon.paths["float_state"], self._float_state())
            return {
                "ok": False,
                "exitCode": 1,
                "error": "SeatFloatView exited early with code 0",
                "output": "Another tray instance is already running for channel=main",
            }

        with mock.patch.object(
            self.daemon, "_run_powershell_script", side_effect=fake_start_script
        ) as start_script, mock.patch.object(
            sd, "_get_process_info", return_value=self._process_info()
        ):
            self.daemon._check_components()
            status = self.daemon.get_status()

        start_script.assert_called_once()
        self.assertEqual(status.get("state"), "READY")
        self.assertEqual(status.get("sessionId"), 8)
        self.assertIsNone(status.get("lastError"))
        self.assertTrue(status.get("seatFloatView", {}).get("alive"))
        self.assertTrue(self.daemon._float_was_alive)

    def test_transient_state_failure_does_not_restart_live_view(self):
        sd._atomic_write_json(self.daemon.paths["float_state"], self._float_state())
        self.daemon._float_was_alive = True
        with mock.patch.object(sd, "_get_process_info", return_value=self._process_info()):
            self.assertTrue(self.daemon._probe_float_view().get("alive"))
            with open(self.daemon.paths["float_state"], "w", encoding="utf-8") as f:
                f.write("{")
            with mock.patch.object(self.daemon, "_run_powershell_script") as start_script:
                self.daemon._check_components()

        start_script.assert_not_called()
        self.assertIsNone(self.daemon._last_error)

    def test_cached_pid_reuse_with_new_start_time_is_rejected(self):
        sd._atomic_write_json(self.daemon.paths["float_state"], self._float_state())
        with mock.patch.object(
            sd, "_get_process_info", return_value=self._process_info(start_time_ms=123456)
        ):
            self.daemon.manifest.register_process("seat-float-view", 4321, self.exe)
            self.assertTrue(self.daemon._probe_float_view().get("alive"))

        with open(self.daemon.paths["float_state"], "w", encoding="utf-8") as f:
            f.write("{")
        with mock.patch.object(
            sd, "_get_process_info", return_value=self._process_info(start_time_ms=999999)
        ):
            rejected = self.daemon._probe_float_view()

        self.assertFalse(rejected.get("alive"), rejected)
        self.assertEqual(rejected.get("reason"), "start_time_mismatch")

    def test_reused_float_view_clears_component_error_to_ready(self):
        self.daemon._record_error(
            sd.make_error(
                "COMPONENT_START_FAILED",
                message="Failed to start SeatFloatView",
                details={"component": "seat-float-view"},
            )
        )
        self.assertEqual(self.daemon._derived_state(self.status(), {}), "ERROR")
        self.assertEqual(self.daemon._last_error_component, "seat-float-view")

        sd._atomic_write_json(self.daemon.paths["float_state"], self._float_state())
        self.daemon._float_was_alive = True
        with mock.patch.object(sd, "_get_process_info", return_value=self._process_info()):
            result = self.daemon._start_float_view()
            status = self.daemon.get_status()

        self.assertTrue(result.get("ok"), result)
        self.assertTrue(result.get("reused"), result)
        self.assertEqual(status.get("state"), "READY")
        self.assertIsNone(status.get("lastError"))
        self.assertIsNone(self.daemon._error_state)
        self.assertIsNone(self.daemon._last_error_component)

    def test_float_health_does_not_clear_stream_component_error(self):
        self.daemon._record_error(
            sd.make_error(
                "COMPONENT_START_FAILED",
                message="Failed to start SeatStream",
                details={"component": "seat-stream"},
            )
        )
        sd._atomic_write_json(self.daemon.paths["float_state"], self._float_state())
        self.daemon._float_was_alive = True
        with mock.patch.object(sd, "_get_process_info", return_value=self._process_info()):
            result = self.daemon._start_float_view()
            status = self.daemon.get_status()

        self.assertTrue(result.get("ok"), result)
        self.assertEqual(status.get("state"), "ERROR")
        self.assertEqual(status.get("lastError", {}).get("code"), "COMPONENT_START_FAILED")
        self.assertEqual(self.daemon._last_error_component, "seat-stream")

    def test_healthy_stream_clears_matching_component_error_to_ready(self):
        self.daemon.enable_float_view = False
        self.daemon._tray_expected = False
        self.daemon._record_error(
            sd.make_error(
                "COMPONENT_START_FAILED",
                message="Failed to start SeatStream",
                details={"component": "seat-stream"},
            )
        )
        self.daemon._stream_was_alive = True
        healthy_stream = {
            "alive": True,
            "pid": 5555,
            "port": 18920,
            "sessionId": 8,
            "source": "screen",
            "fps": 7.5,
        }
        with mock.patch.object(self.daemon, "_probe_stream", return_value=healthy_stream):
            self.daemon._check_components()
            status = self.daemon.get_status()

        self.assertEqual(status.get("state"), "READY")
        self.assertIsNone(status.get("lastError"))
        self.assertIsNone(self.daemon._error_state)
        self.assertIsNone(self.daemon._last_error_component)

    def test_stream_recovery_waits_for_ensure_lock(self):
        self.daemon.enable_float_view = False
        self.daemon._tray_expected = False
        self.daemon._stream_was_alive = True
        self.daemon._last_stream_restart = 0.0
        entered = threading.Event()

        def fake_start(expected_session):
            entered.set()
            return {"ok": True, "stream": {"alive": True, "sessionId": expected_session}}

        worker = threading.Thread(target=self.daemon._check_components, daemon=True)
        with mock.patch.object(
            self.daemon,
            "_probe_stream",
            return_value={"alive": False, "reason": "process_dead"},
        ), mock.patch.object(
            self.daemon, "_start_stream_via_upstream", side_effect=fake_start
        ) as start_stream:
            self.daemon._ensure_lock.acquire()
            try:
                worker.start()
                time.sleep(0.15)
                self.assertFalse(entered.is_set())
                start_stream.assert_not_called()
            finally:
                self.daemon._ensure_lock.release()
            worker.join(3.0)

        self.assertFalse(worker.is_alive())
        self.assertTrue(entered.is_set())
        start_stream.assert_called_once_with(8)


class ChannelPathTests(unittest.TestCase):
    def test_main_paths_keep_legacy_names(self):
        paths = sd.build_paths(r"C:\state", "main")
        self.assertEqual(paths["stream_state"], r"C:\state\seat-stream-state.json")
        self.assertEqual(paths["float_state"], r"C:\state\seat-floatview-state.json")
        self.assertEqual(paths["mcp_log"], r"C:\state\seat-mcp.log")

    def test_non_main_paths_are_channel_specific(self):
        paths = sd.build_paths(r"C:\state", "alpha/beta:01")
        self.assertIn("alpha_beta_01--", paths["stream_state"])
        self.assertTrue(paths["stream_state"].endswith(".json"))
        self.assertIn("alpha_beta_01--", paths["float_profile"])
        self.assertNotEqual(
            sd.safe_channel("team/a"), sd.safe_channel("team?a")
        )
        self.assertTrue(sd.is_runtime_state_basename("seat-stream-state-alpha--1234.json"))
        self.assertTrue(sd.is_runtime_state_basename("seat-floatview-alpha--1234.stop"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
