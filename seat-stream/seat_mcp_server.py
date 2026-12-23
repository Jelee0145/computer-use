"""Stdio MCP proxy for cu-seat-daemon.

This process only connects to (or starts) the per-channel cu-seat-daemon and
relays line-delimited MCP JSON-RPC between the MCP host and the daemon IPC.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
from typing import Any, Dict, List, Optional

import seat_daemon as sd


def parse_args(argv: List[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="seat_mcp_server.py",
        description="Stdio MCP proxy backed by cu-seat-daemon with SeatStream action tracing.",
    )
    p.add_argument("--anode-exe", default=sd.DEFAULT_ANODE_EXE, help="Path to anode.exe")
    p.add_argument("--channel", default=os.environ.get("ANODE_CHANNEL") or "main")
    p.add_argument("--state-dir", default=sd.DEFAULT_STATE_DIR)
    p.add_argument("--stream-port", type=int, default=18920)
    p.add_argument("--stream-fps", type=int, default=8)
    p.add_argument("--stream-quality", type=int, default=75)
    p.add_argument("--stream-max-width", type=int, default=1280)
    p.add_argument("--agent-id", default="")
    p.add_argument("--agent-name", default="")
    p.add_argument("--no-stream", action="store_true", help="Do not auto-ensure SeatStream")
    p.add_argument("--no-float-view", action="store_true", help="Do not auto-ensure SeatFloatView")
    p.add_argument("--redact-type", action="store_true", help="Hide typed characters from overlay/event labels")
    p.add_argument("--log-stderr", action="store_true", help="Mirror proxy logs to stderr")
    return p.parse_args(argv)


def _id_key(value: Any) -> Any:
    return (type(value).__name__, value)


class StdioRelay:
    def __init__(self, args: argparse.Namespace, log: sd.FileLogger) -> None:
        self.args = args
        self.log = log
        self.state_dir = os.path.abspath(args.state_dir)
        self.channel = str(args.channel or "main")
        self._stdout_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: Dict[Any, Dict[str, Any]] = {}
        self._disconnected = threading.Event()
        self._client: Optional[sd.DaemonClient] = None
        self._disconnect_message = "cu-seat-daemon IPC disconnected"

    def _write(self, obj: Dict[str, Any]) -> None:
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with self._stdout_lock:
            try:
                sys.stdout.buffer.write(data)
                sys.stdout.buffer.flush()
            except Exception:
                pass

    def _unavailable_error(self, detail: str) -> Dict[str, Any]:
        return sd.make_error(
            "DAEMON_UNAVAILABLE",
            message=detail,
            state="ERROR",
            retryable=True,
            retry_after_ms=1000,
        )

    def _synthesize_failure(self, req_id: Any, info: Dict[str, Any], detail: str) -> None:
        err = self._unavailable_error(detail)
        if info.get("method") == "tools/call":
            self._write({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(err, ensure_ascii=False)}],
                    "structuredContent": err,
                    "isError": True,
                },
            })
        else:
            self._write({
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32000, "message": f"DAEMON_UNAVAILABLE: {detail}", "data": err},
            })

    def _ensure_client(self) -> Optional[sd.DaemonClient]:
        spawn_options: List[str] = [
            "--stream-port",
            str(self.args.stream_port),
            "--stream-fps",
            str(self.args.stream_fps),
            "--stream-quality",
            str(self.args.stream_quality),
            "--stream-max-width",
            str(self.args.stream_max_width),
        ]
        if self.args.no_stream:
            spawn_options.append("--no-stream")
        if self.args.no_float_view:
            spawn_options.append("--no-float-view")
        if self.args.redact_type:
            spawn_options.append("--redact-type")
        agent_id = self.args.agent_id or os.environ.get("ANODE_AGENT_ID") or f"mcp-{os.getpid()}"
        agent_name = self.args.agent_name or os.environ.get("ANODE_AGENT_NAME") or "MCP Agent"
        return sd.ensure_daemon(
            self.state_dir,
            self.args.channel,
            os.path.abspath(self.args.anode_exe),
            spawn_options=spawn_options,
            client_id=f"mcp-stdio-{os.getpid()}",
            agent_id=agent_id,
            agent_name=agent_name,
            timeout=12.0,
        )

    def _reader_loop(self) -> None:
        client = self._client
        if client is None:
            return
        while True:
            obj = client.read_obj()
            if obj is None:
                break
            op = obj.get("op")
            if op == "mcp":
                msg = obj.get("message")
                if not isinstance(msg, dict):
                    continue
                if "id" in msg and msg.get("id") is not None:
                    with self._pending_lock:
                        self._pending.pop(_id_key(msg.get("id")), None)
                self._write(msg)
            elif op == "control":
                self.log.info(f"unexpected control message in proxy: {obj}")
            elif op == "error":
                self.log.info(f"daemon ipc error: {obj.get('error')}")
        self._disconnected.set()
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for info in pending:
            self._synthesize_failure(info.get("id"), info, self._disconnect_message)
        self.log.info("daemon IPC disconnected; pending MCP requests answered with DAEMON_UNAVAILABLE")

    def run(self) -> int:
        client = self._ensure_client()
        if client is None:
            self.log.info("unable to connect or start cu-seat-daemon")
            self._disconnected.set()
            self._disconnect_message = "Unable to connect or start cu-seat-daemon"
        else:
            self._client = client
            threading.Thread(target=self._reader_loop, name="cu-daemon-reader", daemon=True).start()
        try:
            for raw in sys.stdin.buffer:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception as exc:
                    self._write({
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    })
                    continue
                if not isinstance(msg, dict):
                    continue
                has_id = "id" in msg and msg.get("id") is not None
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                if self._disconnected.is_set():
                    if has_id:
                        self._synthesize_failure(
                            msg.get("id"),
                            {"method": msg.get("method"), "name": params.get("name")},
                            self._disconnect_message,
                        )
                    continue
                if has_id:
                    info = {"id": msg.get("id"), "method": msg.get("method"), "name": params.get("name")}
                    with self._pending_lock:
                        self._pending[_id_key(msg.get("id"))] = info
                ok = self._client is not None and self._client.send_mcp(msg)
                if not ok and has_id:
                    with self._pending_lock:
                        self._pending.pop(_id_key(msg.get("id")), None)
                    self._synthesize_failure(
                        msg.get("id"),
                        {"method": msg.get("method"), "name": params.get("name")},
                        "Failed to write to cu-seat-daemon IPC",
                    )
        except KeyboardInterrupt:
            pass
        finally:
            if self._client is not None:
                self._client.close()
            self.log.info("proxy exited; daemon preserved")
        return 0


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    state_dir = os.path.abspath(args.state_dir)
    paths = sd.build_paths(state_dir, args.channel)
    log = sd.FileLogger(paths["mcp_log"], to_stderr=args.log_stderr, prefix="seat-mcp")
    relay = StdioRelay(args, log)
    return relay.run()


if __name__ == "__main__":
    raise SystemExit(main())
