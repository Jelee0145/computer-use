"""Reusable Anode CLI wrapper that mirrors action events to SeatStream."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_ANODE_EXE = os.path.abspath(
    os.path.join(
        os.path.dirname(__file__),
        "..",
        "work",
        "anode-portable",
        "app",
        "anode.exe",
    )
)


def default_stream_state_file() -> str:
    return os.path.join(
        os.environ.get("LOCALAPPDATA", ""),
        "Anode",
        "seat-stream-state.json",
    )


class TracedAnode:
    def __init__(
        self,
        anode_exe: str = DEFAULT_ANODE_EXE,
        channel: str = "main",
        agent_id: Optional[str] = None,
        agent_name: Optional[str] = None,
        lease_token: Optional[str] = None,
        stream_state_file: Optional[str] = None,
    ) -> None:
        self.anode_exe = anode_exe
        self.channel = channel
        self.agent_id = agent_id or os.environ.get("ANODE_AGENT_ID") or ""
        self.agent_name = agent_name or os.environ.get("ANODE_AGENT_NAME") or ""
        self.lease_token = lease_token or os.environ.get("ANODE_LEASE_TOKEN") or ""
        self.stream_state_file = stream_state_file or default_stream_state_file()
        self._last_xy: Tuple[float, float] = (0.0, 0.0)

    def _env(self) -> Dict[str, str]:
        env = dict(os.environ)
        if self.agent_id:
            env["ANODE_AGENT_ID"] = self.agent_id
        if self.agent_name:
            env["ANODE_AGENT_NAME"] = self.agent_name
        if self.lease_token:
            env["ANODE_LEASE_TOKEN"] = self.lease_token
        return env

    def _run_anode(self, args: List[str], timeout: int = 30) -> subprocess.CompletedProcess:
        cmd = [self.anode_exe, "--channel", self.channel] + args
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=self._env(),
            timeout=timeout,
        )

    def _load_stream(self) -> Optional[Dict[str, Any]]:
        if not self.stream_state_file or not os.path.exists(self.stream_state_file):
            return None
        try:
            with open(self.stream_state_file, "r", encoding="utf-8-sig") as f:
                return json.load(f)
        except Exception:
            return None

    def emit(self, kind: str, x: float, y: float, label: str = "") -> bool:
        info = self._load_stream()
        if not info:
            return False
        port = info.get("port")
        token = info.get("token", "")
        if not port:
            return False
        url = f"http://127.0.0.1:{port}/api/event"
        if token:
            url += f"?token={token}"
        payload = json.dumps(
            {"kind": kind, "x": float(x), "y": float(y), "label": label},
            ensure_ascii=False,
        ).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                return resp.status == 200
        except Exception:
            return False

    def status(self) -> Dict[str, Any]:
        r = self._run_anode(["status", "--json"], timeout=10)
        if r.returncode != 0 or not r.stdout.strip():
            return {}
        data = json.loads(r.stdout)
        cursor = (data.get("seat") or {}).get("cursor") or {}
        if "x" in cursor and "y" in cursor:
            self._last_xy = (float(cursor["x"]), float(cursor["y"]))
        return data

    def acquire_lease(self, ttl: int = 120, wait: int = 15) -> str:
        if not self.agent_id:
            raise ValueError("agent_id is required to acquire a lease")
        r = self._run_anode(
            ["--agent", self.agent_id, "lease", "acquire", "--ttl", str(ttl), "--wait", str(wait)],
            timeout=wait + 15,
        )
        if r.returncode != 0:
            raise RuntimeError(f"lease acquire failed ({r.returncode}): {r.stderr.strip()}")
        tok = json.loads(r.stdout)["leaseToken"]
        self.lease_token = tok
        return tok

    def release_lease(self, cancel_jobs: bool = False) -> None:
        if not self.agent_id or not self.lease_token:
            return
        args = ["--agent", self.agent_id, "--lease", self.lease_token, "lease", "release"]
        if cancel_jobs:
            args.append("--cancel-jobs")
        self._run_anode(args, timeout=15)
        self.lease_token = ""

    def _current_xy(self) -> Tuple[float, float]:
        st = self.status()
        cursor = (st.get("seat") or {}).get("cursor") or {}
        if "x" in cursor and "y" in cursor:
            return float(cursor["x"]), float(cursor["y"])
        return self._last_xy

    def move(self, x: float, y: float, label: str = "") -> subprocess.CompletedProcess:
        self._last_xy = (float(x), float(y))
        self.emit("move", x, y, label or f"移动至 {int(x)},{int(y)}")
        return self._run_anode(["move", str(int(round(x))), str(int(round(y)))])

    def click(
        self,
        x: Optional[float] = None,
        y: Optional[float] = None,
        right: bool = False,
        middle: bool = False,
        double: bool = False,
        label: str = "",
    ) -> subprocess.CompletedProcess:
        args = ["click"]
        if x is not None and y is not None:
            cx, cy = float(x), float(y)
            self._last_xy = (cx, cy)
            args += [str(int(round(cx))), str(int(round(cy)))]
        else:
            cx, cy = self._current_xy()
        kind = "doubleclick" if double else ("rightclick" if right else "click")
        if right:
            args.append("--right")
        if middle:
            args.append("--middle")
        if double:
            args.append("--double")
        default_lbl = {
            "click": f"点击 {int(cx)},{int(cy)}",
            "rightclick": f"右键 {int(cx)},{int(cy)}",
            "doubleclick": f"双击 {int(cx)},{int(cy)}",
        }[kind]
        self.emit(kind, cx, cy, label or default_lbl)
        return self._run_anode(args)

    def scroll(self, notches: int = -3, label: str = "") -> subprocess.CompletedProcess:
        cx, cy = self._current_xy()
        self.emit("scroll", cx, cy, label or f"滚轮 {notches}")
        return self._run_anode(["scroll", str(notches)])

    def key(self, chord: str, label: str = "") -> subprocess.CompletedProcess:
        cx, cy = self._current_xy()
        self.emit("key", cx, cy, label or f"按键 {chord}")
        return self._run_anode(["key", chord])

    def type_text(self, text: str, label: str = "") -> subprocess.CompletedProcess:
        cx, cy = self._current_xy()
        preview = text if len(text) <= 24 else text[:24] + "..."
        self.emit("type", cx, cy, label or f"输入 {preview}")
        return self._run_anode(["type", text])

    def run_program(self, program: str, prog_args: Optional[List[str]] = None, label: str = "") -> subprocess.CompletedProcess:
        cx, cy = self._current_xy()
        base = os.path.basename(program)
        self.emit("run", cx, cy, label or f"启动 {base}")
        return self._run_anode(["run", program] + (prog_args or []))

    def note(self, label: str, x: Optional[float] = None, y: Optional[float] = None) -> bool:
        if x is None or y is None:
            cx, cy = self._current_xy()
        else:
            cx, cy = float(x), float(y)
        return self.emit("note", cx, cy, label)


def _main(argv: List[str]) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if not argv:
        print("usage: anode_traced.py [--label TEXT] <move|click|scroll|key|type|run|note|status> [args...]")
        return 2

    label = ""
    rest: List[str] = []
    i = 0
    while i < len(argv):
        if argv[i] == "--label" and i + 1 < len(argv):
            label = argv[i + 1]
            i += 2
        else:
            rest.append(argv[i])
            i += 1
    if not rest:
        return 2

    cmd = rest[0].lower()
    args = rest[1:]
    client = TracedAnode()

    if cmd == "status":
        print(json.dumps(client.status(), ensure_ascii=False, indent=2))
        return 0
    if cmd == "note":
        ok = client.note(" ".join(args) or label)
        print("OK" if ok else "NO_STREAM")
        return 0 if ok else 1
    if cmd == "move" and len(args) >= 2:
        r = client.move(float(args[0]), float(args[1]), label=label)
    elif cmd == "click":
        right = "--right" in args
        middle = "--middle" in args
        double = "--double" in args
        nums = [a for a in args if not a.startswith("--")]
        if len(nums) >= 2:
            r = client.click(float(nums[0]), float(nums[1]), right=right, middle=middle, double=double, label=label)
        else:
            r = client.click(right=right, middle=middle, double=double, label=label)
    elif cmd == "scroll":
        n = int(args[0]) if args else -3
        r = client.scroll(n, label=label)
    elif cmd == "key" and args:
        r = client.key(args[0], label=label)
    elif cmd == "type" and args:
        r = client.type_text(" ".join(args), label=label)
    elif cmd == "run" and args:
        r = client.run_program(args[0], args[1:], label=label)
    else:
        print(f"unsupported command or args: {cmd} {args}", file=sys.stderr)
        return 2

    if r.stdout:
        print(r.stdout.strip())
    if r.stderr:
        print(r.stderr.strip(), file=sys.stderr)
    return r.returncode


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv[1:]))
