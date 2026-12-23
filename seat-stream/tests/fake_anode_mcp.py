"""Minimal fake `anode.exe mcp` used by unit tests."""

from __future__ import annotations

import json
import os
import sys
import time


def _log_call(name: str, args: dict) -> None:
    path = os.environ.get("FAKE_ANODE_LOG")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps({"tool": name, "arguments": args}, ensure_ascii=False) + "\n")
    except OSError:
        pass


TOOLS = [
    {
        "name": "seat_click",
        "description": "fake click",
        "inputSchema": {"type": "object", "properties": {"x": {"type": "number"}, "y": {"type": "number"}}},
    },
    {
        "name": "seat_observe",
        "description": "fake observe",
        "inputSchema": {"type": "object", "properties": {"windowId": {"type": "string"}}},
    },
    {
        "name": "seat_lease",
        "description": "fake lease",
        "inputSchema": {"type": "object", "properties": {"action": {"type": "string"}}},
    },
    {
        "name": "seat_start",
        "description": "fake start",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "seat_run",
        "description": "fake run",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
    },
]


def main() -> int:
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        method = msg.get("method")
        msg_id = msg.get("id")
        if msg_id is None:
            continue
        params = msg.get("params") or {}
        if method == "initialize":
            result = {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "anode", "version": "0.11.5"},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name = str(params.get("name") or "")
            args = dict(params.get("arguments") or {})
            delay_ms = args.pop("delayMs", 0)
            _log_call(name, args)
            if delay_ms:
                time.sleep(float(delay_ms) / 1000.0)
            payload = {"ok": True, "tool": name, "arguments": args}
            result = {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
                "structuredContent": payload,
                "isError": False,
            }
        else:
            result = {}
        print(json.dumps({"jsonrpc": "2.0", "id": msg_id, "result": result}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
