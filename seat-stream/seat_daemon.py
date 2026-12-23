"""cu-seat-daemon: single lifecycle owner for Anode, SeatStream, SeatFloatView and locks.

The daemon exposes a small line-delimited JSON IPC protocol on 127.0.0.1. MCP
clients connect through seat_mcp_server.py and share one upstream
`anode.exe mcp` connection, one desktop lock manager and one managed run
manifest.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import ctypes
import datetime as _dt
import glob
import json
import hashlib
import os
import queue
import re
import secrets
import shutil
import signal
import sqlite3
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DAEMON_SCRIPT = os.path.abspath(__file__)
DEFAULT_ANODE_EXE = os.path.abspath(
    os.path.join(SCRIPT_DIR, "..", "work", "anode-portable", "app", "anode.exe")
)
DEFAULT_STATE_DIR = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Anode")
DAEMON_VERSION = "0.12.0+cu2"

DESKTOP_TRIGGER_TOOLS = {
    "seat_lease",
    "seat_start",
    "seat_run",
    "seat_browser",
    "seat_windows",
    "seat_observe",
    "seat_element",
    "seat_wait",
    "seat_screenshot",
    "seat_click",
    "seat_move",
    "seat_drag",
    "seat_scroll",
    "seat_key",
    "seat_type",
    "seat_window",
    "seat_exec",
    "seat_display",
    "steam_launch",
}

DESKTOP_MUTATING_TOOLS = {
    "seat_start",
    "seat_run",
    "seat_browser",
    "seat_element",
    "seat_click",
    "seat_move",
    "seat_drag",
    "seat_scroll",
    "seat_key",
    "seat_type",
    "seat_window",
    "seat_exec",
    "seat_display",
    "steam_launch",
}

DESKTOP_GATE_TOOLS = DESKTOP_TRIGGER_TOOLS | DESKTOP_MUTATING_TOOLS

CUSTOM_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "cu_desktop_lock",
        "description": (
            "Acquire, heartbeat, inspect, or release the exclusive desktop operation lock. "
            "Acquire before mutating desktop tools; pass the returned lockToken and epoch with them. "
            "The lock is owned by cu-seat-daemon and is released automatically if the owner disconnects or expires."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["acquire", "heartbeat", "status", "release"]},
                "ownerName": {"type": "string"},
                "ttlMs": {"type": "integer", "minimum": 5000, "maximum": 300000},
                "lockToken": {"type": "string"},
                "epoch": {"type": "integer"},
                "resetDesktop": {
                    "type": "boolean",
                    "description": "For release only: reset the managed desktop before returning the lock.",
                },
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cu_desktop_reset",
        "description": (
            "Reset the managed Anode desktop and preview components through the daemon state machine "
            "(READY -> RESETTING -> CLEANING -> STOPPED). Does not launch a login prompt. "
            "The caller must own the desktop lock."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "lockToken": {"type": "string"},
                "epoch": {"type": "integer"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cu_recovery",
        "description": (
            "Inspect or resolve a managed-run NEEDS_REVIEW state. Inspect is read-only. "
            "Confirm cleans only resources whose ownership is verified. Abandon records an explicit "
            "decision without deleting uncertain resources. Resume starts a new managed run after resolution."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["inspect", "confirm", "abandon", "resume", "restore_backup"]},
                "runId": {"type": "string"},
                "generation": {"type": "integer", "minimum": 1},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cu_audit",
        "description": "Query the append-only manifest state-transition audit log.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "after": {"type": "integer", "description": "Only events after this epoch-millisecond timestamp."},
                "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                "runId": {"type": "string"},
                "state": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cu_preview_status",
        "description": (
            "Report merged daemon state: desktop state, Anode, SeatStream, SeatFloatView, "
            "desktop lock, reset progress, last error and current runId. Starts nothing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "includeUrls": {
                    "type": "boolean",
                    "description": "Include local authenticated SeatStream URLs (default false).",
                }
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "cu_preview_control",
        "description": (
            "Manage SeatStream and SeatFloatView preview components through the daemon without stopping "
            "the persistent Anode child session or opening a Windows credential prompt. "
            "Non-status actions require the desktop lock."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "status",
                        "ensure",
                        "start_stream",
                        "stop_stream",
                        "start_float_view",
                        "stop_float_view",
                    ],
                    "description": "Preview action to perform.",
                },
                "lockToken": {"type": "string"},
                "epoch": {"type": "integer"},
            },
            "required": ["action"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cu_preview_event",
        "description": (
            "Send a custom annotation or marker event to SeatStream overlay and event log."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "description": "Event kind such as note, move, click, key, type, wait.",
                },
                "x": {
                    "type": "number",
                    "description": "Optional X coordinate in seat pixels; defaults to last known cursor.",
                },
                "y": {
                    "type": "number",
                    "description": "Optional Y coordinate in seat pixels; defaults to last known cursor.",
                },
                "label": {
                    "type": "string",
                    "description": "Short human-readable text shown in overlay and event list.",
                },
            },
            "required": ["label"],
            "additionalProperties": False,
        },
    },
]

SNAPSHOT_RE = re.compile(r"\bSnapshot\s+(s_[A-Za-z0-9_]+)\b")
ELEMENT_LINE_RE = re.compile(
    r"^\s*\[(e\d+)\]\s+([A-Za-z0-9_]+)(?:\s+\"([^\"]*)\")?.*?@(-?\d+),(-?\d+),(\d+),(\d+)"
)

ERROR_DEFAULTS: Dict[str, Dict[str, Any]] = {
    "DESKTOP_NOT_READY": {"message": "Desktop is not ready", "retryable": True, "retryAfterMs": 1500},
    "AUTH_REQUIRED": {"message": "Windows sign-in is required in the background desktop", "retryable": False, "retryAfterMs": 0},
    "DESKTOP_LOCKED": {"message": "Desktop is locked by another agent", "retryable": True, "retryAfterMs": 1200},
    "DESKTOP_DRAINING": {"message": "Previous desktop operations are still draining", "retryable": True, "retryAfterMs": 500},
    "LOCK_NOT_OWNER": {"message": "Caller does not own the desktop lock", "retryable": True, "retryAfterMs": 0},
    "LOCK_EXPIRED": {"message": "Desktop lock token expired or was released", "retryable": True, "retryAfterMs": 0},
    "DESKTOP_RESETTING": {"message": "Desktop reset is in progress", "retryable": True, "retryAfterMs": 1500},
    "RECOVERY_REQUIRES_REVIEW": {"message": "Recovery requires manual review", "retryable": False, "retryAfterMs": 0},
    "DAEMON_UNAVAILABLE": {"message": "cu-seat-daemon IPC is unavailable", "retryable": True, "retryAfterMs": 1000},
    "SESSION_MISMATCH": {"message": "SeatStream session does not match the active Anode session", "retryable": True, "retryAfterMs": 1500},
    "COMPONENT_START_FAILED": {"message": "Failed to start a managed component", "retryable": True, "retryAfterMs": 2000},
    "CANCELLED": {"message": "Operation was cancelled", "retryable": False, "retryAfterMs": 0},
    "INVALID_ARGUMENT": {"message": "Invalid argument", "retryable": False, "retryAfterMs": 0},
}


def _now_ms() -> int:
    return int(time.time() * 1000)


def _now_str() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


def make_error(
    code: str,
    message: Optional[str] = None,
    *,
    state: Optional[str] = None,
    retryable: Optional[bool] = None,
    retry_after_ms: Optional[int] = None,
    run_id: Optional[str] = None,
    epoch: Optional[int] = None,
    details: Any = None,
    **extra: Any,
) -> Dict[str, Any]:
    defaults = ERROR_DEFAULTS.get(code, {"message": code, "retryable": False, "retryAfterMs": 0})
    payload: Dict[str, Any] = {
        "ok": False,
        "code": code,
        "message": message or defaults["message"],
        "state": state,
        "retryable": defaults["retryable"] if retryable is None else bool(retryable),
        "retryAfterMs": defaults["retryAfterMs"] if retry_after_ms is None else int(retry_after_ms),
        "runId": run_id,
        "epoch": epoch,
    }
    if details is not None:
        payload["details"] = details
    for key, value in extra.items():
        payload[key] = value
    return payload


def safe_channel(channel: str) -> str:
    value = "main" if channel is None or channel == "" else str(channel)
    if re.fullmatch(r"[A-Za-z0-9_.-]+", value):
        return value
    readable = re.sub(r"[^A-Za-z0-9_.-]", "_", value) or "channel"
    digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    return f"{readable}--{digest}"


def channel_suffix(channel: str) -> str:
    name = safe_channel(channel)
    return "" if name == "main" else "-" + name


def build_paths(state_dir: str, channel: str) -> Dict[str, str]:
    state_dir = os.path.abspath(state_dir)
    suffix = channel_suffix(channel)
    return {
        "state_dir": state_dir,
        "daemon_state": os.path.join(state_dir, f"cu-seat-daemon{suffix}.json"),
        "daemon_log": os.path.join(state_dir, f"cu-seat-daemon{suffix}.log"),
        "daemon_status": os.path.join(state_dir, f"cu-seat-status{suffix}.json"),
        "manifest": os.path.join(state_dir, f"managed-run{suffix}.json"),
        "manifest_db": os.path.join(state_dir, f"managed-run{suffix}.sqlite3"),
        "lock_state": os.path.join(state_dir, f"desktop-lock{suffix}.json"),
        "mcp_log": os.path.join(state_dir, f"seat-mcp{suffix}.log"),
        "stream_state": os.path.join(state_dir, f"seat-stream-state{suffix}.json"),
        "stream_stop": os.path.join(state_dir, f"seat-stream{suffix}.stop"),
        "stream_log": os.path.join(state_dir, f"seat-stream{suffix}.log"),
        "float_state": os.path.join(state_dir, f"seat-floatview-state{suffix}.json"),
        "float_stop": os.path.join(state_dir, f"seat-floatview{suffix}.stop"),
        "float_log": os.path.join(state_dir, f"seat-floatview{suffix}.log"),
        "float_profile": os.path.join(state_dir, f"seat-floatview-webview2{suffix}"),
        "daemon_stop": os.path.join(state_dir, f"cu-seat-daemon{suffix}.stop"),
    }


def _atomic_write_json(path: str, obj: Any) -> None:
    parent = os.path.dirname(path)
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}-{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.write("\n")
    last_exc: Optional[BaseException] = None
    for _ in range(8):
        try:
            os.replace(tmp, path)
            return
        except OSError as exc:
            last_exc = exc
            time.sleep(0.02)
    try:
        if os.path.exists(tmp):
            os.remove(tmp)
    except OSError:
        pass
    if last_exc is not None:
        raise last_exc


def _read_json_file(path: str) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            obj = json.load(f)
            return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _load_json_strict(path: str) -> Optional[Dict[str, Any]]:
    if not path or not os.path.exists(path):
        return None
    with open(path, "r", encoding="utf-8-sig") as f:
        obj = json.load(f)
    if not isinstance(obj, dict):
        raise ValueError("manifest root is not an object")
    return obj


def _remove_file(path: str) -> bool:
    try:
        if os.path.exists(path):
            os.remove(path)
            return True
    except OSError:
        pass
    return False


class FileLogger:
    def __init__(self, path: str, to_stderr: bool = False, prefix: str = "cu-seat-daemon") -> None:
        self._path = path
        self._to_stderr = to_stderr
        self._prefix = prefix
        self._lock = threading.Lock()

    def info(self, message: str) -> None:
        line = f"{_now_str()} [{self._prefix}] {message}\n"
        with self._lock:
            if self._path:
                try:
                    parent = os.path.dirname(self._path)
                    if parent and not os.path.exists(parent):
                        os.makedirs(parent, exist_ok=True)
                    with open(self._path, "a", encoding="utf-8", newline="\n") as f:
                        f.write(line)
                except Exception:
                    pass
            if self._to_stderr:
                try:
                    sys.stderr.write(line)
                    sys.stderr.flush()
                except Exception:
                    pass


if os.name == "nt":
    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]


def _pid_alive(pid: int) -> bool:
    if not pid or int(pid) <= 0:
        return False
    pid = int(pid)
    if os.name == "nt":
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
        kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            ok = kernel.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class _JobObjectBasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JobObjectIoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JobObjectExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JobObjectBasicLimitInformation),
        ("IoInfo", _JobObjectIoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]

class ManagedProcessJob:
    """Owns the Windows process tree for one daemon run.

    Windows child processes inherit the job membership from Anode. Closing the
    job therefore provides a last-resort cleanup path for processes launched by
    seat_run/seat_exec, including descendants that are absent from the manifest.
    """

    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
    PROCESS_SET_QUOTA = 0x0100
    PROCESS_TERMINATE = 0x0001

    def __init__(self, name: str, log: "FileLogger") -> None:
        self.name = name
        self.log = log
        self.handle = None
        if os.name != "nt":
            return
        try:
            kernel = ctypes.windll.kernel32
            kernel.CreateJobObjectW.restype = ctypes.c_void_p
            self.handle = kernel.CreateJobObjectW(None, name)
            if not self.handle:
                raise ctypes.WinError()
            info = _JobObjectExtendedLimitInformation()
            info.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel.SetInformationJobObject(
                self.handle,
                self.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                raise ctypes.WinError()
        except Exception as exc:
            self.log.info(f"managed job unavailable: {exc}")
            self.close()

    @property
    def available(self) -> bool:
        return os.name != "nt" or bool(self.handle)

    def assign(self, pid: int) -> bool:
        if os.name != "nt":
            return True
        if not self.handle or not pid:
            return False
        kernel = ctypes.windll.kernel32
        kernel.OpenProcess.restype = ctypes.c_void_p
        process = kernel.OpenProcess(self.PROCESS_SET_QUOTA | self.PROCESS_TERMINATE, False, int(pid))
        if not process:
            self.log.info(f"managed job could not open pid={pid}")
            return False
        try:
            ok = bool(kernel.AssignProcessToJobObject(self.handle, process))
            if not ok:
                self.log.info(f"managed job could not assign pid={pid}: {ctypes.WinError()}")
            return ok
        finally:
            kernel.CloseHandle(process)

    def terminate(self, exit_code: int = 1) -> None:
        if os.name == "nt" and self.handle:
            try:
                ctypes.windll.kernel32.TerminateJobObject(self.handle, int(exit_code))
            except Exception as exc:
                self.log.info(f"managed job termination failed: {exc}")

    def close(self) -> None:
        if os.name == "nt" and self.handle:
            try:
                ctypes.windll.kernel32.CloseHandle(self.handle)
            except Exception:
                pass
            self.handle = None

def _get_process_user_sid_from_token(token: int) -> Optional[str]:
    if os.name != "nt":
        return None
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.windll.kernel32
    advapi.GetTokenInformation.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)
    ]
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p)]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    size = ctypes.c_ulong(0)
    advapi.GetTokenInformation(ctypes.c_void_p(token), 1, None, 0, ctypes.byref(size))
    if size.value <= 0:
        return None
    buf = ctypes.create_string_buffer(size.value)
    if not advapi.GetTokenInformation(ctypes.c_void_p(token), 1, buf, size, ctypes.byref(size)):
        return None
    sid_ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
    sid_str = ctypes.c_wchar_p()
    if not advapi.ConvertSidToStringSidW(ctypes.c_void_p(sid_ptr), ctypes.byref(sid_str)):
        return None
    try:
        return sid_str.value
    finally:
        if sid_str:
            kernel.LocalFree(sid_str)


def _get_current_user_sid() -> Optional[str]:
    if os.name != "nt":
        return None
    kernel = ctypes.windll.kernel32
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    advapi.OpenProcessToken.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_void_p)]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    token = ctypes.c_void_p()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        return None
    try:
        return _get_process_user_sid_from_token(token.value)
    finally:
        kernel.CloseHandle(token)


_CURRENT_USER_SID: Optional[str] = None
_CURRENT_USER_SID_READY = False


def _current_user_sid() -> Optional[str]:
    global _CURRENT_USER_SID, _CURRENT_USER_SID_READY
    if not _CURRENT_USER_SID_READY:
        _CURRENT_USER_SID = _get_current_user_sid()
        _CURRENT_USER_SID_READY = True
    return _CURRENT_USER_SID


def _get_process_info(pid: int) -> Dict[str, Any]:
    pid = int(pid or 0)
    result: Dict[str, Any] = {
        "alive": False,
        "pid": pid,
        "startTimeMs": None,
        "executable": None,
        "sessionId": None,
        "userSid": None,
        "queryError": None,
    }
    if pid <= 0:
        result["queryError"] = "invalid_pid"
        return result
    if os.name != "nt":
        result["alive"] = _pid_alive(pid)
        return result

    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel.GetProcessTimes.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
        ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
    ]
    kernel.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)
    ]
    kernel.ProcessIdToSessionId.argtypes = [ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.OpenProcessToken.argtypes = [ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(ctypes.c_void_p)]

    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        result["alive"] = False
        result["queryError"] = f"open_process_failed:{ctypes.get_last_error()}"
        return result
    try:
        code = ctypes.c_ulong(0)
        if kernel.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != 259:
            return result
        result["alive"] = True
        creation = _FILETIME()
        exit_t = _FILETIME()
        kernel_t = _FILETIME()
        user_t = _FILETIME()
        if kernel.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exit_t), ctypes.byref(kernel_t), ctypes.byref(user_t)
        ):
            ticks = (creation.dwHighDateTime << 32) | creation.dwLowDateTime
            result["startTimeMs"] = (ticks - 116444736000000000) // 10000
        size = ctypes.c_ulong(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            result["executable"] = buf.value
        sid = ctypes.c_ulong(0)
        if kernel.ProcessIdToSessionId(pid, ctypes.byref(sid)):
            result["sessionId"] = int(sid.value)
        token = ctypes.c_void_p()
        if advapi.OpenProcessToken(handle, 0x0008, ctypes.byref(token)):
            try:
                result["userSid"] = _get_process_user_sid_from_token(token.value)
            finally:
                kernel.CloseHandle(token)
    finally:
        kernel.CloseHandle(handle)
    return result


def _terminate_pid(pid: int) -> Tuple[bool, Optional[str]]:
    pid = int(pid or 0)
    if pid <= 0:
        return False, "invalid_pid"
    if os.name != "nt":
        try:
            os.kill(pid, signal.SIGTERM)
            return True, None
        except OSError as exc:
            return False, str(exc)
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_bool, ctypes.c_ulong]
    kernel.TerminateProcess.argtypes = [ctypes.c_void_p, ctypes.c_uint]
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenProcess(0x0001 | 0x00100000 | 0x1000, False, pid)
    if not handle:
        return False, f"open_process_failed:{ctypes.get_last_error()}"
    try:
        ok = bool(kernel.TerminateProcess(handle, 1))
        kernel.WaitForSingleObject(handle, 3000)
        if not ok:
            return False, f"terminate_failed:{ctypes.get_last_error()}"
        return True, None
    finally:
        kernel.CloseHandle(handle)


class SingleInstance:
    def __init__(self, name: str) -> None:
        self.name = name
        self._handle = None
        self._file = None

    def acquire(self) -> bool:
        if os.name == "nt":
            kernel = ctypes.windll.kernel32
            kernel.CreateMutexW.restype = ctypes.c_void_p
            kernel.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
            kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            kernel.CloseHandle.argtypes = [ctypes.c_void_p]
            handle = kernel.CreateMutexW(None, False, self.name)
            if not handle:
                return False
            wait = kernel.WaitForSingleObject(handle, 0)
            if wait in (0x00000000, 0x00000080):
                self._handle = handle
                return True
            kernel.CloseHandle(handle)
            return False
        lock_path = os.path.join(DEFAULT_STATE_DIR, self.name.replace("\\", "_") + ".lock")
        try:
            self._file = open(lock_path, "a+")
            try:
                import msvcrt
                msvcrt.locking(self._file.fileno(), msvcrt.LK_NBLCK, 1)
            except ImportError:
                pass
            return True
        except OSError:
            return False

    def release(self) -> None:
        if os.name == "nt" and self._handle:
            kernel = ctypes.windll.kernel32
            kernel.ReleaseMutex.argtypes = [ctypes.c_void_p]
            kernel.CloseHandle.argtypes = [ctypes.c_void_p]
            try:
                kernel.ReleaseMutex(self._handle)
                kernel.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None
        elif self._file is not None:
            try:
                self._file.close()
            except Exception:
                pass
            self._file = None


@dataclass
class Operation:
    id: str
    conn_id: str
    agent_id: str
    tool: str
    started_at: int
    args_summary: Dict[str, Any] = field(default_factory=dict)


class DesktopLockManager:
    def __init__(
        self,
        state_path: str,
        channel: str,
        log: FileLogger,
        on_abort: Optional[Callable[[Operation, str, str], None]] = None,
    ) -> None:
        self.state_path = state_path
        self.channel = channel
        self.log = log
        self.on_abort = on_abort
        self._lock = threading.RLock()
        self._entry: Optional[Dict[str, Any]] = None
        self._epoch = 0
        self._inflight: Dict[str, Operation] = {}
        self._draining: Dict[str, Operation] = {}
        self._draining_since: Optional[int] = None
        self._draining_reason: Optional[str] = None
        self._blocked_reason: Optional[str] = None
        self._load_epoch()

    def _load_epoch(self) -> None:
        data = _read_json_file(self.state_path)
        if data:
            try:
                self._epoch = int(data.get("epoch") or 0)
            except (TypeError, ValueError):
                self._epoch = 0

    def recover_on_startup(self) -> None:
        data = _read_json_file(self.state_path)
        with self._lock:
            if data:
                try:
                    self._epoch = max(self._epoch, int(data.get("epoch") or 0))
                except (TypeError, ValueError):
                    pass
                if data.get("locked"):
                    self.log.info(
                        f"released stale desktop lock from previous daemon pid={data.get('pid')} "
                        f"owner={data.get('ownerAgentId')} epoch={data.get('epoch')}"
                    )
            self._entry = None
            self._inflight.clear()
            self._draining.clear()
            self._draining_since = None
            self._draining_reason = None
            self._persist()

    def set_blocked(self, reason: Optional[str]) -> None:
        with self._lock:
            self._blocked_reason = reason

    def blocked_reason(self) -> Optional[str]:
        with self._lock:
            return self._blocked_reason

    def _persist(self) -> None:
        if self._entry:
            state = {
                "locked": True,
                "channel": self.channel,
                "ownerAgentId": self._entry["ownerAgentId"],
                "ownerName": self._entry["ownerName"],
                "lockToken": self._entry["lockToken"],
                "epoch": self._entry["epoch"],
                "pid": os.getpid(),
                "acquiredAt": self._entry["acquiredAt"],
                "lastHeartbeatAt": self._entry["lastHeartbeatAt"],
                "expiresAt": self._entry["expiresAt"],
                "ttlMs": self._entry["ttlMs"],
                "currentOperation": self._entry.get("currentOperation"),
                "ownerPid": self._entry.get("ownerPid"),
            }
        else:
            state = {
                "locked": False,
                "channel": self.channel,
                "epoch": self._epoch,
                "draining": bool(self._draining),
                "drainingCount": len(self._draining),
                "drainingSince": self._draining_since,
                "drainingReason": self._draining_reason,
                "pid": os.getpid(),
                "updatedAt": _now_ms(),
            }
        try:
            _atomic_write_json(self.state_path, state)
        except Exception as exc:
            self.log.info(f"desktop lock state write failed: {exc}")

    def _owner_view(self, include_token: bool) -> Dict[str, Any]:
        if not self._entry:
            return {
                "ok": True,
                "locked": False,
                "ownerAgentId": None,
                "ownerName": None,
                "epoch": self._epoch,
                "acquiredAt": None,
                "lastHeartbeatAt": None,
                "expiresAt": None,
                "ttlMs": None,
                "currentOperation": None,
                "ownerPid": None,
                "pid": os.getpid(),
                "channel": self.channel,
                "draining": bool(self._draining),
                "drainingCount": len(self._draining),
                "drainingSince": self._draining_since,
                "drainingReason": self._draining_reason,
            }
        now = time.time()
        view: Dict[str, Any] = {
            "ok": True,
            "locked": True,
            "ownerAgentId": self._entry["ownerAgentId"],
            "ownerName": self._entry["ownerName"],
            "epoch": self._entry["epoch"],
            "acquiredAt": self._entry["acquiredAt"],
            "lastHeartbeatAt": self._entry["lastHeartbeatAt"],
            "expiresAt": self._entry["expiresAt"],
            "ttlMs": self._entry["ttlMs"],
            "remainingMs": max(0, int((self._entry["expiresAt"] - now) * 1000)),
            "currentOperation": self._entry.get("currentOperation"),
            "ownerPid": self._entry.get("ownerPid"),
            "pid": os.getpid(),
            "channel": self.channel,
        }
        if include_token:
            view["lockToken"] = self._entry["lockToken"]
        return view

    @staticmethod
    def _agent_id(conn: Any) -> str:
        return str(getattr(conn, "agent_id", "") or getattr(conn, "id", "unknown"))

    def _locked_error(self, state: Optional[str] = None) -> Dict[str, Any]:
        assert self._entry is not None
        now = time.time()
        retry = max(200, int((self._entry["expiresAt"] - now) * 1000))
        return make_error(
            "DESKTOP_LOCKED",
            state=state,
            retry_after_ms=retry,
            epoch=self._entry["epoch"],
            ownerAgentId=self._entry["ownerAgentId"],
            ownerName=self._entry["ownerName"],
            locked=True,
        )

    def _draining_error(self, state: Optional[str] = None) -> Dict[str, Any]:
        return make_error(
            "DESKTOP_DRAINING",
            state=state,
            retry_after_ms=500,
            epoch=self._epoch,
            draining=True,
            drainingCount=len(self._draining),
            drainingSince=self._draining_since,
            drainingReason=self._draining_reason,
        )

    def acquire(self, conn: Any, owner_name: str = "", ttl_ms: int = 30000) -> Dict[str, Any]:
        now = time.time()
        ttl_ms = max(200, min(int(ttl_ms or 30000), 300000))
        expired_ops: List[Operation] = []
        with self._lock:
            if self._blocked_reason:
                return make_error("DESKTOP_RESETTING", state=self._blocked_reason, epoch=self._epoch)
            if self._draining:
                return self._draining_error()
            if self._entry and now >= self._entry["expiresAt"]:
                _, expired_ops = self._release_locked("expired")
            if self._entry:
                if self._entry["ownerConnId"] == getattr(conn, "id", None):
                    self._entry["expiresAt"] = now + ttl_ms / 1000.0
                    self._entry["lastHeartbeatAt"] = now
                    self._entry["ttlMs"] = ttl_ms
                    if owner_name:
                        self._entry["ownerName"] = owner_name
                    self._persist()
                    view = self._owner_view(True)
                    view["reused"] = True
                else:
                    view = self._locked_error()
            elif self._draining:
                view = self._draining_error()
            else:
                self._epoch += 1
                epoch = self._epoch
                token = secrets.token_urlsafe(24)
                self._entry = {
                    "ownerAgentId": self._agent_id(conn),
                    "ownerName": owner_name or self._agent_id(conn),
                    "ownerConnId": getattr(conn, "id", None),
                    "lockToken": token,
                    "epoch": epoch,
                    "acquiredAt": now,
                    "lastHeartbeatAt": now,
                    "expiresAt": now + ttl_ms / 1000.0,
                    "ttlMs": ttl_ms,
                    "currentOperation": None,
                    "ownerPid": int(getattr(conn, "pid", 0) or 0),
                }
                self._persist()
                self.log.info(f"desktop lock acquired owner={self._entry['ownerAgentId']} epoch={epoch}")
                view = self._owner_view(True)
        if expired_ops:
            self._notify_aborts(expired_ops, "expired", "LOCK_EXPIRED")
        return view

    def _notify_aborts(self, ops: List[Operation], reason: str, code: str) -> None:
        for op in ops:
            if self.on_abort:
                try:
                    self.on_abort(op, reason, code)
                except Exception as exc:
                    self.log.info(f"lock abort callback failed: {exc}")

    def _drop_inflight_locked(self, pred: Callable[[Operation], bool]) -> List[Operation]:
        dropped = [op for op_id, op in list(self._inflight.items()) if pred(op)]
        for op in dropped:
            self._inflight.pop(op.id, None)
            self._draining.pop(op.id, None)
        if self._entry and self._entry.get("currentOperation"):
            cur_id = self._entry["currentOperation"].get("id")
            if cur_id and any(op.id == cur_id for op in dropped):
                self._entry["currentOperation"] = None
        return dropped

    def _release_locked(self, reason: str) -> Tuple[Optional[Dict[str, Any]], List[Operation]]:
        entry = self._entry
        if not entry:
            return None, []
        ops = [op for op in self._inflight.values() if op.conn_id == entry.get("ownerConnId")]
        for op in ops:
            self._draining[op.id] = op
        if ops and self._draining_since is None:
            self._draining_since = _now_ms()
        if ops:
            self._draining_reason = reason
        self._entry = None
        self._persist()
        self.log.info(f"desktop lock released owner={entry['ownerAgentId']} epoch={entry['epoch']} reason={reason}")
        return entry, ops

    def _expired_error(self, state: Optional[str] = None) -> Dict[str, Any]:
        return make_error("LOCK_EXPIRED", state=state, epoch=self._epoch)

    def _match_locked(
        self, conn: Any, token: Optional[str], epoch: Any, state: Optional[str] = None
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        now = time.time()
        explicit = token is not None or epoch is not None
        try:
            epoch_int = int(epoch) if epoch is not None else None
        except (TypeError, ValueError):
            epoch_int = None
        if self._entry is None:
            if self._draining:
                return None, self._draining_error(state)
            if explicit and epoch_int is not None and epoch_int <= self._epoch:
                return None, self._expired_error(state)
            err = make_error("LOCK_NOT_OWNER", state=state, epoch=self._epoch)
            return None, err
        # The PID in the hello message is client-reported. The socket lifecycle
        # and TTL are the authoritative liveness signals until IPC moves to a
        # Windows identity-bound transport.
        expired = now >= self._entry["expiresAt"]
        if expired:
            entry, ops = self._release_locked("expired_or_owner_dead")
            if ops:
                self._notify_aborts(ops, "expired", "LOCK_EXPIRED")
            if explicit and epoch_int is not None and epoch_int <= self._epoch:
                return None, self._expired_error(state)
            return None, make_error("LOCK_EXPIRED", state=state, epoch=self._epoch if entry else None)
        if explicit:
            if epoch_int is not None and epoch_int < self._entry["epoch"]:
                return None, make_error("LOCK_EXPIRED", state=state, epoch=self._entry["epoch"])
            if epoch_int is not None and epoch_int != self._entry["epoch"]:
                return None, make_error("LOCK_NOT_OWNER", state=state, epoch=self._entry["epoch"])
            if not token or not secrets.compare_digest(str(token), str(self._entry["lockToken"])):
                return None, make_error("LOCK_NOT_OWNER", state=state, epoch=self._entry["epoch"])
            if getattr(conn, "id", None) != self._entry.get("ownerConnId"):
                return None, make_error("LOCK_NOT_OWNER", state=state, epoch=self._entry["epoch"])
            return self._entry, None
        if getattr(conn, "id", None) != self._entry.get("ownerConnId"):
            return None, self._locked_error(state)
        return self._entry, None

    def validate_for_operation(
        self, conn: Any, token: Optional[str] = None, epoch: Any = None, state: Optional[str] = None
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        with self._lock:
            return self._match_locked(conn, token, epoch, state)

    def status(self, conn: Any = None, include_token: bool = False, state: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if self._entry:
                if time.time() >= self._entry["expiresAt"]:
                    entry, ops = self._release_locked("expired_or_owner_dead")
                    if ops:
                        self._notify_aborts(ops, "expired", "LOCK_EXPIRED")
            is_owner = bool(
                self._entry and conn is not None and getattr(conn, "id", None) == self._entry.get("ownerConnId")
            )
            view = self._owner_view(include_token and is_owner)
            if self._entry and conn is not None and not is_owner:
                view["lockToken"] = None
            return view

    def heartbeat(self, conn: Any, token: Optional[str], epoch: Any, state: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            entry, err = self._match_locked(conn, token, epoch, state)
            if err:
                return err
            assert entry is not None
            now = time.time()
            entry["lastHeartbeatAt"] = now
            entry["expiresAt"] = now + entry["ttlMs"] / 1000.0
            self._persist()
            return self._owner_view(True)

    def release(self, conn: Any, token: Optional[str], epoch: Any, state: Optional[str] = None) -> Dict[str, Any]:
        with self._lock:
            if self._entry is None:
                return {"ok": True, "locked": False, "alreadyUnlocked": True, "epoch": self._epoch}
            entry, err = self._match_locked(conn, token, epoch, state)
            if err:
                return err
            entry, ops = self._release_locked("released")
            epoch_value = entry["epoch"] if entry else self._epoch
        if ops:
            self._notify_aborts(ops, "released", "LOCK_EXPIRED")
        return {
            "ok": True,
            "locked": False,
            "epoch": epoch_value,
            "draining": bool(self._draining),
            "drainingCount": len(self._draining),
            "state": "DRAINING" if self._draining else "FREE",
        }

    def begin_operation(
        self, conn: Any, token: Optional[str], epoch: Any, tool: str, args_summary: Dict[str, Any], state: Optional[str] = None
    ) -> Tuple[Optional[Operation], Optional[Dict[str, Any]]]:
        with self._lock:
            entry, err = self._match_locked(conn, token, epoch, state)
            if err:
                return None, err
            assert entry is not None
            op = Operation(
                id="op_" + uuid.uuid4().hex[:16],
                conn_id=str(getattr(conn, "id", "")),
                agent_id=self._agent_id(conn),
                tool=tool,
                started_at=_now_ms(),
                args_summary=args_summary,
            )
            self._inflight[op.id] = op
            entry["currentOperation"] = {
                "id": op.id,
                "tool": tool,
                "ownerAgentId": op.agent_id,
                "startedAt": op.started_at,
            }
            self._persist()
            return op, None

    def end_operation(self, op_id: Optional[str]) -> None:
        if not op_id:
            return
        with self._lock:
            self._inflight.pop(op_id, None)
            self._draining.pop(op_id, None)
            if not self._draining:
                self._draining_since = None
                self._draining_reason = None
            if self._entry and self._entry.get("currentOperation", {}).get("id") == op_id:
                self._entry["currentOperation"] = None
            self._persist()

    def current_operation(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return dict(self._entry.get("currentOperation")) if self._entry and self._entry.get("currentOperation") else None

    def entry_owned_by(self, conn: Any) -> bool:
        with self._lock:
            return bool(self._entry and self._entry.get("ownerConnId") == getattr(conn, "id", None))

    def owner_token_epoch(self) -> Optional[Tuple[str, int]]:
        with self._lock:
            if not self._entry:
                return None
            return self._entry["lockToken"], int(self._entry["epoch"])

    def release_by_conn(self, conn_id: str, reason: str = "client_disconnected") -> None:
        ops: List[Operation] = []
        with self._lock:
            if not self._entry or self._entry.get("ownerConnId") != conn_id:
                ops = [op for op in self._inflight.values() if op.conn_id == conn_id]
                for op in ops:
                    self._draining[op.id] = op
                if ops and self._draining_since is None:
                    self._draining_since = _now_ms()
                if ops:
                    self._draining_reason = reason
                self._persist()
            else:
                _, ops = self._release_locked(reason)
        if ops:
            self._notify_aborts(ops, reason, "LOCK_EXPIRED")

    def expire_if_needed(self) -> bool:
        ops: List[Operation] = []
        with self._lock:
            if not self._entry:
                return False
            reason = "expired" if time.time() >= self._entry["expiresAt"] else None
            if reason is None:
                return False
            _, ops = self._release_locked(reason)
        if ops:
            self._notify_aborts(ops, reason, "LOCK_EXPIRED")
        return True

    def force_recover(self, reason: str) -> Dict[str, Any]:
        with self._lock:
            _, ops = self._release_locked("force_recover:" + reason) if self._entry else (None, [])
            ops += self._drop_inflight_locked(lambda op: True)
            self._draining.clear()
            self._draining_since = None
            self._draining_reason = None
            self._persist()
        if ops:
            self._notify_aborts(ops, reason, "LOCK_EXPIRED")
        return self._owner_view(False)


RUNTIME_STATE_PATTERNS = (
    re.compile(r"^seat-stream-state(?:-[A-Za-z0-9_.-]+)?\.json$"),
    re.compile(r"^seat-floatview-state(?:-[A-Za-z0-9_.-]+)?\.json$"),
    re.compile(r"^seat-stream(?:-[A-Za-z0-9_.-]+)?\.stop$"),
    re.compile(r"^seat-floatview(?:-[A-Za-z0-9_.-]+)?\.stop$"),
)


def is_runtime_state_basename(name: str) -> bool:
    return any(pattern.fullmatch(name) for pattern in RUNTIME_STATE_PATTERNS)


class ManifestManager:
    def __init__(self, path: str, state_dir: str, channel: str, log: FileLogger) -> None:
        self.path = path
        self.primary_db_path = os.path.splitext(path)[0] + ".sqlite3"
        self.db_path = self.primary_db_path
        self.backup_path = os.path.splitext(path)[0] + "-backup.sqlite3"
        self.restore_marker_path = self.primary_db_path + ".restore-source.json"
        if os.path.exists(self.restore_marker_path):
            try:
                marker = _load_json_strict(self.restore_marker_path)
                active_path = str(marker.get("activePath") or "")
                if active_path and os.path.exists(active_path):
                    self.db_path = active_path
            except Exception:
                pass
        self.audit_path = os.path.splitext(path)[0] + "-audit.jsonl"
        self.state_dir = os.path.abspath(state_dir)
        self.channel = channel
        self.log = log
        self._lock = threading.RLock()
        self._manifest: Optional[Dict[str, Any]] = None
        self._load_diagnostic: Optional[Dict[str, Any]] = None
        self.backup_retention = 5

    @property
    def load_diagnostic(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return json.loads(json.dumps(self._load_diagnostic)) if self._load_diagnostic else None

    def _integrity_check(self, path: str) -> Dict[str, Any]:
        result: Dict[str, Any] = {"path": path, "exists": os.path.exists(path)}
        if not result["exists"]:
            return result
        try:
            conn = sqlite3.connect(path, timeout=5.0)
            try:
                result["journalMode"] = str(conn.execute("PRAGMA journal_mode").fetchone()[0])
                result["integrity"] = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
            finally:
                conn.close()
        except Exception as exc:
            result["error"] = str(exc)
        return result

    def _write_audit(self, event: Dict[str, Any]) -> None:
        try:
            parent = os.path.dirname(self.audit_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.audit_path, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except Exception as exc:
            self.log.info(f"manifest audit log write failed: {exc}")

    def _create_backup(self, generation: int) -> None:
        tmp = f"{self.backup_path}.tmp-{os.getpid()}-{threading.get_ident()}"
        archive_path = os.path.splitext(self.backup_path)[0] + f"-{int(generation)}.sqlite3"
        archive_tmp = f"{archive_path}.tmp-{os.getpid()}-{threading.get_ident()}"
        try:
            source = sqlite3.connect(self.db_path, timeout=10.0)
            destination = sqlite3.connect(tmp)
            try:
                source.backup(destination)
                destination.commit()
            finally:
                destination.close()
                source.close()
            os.replace(tmp, self.backup_path)
            shutil.copy2(self.backup_path, archive_tmp)
            os.replace(archive_tmp, archive_path)
            meta = {"generation": generation, "createdAt": _now_ms(), "source": self.db_path}
            _atomic_write_json(self.backup_path + ".meta.json", meta)
            _atomic_write_json(archive_path + ".meta.json", meta)
            archives = sorted(
                glob.glob(os.path.splitext(self.backup_path)[0] + "-*.sqlite3"),
                key=lambda p: os.path.getmtime(p),
                reverse=True,
            )
            for stale in archives[self.backup_retention :]:
                _remove_file(stale)
                _remove_file(stale + ".meta.json")
        except Exception as exc:
            self.log.info(f"manifest backup failed generation={generation}: {exc}")
            _remove_file(tmp)
            _remove_file(archive_tmp)

    def list_backups(self) -> List[Dict[str, Any]]:
        paths = [self.backup_path] + sorted(glob.glob(os.path.splitext(self.backup_path)[0] + "-*.sqlite3"))
        result: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for path in paths:
            path = os.path.abspath(path)
            if path in seen or not os.path.exists(path):
                continue
            seen.add(path)
            item = self._integrity_check(path)
            item["latest"] = path == os.path.abspath(self.backup_path)
            item["size"] = os.path.getsize(path)
            item["modifiedAt"] = int(os.path.getmtime(path) * 1000)
            name = os.path.basename(path)
            match = re.search(r"-(\d+)\.sqlite3$", name)
            item["generation"] = int(match.group(1)) if match else None
            result.append(item)
        result.sort(key=lambda x: x.get("modifiedAt", 0), reverse=True)
        return result

    def query_audit(
        self,
        *,
        after: Optional[int] = None,
        limit: int = 100,
        run_id: Optional[str] = None,
        state: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit or 100), 1000))
        if not os.path.exists(self.audit_path):
            return []
        events: List[Dict[str, Any]] = []
        try:
            with open(self.audit_path, "r", encoding="utf-8") as f:
                for line in f:
                    try:
                        event = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if after is not None and int(event.get("at") or 0) <= int(after):
                        continue
                    if run_id and event.get("runId") != run_id:
                        continue
                    if state and event.get("toState") != state:
                        continue
                    events.append(event)
        except OSError as exc:
            self.log.info(f"manifest audit query failed: {exc}")
            return []
        return events[-limit:]

    def _sqlite_connect(self) -> sqlite3.Connection:
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS manifest_state ("
            "id INTEGER PRIMARY KEY CHECK (id = 1), generation INTEGER NOT NULL, "
            "payload TEXT NOT NULL, updated_at INTEGER NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS manifest_transitions ("
            "generation INTEGER PRIMARY KEY, state TEXT NOT NULL, payload TEXT NOT NULL, at INTEGER NOT NULL)"
        )
        return conn

    def _sqlite_load(self) -> Tuple[Optional[Dict[str, Any]], Optional[str], bool]:
        if not os.path.exists(self.db_path):
            return None, None, False
        try:
            conn = self._sqlite_connect()
            try:
                row = conn.execute("SELECT payload FROM manifest_state WHERE id = 1").fetchone()
            finally:
                conn.close()
            if row is None:
                self._load_diagnostic = {
                    "kind": "sqlite_missing_snapshot",
                    "database": self._integrity_check(self.db_path),
                    "backup": self._integrity_check(self.backup_path),
                    "backups": self.list_backups(),
                }
                return None, "manifest database has no committed snapshot", True
            obj = json.loads(str(row[0]))
            if not isinstance(obj, dict):
                raise ValueError("manifest database payload is not an object")
            return obj, None, True
        except Exception as exc:
            self.log.info(f"manifest sqlite corrupt: {exc}")
            self._load_diagnostic = {
                "kind": "sqlite_corrupt",
                "error": str(exc),
                "database": self._integrity_check(self.db_path),
                "backup": self._integrity_check(self.backup_path),
                "backups": self.list_backups(),
                "auditPath": self.audit_path,
            }
            return None, str(exc), True

    def _sqlite_save(self, transition: Optional[Dict[str, Any]] = None) -> int:
        if self._manifest is None:
            return 0
        payload = json.dumps(self._manifest, ensure_ascii=False, separators=(",", ":"))
        conn = self._sqlite_connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT generation FROM manifest_state WHERE id = 1").fetchone()
            generation = int(row[0]) + 1 if row else 1
            conn.execute(
                "INSERT INTO manifest_state(id, generation, payload, updated_at) VALUES(1, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET generation=excluded.generation, "
                "payload=excluded.payload, updated_at=excluded.updated_at",
                (generation, payload, _now_ms()),
            )
            if transition is not None:
                conn.execute(
                    "INSERT INTO manifest_transitions(generation, state, payload, at) VALUES(?, ?, ?, ?)",
                    (generation, str(transition.get("state") or ""), payload, int(transition.get("at") or _now_ms())),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        self._create_backup(generation)
        return generation

    @property
    def manifest(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return json.loads(json.dumps(self._manifest)) if self._manifest is not None else None

    @property
    def state(self) -> Optional[str]:
        with self._lock:
            return self._manifest.get("state") if self._manifest else None

    @property
    def run_id(self) -> Optional[str]:
        with self._lock:
            return self._manifest.get("runId") if self._manifest else None

    def load_for_startup(self) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        with self._lock:
            self._load_diagnostic = None
            sqlite_obj, sqlite_error, sqlite_exists = self._sqlite_load()
            if sqlite_exists:
                if sqlite_error:
                    return None, "corrupt"
                self._manifest = sqlite_obj
                return (json.loads(json.dumps(sqlite_obj)) if sqlite_obj is not None else None), None
            try:
                obj = _load_json_strict(self.path)
            except Exception as exc:
                self.log.info(f"manifest corrupt: {exc}")
                self._load_diagnostic = {
                    "kind": "json_corrupt",
                    "error": str(exc),
                    "jsonPath": self.path,
                    "backup": self._integrity_check(self.backup_path),
                    "auditPath": self.audit_path,
                }
                return None, "corrupt"
            self._manifest = obj
            if obj is not None:
                try:
                    self._sqlite_save()
                except Exception as exc:
                    self.log.info(f"manifest sqlite migration failed: {exc}")
            return (json.loads(json.dumps(obj)) if obj is not None else None), None

    def adopt_loaded(self) -> None:
        with self._lock:
            if self._manifest is None:
                obj, error = self.load_for_startup()
                if error:
                    self._manifest = None
                else:
                    self._manifest = obj

    def save(self) -> None:
        with self._lock:
            if self._manifest is None:
                return
            self._manifest["lastTransitionAt"] = _now_ms()
            self._sqlite_save()
            try:
                _atomic_write_json(self.path, self._manifest)
            except Exception as exc:
                self.log.info(f"manifest JSON mirror write failed: {exc}")

    def new_run(self, owner_agent_id: str = "daemon", owner_name: str = "cu-seat-daemon") -> Dict[str, Any]:
        with self._lock:
            now = _now_ms()
            self._manifest = {
                "version": 1,
                "runId": "run_" + uuid.uuid4().hex[:16],
                "channel": self.channel,
                "ownerAgentId": owner_agent_id,
                "ownerName": owner_name,
                "createdAt": now,
                "lastTransitionAt": now,
                "state": "RUNNING",
                "sessionId": None,
                "managedProcesses": [],
                "managedPaths": [],
                "transitions": [{"state": "RUNNING", "at": now, "note": "daemon_started"}],
                "lastError": None,
            }
            generation = self._sqlite_save({"state": "RUNNING", "at": now})
            self._write_audit({
                "at": now,
                "channel": self.channel,
                "runId": self._manifest["runId"],
                "fromState": None,
                "toState": "RUNNING",
                "note": "daemon_started",
                "generation": generation,
            })
            try:
                _atomic_write_json(self.path, self._manifest)
            except Exception as exc:
                self.log.info(f"manifest JSON mirror write failed: {exc}")
            return json.loads(json.dumps(self._manifest))

    def transition(self, state: str, note: str = "", last_error: Any = None) -> Optional[Dict[str, Any]]:
        with self._lock:
            if self._manifest is None:
                return None
            previous_state = self._manifest.get("state")
            now = _now_ms()
            self._manifest["state"] = state
            self._manifest["lastTransitionAt"] = now
            if last_error is not None:
                self._manifest["lastError"] = last_error
            self._manifest.setdefault("transitions", []).append({"state": state, "at": now, "note": note})
            self._manifest["transitions"] = self._manifest["transitions"][-100:]
            self._manifest["lastTransitionAt"] = now
            generation = self._sqlite_save({"state": state, "at": now})
            self._write_audit({
                "at": now,
                "channel": self.channel,
                "runId": self._manifest.get("runId"),
                "fromState": previous_state,
                "toState": state,
                "note": note,
                "generation": generation,
                "lastError": last_error,
            })
            try:
                _atomic_write_json(self.path, self._manifest)
            except Exception as exc:
                self.log.info(f"manifest JSON mirror write failed: {exc}")
            return json.loads(json.dumps(self._manifest))

    def archive_recovered(self) -> None:
        with self._lock:
            if self._manifest is None:
                return
            run_id = self._manifest.get("runId") or "unknown"
            target = os.path.join(self.state_dir, f"managed-run-recovered-{run_id}.json")
            try:
                _atomic_write_json(target, self._manifest)
            except Exception as exc:
                self.log.info(f"archive recovered manifest failed: {exc}")

    def restore_backup(self, generation: Optional[int] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        with self._lock:
            target = self.backup_path
            if generation is not None:
                target = os.path.splitext(self.backup_path)[0] + f"-{int(generation)}.sqlite3"
            backup_check = self._integrity_check(target)
            if not backup_check.get("exists"):
                return None, "manifest backup does not exist"
            if backup_check.get("integrity") != "ok":
                return None, f"manifest backup failed integrity check: {backup_check}"
            tmp = f"{self.db_path}.restore-{os.getpid()}-{threading.get_ident()}"
            try:
                shutil.copy2(target, tmp)
                for sidecar in (self.db_path + "-wal", self.db_path + "-shm"):
                    try:
                        if os.path.exists(sidecar):
                            os.remove(sidecar)
                    except OSError:
                        pass
                replaced = False
                last_replace_error: Optional[Exception] = None
                for _ in range(12):
                    try:
                        os.replace(tmp, self.primary_db_path)
                        replaced = True
                        break
                    except OSError as exc:
                        last_replace_error = exc
                        time.sleep(0.1)
                if replaced:
                    self.db_path = self.primary_db_path
                    _remove_file(self.restore_marker_path)
                else:
                    recovered_path = self.primary_db_path + ".recovered"
                    shutil.copy2(target, recovered_path)
                    _atomic_write_json(
                        self.restore_marker_path,
                        {"activePath": recovered_path, "restoredAt": _now_ms(), "reason": "primary_replace_failed"},
                    )
                    self.db_path = recovered_path
                    _remove_file(tmp)
                obj, error, exists = self._sqlite_load()
                if error or obj is None:
                    return None, error or "restored manifest has no snapshot"
                self._manifest = obj
                self._load_diagnostic = {
                    "kind": "sqlite_restored_from_backup",
                    "database": self._integrity_check(self.db_path),
                    "backup": backup_check,
                }
                return json.loads(json.dumps(obj)), None
            except Exception as exc:
                try:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                except OSError:
                    pass
                return None, str(exc)

    def update(self, fn: Callable[[Dict[str, Any]], None]) -> None:
        with self._lock:
            if self._manifest is None:
                return
            fn(self._manifest)
            self.save()

    def set_session(self, session_id: Optional[int]) -> None:
        def apply(m: Dict[str, Any]) -> None:
            m["sessionId"] = int(session_id) if session_id is not None else None
        self.update(apply)

    def register_process(self, role: str, pid: int, executable_hint: str = "") -> Optional[Dict[str, Any]]:
        info = _get_process_info(int(pid or 0))
        if not info.get("alive"):
            return None
        now = _now_ms()
        entry = {
            "role": role,
            "pid": int(pid),
            "startTimeMs": info.get("startTimeMs"),
            "executable": info.get("executable") or (os.path.abspath(executable_hint) if executable_hint else ""),
            "sessionId": info.get("sessionId"),
            "userSid": info.get("userSid"),
            "addedAt": now,
        }
        with self._lock:
            if self._manifest is None:
                return None
            procs = self._manifest.setdefault("managedProcesses", [])
            kept = []
            for p in procs:
                if p.get("role") == role and (p.get("pid") == entry["pid"] or not _pid_alive(p.get("pid", 0))):
                    continue
                kept.append(p)
            kept.append(entry)
            self._manifest["managedProcesses"] = kept
            self.save()
        return entry

    def unregister_process(self, role: Optional[str] = None, pid: Optional[int] = None) -> None:
        def apply(m: Dict[str, Any]) -> None:
            kept = []
            for p in m.get("managedProcesses", []):
                if role is not None and p.get("role") != role:
                    kept.append(p)
                elif pid is not None and int(p.get("pid") or 0) != int(pid):
                    kept.append(p)
                elif role is None and pid is None:
                    continue
            m["managedProcesses"] = kept
        self.update(apply)

    def register_path(self, path: str, kind: str) -> None:
        path = os.path.abspath(path)
        with self._lock:
            if self._manifest is None:
                return
            paths = self._manifest.setdefault("managedPaths", [])
            if any(os.path.normcase(os.path.abspath(p.get("path") or "")) == os.path.normcase(path) for p in paths):
                return
            paths.append({"path": path, "kind": kind, "addedAt": _now_ms()})
            self.save()

    def create_managed_dir(self, name: str) -> str:
        with self._lock:
            if self._manifest is None:
                raise RuntimeError("manifest not initialized")
            run_id = self._manifest["runId"]
        base = os.path.join(self.state_dir, "runs", run_id, re.sub(r"[^A-Za-z0-9_.-]", "_", name or "tmp"))
        os.makedirs(base, exist_ok=True)
        marker = os.path.join(base, ".cu-managed-run")
        with open(marker, "w", encoding="utf-8", newline="\n") as f:
            f.write(run_id)
        self.register_path(base, "run-dir")
        return base

    def verify_process_entry(self, entry: Dict[str, Any]) -> Tuple[str, Optional[Dict[str, Any]], str]:
        pid = int(entry.get("pid") or 0)
        info = _get_process_info(pid)
        if not info.get("alive"):
            return "gone", info, "process_gone"
        if info.get("queryError"):
            return "uncertain", info, "query_failed:" + str(info.get("queryError"))
        if entry.get("startTimeMs") is None or info.get("startTimeMs") is None:
            return "uncertain", info, "missing_start_time"
        if abs(int(entry["startTimeMs"]) - int(info["startTimeMs"])) > 2:
            return "uncertain", info, "start_time_mismatch"
        expected_exe = entry.get("executable") or ""
        actual_exe = info.get("executable") or ""
        if expected_exe and actual_exe:
            if os.path.normcase(os.path.abspath(expected_exe)) != os.path.normcase(os.path.abspath(actual_exe)):
                return "uncertain", info, "executable_mismatch"
        elif not actual_exe:
            return "uncertain", info, "executable_unknown"
        if entry.get("sessionId") is not None and info.get("sessionId") is not None:
            if int(entry["sessionId"]) != int(info["sessionId"]):
                return "uncertain", info, "session_mismatch"
        if entry.get("userSid") and info.get("userSid") and entry["userSid"] != info["userSid"]:
            return "uncertain", info, "user_mismatch"
        return "owned", info, "verified"

    def verify_path_entry(self, entry: Dict[str, Any]) -> Tuple[str, str]:
        path = os.path.abspath(entry.get("path") or "")
        if not path:
            return "uncertain", "empty_path"
        if not os.path.exists(path) and not os.path.islink(path):
            return "gone", "missing"
        if os.path.islink(path):
            return "uncertain", "symlink"
        real_state = os.path.realpath(self.state_dir)
        real_path = os.path.realpath(path)
        kind = entry.get("kind") or ""
        try:
            common = os.path.commonpath([os.path.normcase(real_state), os.path.normcase(real_path)])
        except ValueError:
            common = ""
        inside_state = common == os.path.normcase(real_state)
        if os.path.isfile(path):
            if inside_state and is_runtime_state_basename(os.path.basename(path)):
                return "owned", "runtime_state_file"
            return "uncertain", "file_not_owned"
        if os.path.isdir(path):
            marker = os.path.join(path, ".cu-managed-run")
            run_id = self.run_id
            if os.path.isfile(marker):
                try:
                    with open(marker, "r", encoding="utf-8") as f:
                        marker_id = f.read().strip()
                    if run_id and marker_id == run_id:
                        return "owned", "marker_match"
                except OSError as exc:
                    return "uncertain", "marker_read_failed:" + str(exc)
            if inside_state and kind == "run-dir":
                return "uncertain", "missing_marker"
            return "uncertain", "dir_not_owned"
        return "uncertain", "unknown_path_type"

    def cleanup_paths(self) -> Dict[str, Any]:
        steps: List[Dict[str, Any]] = []
        ok = True
        with self._lock:
            entries = list((self._manifest or {}).get("managedPaths", []))
        for entry in entries:
            path = entry.get("path") or ""
            status, reason = self.verify_path_entry(entry)
            if status == "gone":
                steps.append({"path": path, "status": "gone"})
                continue
            if status != "owned":
                ok = False
                steps.append({"path": path, "status": "skipped", "reason": reason})
                continue
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path)
                else:
                    os.remove(path)
                steps.append({"path": path, "status": "removed"})
            except OSError as exc:
                ok = False
                steps.append({"path": path, "status": "failed", "reason": str(exc)})
        return {"ok": ok, "steps": steps}


class EventDispatcher:
    def __init__(self, stream_state_file: str, log: FileLogger) -> None:
        self._state_file = stream_state_file
        self._log = log
        self._queue: "queue.Queue[Optional[Tuple[str, float, float, str]]]" = queue.Queue(maxsize=512)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="cu-event-sender", daemon=True)
        self._thread.start()
        self._cached_port: Optional[int] = None
        self._cached_token: str = ""
        self._cached_at: float = 0.0

    def _endpoint(self, force_refresh: bool = False) -> Optional[Tuple[int, str]]:
        now = time.monotonic()
        if not force_refresh and self._cached_port and (now - self._cached_at < 2.0):
            return self._cached_port, self._cached_token
        info = _read_json_file(self._state_file)
        if not info:
            self._cached_port = None
            self._cached_token = ""
            self._cached_at = now
            return None
        port = info.get("port")
        if not isinstance(port, int) or port <= 0:
            self._cached_port = None
            return None
        self._cached_port = port
        self._cached_token = str(info.get("token") or "")
        self._cached_at = now
        return port, self._cached_token

    def send(self, kind: str, x: float, y: float, label: str = "") -> None:
        if self._stop.is_set():
            return
        try:
            self._queue.put_nowait((kind, float(x), float(y), label or ""))
        except queue.Full:
            self._log.info("event queue full; dropped event")

    def flush(self, timeout: float = 1.5) -> None:
        deadline = time.monotonic() + timeout
        while not self._queue.empty() and time.monotonic() < deadline:
            time.sleep(0.02)

    def close(self, timeout: float = 1.5) -> None:
        self.flush(timeout=timeout)
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout=timeout)

    def _post_once(self, port: int, token: str, payload: bytes) -> bool:
        url = f"http://127.0.0.1:{port}/api/event"
        if token:
            url += f"?token={token}"
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json; charset=utf-8"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=0.9) as resp:
            return resp.status == 200

    def _loop(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                break
            kind, x, y, label = item
            payload = json.dumps({"kind": kind, "x": x, "y": y, "label": label}, ensure_ascii=False).encode("utf-8")
            ep = self._endpoint(False) or self._endpoint(True)
            if not ep:
                continue
            try:
                self._post_once(ep[0], ep[1], payload)
            except Exception:
                ep2 = self._endpoint(True)
                if ep2 and ep2 != ep:
                    try:
                        self._post_once(ep2[0], ep2[1], payload)
                    except Exception:
                        pass


@dataclass
class PendingRequest:
    uid: str
    conn_id: Optional[str]
    orig_id: Any
    method: str
    name: str
    kind: str
    meta: Dict[str, Any] = field(default_factory=dict)
    queue_obj: Optional["queue.Queue[Optional[Dict[str, Any]]]"] = None
    created_at: float = field(default_factory=time.monotonic)
    gen: int = 0


class UpstreamManager:
    def __init__(self, daemon: "SeatDaemon", cmd: Optional[List[str]] = None) -> None:
        self.daemon = daemon
        self.cmd = list(cmd) if cmd else [daemon.anode_exe, "--channel", daemon.channel, "mcp"]
        self._proc: Optional[subprocess.Popen] = None
        self._reader: Optional[threading.Thread] = None
        self._stderr: Optional[threading.Thread] = None
        self._write_lock = threading.RLock()
        self._pending_lock = threading.RLock()
        self._pending: Dict[str, PendingRequest] = {}
        self._seq = 0
        self._gen = 0
        self._stopping = False
        self._started_once = False

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> bool:
        if self.is_running():
            return True
        self._stopping = False
        try:
            env = dict(os.environ)
            env["ANODE_CHANNEL"] = self.daemon.channel
            creation_flags = 0x08000000 if os.name == "nt" else 0
            self._proc = subprocess.Popen(
                self.cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=creation_flags,
            )
            if not self.daemon._assign_managed_process(self._proc.pid):
                self.daemon.log.info(f"refusing unmanaged upstream anode mcp pid={self._proc.pid}")
                self._proc.terminate()
                self._proc.wait(timeout=3.0)
                self._proc = None
                return False
        except Exception as exc:
            self.daemon.log.info(f"failed to start upstream anode mcp: {exc}")
            self._proc = None
            return False
        self._started_once = True
        self._gen += 1
        self._reader = threading.Thread(
            target=self._reader_loop,
            args=(self._proc, self._gen),
            name="cu-upstream-reader",
            daemon=True,
        )
        self._stderr = threading.Thread(target=self._stderr_loop, name="cu-upstream-stderr", daemon=True)
        self._reader.start()
        self._stderr.start()
        self.daemon.log.info(f"started upstream anode mcp pid={self._proc.pid} channel={self.daemon.channel}")
        self.daemon.on_upstream_started(self._proc.pid)
        return True

    def _write_locked(self, msg: Dict[str, Any]) -> bool:
        if not self._proc or not self._proc.stdin:
            return False
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                self._proc.stdin.write(data)
                self._proc.stdin.flush()
                return True
            except Exception as exc:
                self.daemon.log.info(f"upstream write failed: {exc}")
                return False

    def send_notification(self, msg: Dict[str, Any]) -> bool:
        return self._write_locked(msg)

    def send_request(
        self, conn: Any, msg: Dict[str, Any], kind: str = "default", meta: Optional[Dict[str, Any]] = None
    ) -> Optional[PendingRequest]:
        if not self.is_running():
            return None
        with self._pending_lock:
            self._seq += 1
            uid = f"__cu_{self._seq}__"
            pending = PendingRequest(
                uid=uid,
                conn_id=getattr(conn, "id", None) if conn is not None else None,
                orig_id=msg.get("id"),
                method=str(msg.get("method") or ""),
                name=str((msg.get("params") or {}).get("name") or ""),
                kind=kind,
                meta=meta or {},
                gen=self._gen,
            )
            self._pending[uid] = pending
        forwarded = dict(msg)
        forwarded["id"] = uid
        if not self._write_locked(forwarded):
            with self._pending_lock:
                self._pending.pop(uid, None)
            return None
        return pending

    def call_sync(self, method: str, params: Optional[Dict[str, Any]], timeout: float = 25.0) -> Optional[Dict[str, Any]]:
        if not self.is_running():
            return None
        q: "queue.Queue[Optional[Dict[str, Any]]]" = queue.Queue(maxsize=1)
        with self._pending_lock:
            self._seq += 1
            uid = f"__cu_{self._seq}__"
            pending = PendingRequest(
                uid=uid,
                conn_id=None,
                orig_id=None,
                method=method,
                name="",
                kind="internal",
                queue_obj=q,
                gen=self._gen,
            )
            self._pending[uid] = pending
        req: Dict[str, Any] = {"jsonrpc": "2.0", "id": uid, "method": method}
        if params is not None:
            req["params"] = params
        if not self._write_locked(req):
            with self._pending_lock:
                self._pending.pop(uid, None)
            return None
        try:
            return q.get(timeout=timeout)
        except queue.Empty:
            with self._pending_lock:
                self._pending.pop(uid, None)
            return None

    def _reader_loop(self, proc: subprocess.Popen, gen: int) -> None:
        if not proc or not proc.stdout:
            return
        try:
            for raw in proc.stdout:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception as exc:
                    self.daemon.log.info(f"invalid json from upstream: {exc}")
                    continue
                msg_id = msg.get("id")
                pending: Optional[PendingRequest] = None
                if msg_id is not None:
                    with self._pending_lock:
                        pending = self._pending.pop(str(msg_id), None)
                if pending is not None:
                    if pending.kind == "internal":
                        if pending.queue_obj is not None:
                            pending.queue_obj.put(msg)
                    else:
                        self.daemon.on_upstream_response(pending, msg)
                elif "method" in msg:
                    self.daemon.broadcast_mcp(msg)
                else:
                    self.daemon.log.info(f"unmatched upstream response id={msg_id}")
        finally:
            self._on_exit(proc, gen)

    def _stderr_loop(self) -> None:
        proc = self._proc
        if not proc or not proc.stderr:
            return
        try:
            for raw in proc.stderr:
                txt = raw.decode("utf-8", errors="replace").strip()
                if txt:
                    self.daemon.log.info(f"upstream stderr: {txt}")
        except Exception:
            pass

    def _on_exit(self, proc: Optional[subprocess.Popen] = None, gen: Optional[int] = None) -> None:
        if proc is None:
            proc = self._proc
        rc = None
        if proc is not None:
            try:
                rc = proc.wait(timeout=1.0)
            except Exception:
                rc = proc.poll()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
        is_current = proc is not None and self._proc is proc
        if is_current:
            self._proc = None
        with self._pending_lock:
            if gen is None:
                pending = list(self._pending.values())
                self._pending.clear()
            else:
                pending = [p for p in self._pending.values() if p.gen == gen]
                for p in pending:
                    self._pending.pop(p.uid, None)
        for p in pending:
            if p.kind == "internal":
                if p.queue_obj is not None:
                    p.queue_obj.put(None)
            else:
                self.daemon.on_upstream_failure(p)
        if is_current and not self._stopping:
            self.daemon.log.info(f"upstream anode mcp exited rc={rc}")
            try:
                self.daemon.on_upstream_exit(rc)
            except Exception as exc:
                self.daemon.log.info(f"on_upstream_exit failed: {exc}")

    def cancel_pending(self, uid: str, reason: str, notify: bool = True) -> Optional[PendingRequest]:
        with self._pending_lock:
            p = self._pending.pop(uid, None)
        if p is None:
            return None
        if notify:
            self._write_locked({
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": uid, "reason": reason},
            })
        return p

    def abort_operation(self, op_id: str, reason: str, code: str) -> None:
        matches: List[PendingRequest] = []
        with self._pending_lock:
            for p in self._pending.values():
                if p.meta.get("op_id") == op_id:
                    matches.append(p)
        for p in matches:
            if p.meta.get("cancelRequested"):
                continue
            p.meta["cancelRequested"] = True
            p.meta["cancelResponseSent"] = True
            self._write_locked({
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": p.uid, "reason": reason},
            })
            self.daemon.on_reset_pending(p, code=code, message=reason)

    def abort_for_conn(self, conn_id: str, reason: str = "client disconnected") -> None:
        matches: List[PendingRequest] = []
        with self._pending_lock:
            for p in self._pending.values():
                if p.conn_id == conn_id:
                    matches.append(p)
        for p in matches:
            if p.meta.get("cancelRequested"):
                continue
            p.meta["cancelRequested"] = True
            self._write_locked({
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": p.uid, "reason": reason},
            })

    def stop(self) -> Dict[str, Any]:
        self._stopping = True
        proc = self._proc
        if not proc:
            self.daemon.manifest.unregister_process(role="anode-mcp")
            return {"ok": True, "stopped": False}
        pid = int(proc.pid)
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except Exception:
                    pass
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
        self._proc = None
        self.daemon.manifest.unregister_process(role="anode-mcp")
        exit_code = proc.poll()
        return {
            "ok": exit_code is not None,
            "stopped": True,
            "pid": pid,
            "exitCode": exit_code,
        }


class ClientConn:
    def __init__(self, conn_id: str, sock: socket.socket, addr: Any) -> None:
        self.id = conn_id
        self.sock = sock
        self.addr = addr
        self.agent_id = ""
        self.agent_name = ""
        self.client_id = ""
        self.pid = 0
        self.write_lock = threading.Lock()
        self.closed = False
        self.initialized = False


class SeatDaemon:
    def __init__(
        self,
        args: argparse.Namespace,
        *,
        upstream_cmd: Optional[List[str]] = None,
        status_provider: Optional[Callable[[], Optional[Dict[str, Any]]]] = None,
        enable_health_monitor: bool = True,
    ) -> None:
        self.args = args
        self.channel = str(getattr(args, "channel", "main") or "main")
        self.state_dir = os.path.abspath(getattr(args, "state_dir", DEFAULT_STATE_DIR))
        self.anode_exe = os.path.abspath(getattr(args, "anode_exe", DEFAULT_ANODE_EXE))
        self.stream_port = int(getattr(args, "stream_port", 18920))
        self.stream_fps = int(getattr(args, "stream_fps", 8))
        self.stream_quality = int(getattr(args, "stream_quality", 75))
        self.stream_max_width = int(getattr(args, "stream_max_width", 1280))
        self.enable_stream = not bool(getattr(args, "no_stream", False))
        self.enable_float_view = not bool(getattr(args, "no_float_view", False))
        self.redact_type = bool(getattr(args, "redact_type", False))
        self.enable_health_monitor = enable_health_monitor
        self.upstream_cmd = upstream_cmd
        self._status_provider = status_provider
        self.paths = build_paths(self.state_dir, self.channel)
        self.log = FileLogger(
            self.paths["daemon_log"], to_stderr=bool(getattr(args, "log_stderr", False))
        )
        self.started_at = _now_ms()
        self.manifest = ManifestManager(
            self.paths["manifest"], self.state_dir, self.channel, self.log
        )
        self.lock_manager = DesktopLockManager(
            self.paths["lock_state"],
            self.channel,
            self.log,
            on_abort=self._on_lock_abort,
        )
        self.events = EventDispatcher(self.paths["stream_state"], self.log)
        self.upstream = UpstreamManager(self, cmd=upstream_cmd)
        self._cache_lock = threading.RLock()
        self._last_xy: Tuple[float, float] = (0.0, 0.0)
        self._has_xy = False
        self._windows: Dict[str, Dict[str, Any]] = {}
        self._snapshots: Dict[str, Tuple[float, Dict[str, Dict[str, Any]]]] = {}
        self._known_session: Optional[int] = None
        self._ensure_lock = threading.Lock()
        self._status_query_lock = threading.Lock()
        self._status_cache: Optional[Dict[str, Any]] = None
        self._status_cache_at = 0.0
        self._last_overall_state = "STOPPED"
        self._last_error: Optional[Dict[str, Any]] = None
        self._last_error_component: Optional[str] = None
        self._error_state: Optional[str] = None
        self._review_mode = False
        self._review_error: Optional[Dict[str, Any]] = None
        self._last_recovery: Optional[Dict[str, Any]] = None
        self._resetting = False
        self._starting = False
        self._credential_retry_lock = threading.RLock()
        self._credential_retry_cancel = threading.Event()
        self._credential_retry_state: Dict[str, Any] = self._empty_credential_retry_state()
        self._credential_retry_last_status: Optional[Dict[str, Any]] = None
        self._credential_retry_base_seconds = 3.0
        self._credential_retry_max_seconds = 30.0
        self._credential_retry_window_seconds = 170.0
        self._credential_retry_max_auth_failures = 1
        self._reset_lock = threading.Lock()
        self._reset_state: Dict[str, Any] = {"state": "IDLE", "steps": []}
        self._last_reset: Optional[Dict[str, Any]] = None
        self._stopping = threading.Event()
        self._shutdown_done = False
        self._shutdown_lock = threading.Lock()
        self._server_sock: Optional[socket.socket] = None
        self._server_port = 0
        self._ipc_token = secrets.token_urlsafe(24)
        self._connections: Dict[str, ClientConn] = {}
        self._connections_lock = threading.RLock()
        self._conn_seq = 0
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=24, thread_name_prefix="cu-daemon")
        self._single: Optional[SingleInstance] = None
        self._owns_instance = False
        self._health_thread: Optional[threading.Thread] = None
        self._float_was_alive = False
        self._float_identity_lock = threading.RLock()
        self._float_last_pid = 0
        self._float_last_start_time_ms: Optional[int] = None
        self._float_last_state: Optional[Dict[str, Any]] = None
        self._stream_was_alive = False
        self._tray_expected = self.enable_float_view
        self._last_float_restart = 0.0
        self._last_stream_restart = 0.0
        self._last_upstream_restart = 0.0
        self._upstream_restart_failures = 0
        self._upstream_disabled_logged = False
        self._last_component_check = 0.0
        self._last_status_write = 0.0
        self._startup_done = threading.Event()
        self._managed_job: Optional[ManagedProcessJob] = None

    @property
    def daemon_mutex_name(self) -> str:
        return "Local\\CuSeatDaemon_" + safe_channel(self.channel)

    def _run_id(self) -> Optional[str]:
        return self.manifest.run_id

    def _managed_job_name(self) -> str:
        run_id = self._run_id() or ("boot_" + uuid.uuid4().hex[:16])
        return "Local\\CuSeatRun_" + safe_channel(self.channel) + "_" + run_id

    def _ensure_managed_job(self) -> bool:
        if self._managed_job is not None and self._managed_job.available:
            return True
        job = ManagedProcessJob(self._managed_job_name(), self.log)
        if not job.available:
            return False
        self._managed_job = job
        return True

    def _assign_managed_process(self, pid: int) -> bool:
        if not self._ensure_managed_job():
            self.log.info(f"managed process job unavailable for pid={pid}")
            return False
        return bool(self._managed_job and self._managed_job.assign(int(pid)))

    def _close_managed_job(self) -> None:
        job = self._managed_job
        self._managed_job = None
        if job is not None:
            job.close()

    def _context_error(self, err: Dict[str, Any], state: Optional[str] = None) -> Dict[str, Any]:
        out = dict(err)
        if out.get("state") is None:
            out["state"] = state or self._last_overall_state
        if out.get("runId") is None:
            out["runId"] = self._run_id()
        if out.get("epoch") is None:
            st = self.lock_manager.status()
            out["epoch"] = st.get("epoch")
        return out

    def _guard_error(self, state: Optional[str] = None) -> Optional[Dict[str, Any]]:
        if self._review_mode or self.manifest.state == "NEEDS_REVIEW":
            return self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    state="NEEDS_REVIEW",
                    details=self._review_error,
                ),
                state="NEEDS_REVIEW",
            )
        if self._resetting:
            return self._context_error(make_error("DESKTOP_RESETTING", state="RESETTING"), state="RESETTING")
        return None

    def _require_lock(
        self, conn: Any, token: Optional[str], epoch: Any
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        err = self._guard_error()
        if err:
            return None, err
        entry, lerr = self.lock_manager.validate_for_operation(
            conn, token, epoch, state=self._last_overall_state
        )
        if lerr:
            return None, self._context_error(lerr)
        return entry, None

    @staticmethod
    def _tool_result(req_id: Any, payload: Dict[str, Any], is_error: Optional[bool] = None) -> Dict[str, Any]:
        if is_error is None:
            is_error = payload.get("ok") is False or ("code" in payload and payload.get("ok") is not True)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                "structuredContent": payload,
                "isError": bool(is_error),
            },
        }

    @staticmethod
    def _jsonrpc_error(req_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
        err: Dict[str, Any] = {"code": code, "message": message}
        if data is not None:
            err["data"] = data
        return {"jsonrpc": "2.0", "id": req_id, "error": err}

    def _audit_augment_tools(self, tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for raw in tools:
            if not isinstance(raw, dict):
                continue
            t = json.loads(json.dumps(raw))
            name = t.get("name")
            if name in DESKTOP_MUTATING_TOOLS or name == "seat_lease":
                schema = t.get("inputSchema")
                if not isinstance(schema, dict):
                    schema = {"type": "object", "properties": {}}
                    t["inputSchema"] = schema
                props = schema.setdefault("properties", {})
                if isinstance(props, dict):
                    props.setdefault(
                        "lockToken",
                        {"type": "string", "description": "Desktop lock token from cu_desktop_lock acquire"},
                    )
                    props.setdefault(
                        "epoch",
                        {"type": "integer", "description": "Desktop lock epoch from cu_desktop_lock acquire"},
                    )
            out.append(t)
        existing = {t.get("name") for t in out}
        for extra in CUSTOM_TOOLS:
            if extra["name"] not in existing:
                out.append(json.loads(json.dumps(extra)))
        return out

    @staticmethod
    def _empty_credential_retry_state() -> Dict[str, Any]:
        return {
            "active": False,
            "attempts": 0,
            "startedAt": None,
            "finishedAt": None,
            "lastAttemptAt": None,
            "nextAttemptAt": None,
            "anodeState": None,
            "credentialState": None,
            "credentialUser": None,
            "credentialRejected": False,
            "lastError": None,
            "stopRequested": False,
            "outcome": None,
        }

    @staticmethod
    def _credential_status_fields(st: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not isinstance(st, dict):
            return {
                "anodeState": None,
                "credentialState": None,
                "credentialUser": None,
                "credentialRejected": False,
                "lastError": None,
            }
        last_error = st.get("lastError")
        if last_error is not None and not isinstance(last_error, (str, int, float, bool, dict, list)):
            last_error = str(last_error)
        return {
            "anodeState": st.get("state"),
            "credentialState": st.get("credentialState"),
            "credentialUser": st.get("credentialUser"),
            "credentialRejected": bool(st.get("credentialRejected")),
            "lastError": last_error,
        }

    def _effective_credential_status(self, st: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if isinstance(st, dict):
            has_credential_fields = any(
                key in st
                for key in ("credentialState", "credentialUser", "credentialRejected", "lastError")
            )
            if has_credential_fields or str(st.get("state") or "").lower() not in ("stopped", ""):
                return st
        if self._credential_retry_last_status is not None:
            return self._credential_retry_last_status
        return st

    def _credential_retry_snapshot(self) -> Dict[str, Any]:
        with self._credential_retry_lock:
            return dict(self._credential_retry_state)

    def _update_credential_retry(self, **updates: Any) -> None:
        with self._credential_retry_lock:
            self._credential_retry_state.update(updates)

    def _saved_credential_retry_active(self) -> bool:
        with self._credential_retry_lock:
            return bool(self._credential_retry_state.get("active"))

    def _request_saved_credential_cancel(self, reason: str = "cancel_requested") -> bool:
        with self._credential_retry_lock:
            active = bool(self._credential_retry_state.get("active"))
            if active:
                self._credential_retry_cancel.set()
                self._credential_retry_state["stopRequested"] = True
                self._credential_retry_state["outcome"] = reason
            return active

    def _wait_saved_credential_retry_idle(self, timeout: float = 12.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if not self._saved_credential_retry_active():
                return True
            time.sleep(0.1)
        return not self._saved_credential_retry_active()

    def _query_anode_status(self, force: bool = False) -> Optional[Dict[str, Any]]:
        if self._status_provider is not None:
            try:
                st = self._status_provider()
                return st if isinstance(st, dict) else None
            except Exception as exc:
                self.log.info(f"status provider failed: {exc}")
                return None
        now = time.monotonic()
        if not force and self._status_cache is not None and now - self._status_cache_at < 0.7:
            return self._status_cache
        with self._status_query_lock:
            now = time.monotonic()
            if not force and self._status_cache is not None and now - self._status_cache_at < 0.7:
                return self._status_cache
            if not os.path.exists(self.anode_exe):
                self._status_cache = None
                return None
            creation_flags = 0x08000000 if os.name == "nt" else 0
            try:
                r = subprocess.run(
                    [self.anode_exe, "--channel", self.channel, "status", "--json"],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                    creationflags=creation_flags,
                )
                if not r.stdout.strip():
                    self._status_cache = None
                    return None
                obj = json.loads(r.stdout)
                if not isinstance(obj, dict):
                    self._status_cache = None
                    return None
                sess = obj.get("session")
                if isinstance(sess, int):
                    self._known_session = sess
                cur = (obj.get("seat") or {}).get("cursor") or {}
                if "x" in cur and "y" in cur:
                    with self._cache_lock:
                        self._last_xy = (float(cur["x"]), float(cur["y"]))
                        self._has_xy = True
                self._status_cache = obj
                self._status_cache_at = time.monotonic()
                return obj
            except Exception as exc:
                self.log.info(f"anode status query failed: {exc}")
                self._status_cache = None
                return None

    def _probe_stream(self, expected_session: Optional[int] = None) -> Dict[str, Any]:
        info = _read_json_file(self.paths["stream_state"])
        if not info:
            return {"alive": False, "reason": "no_state_file"}
        pid = int(info.get("pid") or 0)
        port = int(info.get("port") or 0)
        token = str(info.get("token") or "")
        if not port or not _pid_alive(pid):
            return {"alive": False, "reason": "process_dead", "pid": pid}
        url = f"http://127.0.0.1:{port}/api/state"
        if token:
            url += f"?token={token}"
        try:
            with urllib.request.urlopen(url, timeout=0.9) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception as exc:
            return {"alive": False, "reason": f"http_error:{exc}", "pid": pid, "port": port}
        sess = data.get("sessionId")
        if expected_session is not None and sess != expected_session:
            return {
                "alive": False,
                "reason": "session_mismatch",
                "code": "SESSION_MISMATCH",
                "pid": pid,
                "port": port,
                "sessionId": sess,
                "expectedSession": expected_session,
            }
        if data.get("hasCursor"):
            with self._cache_lock:
                self._last_xy = (float(data.get("cursorX", 0)), float(data.get("cursorY", 0)))
                self._has_xy = True
        return {
            "alive": True,
            "pid": pid,
            "port": port,
            "sessionId": sess,
            "source": data.get("source"),
            "fps": data.get("fps"),
            "capturedFrames": data.get("capturedFrames"),
            "eventSeq": data.get("eventSeq"),
            "cursorX": data.get("cursorX"),
            "cursorY": data.get("cursorY"),
            "url": info.get("url"),
            "compactUrl": info.get("compactUrl"),
            "bareUrl": info.get("bareUrl"),
        }

    @staticmethod
    def _float_view_payload(
        info: Optional[Dict[str, Any]],
        pid: int,
        alive: bool,
        **extra: Any,
    ) -> Dict[str, Any]:
        state = info or {}
        payload = {
            "alive": alive,
            "pid": pid,
            "hwnd": state.get("hwnd"),
            "visible": state.get("visible"),
            "pinned": state.get("pinned"),
            "webviewReady": state.get("webviewReady"),
            "leaseActive": state.get("leaseActive"),
            "ownerName": state.get("ownerName"),
            "showCount": state.get("showCount"),
            "hideCount": state.get("hideCount"),
            "x": state.get("x"),
            "y": state.get("y"),
            "width": state.get("width"),
            "height": state.get("height"),
            "lastError": state.get("lastError"),
        }
        payload.update(extra)
        return payload

    def _managed_float_view_process(self) -> Optional[Dict[str, Any]]:
        manifest = self.manifest.manifest or {}
        entries = [
            entry
            for entry in manifest.get("managedProcesses", [])
            if entry.get("role") == "seat-float-view"
        ]
        if not entries:
            return None
        return sorted(entries, key=lambda item: int(item.get("addedAt") or 0))[-1]

    def _verify_float_view_process(
        self,
        pid: int,
        expected_start_time_ms: Optional[int] = None,
    ) -> Tuple[bool, Optional[Dict[str, Any]], str]:
        info = _get_process_info(pid)
        if not info.get("alive"):
            return False, info, "process_dead"

        manifest_entry = self._managed_float_view_process()
        if manifest_entry and int(manifest_entry.get("pid") or 0) == int(pid):
            status, verified_info, reason = self.manifest.verify_process_entry(manifest_entry)
            if status == "owned":
                return True, verified_info or info, "manifest_verified"
            if status == "gone":
                return False, verified_info or info, "process_dead"
            return False, verified_info or info, reason

        executable = str(info.get("executable") or "")
        if executable:
            if os.path.basename(executable).lower() != "seatfloatview.exe":
                return False, info, "executable_mismatch"
        elif os.name == "nt":
            return False, info, "executable_unknown"

        actual_start = info.get("startTimeMs")
        if expected_start_time_ms is not None and actual_start is not None:
            if abs(int(expected_start_time_ms) - int(actual_start)) > 2:
                return False, info, "start_time_mismatch"
        return True, info, "process_verified"

    def _remember_float_view(
        self,
        pid: int,
        info: Dict[str, Any],
        process_info: Optional[Dict[str, Any]],
    ) -> None:
        with self._float_identity_lock:
            self._float_last_pid = int(pid)
            self._float_last_start_time_ms = (
                int(process_info["startTimeMs"])
                if process_info and process_info.get("startTimeMs") is not None
                else None
            )
            self._float_last_state = dict(info)

    def _probe_float_view(self) -> Dict[str, Any]:
        info = _read_json_file(self.paths["float_state"])
        invalid_reason = "no_state_file" if not os.path.exists(self.paths["float_state"]) else "invalid_state_file"
        if info:
            try:
                pid = int(info.get("pid") or 0)
            except (TypeError, ValueError):
                pid = 0
            if pid > 0:
                with self._float_identity_lock:
                    expected_start = self._float_last_start_time_ms if self._float_last_pid == pid else None
                alive, process_info, identity_reason = self._verify_float_view_process(pid, expected_start)
                if alive:
                    self._remember_float_view(pid, info, process_info)
                    return self._float_view_payload(
                        info,
                        pid,
                        True,
                        identityVerified=True,
                        identitySource=identity_reason,
                    )
                invalid_reason = identity_reason

        with self._float_identity_lock:
            cached_pid = int(self._float_last_pid or 0)
            cached_start = self._float_last_start_time_ms
            cached_state = dict(self._float_last_state or {})
        if cached_pid > 0:
            alive, process_info, identity_reason = self._verify_float_view_process(cached_pid, cached_start)
            if alive:
                self._remember_float_view(cached_pid, cached_state, process_info)
                return self._float_view_payload(
                    cached_state,
                    cached_pid,
                    True,
                    identityVerified=True,
                    identitySource=identity_reason,
                    stateFileTransient=True,
                    reason=invalid_reason,
                )
            invalid_reason = identity_reason

        manifest_entry = self._managed_float_view_process()
        if manifest_entry:
            manifest_pid = int(manifest_entry.get("pid") or 0)
            if manifest_pid > 0 and manifest_pid != cached_pid:
                alive, process_info, identity_reason = self._verify_float_view_process(manifest_pid, None)
                if alive:
                    self._remember_float_view(manifest_pid, {}, process_info)
                    return self._float_view_payload(
                        {},
                        manifest_pid,
                        True,
                        identityVerified=True,
                        identitySource=identity_reason,
                        stateFileTransient=True,
                        reason=invalid_reason,
                    )
                invalid_reason = identity_reason

        with self._float_identity_lock:
            if cached_pid > 0:
                self._float_last_pid = 0
                self._float_last_start_time_ms = None
                self._float_last_state = None
        return {"alive": False, "reason": invalid_reason}

    def _run_powershell_script(self, script: str, script_args: List[str], timeout: float) -> Dict[str, Any]:
        if not os.path.exists(script):
            return {"ok": False, "error": f"missing script: {script}"}
        creation_flags = 0x08000000 if os.name == "nt" else 0
        try:
            r = subprocess.run(
                ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script] + script_args,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=creation_flags,
            )
            return {
                "ok": r.returncode == 0,
                "exitCode": r.returncode,
                "output": r.stdout.strip(),
                "stderr": r.stderr.strip(),
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _stop_stream(self) -> Dict[str, Any]:
        script = os.path.join(SCRIPT_DIR, "Stop-SeatStream.ps1")
        result = self._run_powershell_script(script, ["-StateDir", self.state_dir, "-Channel", self.channel], timeout=12)
        if result.get("ok"):
            self.manifest.unregister_process(role="seat-stream")
            self._stream_was_alive = False
            return result
        try:
            with open(self.paths["stream_stop"], "w", encoding="utf-8", newline="\n") as f:
                f.write("stop")
        except OSError as exc:
            result.setdefault("detail", str(exc))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            probe = self._probe_stream()
            if not probe.get("alive"):
                self.manifest.unregister_process(role="seat-stream")
                self._stream_was_alive = False
                return {"ok": True, "fallback": True, "output": "STOPPED_OK"}
            time.sleep(0.15)
        return result

    def _start_stream_via_upstream(self, expected_session: int) -> Dict[str, Any]:
        exe = os.path.join(SCRIPT_DIR, "SeatStream.exe")
        if not os.path.exists(exe):
            return self._context_error(
                make_error(
                    "COMPONENT_START_FAILED",
                    message=f"SeatStream.exe missing at {exe}",
                    details={"component": "seat-stream", "reason": "missing_executable"},
                ),
                state=self._last_overall_state,
            )
        for stale in (self.paths["stream_stop"], self.paths["stream_state"]):
            _remove_file(stale)
        stream_args = [
            "--source",
            "screen",
            "--port",
            str(self.stream_port),
            "--fps",
            str(self.stream_fps),
            "--quality",
            str(self.stream_quality),
            "--max-width",
            str(self.stream_max_width),
            "--state-file",
            self.paths["stream_state"],
            "--stop-file",
            self.paths["stream_stop"],
            "--log",
            self.paths["stream_log"],
        ]
        call_params = {"name": "seat_run", "arguments": {"path": exe, "args": stream_args}}
        resp: Optional[Dict[str, Any]] = None
        for attempt in range(2):
            resp = self.upstream.call_sync("tools/call", call_params, timeout=25.0)
            if not self._upstream_response_is_stale(resp) or attempt == 1:
                break
            self.log.info(
                "upstream anode mcp returned a stale control-pipe error; "
                "recycling it before retrying seat_run"
            )
            if not self._recycle_upstream_mcp("stale_control_pipe"):
                break
        if not resp or "error" in resp or (resp.get("result") or {}).get("isError"):
            self.log.info(f"upstream seat_run for SeatStream failed: {resp}")
            return self._context_error(
                make_error(
                    "COMPONENT_START_FAILED",
                    message="Failed to start SeatStream through Anode seat_run",
                    details={"component": "seat-stream", "upstream": resp},
                ),
                state=self._last_overall_state,
            )
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            probe = self._probe_stream(expected_session=expected_session)
            if probe.get("alive"):
                self.log.info(
                    f"SeatStream started via upstream seat_run pid={probe.get('pid')} "
                    f"session={expected_session} port={probe.get('port')}"
                )
                self.manifest.register_process("seat-stream", int(probe.get("pid") or 0), exe)
                self._mark_stream_healthy()
                return {"ok": True, "stream": probe}
            time.sleep(0.15)
        return self._context_error(
            make_error(
                "COMPONENT_START_FAILED",
                message="SeatStream did not become healthy in time",
                details={"component": "seat-stream"},
            ),
            state=self._last_overall_state,
        )

    @staticmethod
    def _upstream_response_is_stale(resp: Optional[Dict[str, Any]]) -> bool:
        if not isinstance(resp, dict):
            return False
        strings: List[str] = []

        def collect(value: Any) -> None:
            if isinstance(value, str):
                strings.append(value)
            elif isinstance(value, dict):
                for child in value.values():
                    collect(child)
            elif isinstance(value, list):
                for child in value:
                    collect(child)

        collect(resp)
        text = "\n".join(strings).lower()
        markers = (
            "connection lost during '",
            "connection closed during '",
            "connection is closed; reconnect before sending another request",
        )
        return any(marker in text for marker in markers)

    def _recycle_upstream_mcp(self, reason: str) -> bool:
        proc = self.upstream._proc
        old_pid = getattr(proc, "pid", None)
        self.log.info(f"recycling upstream anode mcp reason={reason} pid={old_pid}")
        stopped = self.upstream.stop()
        if not stopped.get("ok"):
            self.log.info(f"failed to stop stale upstream anode mcp: {stopped}")
            return False
        return self._ensure_upstream()

    def _start_float_view(self) -> Dict[str, Any]:
        fv = self._probe_float_view()
        if fv.get("alive"):
            exe = os.path.join(SCRIPT_DIR, "SeatFloatView.exe")
            self.manifest.register_process("seat-float-view", int(fv.get("pid") or 0), exe)
            self._mark_float_view_healthy()
            return {"ok": True, "reused": True, "floatView": fv}

        script = os.path.join(SCRIPT_DIR, "Start-SeatFloatView.ps1")
        result = self._run_powershell_script(
            script,
            [
                "-AnodeExe",
                self.anode_exe,
                "-Channel",
                self.channel,
                "-StateDir",
                self.state_dir,
            ],
            timeout=18,
        )
        deadline = time.monotonic() + (2.0 if not result.get("ok") else 0.5)
        fv_after: Dict[str, Any] = {"alive": False, "reason": "not_probed_after_start"}
        while True:
            fv_after = self._probe_float_view()
            if fv_after.get("alive") or time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        if fv_after.get("alive"):
            exe = os.path.join(SCRIPT_DIR, "SeatFloatView.exe")
            self.manifest.register_process("seat-float-view", int(fv_after.get("pid") or 0), exe)
            self._mark_float_view_healthy()
            payload: Dict[str, Any] = {"ok": True, "floatView": fv_after}
            if not result.get("ok"):
                payload["reused"] = True
                payload["startError"] = result
            return payload
        if not result.get("ok"):
            return self._context_error(
                make_error(
                    "COMPONENT_START_FAILED",
                    message="Failed to start SeatFloatView",
                    details={"component": "seat-float-view", "result": result},
                ),
                state=self._last_overall_state,
            )
        return self._context_error(
            make_error(
                "COMPONENT_START_FAILED",
                message="SeatFloatView did not become healthy after launch",
                details={"component": "seat-float-view", "result": result, "floatView": fv_after},
            ),
            state=self._last_overall_state,
        )

    def _stop_float_view(self) -> Dict[str, Any]:
        script = os.path.join(SCRIPT_DIR, "Stop-SeatFloatView.ps1")
        result = self._run_powershell_script(script, ["-StateDir", self.state_dir, "-Channel", self.channel], timeout=12)
        if result.get("ok"):
            self.manifest.unregister_process(role="seat-float-view")
            self._float_was_alive = False
            return result
        try:
            with open(self.paths["float_stop"], "w", encoding="utf-8", newline="\n") as f:
                f.write("stop")
        except OSError as exc:
            result.setdefault("detail", str(exc))
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            probe = self._probe_float_view()
            if not probe.get("alive"):
                self.manifest.unregister_process(role="seat-float-view")
                self._float_was_alive = False
                return {"ok": True, "fallback": True, "output": "STOPPED_OK"}
            time.sleep(0.15)
        return result

    def ensure_preview(
        self,
        force_stream: bool = False,
        force_float: bool = False,
        verify_session: bool = False,
        only_when_requested: bool = False,
    ) -> Dict[str, Any]:
        with self._ensure_lock:
            result: Dict[str, Any] = {"stream": None, "floatView": None}
            want_stream = force_stream if only_when_requested else (self.enable_stream or force_stream)
            want_float = force_float if only_when_requested else (self.enable_float_view or force_float)
            if want_stream:
                stream = self._probe_stream(expected_session=self._known_session)
                if not verify_session and stream.get("alive") and self._known_session is not None:
                    result["stream"] = stream
                    self._mark_stream_healthy()
                else:
                    st = self._query_anode_status(force=True)
                    if st and st.get("state") == "ready" and st.get("loginComplete") is True:
                        sess = int(st.get("session"))
                        self.manifest.set_session(sess)
                        stream = self._probe_stream(expected_session=sess)
                        if not stream.get("alive"):
                            if stream.get("reason") == "session_mismatch":
                                self._stop_stream()
                            started = self._start_stream_via_upstream(expected_session=sess)
                            result["stream"] = started
                            if started.get("ok") is False:
                                self._record_error(started)
                        else:
                            result["stream"] = stream
                            self.manifest.register_process(
                                "seat-stream",
                                int(stream.get("pid") or 0),
                                os.path.join(SCRIPT_DIR, "SeatStream.exe"),
                            )
                            self._mark_stream_healthy()
                    else:
                        result["stream"] = {
                            "alive": False,
                            "reason": f"seat_not_ready:{st.get('state') if st else 'stopped'}",
                        }
            if want_float:
                fv = self._probe_float_view()
                if fv.get("alive"):
                    result["floatView"] = fv
                    self._mark_float_view_healthy()
                    self.manifest.register_process(
                        "seat-float-view",
                        int(fv.get("pid") or 0),
                        os.path.join(SCRIPT_DIR, "SeatFloatView.exe"),
                    )
                else:
                    st = self._query_anode_status() if self._known_session is None else None
                    if self._known_session is not None or (st and st.get("state") == "ready"):
                        started = self._start_float_view()
                        result["floatView"] = started
                    else:
                        result["floatView"] = {"alive": False, "reason": "seat_not_ready"}
            return result

    def _ensure_tray_only(self) -> None:
        if not self.enable_float_view or self._review_mode or self._resetting or self._stopping.is_set():
            return
        if self._probe_float_view().get("alive"):
            self._mark_float_view_healthy()
            return
        with self._ensure_lock:
            if self._probe_float_view().get("alive"):
                self._mark_float_view_healthy()
                return
            started = self._start_float_view()
            if started.get("ok") is False:
                self._record_error(started)

    def _get_cursor(self) -> Tuple[float, float]:
        with self._cache_lock:
            if self._has_xy:
                return self._last_xy
        st = self._probe_stream()
        if st.get("alive") and st.get("cursorX") is not None and st.get("cursorY") is not None:
            return float(st["cursorX"]), float(st["cursorY"])
        return 0.0, 0.0

    def _set_cursor(self, x: float, y: float) -> None:
        with self._cache_lock:
            self._last_xy = (float(x), float(y))
            self._has_xy = True

    def _prune_snapshots(self) -> None:
        now = time.monotonic()
        expired = [sid for sid, (ts, _) in self._snapshots.items() if now - ts > 120.0]
        for sid in expired:
            self._snapshots.pop(sid, None)
        while len(self._snapshots) > 20:
            oldest = min(self._snapshots.items(), key=lambda kv: kv[1][0])[0]
            self._snapshots.pop(oldest, None)

    def _record_windows_result(self, resp: Dict[str, Any]) -> None:
        res = resp.get("result") or {}
        sc = res.get("structuredContent") or {}
        wins = sc.get("windows")
        if not isinstance(wins, list):
            return
        with self._cache_lock:
            for w in wins:
                if not isinstance(w, dict):
                    continue
                wid = str(w.get("windowId") or "")
                if not wid:
                    continue
                b = w.get("bounds") or {}
                bx = float(b.get("x") or 0)
                by = float(b.get("y") or 0)
                bw = float(b.get("width") or 0)
                bh = float(b.get("height") or 0)
                self._windows[wid] = {
                    "title": str(w.get("title") or ""),
                    "process": str(w.get("process") or ""),
                    "cx": bx + bw / 2.0,
                    "cy": by + bh / 2.0,
                }

    def _record_observe_result(self, resp: Dict[str, Any]) -> None:
        res = resp.get("result") or {}
        texts: List[str] = []
        for item in res.get("content") or []:
            if isinstance(item, dict) and item.get("type") == "text":
                texts.append(str(item.get("text") or ""))
        if not texts:
            return
        full = "\n".join(texts)
        m_snap = SNAPSHOT_RE.search(full)
        if not m_snap:
            return
        snap_id = m_snap.group(1)
        elements: Dict[str, Dict[str, Any]] = {}
        for line in full.splitlines():
            m_el = ELEMENT_LINE_RE.match(line)
            if not m_el:
                continue
            eid, role, name, sx, sy, sw, sh = m_el.groups()
            x, y, w, h = float(sx), float(sy), float(sw), float(sh)
            elements[eid] = {
                "role": role,
                "name": name or "",
                "x": x + w / 2.0,
                "y": y + h / 2.0,
                "w": w,
                "h": h,
            }
        with self._cache_lock:
            self._snapshots[snap_id] = (time.monotonic(), elements)
            self._prune_snapshots()
        self.log.info(f"cached snapshot={snap_id} elements={len(elements)}")

    def _emit_pre_action(self, tool_name: str, args: Dict[str, Any]) -> None:
        if tool_name == "seat_move":
            if "x" in args and "y" in args:
                x, y = float(args["x"]), float(args["y"])
            else:
                cx, cy = self._get_cursor()
                x = cx + float(args.get("dx") or 0)
                y = cy + float(args.get("dy") or 0)
            self._set_cursor(x, y)
            self.events.send("move", x, y, f"移动 ({int(round(x))},{int(round(y))})")
        elif tool_name == "seat_click":
            if "x" in args and "y" in args:
                x, y = float(args["x"]), float(args["y"])
                self._set_cursor(x, y)
            else:
                x, y = self._get_cursor()
            button = str(args.get("button") or "left").lower()
            count = int(args.get("count") or 1)
            if button == "right":
                kind, desc = "rightclick", "右键点击"
            elif count == 2:
                kind, desc = "doubleclick", "双击"
            elif button == "middle":
                kind, desc = "click", "中键点击"
            else:
                kind, desc = "click", "点击"
            self.events.send(kind, x, y, f"{desc} ({int(round(x))},{int(round(y))})")
        elif tool_name == "seat_drag":
            fx, fy = float(args.get("fromX") or 0), float(args.get("fromY") or 0)
            tx, ty = float(args.get("toX") or 0), float(args.get("toY") or 0)
            self._set_cursor(tx, ty)
            self.events.send("move", fx, fy, f"拖动起点 ({int(round(fx))},{int(round(fy))})")
            self.events.send("click", tx, ty, f"拖动到 ({int(round(tx))},{int(round(ty))})")
        elif tool_name == "seat_scroll":
            x, y = self._get_cursor()
            amt = int(args.get("amount") if args.get("amount") is not None else -3)
            horiz = bool(args.get("horizontal"))
            direction = ("右" if amt > 0 else "左") if horiz else ("上" if amt > 0 else "下")
            self.events.send("scroll", x, y, f"向{direction}滚动 {abs(amt)}")
        elif tool_name == "seat_type":
            x, y = self._get_cursor()
            text = str(args.get("text") or "")
            label = f"输入 ({len(text)} 字)" if self.redact_type else f"输入 {_truncate(text, 40)}"
            self.events.send("type", x, y, label)
        elif tool_name == "seat_key":
            x, y = self._get_cursor()
            self.events.send("key", x, y, f"按键 {str(args.get('keys') or '')}")
        elif tool_name == "seat_element":
            snap_id = str(args.get("snapshotId") or "")
            el_id = str(args.get("elementId") or "")
            action = str(args.get("action") or "invoke").lower()
            el_info: Optional[Dict[str, Any]] = None
            with self._cache_lock:
                entry = self._snapshots.get(snap_id)
                if entry:
                    el_info = entry[1].get(el_id)
            if el_info:
                x, y = el_info["x"], el_info["y"]
                self._set_cursor(x, y)
                target = el_info["name"] or el_info["role"] or el_id
            else:
                x, y = self._get_cursor()
                target = el_id
            if action in ("invoke", "toggle", "select", "expand", "collapse"):
                kind = "click"
            elif action == "set_value":
                kind = "type"
            elif action == "scroll":
                kind = "scroll"
            else:
                kind = "move"
            lbl = f"{action} {target}"
            if action == "set_value" and "value" in args:
                val = str(args.get("value") or "")
                lbl = f"{target} = ***" if self.redact_type else f"{target} = {_truncate(val, 24)}"
            self.events.send(kind, x, y, lbl)
        elif tool_name == "seat_run":
            x, y = self._get_cursor()
            prog = _short_program_name(str(args.get("path") or ""))
            self.events.send("run", x, y, f"启动 {prog}")
        elif tool_name == "seat_window":
            wid = str(args.get("windowId") or "")
            with self._cache_lock:
                winfo = self._windows.get(wid)
            if winfo:
                x, y = winfo["cx"], winfo["cy"]
                name = winfo["title"] or winfo["process"] or wid
            else:
                x, y = self._get_cursor()
                name = wid
            self.events.send("window", x, y, f"窗口 {str(args.get('action') or '')} {name}")
        elif tool_name == "seat_browser":
            x, y = self._get_cursor()
            self.events.send("run", x, y, f"打开浏览器 {_truncate(str(args.get('url') or '空白页'), 40)}")
        elif tool_name == "seat_exec":
            x, y = self._get_cursor()
            prog = _short_program_name(str(args.get("path") or ""))
            self.events.send("exec", x, y, f"执行 {prog}")
        elif tool_name == "seat_wait":
            x, y = self._get_cursor()
            hint = args.get("name") or args.get("textContains") or args.get("automationId") or args.get("role") or ""
            self.events.send("wait", x, y, f"等待控件 {_truncate(str(hint), 30)}")
        elif tool_name == "seat_observe":
            wid = str(args.get("windowId") or "")
            with self._cache_lock:
                winfo = self._windows.get(wid)
            x, y = (winfo["cx"], winfo["cy"]) if winfo else self._get_cursor()
            name = (winfo["title"] or winfo["process"]) if winfo else wid
            self.events.send("observe", x, y, f"观察 {name}")

    def _record_error(self, err: Dict[str, Any]) -> None:
        details = err.get("details")
        component = details.get("component") if isinstance(details, dict) else None
        self._last_error_component = (
            str(component)
            if err.get("code") == "COMPONENT_START_FAILED" and component
            else None
        )
        self._last_error = {
            "code": err.get("code"),
            "message": err.get("message"),
            "state": err.get("state"),
            "retryable": err.get("retryable"),
            "retryAfterMs": err.get("retryAfterMs"),
            "runId": err.get("runId") or self._run_id(),
            "epoch": err.get("epoch"),
            "at": _now_ms(),
        }
        if err.get("code") in ("COMPONENT_START_FAILED", "DAEMON_UNAVAILABLE", "SESSION_MISMATCH"):
            self._error_state = "ERROR"

    def _clear_error(self) -> None:
        self._error_state = None
        self._last_error = None
        self._last_error_component = None

    def _clear_component_error(self, component: str) -> bool:
        if (
            self._last_error
            and self._last_error.get("code") == "COMPONENT_START_FAILED"
            and self._last_error_component == component
        ):
            self._last_error = None
            self._last_error_component = None
            if self._error_state == "ERROR":
                self._error_state = None
            return True
        return False

    def _mark_float_view_healthy(self) -> None:
        self._float_was_alive = True
        self._clear_component_error("seat-float-view")

    def _mark_stream_healthy(self) -> None:
        self._stream_was_alive = True
        self._clear_component_error("seat-stream")

    def _derived_state(self, st: Optional[Dict[str, Any]], lock_status: Dict[str, Any]) -> str:
        if self._review_mode or self.manifest.state == "NEEDS_REVIEW":
            return "NEEDS_REVIEW"
        if self._resetting or self.manifest.state in ("RESETTING", "CLEANING"):
            return "RESETTING"
        if self._starting:
            if st and st.get("state") == "ready" and st.get("loginComplete") is True:
                return "LOCKED" if lock_status.get("locked") else "READY"
            return "STARTING"
        if self._error_state:
            return "ERROR"
        anode_state = str(st.get("state") or "stopped").lower() if st else "stopped"
        if anode_state == "ready" and (st or {}).get("loginComplete") is True:
            return "LOCKED" if lock_status.get("locked") else "READY"
        credential_state = str((st or {}).get("credentialState") or "").lower()
        if st and (
            st.get("signInPrompt")
            or anode_state in ("auth_required", "signin_required", "login", "logon-error")
            or st.get("credentialRejected")
            or credential_state in ("missing", "invalid", "read-error", "rejected", "failed")
        ):
            return "AUTH_REQUIRED"
        if anode_state in ("starting", "starting-agent", "connecting", "signing-in"):
            return "STARTING"
        if anode_state in ("error", "detached", "stopping"):
            return "ERROR"
        return "STOPPED"

    def get_status(self, include_urls: bool = False, conn: Any = None) -> Dict[str, Any]:
        st = self._query_anode_status()
        credential_st = self._effective_credential_status(st)
        credential_fields = self._credential_status_fields(credential_st)
        expected_sess = st.get("session") if st and st.get("state") == "ready" else None
        stream = self._probe_stream(expected_session=expected_sess)
        if stream.get("alive"):
            self._mark_stream_healthy()
        if not include_urls:
            for k in ("url", "compactUrl", "bareUrl"):
                if k in stream:
                    stream[k] = "<hidden; pass includeUrls=true>"
        fv = self._probe_float_view()
        if fv.get("alive"):
            self._mark_float_view_healthy()
        lock_st = self.lock_manager.status(conn=conn, include_token=False)
        if conn is not None and lock_st.get("locked") and self.lock_manager.entry_owned_by(conn):
            lock_st = self.lock_manager.status(conn=conn, include_token=True)
        state = self._derived_state(credential_st, lock_st)
        self._last_overall_state = state
        with self._cache_lock:
            cached_snaps = len(self._snapshots)
            cached_wins = len(self._windows)
            last_cursor = list(self._last_xy) if self._has_xy else None
        if last_cursor is None:
            last_cursor = list(self._get_cursor())
        payload = {
            "ok": True,
            "state": state,
            "runId": self._run_id(),
            "sessionId": expected_sess if expected_sess is not None else (st.get("session") if st else None),
            "loginComplete": bool(st.get("loginComplete")) if st else False,
            "anode": {
                "state": st.get("state") if st else "stopped",
                "session": st.get("session") if st else None,
                "uptimeSeconds": st.get("uptimeSeconds") if st else 0,
                "signInPrompt": st.get("signInPrompt") if st else False,
                "viewerVisible": st.get("viewerVisible") if st else False,
                "loginComplete": st.get("loginComplete") if st else False,
                "lease": (st.get("lease") or {}) if st else {},
                "credentialState": credential_fields["credentialState"],
                "credentialUser": credential_fields["credentialUser"],
                "credentialRejected": credential_fields["credentialRejected"],
                "lastError": credential_fields["lastError"],
            },
            "seatStream": stream,
            "seatFloatView": fv,
            "desktopLock": lock_st,
            "reset": dict(self._reset_state),
            "lastError": self._last_error,
            "credential": {
                "state": credential_fields["credentialState"],
                "user": credential_fields["credentialUser"],
                "rejected": credential_fields["credentialRejected"],
                "lastError": credential_fields["lastError"],
            },
            "credentialRetry": self._credential_retry_snapshot(),
            "recovery": {
                "review": self._review_mode,
                "error": self._review_error,
                "last": self._last_recovery,
            },
            "cache": {
                "snapshots": cached_snaps,
                "windows": cached_wins,
                "lastCursor": last_cursor,
            },
            "daemon": {
                "running": True,
                "version": DAEMON_VERSION,
                "pid": os.getpid(),
                "channel": self.channel,
                "startedAt": self.started_at,
            },
        }
        return payload

    def _refresh_status_file(self, force: bool = False) -> None:
        if not force and time.monotonic() - self._last_status_write < 0.5:
            return
        try:
            payload = self.get_status(include_urls=True)
            _atomic_write_json(self.paths["daemon_status"], payload)
            self._last_status_write = time.monotonic()
        except Exception as exc:
            self.log.info(f"status file write failed: {exc}")

    def on_upstream_started(self, pid: int) -> None:
        self.manifest.register_process("anode-mcp", int(pid or 0), self.upstream.cmd[0])
        self._upstream_restart_failures = 0

    def on_upstream_response(self, pending: PendingRequest, msg: Dict[str, Any]) -> None:
        if pending.meta.get("cancelRequested"):
            op_id = pending.meta.get("op_id")
            if op_id:
                self.lock_manager.end_operation(op_id)
            return
        if "id" in msg or pending.orig_id is not None:
            msg = dict(msg)
            msg["id"] = pending.orig_id
        if pending.kind == "initialize":
            result = msg.get("result")
            if isinstance(result, dict):
                info = result.get("serverInfo")
                if isinstance(info, dict):
                    base_ver = str(info.get("version") or "0.0.0")
                    result["serverInfo"] = {
                        "name": "cu-seat-mcp",
                        "title": "CU Persistent Seat MCP (daemon managed)",
                        "version": f"{base_ver}+cu2",
                        "description": (
                            "Proxies Anode background Windows desktop MCP through cu-seat-daemon with "
                            "shared lock, manifest, recovery and SeatStream/SeatFloatView tracing."
                        ),
                        "websiteUrl": info.get("websiteUrl") or "https://github.com/skulitom/Anode",
                    }
        elif pending.kind == "tools_list":
            result = msg.get("result")
            if isinstance(result, dict) and isinstance(result.get("tools"), list):
                result["tools"] = self._audit_augment_tools(result["tools"])
        elif pending.kind == "tool_call":
            op_id = pending.meta.get("op_id")
            if op_id:
                self.lock_manager.end_operation(op_id)
            tool_name = pending.name
            result_obj = msg.get("result") or {}
            is_err = bool(result_obj.get("isError")) or ("error" in msg)
            if tool_name == "seat_windows" and not is_err:
                self._record_windows_result(msg)
            elif tool_name == "seat_observe" and not is_err:
                self._record_observe_result(msg)
            elif tool_name in ("seat_lease", "seat_start") and not is_err:
                action = str(pending.meta.get("action") or "status").lower()
                if tool_name == "seat_start" or action == "acquire":
                    if (self.enable_stream or self.enable_float_view) and not self._resetting:
                        self._executor.submit(self.ensure_preview, False, False, True)
            if is_err and tool_name in DESKTOP_TRIGGER_TOOLS:
                err_txt = ""
                if "error" in msg:
                    err_txt = str((msg.get("error") or {}).get("message") or "")
                else:
                    for item in result_obj.get("content") or []:
                        if isinstance(item, dict) and item.get("type") == "text":
                            err_txt = str(item.get("text") or "")
                            break
                x, y = self._get_cursor()
                self.events.send("error", x, y, f"{tool_name} 失败 {_truncate(err_txt, 36)}")
        if pending.conn_id:
            self._send_mcp_to_conn_id(pending.conn_id, msg)

    def on_upstream_failure(self, pending: PendingRequest) -> None:
        if pending.kind == "tool_call":
            op_id = pending.meta.get("op_id")
            if op_id:
                self.lock_manager.end_operation(op_id)
        if pending.meta.get("cancelRequested"):
            return
        if pending.kind == "tool_call":
            err = self._context_error(
                make_error("DAEMON_UNAVAILABLE", message="Upstream anode mcp exited unexpectedly", state="ERROR"),
                state="ERROR",
            )
            self._record_error(err)
            resp = self._tool_result(pending.orig_id, err, is_error=True)
        else:
            resp = self._jsonrpc_error(
                pending.orig_id, -32000, "DAEMON_UNAVAILABLE: upstream anode mcp exited unexpectedly"
            )
        if pending.conn_id:
            self._send_mcp_to_conn_id(pending.conn_id, resp)

    def on_reset_pending(self, pending: PendingRequest, code: str = "LOCK_EXPIRED", message: str = "lock aborted") -> None:
        err = self._context_error(make_error(code, message=message, state=self._last_overall_state))
        if pending.kind == "tool_call":
            resp = self._tool_result(pending.orig_id, err, is_error=True)
        else:
            resp = self._jsonrpc_error(pending.orig_id, -32000, f"{code}: {message}", data=err)
        if pending.conn_id:
            self._send_mcp_to_conn_id(pending.conn_id, resp)

    def on_upstream_exit(self, rc: Optional[int]) -> None:
        if self._stopping.is_set() or self._review_mode:
            return
        self._error_state = None if self._status_provider is not None else self._error_state
        self._record_error(
            self._context_error(
                make_error(
                    "DAEMON_UNAVAILABLE",
                    message=f"Upstream anode mcp exited rc={rc}",
                    state="ERROR",
                    details={"exitCode": rc},
                ),
                state="ERROR",
            )
        )

    def _on_lock_abort(self, op: Operation, reason: str, code: str) -> None:
        try:
            self.upstream.abort_operation(op.id, reason, code)
        except Exception as exc:
            self.log.info(f"abort operation failed: {exc}")

    def _ensure_upstream(self, auto_restart: bool = False) -> bool:
        if self._review_mode or self._resetting or self._stopping.is_set():
            return False
        if self.upstream.is_running():
            return True
        cmd0 = self.upstream.cmd[0] if self.upstream.cmd else self.anode_exe
        if self.upstream_cmd is None and not os.path.exists(self.anode_exe):
            if not self._upstream_disabled_logged:
                self.log.info(f"anode.exe not found at {self.anode_exe}; upstream not started")
                self._upstream_disabled_logged = True
            return False
        if auto_restart:
            now = time.monotonic()
            if now - self._last_upstream_restart < 3.0:
                return False
            self._last_upstream_restart = now
            if self._upstream_restart_failures >= 5:
                return False
        ok = self.upstream.start()
        if ok:
            self._clear_error()
        elif auto_restart:
            self._upstream_restart_failures += 1
            self._record_error(
                self._context_error(
                    make_error("DAEMON_UNAVAILABLE", message="Failed to restart upstream anode mcp", state="ERROR"),
                    state="ERROR",
                )
            )
        return ok

    def _run_anode_quit(self) -> Dict[str, Any]:
        if not os.path.exists(self.anode_exe):
            return {"ok": True, "skipped": True, "reason": "anode_missing"}
        creation_flags = 0x08000000 if os.name == "nt" else 0
        try:
            r = subprocess.run(
                [self.anode_exe, "--channel", self.channel, "quit"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                creationflags=creation_flags,
            )
            result = {"ok": r.returncode == 0, "exitCode": r.returncode, "stderr": r.stderr.strip()}
            if not result["ok"]:
                st = self._query_anode_status(force=True)
                if not st or st.get("state") != "ready":
                    result["ok"] = True
                    result["note"] = "seat already stopped"
            return result
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def _run_clean_anode_script(
        self,
        *,
        use_saved_credential: bool = False,
        cancel_event: Optional[threading.Event] = None,
        ready_wait_seconds: Optional[int] = None,
    ) -> Dict[str, Any]:
        script = os.path.abspath(
            os.path.join(SCRIPT_DIR, "..", "child-session-startup-guard", "Start-CleanAnode.ps1")
        )
        if not os.path.exists(script):
            return {"ok": False, "error": f"missing script: {script}"}
        creation_flags = 0x08000000 if os.name == "nt" else 0
        cancel_file = os.path.join(
            self.state_dir, f"credential-retry-{safe_channel(self.channel)}.cancel"
        )
        if cancel_event is not None and cancel_event.is_set():
            return {"ok": False, "cancelled": True, "error": "cancelled before launch"}
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            if os.path.exists(cancel_file):
                os.remove(cancel_file)
        except OSError as exc:
            return {"ok": False, "error": f"unable to prepare launch cancel file: {exc}"}
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            script,
            "-AnodeExe",
            self.anode_exe,
            "-Channel",
            self.channel,
            "-StateDir",
            self.state_dir,
            "-CancelFile",
            cancel_file,
        ]
        if use_saved_credential:
            cmd.extend(["-UseSavedCredential", "-Hidden"])
        else:
            cmd.append("-SignIn")
        if ready_wait_seconds is not None:
            cmd.extend(["-ReadyWaitSeconds", str(max(5, int(ready_wait_seconds)))])
        wait_budget = max(30, int(ready_wait_seconds if ready_wait_seconds is not None else 180) + 30)
        proc: Optional[subprocess.Popen] = None
        cancelled = False
        timed_out = False
        stdout = ""
        stderr = ""
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creation_flags,
            )
            if getattr(proc, "pid", 0) and not self._assign_managed_process(proc.pid):
                proc.terminate()
                proc.wait(timeout=3.0)
                return {"ok": False, "error": "managed process job unavailable"}
            deadline = time.monotonic() + wait_budget
            cancel_sent = False
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    if not cancel_sent:
                        try:
                            with open(cancel_file, "w", encoding="utf-8", newline="\n") as f:
                                f.write("cancel")
                        except OSError:
                            pass
                        cancel_sent = True
                if time.monotonic() >= deadline:
                    timed_out = True
                    if not cancel_sent:
                        try:
                            with open(cancel_file, "w", encoding="utf-8", newline="\n") as f:
                                f.write("timeout")
                        except OSError:
                            pass
                        cancel_sent = True
                    break
                time.sleep(0.15)
            if proc.poll() is None:
                try:
                    proc.wait(timeout=8.0)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                        proc.wait(timeout=3.0)
                    except Exception:
                        try:
                            proc.kill()
                        except Exception:
                            pass
            try:
                stdout, stderr = proc.communicate(timeout=5.0)
            except Exception:
                stdout, stderr = "", ""
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        finally:
            try:
                if os.path.exists(cancel_file):
                    os.remove(cancel_file)
            except OSError:
                pass

        exit_code = proc.returncode if proc is not None else None
        launch: Optional[Dict[str, Any]] = None
        raw_status: Optional[Dict[str, Any]] = None
        for line in reversed((stdout or "").splitlines()):
            marker = line.strip()
            if not marker.startswith("LAUNCH_RESULT="):
                continue
            try:
                parsed = json.loads(marker[len("LAUNCH_RESULT="):])
                if isinstance(parsed, dict):
                    launch = parsed
                    candidate = parsed.get("status")
                    if isinstance(candidate, dict):
                        raw_status = candidate
                break
            except Exception:
                continue
        status: Dict[str, Any] = {
            "state": (raw_status or {}).get("state"),
            "session": (raw_status or {}).get("session"),
            "loginComplete": bool((raw_status or {}).get("loginComplete")),
            "signInPrompt": bool((raw_status or {}).get("signInPrompt")),
            "credentialState": (raw_status or {}).get("credentialState"),
            "credentialUser": (raw_status or {}).get("credentialUser"),
            "credentialRejected": bool((raw_status or {}).get("credentialRejected")),
            "lastError": (raw_status or {}).get("lastError"),
        }
        ok = bool(exit_code == 0 and launch and launch.get("ready"))
        result: Dict[str, Any] = {
            "ok": ok,
            "exitCode": exit_code,
            "status": status,
        }
        if cancelled:
            result["cancelled"] = True
            result["error"] = "saved-credential launch cancelled"
        elif timed_out:
            result["timedOut"] = True
            result["error"] = "Start-CleanAnode.ps1 did not finish within the retry window"
        elif not ok:
            failure_text = status.get("lastError")
            if not failure_text and launch:
                failure_text = launch.get("error")
            if not failure_text and (stderr or stdout):
                lines = [x.strip() for x in (stderr or stdout).splitlines() if x.strip()]
                failure_text = lines[-1][:500] if lines else None
            result["error"] = str(failure_text or f"Start-CleanAnode.ps1 exited rc={exit_code}")
        return result

    def _terminate_verified_role(self, role: str) -> Dict[str, Any]:
        manifest = self.manifest.manifest or {}
        entries = [p for p in manifest.get("managedProcesses", []) if p.get("role") == role]
        if not entries:
            return {"ok": False, "results": [], "reason": "no_managed_process_entry"}
        results = []
        ok = True
        for entry in entries:
            status, info, reason = self.manifest.verify_process_entry(entry)
            if status == "gone":
                results.append({"role": role, "pid": entry.get("pid"), "status": "gone"})
                continue
            if status != "owned":
                ok = False
                results.append({"role": role, "pid": entry.get("pid"), "status": "uncertain", "reason": reason})
                continue
            killed, err = _terminate_pid(int(entry.get("pid") or 0))
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and _pid_alive(int(entry.get("pid") or 0)):
                time.sleep(0.05)
            still = self.manifest.verify_process_entry(entry)
            if still[0] == "gone" or killed:
                results.append({"role": role, "pid": entry.get("pid"), "status": "terminated" if killed else "gone"})
            else:
                ok = False
                results.append({"role": role, "pid": entry.get("pid"), "status": "failed", "reason": err or still[2]})
        return {"ok": ok, "results": results}

    def _stop_desktop_components(self) -> Dict[str, Any]:
        steps: List[Dict[str, Any]] = []
        ok = True
        try:
            with open(self.paths["float_stop"], "w", encoding="utf-8", newline="\n") as f:
                f.write("stop")
        except OSError as exc:
            steps.append({"name": "write_float_stop", "ok": False, "error": str(exc)})
        try:
            with open(self.paths["stream_stop"], "w", encoding="utf-8", newline="\n") as f:
                f.write("stop")
        except OSError as exc:
            steps.append({"name": "write_stream_stop", "ok": False, "error": str(exc)})

        fv = self._stop_float_view()
        steps.append({"name": "stop_float_view", "result": fv})
        if not fv.get("ok"):
            fv_probe = self._probe_float_view()
            if fv_probe.get("alive"):
                kill = self._terminate_verified_role("seat-float-view")
                steps.append({"name": "terminate_float_view", "result": kill})
                if not kill.get("ok"):
                    ok = False
        stream = self._stop_stream()
        steps.append({"name": "stop_stream", "result": stream})
        if not stream.get("ok"):
            st_probe = self._probe_stream()
            if st_probe.get("alive"):
                kill = self._terminate_verified_role("seat-stream")
                steps.append({"name": "terminate_stream", "result": kill})
                if not kill.get("ok"):
                    ok = False
        anode = self._run_anode_quit()
        steps.append({"name": "anode_quit", "result": anode})
        if not anode.get("ok"):
            ok = False
        upstream = self.upstream.stop()
        steps.append({"name": "stop_upstream_anode_mcp", "result": upstream})
        if not upstream.get("ok"):
            ok = False
        return {"ok": ok, "steps": steps}

    def _register_runtime_paths(self) -> None:
        self.manifest.register_path(self.paths["stream_state"], "runtime-state")
        self.manifest.register_path(self.paths["float_state"], "runtime-state")
        self.manifest.register_path(self.paths["stream_stop"], "runtime-stop")
        self.manifest.register_path(self.paths["float_stop"], "runtime-stop")

    def _new_manifest_if_needed(self, conn: Any = None) -> None:
        state = self.manifest.state
        if state in (None, "CLEAN_SHUTDOWN", "RECOVERED"):
            owner_id = getattr(conn, "agent_id", None) or "daemon"
            owner_name = getattr(conn, "agent_name", None) or "cu-seat-daemon"
            self.manifest.new_run(owner_id, owner_name)
            self._register_runtime_paths()

    def recover_on_startup(self) -> None:
        self.lock_manager.recover_on_startup()
        old, load_error = self.manifest.load_for_startup()
        if load_error:
            self._review_mode = True
            self._review_error = self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    message="Managed run manifest is corrupt; refusing destructive cleanup",
                    state="NEEDS_REVIEW",
                    details={"diagnostic": self.manifest.load_diagnostic},
                ),
                state="NEEDS_REVIEW",
            )
            self._last_recovery = {"recovered": False, "state": "NEEDS_REVIEW", "reason": "manifest_corrupt"}
            return
        if old is None:
            self._last_recovery = {"recovered": False, "state": "NONE", "reason": "no_manifest"}
            return
        old_state = old.get("state")
        if old_state == "NEEDS_REVIEW":
            self._review_mode = True
            self._review_error = self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    message="Previous managed run requires manual review",
                    state="NEEDS_REVIEW",
                    details=old.get("lastError"),
                ),
                state="NEEDS_REVIEW",
            )
            self._last_recovery = {"recovered": False, "state": "NEEDS_REVIEW", "reason": "previous_review"}
            return
        if old_state in ("CLEAN_SHUTDOWN", "RECOVERED"):
            self._last_recovery = {"recovered": False, "state": old_state, "reason": "clean_previous"}
            return
        if old_state not in ("RUNNING", "RESETTING", "CLEANING"):
            self._review_mode = True
            self._review_error = self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    message=f"Unknown manifest state: {old_state}",
                    state="NEEDS_REVIEW",
                ),
                state="NEEDS_REVIEW",
            )
            self._last_recovery = {"recovered": False, "state": "NEEDS_REVIEW", "reason": "unknown_state"}
            return

        steps: List[Dict[str, Any]] = []
        uncertain: List[Dict[str, Any]] = []
        for entry in old.get("managedProcesses", []):
            status, info, reason = self.manifest.verify_process_entry(entry)
            steps.append({
                "name": "verify_process",
                "role": entry.get("role"),
                "pid": entry.get("pid"),
                "status": status,
                "reason": reason,
            })
            if status == "uncertain":
                uncertain.append({"kind": "process", "entry": entry, "reason": reason})
        for entry in old.get("managedPaths", []):
            status, reason = self.manifest.verify_path_entry(entry)
            steps.append({"name": "verify_path", "path": entry.get("path"), "status": status, "reason": reason})
            if status == "uncertain":
                uncertain.append({"kind": "path", "entry": entry, "reason": reason})

        if uncertain:
            self.manifest.transition("NEEDS_REVIEW", "startup_recovery_uncertain")
            self._review_mode = True
            self._review_error = self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    message="Managed resources cannot be verified; refusing destructive cleanup",
                    state="NEEDS_REVIEW",
                    details={"steps": steps, "uncertain": uncertain},
                ),
                state="NEEDS_REVIEW",
            )
            self._last_recovery = {
                "recovered": False,
                "state": "NEEDS_REVIEW",
                "steps": steps,
                "oldRunId": old.get("runId"),
            }
            return

        try:
            try:
                with open(self.paths["float_stop"], "w", encoding="utf-8", newline="\n") as f:
                    f.write("stop")
                with open(self.paths["stream_stop"], "w", encoding="utf-8", newline="\n") as f:
                    f.write("stop")
            except OSError:
                pass
            for entry in old.get("managedProcesses", []):
                status, info, reason = self.manifest.verify_process_entry(entry)
                if status == "owned":
                    _terminate_pid(int(entry.get("pid") or 0))
            self._run_anode_quit()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                alive = []
                for entry in old.get("managedProcesses", []):
                    status, info, reason = self.manifest.verify_process_entry(entry)
                    if status == "owned":
                        alive.append(entry)
                    elif status == "uncertain":
                        uncertain.append({"kind": "process", "entry": entry, "reason": reason})
                if uncertain or not alive:
                    break
                time.sleep(0.15)
            if uncertain:
                raise RuntimeError("process became uncertain during recovery")
            if alive:
                for entry in alive:
                    _terminate_pid(int(entry.get("pid") or 0))
                time.sleep(0.4)
                for entry in alive:
                    status, info, reason = self.manifest.verify_process_entry(entry)
                    if status == "owned":
                        raise RuntimeError(f"process still alive pid={entry.get('pid')}")
                    if status == "uncertain":
                        raise RuntimeError(f"process uncertain during recovery: {reason}")
            cleanup = self.manifest.cleanup_paths()
            steps.append({"name": "cleanup_paths", "result": cleanup})
            if not cleanup.get("ok"):
                raise RuntimeError("managed path cleanup failed or unverified")
            self.lock_manager.force_recover("startup_recovery")
            self.manifest.transition("RECOVERED", "startup_recovery_completed")
            self.manifest.archive_recovered()
            self._last_recovery = {
                "recovered": True,
                "state": "RECOVERED",
                "steps": steps,
                "oldRunId": old.get("runId"),
            }
            self.log.info(f"recovered stale run {old.get('runId')} state={old_state}")
        except Exception as exc:
            self.log.info(f"startup recovery failed: {exc}")
            self.manifest.transition(
                "NEEDS_REVIEW",
                "startup_recovery_failed",
                last_error={"message": str(exc), "at": _now_ms()},
            )
            self._review_mode = True
            self._review_error = self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    message=f"Startup recovery failed: {exc}",
                    state="NEEDS_REVIEW",
                    details={"steps": steps, "uncertain": uncertain},
                ),
                state="NEEDS_REVIEW",
            )
            self._last_recovery = {
                "recovered": False,
                "state": "NEEDS_REVIEW",
                "steps": steps,
                "reason": str(exc),
                "oldRunId": old.get("runId"),
            }

    def _review_inventory(self) -> Dict[str, Any]:
        manifest = self.manifest.manifest or {}
        steps: List[Dict[str, Any]] = []
        uncertain: List[Dict[str, Any]] = []
        for entry in manifest.get("managedProcesses", []):
            status, info, reason = self.manifest.verify_process_entry(entry)
            item = {
                "kind": "process",
                "role": entry.get("role"),
                "pid": entry.get("pid"),
                "status": status,
                "reason": reason,
                "executable": entry.get("executable"),
            }
            steps.append(item)
            if status == "uncertain":
                uncertain.append(item)
        for entry in manifest.get("managedPaths", []):
            status, reason = self.manifest.verify_path_entry(entry)
            item = {"kind": "path", "path": entry.get("path"), "status": status, "reason": reason}
            steps.append(item)
            if status == "uncertain":
                uncertain.append(item)
        return {
            "state": manifest.get("state"),
            "runId": manifest.get("runId"),
            "steps": steps,
            "uncertain": uncertain,
            "canConfirm": not uncertain,
            "reviewMode": self._review_mode,
            "lastError": manifest.get("lastError"),
            "diagnostic": self.manifest.load_diagnostic,
            "backups": self.manifest.list_backups(),
            "auditPath": self.manifest.audit_path,
        }

    def _review_run_matches(self, args: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        current = self.manifest.run_id
        supplied = args.get("runId")
        if supplied is not None and str(supplied) != str(current):
            return self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    message="The supplied runId does not match the run requiring review",
                    state="NEEDS_REVIEW",
                    details={"currentRunId": current, "suppliedRunId": supplied},
                ),
                state="NEEDS_REVIEW",
            )
        return None

    def _recovery_confirm(self, args: Dict[str, Any]) -> Dict[str, Any]:
        mismatch = self._review_run_matches(args)
        if mismatch:
            return mismatch
        if self.manifest.state != "NEEDS_REVIEW":
            return self._context_error(
                make_error("INVALID_ARGUMENT", message="No managed run is waiting for review", state=self._last_overall_state)
            )
        inventory = self._review_inventory()
        if inventory["uncertain"]:
            return self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    message="Some managed resources still cannot be verified",
                    state="NEEDS_REVIEW",
                    details=inventory,
                ),
                state="NEEDS_REVIEW",
            )
        steps: List[Dict[str, Any]] = []
        try:
            for stop_path in (self.paths["float_stop"], self.paths["stream_stop"]):
                try:
                    with open(stop_path, "w", encoding="utf-8", newline="\n") as f:
                        f.write("stop")
                except OSError:
                    pass
            for entry in (self.manifest.manifest or {}).get("managedProcesses", []):
                status, _, _ = self.manifest.verify_process_entry(entry)
                if status == "owned":
                    _terminate_pid(int(entry.get("pid") or 0))
                    steps.append({"name": "terminate_process", "pid": entry.get("pid"), "role": entry.get("role")})
            self._run_anode_quit()
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                alive = []
                uncertain = []
                for entry in (self.manifest.manifest or {}).get("managedProcesses", []):
                    status, _, reason = self.manifest.verify_process_entry(entry)
                    if status == "owned":
                        alive.append(entry)
                    elif status == "uncertain":
                        uncertain.append({"entry": entry, "reason": reason})
                if uncertain:
                    raise RuntimeError(f"process verification became uncertain: {uncertain}")
                if not alive:
                    break
                time.sleep(0.15)
            remaining = []
            for entry in (self.manifest.manifest or {}).get("managedProcesses", []):
                status, _, reason = self.manifest.verify_process_entry(entry)
                if status == "owned":
                    remaining.append({"entry": entry, "reason": reason})
                elif status == "uncertain":
                    raise RuntimeError(f"process verification became uncertain: {reason}")
            if remaining:
                raise RuntimeError(f"managed processes did not stop: {remaining}")
            cleanup = self.manifest.cleanup_paths()
            steps.append({"name": "cleanup_paths", "result": cleanup})
            if not cleanup.get("ok"):
                raise RuntimeError("managed path cleanup failed or was not verified")
            self._close_managed_job()
            self.lock_manager.force_recover("manual_review_confirm")
            self.manifest.transition("RECOVERED", "manual_review_confirmed")
            self.manifest.archive_recovered()
            self._review_mode = True
            self._review_error = None
            self._last_recovery = {"recovered": True, "state": "RECOVERED", "steps": steps, "manual": True}
            return {"ok": True, "state": "RECOVERED", "runId": self._run_id(), "steps": steps}
        except Exception as exc:
            details = {"inventory": inventory, "steps": steps, "error": str(exc)}
            error = self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    message=f"Manual recovery could not be completed: {exc}",
                    state="NEEDS_REVIEW",
                    details=details,
                ),
                state="NEEDS_REVIEW",
            )
            self.manifest.transition("NEEDS_REVIEW", "manual_review_confirm_failed", last_error=error)
            self._review_mode = True
            self._review_error = error
            return error

    def _recovery_abandon(self, args: Dict[str, Any]) -> Dict[str, Any]:
        mismatch = self._review_run_matches(args)
        if mismatch:
            return mismatch
        if self.manifest.state != "NEEDS_REVIEW":
            return self._context_error(
                make_error("INVALID_ARGUMENT", message="No managed run is waiting for review", state=self._last_overall_state)
            )
        run_id = self.manifest.run_id or "unknown"
        archive = os.path.join(self.state_dir, f"managed-run-abandoned-{run_id}.json")
        self.manifest.update(lambda m: m.update({"reviewDecision": "abandon", "reviewedAt": _now_ms()}))
        self.manifest.transition("ABANDONED", "manual_review_abandoned")
        try:
            _atomic_write_json(archive, self.manifest.manifest or {})
        except Exception as exc:
            self.log.info(f"archive abandoned manifest failed: {exc}")
        return {
            "ok": True,
            "state": "ABANDONED",
            "runId": run_id,
            "warning": "Uncertain managed resources were left untouched",
            "review": self._review_inventory(),
        }

    def _recovery_resume(self, args: Dict[str, Any]) -> Dict[str, Any]:
        mismatch = self._review_run_matches(args)
        if mismatch:
            return mismatch
        state = self.manifest.state
        if state not in ("RECOVERED", "ABANDONED"):
            return self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    message="Resolve the review with confirm or abandon before resume",
                    state="NEEDS_REVIEW",
                    details=self._review_inventory(),
                ),
                state="NEEDS_REVIEW",
            )
        previous_run = self.manifest.run_id
        self.manifest.new_run("recovery", "manual-review-resume")
        self._register_runtime_paths()
        self._review_mode = False
        self._review_error = None
        self._last_recovery = {"recovered": True, "state": "RESUMED", "previousRunId": previous_run}
        self._refresh_status_file(force=True)
        return {"ok": True, "state": "STOPPED", "runId": self._run_id(), "previousRunId": previous_run}

    def _recovery_restore_backup(self, args: Dict[str, Any]) -> Dict[str, Any]:
        mismatch = self._review_run_matches(args)
        if mismatch:
            return mismatch
        if not self._review_mode:
            return self._context_error(
                make_error("INVALID_ARGUMENT", message="Manifest backup restore is only available in review mode")
            )
        restored, error = self.manifest.restore_backup(args.get("generation"))
        if error:
            return self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    message=f"Manifest backup restore failed: {error}",
                    state="NEEDS_REVIEW",
                    details={"diagnostic": self.manifest.load_diagnostic},
                ),
                state="NEEDS_REVIEW",
            )
        self._review_error = self._context_error(
            make_error(
                "RECOVERY_REQUIRES_REVIEW",
                message="Manifest was restored from backup and still requires review",
                state="NEEDS_REVIEW",
                details={"restoredRunId": (restored or {}).get("runId")},
            ),
            state="NEEDS_REVIEW",
        )
        self._review_mode = True
        return {
            "ok": True,
            "state": "NEEDS_REVIEW",
            "runId": (restored or {}).get("runId"),
            "next": ["inspect", "confirm", "abandon", "resume"],
        }

    def _handle_recovery(self, action: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if action == "inspect":
            return {"ok": True, **self._review_inventory()}
        if action == "confirm":
            return self._recovery_confirm(args)
        if action == "abandon":
            return self._recovery_abandon(args)
        if action == "resume":
            return self._recovery_resume(args)
        if action == "restore_backup":
            return self._recovery_restore_backup(args)
        return make_error("INVALID_ARGUMENT", message=f"Unknown recovery action: {action}")

    def _ensure_ready_for_operations(self, conn: ClientConn) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        guard = self._guard_error()
        if guard:
            return None, guard
        st = self._query_anode_status(force=False)
        if st and st.get("state") == "ready" and st.get("loginComplete") is True:
            sess = st.get("session")
            if isinstance(sess, int):
                self._known_session = sess
                self.manifest.set_session(sess)
            return st, None
        credential_st = self._effective_credential_status(st)
        credential_fields = self._credential_status_fields(credential_st)
        overall = self._derived_state(credential_st, self.lock_manager.status())
        anode_state = str((credential_st or {}).get("state") or "").lower()
        credential_state = str(credential_fields["credentialState"] or "").lower()
        if credential_st and (
            credential_st.get("signInPrompt")
            or anode_state in ("auth_required", "signin_required", "login")
        ) and not self._saved_credential_retry_active():
            err = make_error("AUTH_REQUIRED", state="AUTH_REQUIRED", message="Windows sign-in is required in the background desktop")
        elif credential_st and (
            anode_state == "logon-error"
            or credential_fields["credentialRejected"]
            or credential_state in ("missing", "invalid", "read-error", "rejected", "failed")
        ) and not self._saved_credential_retry_active():
            err = make_error(
                "AUTH_REQUIRED",
                state="AUTH_REQUIRED",
                message="Saved background desktop credential is not usable; update it and retry",
                details=credential_fields,
            )
        elif overall == "STARTING" or (st and str(st.get("state") or "").lower() == "starting"):
            err = make_error("DESKTOP_NOT_READY", message="Desktop is starting", state="STARTING", retryable=True, retry_after_ms=2000)
        else:
            err = make_error("DESKTOP_NOT_READY", state=overall or "STOPPED")
        return None, self._context_error(err)

    def _handle_custom_tool(self, conn: ClientConn, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "cu_audit":
            return {
                "ok": True,
                "auditPath": self.manifest.audit_path,
                "events": self.manifest.query_audit(
                    after=args.get("after"),
                    limit=int(args.get("limit") or 100),
                    run_id=args.get("runId"),
                    state=args.get("state"),
                ),
            }
        if name == "cu_recovery":
            return self._handle_recovery(str(args.get("action") or "inspect").lower(), args)
        guard = self._guard_error()
        if name == "cu_desktop_lock":
            action = str(args.get("action") or "status").lower()
            if action == "acquire":
                payload = self.lock_manager.acquire(
                    conn,
                    owner_name=str(args.get("ownerName") or conn.agent_name or conn.agent_id),
                    ttl_ms=int(args.get("ttlMs") or 30000),
                )
            elif action == "heartbeat":
                payload = self.lock_manager.heartbeat(
                    conn, args.get("lockToken"), args.get("epoch"), state=self._last_overall_state
                )
            elif action == "release":
                if bool(args.get("resetDesktop")):
                    payload = self.reset_desktop(conn, args, reason="lock_release_reset")
                else:
                    payload = self.lock_manager.release(
                        conn, args.get("lockToken"), args.get("epoch"), state=self._last_overall_state
                    )
            elif action == "status":
                payload = self.lock_manager.status(conn=conn, include_token=True, state=self._last_overall_state)
            else:
                payload = make_error("INVALID_ARGUMENT", message=f"Unknown lock action: {action}")
            if isinstance(payload, dict) and payload.get("ok"):
                if "runId" not in payload:
                    payload["runId"] = self._run_id()
                if "state" not in payload:
                    payload["state"] = self._last_overall_state
            return self._context_error(payload) if payload.get("ok") is False else payload
        if name == "cu_desktop_reset":
            return self.reset_desktop(conn, args, reason="desktop_reset")
        if name == "cu_preview_status":
            return self.get_status(include_urls=bool(args.get("includeUrls")), conn=conn)
        if name == "cu_preview_control":
            action = str(args.get("action") or "status")
            if action == "status":
                return self.get_status(include_urls=False, conn=conn)
            _, lerr = self._require_lock(conn, args.get("lockToken"), args.get("epoch"))
            if lerr:
                return lerr
            if action == "ensure":
                out = self.ensure_preview(force_stream=True, force_float=True)
                if out.get("stream", {}).get("ok") is False:
                    return self._context_error(out["stream"])
                if out.get("floatView", {}).get("ok") is False:
                    return self._context_error(out["floatView"])
                return {"ok": True, **out, "runId": self._run_id()}
            if action == "start_stream":
                st, err = self._ensure_ready_for_operations(conn)
                if err:
                    return err
                sess = int(st["session"])
                with self._ensure_lock:
                    cur = self._probe_stream(expected_session=sess)
                    if cur.get("alive"):
                        self._mark_stream_healthy()
                        return {"ok": True, "reused": True, "stream": cur, "runId": self._run_id()}
                    res = self._start_stream_via_upstream(expected_session=sess)
                    if res.get("ok") is False:
                        self._record_error(res)
                    return res
            if action == "stop_stream":
                res = self._stop_stream()
                return {"ok": bool(res.get("ok")), **res, "runId": self._run_id()}
            if action == "start_float_view":
                with self._ensure_lock:
                    fv = self._probe_float_view()
                    if fv.get("alive"):
                        self._tray_expected = True
                        self._mark_float_view_healthy()
                        return {"ok": True, "reused": True, "floatView": fv, "runId": self._run_id()}
                    res = self._start_float_view()
                    if res.get("ok") is False:
                        self._record_error(res)
                    return res
            if action == "stop_float_view":
                self._tray_expected = False
                res = self._stop_float_view()
                return {"ok": bool(res.get("ok")), **res, "runId": self._run_id()}
            return make_error("INVALID_ARGUMENT", message=f"Unknown preview action: {action}")
        if name == "cu_preview_event":
            kind = str(args.get("kind") or "note")
            label = str(args.get("label") or "")
            cx, cy = self._get_cursor()
            x = float(args["x"]) if "x" in args and args["x"] is not None else cx
            y = float(args["y"]) if "y" in args and args["y"] is not None else cy
            self.events.send(kind, x, y, label)
            self.events.flush(timeout=0.5)
            return {"ok": True, "kind": kind, "x": x, "y": y, "label": label, "runId": self._run_id()}
        return make_error("INVALID_ARGUMENT", message=f"Unknown custom tool: {name}")

    def _handle_tool_call(self, conn: ClientConn, msg: Dict[str, Any]) -> None:
        req_id = msg.get("id")
        params = msg.get("params") or {}
        name = str(params.get("name") or "")
        raw_args = params.get("arguments") or {}
        args = dict(raw_args) if isinstance(raw_args, dict) else {}
        if name in ("cu_desktop_lock", "cu_desktop_reset", "cu_recovery", "cu_audit", "cu_preview_status", "cu_preview_control", "cu_preview_event"):
            try:
                payload = self._handle_custom_tool(conn, name, args)
            except Exception as exc:
                self.log.info(f"custom tool {name} failed: {exc}")
                payload = self._context_error(
                    make_error("DAEMON_UNAVAILABLE", message=f"Internal daemon error: {exc}", state="ERROR"),
                    state="ERROR",
                )
            self._send(conn, {"op": "mcp", "message": self._tool_result(req_id, payload)})
            return

        is_lease_acquire = name == "seat_lease" and str(args.get("action") or "status").lower() == "acquire"
        needs_lock = name in DESKTOP_MUTATING_TOOLS or is_lease_acquire
        needs_ready = name in DESKTOP_GATE_TOOLS and (name != "seat_lease" or is_lease_acquire)
        if needs_ready:
            st, err = self._ensure_ready_for_operations(conn)
            if err:
                self._send(conn, {"op": "mcp", "message": self._tool_result(req_id, err)})
                return
        op: Optional[Operation] = None
        if needs_lock:
            token = args.pop("lockToken", None)
            epoch = args.pop("epoch", None)
            summary = {k: v for k, v in args.items() if k in ("x", "y", "button", "count", "action", "windowId", "path")}
            op, lerr = self.lock_manager.begin_operation(
                conn, token, epoch, name, summary, state=self._last_overall_state
            )
            if lerr:
                self._send(conn, {"op": "mcp", "message": self._tool_result(req_id, self._context_error(lerr))})
                return
        else:
            args.pop("lockToken", None)
            args.pop("epoch", None)

        if not self.upstream.is_running():
            if not self._ensure_upstream():
                if op:
                    self.lock_manager.end_operation(op.id)
                err = self._context_error(
                    make_error(
                        "DAEMON_UNAVAILABLE",
                        message="Upstream anode mcp is not running",
                        state=self._last_overall_state,
                    ),
                    state=self._last_overall_state,
                )
                self._send(conn, {"op": "mcp", "message": self._tool_result(req_id, err)})
                return

        try:
            if name in DESKTOP_TRIGGER_TOOLS and name not in ("seat_lease", "seat_start"):
                if not self._resetting and (self.enable_stream or self.enable_float_view):
                    self.ensure_preview()
                self._emit_pre_action(name, args)
            forwarded = dict(msg)
            forwarded_params = dict(params)
            forwarded_params["arguments"] = args
            forwarded["params"] = forwarded_params
            pending = self.upstream.send_request(
                conn,
                forwarded,
                kind="tool_call",
                meta={
                    "op_id": op.id if op else None,
                    "action": args.get("action"),
                    "tool_name": name,
                },
            )
            if pending is None:
                if op:
                    self.lock_manager.end_operation(op.id)
                err = self._context_error(
                    make_error(
                        "DAEMON_UNAVAILABLE",
                        message="Failed to send request to upstream anode mcp",
                        state=self._last_overall_state,
                    ),
                    state=self._last_overall_state,
                )
                self._send(conn, {"op": "mcp", "message": self._tool_result(req_id, err)})
        except Exception as exc:
            if op:
                self.lock_manager.end_operation(op.id)
            err = self._context_error(
                make_error("DAEMON_UNAVAILABLE", message=f"Tool call failed before upstream: {exc}", state="ERROR"),
                state="ERROR",
            )
            self._send(conn, {"op": "mcp", "message": self._tool_result(req_id, err)})

    def _handle_mcp(self, conn: ClientConn, msg: Dict[str, Any]) -> None:
        method = msg.get("method")
        has_id = "id" in msg and msg.get("id") is not None
        if not has_id:
            if self.upstream.is_running():
                self.upstream.send_notification(msg)
            return
        if method == "ping":
            self._send(conn, {"op": "mcp", "message": {"jsonrpc": "2.0", "id": msg.get("id"), "result": {}}})
            return
        if method == "tools/call":
            self._handle_tool_call(conn, msg)
            return
        if method == "initialize":
            conn.initialized = True
            self._executor.submit(self._maybe_ensure_tray_for_new_client)
        if not self.upstream.is_running() and not self._ensure_upstream():
            if method == "initialize":
                params = msg.get("params") or {}
                result = {
                    "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "cu-seat-mcp",
                        "title": "CU Persistent Seat MCP (daemon managed)",
                        "version": DAEMON_VERSION,
                        "description": "Daemon-managed Anode MCP proxy (upstream unavailable).",
                    },
                }
                self._send(conn, {"op": "mcp", "message": {"jsonrpc": "2.0", "id": msg.get("id"), "result": result}})
            elif method == "tools/list":
                self._send(conn, {"op": "mcp", "message": {
                    "jsonrpc": "2.0", "id": msg.get("id"), "result": {"tools": self._audit_augment_tools([])}
                }})
            else:
                err = make_error("DAEMON_UNAVAILABLE", message="Upstream anode mcp is not running")
                self._send(conn, {"op": "mcp", "message": self._jsonrpc_error(msg.get("id"), -32000, "DAEMON_UNAVAILABLE: upstream anode mcp is not running", data=err)})
            return
        kind = "tools_list" if method == "tools/list" else ("initialize" if method == "initialize" else "default")
        pending = self.upstream.send_request(conn, msg, kind=kind)
        if pending is None:
            if method == "tools/list":
                self._send(conn, {"op": "mcp", "message": {
                    "jsonrpc": "2.0", "id": msg.get("id"), "result": {"tools": self._audit_augment_tools([])}
                }})
            else:
                err = make_error("DAEMON_UNAVAILABLE", message="Failed to forward request to upstream anode mcp")
                self._send(conn, {"op": "mcp", "message": self._jsonrpc_error(msg.get("id"), -32000, "DAEMON_UNAVAILABLE", data=err)})

    def _maybe_ensure_tray_for_new_client(self) -> None:
        if not self.enable_float_view or self._review_mode or self._resetting:
            return
        self._tray_expected = True
        try:
            self._ensure_tray_only()
        except Exception as exc:
            self.log.info(f"ensure tray for new client failed: {exc}")

    def _send(self, conn: ClientConn, obj: Dict[str, Any]) -> None:
        if conn.closed:
            return
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with conn.write_lock:
            try:
                conn.sock.sendall(data)
            except OSError:
                conn.closed = True
                try:
                    conn.sock.close()
                except OSError:
                    pass

    def _send_mcp_to_conn_id(self, conn_id: str, msg: Dict[str, Any]) -> None:
        with self._connections_lock:
            conn = self._connections.get(conn_id)
        if conn is not None:
            self._send(conn, {"op": "mcp", "message": msg})

    def broadcast_mcp(self, msg: Dict[str, Any]) -> None:
        with self._connections_lock:
            conns = list(self._connections.values())
        for conn in conns:
            if not conn.closed and conn.initialized:
                self._send(conn, {"op": "mcp", "message": msg})

    def _handle_control(self, conn: ClientConn, method: str, params: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        if method == "status":
            return True, self.get_status(include_urls=bool(params.get("includeUrls")), conn=conn)
        if method.startswith("recovery."):
            action = method.split(".", 1)[1]
            payload = self._handle_recovery(action, params)
            if payload.get("ok") is False:
                return False, payload
            return True, payload
        if method == "audit.query":
            return True, {
                "ok": True,
                "auditPath": self.manifest.audit_path,
                "events": self.manifest.query_audit(
                    after=params.get("after"),
                    limit=int(params.get("limit") or 100),
                    run_id=params.get("runId"),
                    state=params.get("state"),
                ),
            }
        if method == "lock.acquire":
            payload = self.lock_manager.acquire(
                conn,
                owner_name=str(params.get("ownerName") or conn.agent_name or conn.agent_id),
                ttl_ms=int(params.get("ttlMs") or 30000),
            )
            if payload.get("ok") is False:
                return False, self._context_error(payload)
            payload["runId"] = self._run_id()
            payload["state"] = self._last_overall_state
            return True, payload
        if method == "lock.heartbeat":
            payload = self.lock_manager.heartbeat(conn, params.get("lockToken"), params.get("epoch"), state=self._last_overall_state)
            if payload.get("ok") is False:
                return False, self._context_error(payload)
            payload["runId"] = self._run_id()
            return True, payload
        if method == "lock.release":
            payload = self.lock_manager.release(conn, params.get("lockToken"), params.get("epoch"), state=self._last_overall_state)
            if payload.get("ok") is False:
                return False, self._context_error(payload)
            payload["runId"] = self._run_id()
            return True, payload
        if method == "lock.status":
            payload = self.lock_manager.status(conn=conn, include_token=True, state=self._last_overall_state)
            payload["runId"] = self._run_id()
            return True, payload
        if method == "cancel_ensure":
            active = self._request_saved_credential_cancel("cancel_ensure")
            return True, {
                "ok": True,
                "active": active,
                "runId": self._run_id(),
                "credentialRetry": self._credential_retry_snapshot(),
            }
        if method == "ensure":
            return self._control_ensure(conn, params)
        if method in ("stop_desktop", "reset"):
            payload = self.reset_desktop(conn, params, reason=method)
            if payload.get("ok") is False:
                return False, payload
            return True, payload
        if method == "shutdown":
            threading.Timer(0.08, self.request_shutdown, args=("ipc_shutdown",)).start()
            return True, {"ok": True, "scheduled": True, "runId": self._run_id()}
        return False, self._context_error(make_error("INVALID_ARGUMENT", message=f"Unknown control method: {method}"))

    def _run_saved_credential_ensure(self, cancel_event: threading.Event) -> Dict[str, Any]:
        started = time.monotonic()
        deadline = started + max(1.0, float(self._credential_retry_window_seconds))
        attempts = 0
        last_status: Optional[Dict[str, Any]] = None
        last_error_text: Optional[str] = None
        outcome = "timeout"
        auth_failures = 0
        try:
            with self._credential_retry_lock:
                self._credential_retry_state = self._empty_credential_retry_state()
                self._credential_retry_state.update(
                    active=True,
                    startedAt=_now_ms(),
                    outcome=None,
                )
            self._credential_retry_last_status = None
            self._last_overall_state = "STARTING"
            self._refresh_status_file(force=True)

            while time.monotonic() < deadline:
                if cancel_event.is_set() or self._stopping.is_set() or self._resetting:
                    outcome = "cancelled"
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0.05:
                    break
                attempts += 1
                self._update_credential_retry(
                    attempts=attempts,
                    lastAttemptAt=_now_ms(),
                    nextAttemptAt=None,
                    stopRequested=cancel_event.is_set(),
                )
                self._refresh_status_file(force=True)
                per_attempt_wait = max(5, min(45, int(remaining)))
                result = self._run_clean_anode_script(
                    use_saved_credential=True,
                    cancel_event=cancel_event,
                    ready_wait_seconds=per_attempt_wait,
                )
                raw_status = result.get("status")
                candidate_status = dict(raw_status) if isinstance(raw_status, dict) else None
                if candidate_status is not None:
                    last_status = candidate_status
                    self._credential_retry_last_status = candidate_status
                safe_fields = self._credential_status_fields(last_status)

                if not (result.get("ok") and safe_fields["anodeState"] == "ready" and last_status and last_status.get("loginComplete")):
                    queried = self._query_anode_status(force=True)
                    if isinstance(queried, dict):
                        queried_fields = self._credential_status_fields(queried)
                        if queried_fields["anodeState"] == "ready" and queried.get("loginComplete"):
                            last_status = dict(queried)
                            self._credential_retry_last_status = last_status
                            safe_fields = queried_fields

                ready = bool(
                    last_status
                    and last_status.get("state") == "ready"
                    and last_status.get("loginComplete") is True
                )
                if ready:
                    outcome = "ready"
                    self._update_credential_retry(
                        active=False,
                        finishedAt=_now_ms(),
                        nextAttemptAt=None,
                        anodeState="ready",
                        credentialState=safe_fields["credentialState"],
                        credentialUser=safe_fields["credentialUser"],
                        credentialRejected=safe_fields["credentialRejected"],
                        lastError=safe_fields["lastError"],
                        outcome=outcome,
                    )
                    return {"ready": True, "status": last_status, "attempts": attempts}

                last_error_text = str(
                    result.get("error")
                    or safe_fields["lastError"]
                    or (
                        f"Anode state={safe_fields['anodeState'] or 'unknown'} "
                        f"credentialState={safe_fields['credentialState'] or 'unknown'}"
                    )
                )
                self._update_credential_retry(
                    anodeState=safe_fields["anodeState"],
                    credentialState=safe_fields["credentialState"],
                    credentialUser=safe_fields["credentialUser"],
                    credentialRejected=safe_fields["credentialRejected"],
                    lastError=last_error_text,
                )
                self.log.info(
                    "saved credential start attempt=%d state=%s credentialState=%s rejected=%s error=%s"
                    % (
                        attempts,
                        safe_fields["anodeState"],
                        safe_fields["credentialState"],
                        safe_fields["credentialRejected"],
                        last_error_text[:240],
                    )
                )
                if result.get("cancelled") or cancel_event.is_set():
                    outcome = "cancelled"
                    break

                account_locked = bool(
                    safe_fields["credentialState"] == "locked"
                    or "disconnect reason 3335" in last_error_text.casefold()
                )
                credential_rejected = bool(
                    safe_fields["credentialRejected"]
                    or safe_fields["credentialState"] in ("rejected", "locked", "missing", "invalid", "read-error")
                )
                if credential_rejected:
                    auth_failures += 1
                    if auth_failures >= int(self._credential_retry_max_auth_failures):
                        outcome = "account-locked" if account_locked else "credential-rejected"
                        break

                backoff = min(
                    float(self._credential_retry_max_seconds),
                    float(self._credential_retry_base_seconds) * (2 ** min(attempts - 1, 6)),
                )
                remaining_after_attempt = deadline - time.monotonic()
                if remaining_after_attempt <= 0:
                    break
                delay = min(backoff, remaining_after_attempt)
                self._update_credential_retry(nextAttemptAt=_now_ms() + int(delay * 1000))
                self._refresh_status_file(force=True)
                if cancel_event.wait(delay):
                    outcome = "cancelled"
                    break

            if cancel_event.is_set() or self._stopping.is_set() or self._resetting:
                outcome = "cancelled"
            self._update_credential_retry(
                active=False,
                finishedAt=_now_ms(),
                nextAttemptAt=None,
                outcome=outcome,
                stopRequested=cancel_event.is_set(),
            )
            return {
                "ready": False,
                "attempts": attempts,
                "cancelled": outcome == "cancelled",
                "status": last_status,
                "error": last_error_text,
                "elapsedMs": int((time.monotonic() - started) * 1000),
            }
        finally:
            with self._credential_retry_lock:
                if self._credential_retry_state.get("active"):
                    self._credential_retry_state.update(
                        active=False,
                        finishedAt=_now_ms(),
                        nextAttemptAt=None,
                        outcome=outcome,
                    )

    def _control_ensure(self, conn: ClientConn, params: Dict[str, Any]) -> Tuple[bool, Dict[str, Any]]:
        guard = self._guard_error()
        if guard:
            return False, guard
        if not self.lock_manager.entry_owned_by(conn):
            return False, self._context_error(
                make_error("LOCK_NOT_OWNER", message="Acquire desktop lock before ensure", state=self._last_overall_state)
            )
        allow_sign_in = bool(params.get("allowSignIn"))
        use_saved_credential = bool(params.get("useSavedCredential"))
        with_stream = bool(params.get("withStream"))
        with_float = bool(params.get("withFloatView"))
        if allow_sign_in and use_saved_credential:
            return False, self._context_error(
                make_error(
                    "INVALID_ARGUMENT",
                    message="allowSignIn and useSavedCredential are mutually exclusive",
                    state=self._last_overall_state,
                )
            )
        self._starting = True
        try:
            st = self._query_anode_status(force=True)
            ready = bool(st and st.get("state") == "ready" and st.get("loginComplete") is True)
            if use_saved_credential and ready:
                self._credential_retry_last_status = dict(st) if isinstance(st, dict) else None
                with self._credential_retry_lock:
                    self._credential_retry_state = self._empty_credential_retry_state()
            if use_saved_credential and not ready:
                self._new_manifest_if_needed(conn)
                cancel_event = threading.Event()
                with self._credential_retry_lock:
                    self._credential_retry_cancel = cancel_event
                retry_res = self._run_saved_credential_ensure(cancel_event)
                if retry_res.get("ready"):
                    st = retry_res.get("status")
                    ready = True
                else:
                    retry_state = self._credential_retry_snapshot()
                    attempts = int(retry_res.get("attempts") or retry_state.get("attempts") or 0)
                    if retry_res.get("cancelled"):
                        err = self._context_error(
                            make_error(
                                "CANCELLED",
                                message="Saved-credential desktop start was cancelled",
                                state="STOPPED",
                                details={"attempts": attempts},
                            ),
                            state="STOPPED",
                        )
                        return False, err
                    last_detail = retry_res.get("error") or retry_state.get("lastError")
                    retry_outcome = str(retry_state.get("outcome") or "")
                    auth_error = retry_outcome in ("credential-rejected", "account-locked")
                    if retry_outcome == "account-locked":
                        message = (
                            "Windows temporarily locked the account after repeated sign-in failures. "
                            "Wait for the lockout to expire, sign out and sign in once with the "
                            "Microsoft account password, then retry."
                        )
                    elif auth_error:
                        message = (
                            "Windows did not accept the saved credential for background sign-in. "
                            "Sign out and sign in once with the Microsoft account password, then retry."
                        )
                    else:
                        message = (
                            f"Background desktop did not become ready after {attempts} "
                            "saved-credential attempts"
                        )
                    err = self._context_error(
                        make_error(
                            "AUTH_REQUIRED" if auth_error else "DESKTOP_NOT_READY",
                            message=message,
                            state="STARTING",
                            retryable=not auth_error,
                            retry_after_ms=0 if auth_error else 3000,
                            details={
                                "attempts": attempts,
                                "anodeState": retry_state.get("anodeState"),
                                "credentialState": retry_state.get("credentialState"),
                                "credentialUser": retry_state.get("credentialUser"),
                                "credentialRejected": retry_state.get("credentialRejected"),
                                "lastError": last_detail,
                                "elapsedMs": retry_res.get("elapsedMs"),
                            },
                        ),
                        state="STARTING",
                    )
                    self._record_error(err)
                    return False, err
            if not ready:
                if allow_sign_in:
                    script_res = self._run_clean_anode_script()
                    if not script_res.get("ok"):
                        err = self._context_error(
                            make_error(
                                "COMPONENT_START_FAILED",
                                message="Start-CleanAnode.ps1 failed",
                                details=script_res,
                            ),
                            state=self._last_overall_state,
                        )
                        self._record_error(err)
                        return False, err
                    deadline = time.monotonic() + 45.0
                    while time.monotonic() < deadline:
                        st = self._query_anode_status(force=True)
                        if st and st.get("state") == "ready" and st.get("loginComplete") is True:
                            ready = True
                            break
                        time.sleep(0.3)
                    if not ready:
                        err = self._context_error(
                            make_error(
                                "DESKTOP_NOT_READY",
                                message="Anode seat did not become ready after sign-in",
                                retryable=True,
                                retry_after_ms=2000,
                            ),
                            state="STARTING",
                        )
                        return False, err
                elif st and (st.get("signInPrompt") or str(st.get("state") or "").lower() in ("auth_required", "signin_required", "login")):
                    return False, self._context_error(make_error("AUTH_REQUIRED", state="AUTH_REQUIRED"))
                else:
                    return False, self._context_error(make_error("DESKTOP_NOT_READY", state="STOPPED"))
            sess = st.get("session") if st else None
            if isinstance(sess, int):
                self._known_session = sess
                self._new_manifest_if_needed(conn)
                self.manifest.set_session(sess)
            else:
                self._new_manifest_if_needed(conn)
            preview = self.ensure_preview(
                force_stream=with_stream,
                force_float=with_float,
                verify_session=True,
                only_when_requested=True,
            )
            stream_result = preview.get("stream") or {}
            float_result = preview.get("floatView") or {}
            if stream_result.get("ok") is False:
                self._record_error(stream_result)
                return False, stream_result
            if float_result.get("ok") is False:
                self._record_error(float_result)
                return False, float_result
            self._error_state = None
            self._last_error = None
            self._last_error_component = None
            self._refresh_status_file(force=True)
            status = self.get_status(include_urls=False, conn=conn)
            status["preview"] = preview
            return True, status
        finally:
            self._starting = False

    def reset_desktop(self, conn: ClientConn, args: Dict[str, Any], reason: str = "reset") -> Dict[str, Any]:
        entry, lerr = self._require_lock(conn, args.get("lockToken"), args.get("epoch"))
        if lerr:
            return lerr
        if not self._reset_lock.acquire(blocking=False):
            return self._context_error(make_error("DESKTOP_RESETTING", state="RESETTING"), state="RESETTING")
        self._resetting = True
        self._request_saved_credential_cancel(reason + "_cancel")
        self.lock_manager.set_blocked("RESETTING")
        steps: List[Dict[str, Any]] = []
        self._reset_state = {"state": "RESETTING", "startedAt": _now_ms(), "steps": [], "reason": reason}
        run_id = self._run_id()
        try:
            self.manifest.transition("RESETTING", f"{reason}_started")
            self._refresh_status_file(force=True)
            self._wait_saved_credential_retry_idle(12.0)
            stop_res = self._stop_desktop_components()
            steps.append({"name": "stop_components", "result": stop_res})
            self._reset_state["steps"] = steps
            if not stop_res.get("ok"):
                raise RuntimeError("failed to stop managed components")
            self._close_managed_job()
            steps.append({"name": "close_managed_job", "result": {"ok": True}})
            self.manifest.transition("CLEANING", f"{reason}_cleaning")
            self._reset_state["state"] = "CLEANING"
            self._refresh_status_file(force=True)
            cleanup = self.manifest.cleanup_paths()
            steps.append({"name": "clean_paths", "result": cleanup})
            self._reset_state["steps"] = steps
            if not cleanup.get("ok"):
                raise RuntimeError("managed path cleanup failed or unverified")
            with self._cache_lock:
                self._windows.clear()
                self._snapshots.clear()
            self._known_session = None
            self._credential_retry_last_status = None
            with self._credential_retry_lock:
                self._credential_retry_state = self._empty_credential_retry_state()
            self._stream_was_alive = False
            self._float_was_alive = False
            self._tray_expected = False
            self.manifest.set_session(None)
            self.lock_manager.force_recover(reason + "_completed")
            self.manifest.transition("CLEAN_SHUTDOWN", f"{reason}_completed")
            final_reset = {
                "state": "STOPPED",
                "startedAt": self._reset_state.get("startedAt"),
                "finishedAt": _now_ms(),
                "steps": steps,
                "ok": True,
                "reason": reason,
            }
            self._last_reset = final_reset
            self._reset_state = {"state": "IDLE", "last": final_reset}
            self._error_state = None
            self._last_error_component = None
            return {
                "ok": True,
                "state": "STOPPED",
                "runId": run_id,
                "steps": steps,
                "reset": final_reset,
            }
        except Exception as exc:
            self.log.info(f"reset failed: {exc}")
            review = self._context_error(
                make_error(
                    "RECOVERY_REQUIRES_REVIEW",
                    message=f"Reset failed and requires review: {exc}",
                    state="NEEDS_REVIEW",
                    details={"steps": steps, "reason": str(exc)},
                ),
                state="NEEDS_REVIEW",
            )
            self.manifest.transition("NEEDS_REVIEW", f"{reason}_failed", last_error=review)
            self.lock_manager.force_recover(reason + "_failed")
            self._reset_state = {
                "state": "NEEDS_REVIEW",
                "startedAt": self._reset_state.get("startedAt"),
                "finishedAt": _now_ms(),
                "steps": steps,
                "ok": False,
                "error": review,
                "reason": reason,
            }
            self._review_mode = True
            self._review_error = review
            self._record_error(review)
            return review
        finally:
            self._resetting = False
            self.lock_manager.set_blocked(None)
            self._reset_lock.release()
            self._refresh_status_file(force=True)

    def _client_loop(self, sock: socket.socket, addr: Any) -> None:
        conn: Optional[ClientConn] = None
        try:
            sock.settimeout(5.0)
            rf = sock.makefile("rb")
            first = rf.readline()
            if not first:
                return
            hello = json.loads(first.decode("utf-8", errors="replace"))
            token = str(hello.get("token") or "")
            if hello.get("op") != "hello" or not secrets.compare_digest(token, self._ipc_token):
                try:
                    sock.sendall((json.dumps({"op": "hello", "ok": False, "error": "unauthorized"}) + "\n").encode("utf-8"))
                except OSError:
                    pass
                return
            with self._connections_lock:
                self._conn_seq += 1
                conn = ClientConn(f"conn_{self._conn_seq}", sock, addr)
                conn.client_id = str(hello.get("clientId") or "")
                conn.agent_id = str(hello.get("agentId") or conn.id)
                conn.agent_name = str(hello.get("agentName") or conn.agent_id)
                conn.pid = int(hello.get("pid") or 0)
                self._connections[conn.id] = conn
            sock.settimeout(None)
            self._send(conn, {
                "op": "hello",
                "ok": True,
                "clientId": conn.id,
                "daemonVersion": DAEMON_VERSION,
                "pid": os.getpid(),
                "runId": self._run_id(),
                "state": self._last_overall_state,
            })
            self.log.info(f"client connected id={conn.id} agent={conn.agent_id} pid={conn.pid}")
            for raw in rf:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception as exc:
                    self._send(conn, {"op": "error", "error": f"invalid json: {exc}"})
                    continue
                op = msg.get("op")
                if op == "mcp":
                    payload = msg.get("message")
                    if isinstance(payload, dict):
                        self._executor.submit(self._handle_mcp, conn, payload)
                elif op == "control":
                    self._executor.submit(self._handle_control_request, conn, msg)
                elif op == "ping":
                    self._send(conn, {"op": "pong", "time": _now_ms()})
                else:
                    self._send(conn, {"op": "error", "error": f"unknown op: {op}"})
        except Exception as exc:
            if not self._stopping.is_set():
                self.log.info(f"client loop error: {exc}")
        finally:
            if conn is not None:
                conn.closed = True
                with self._connections_lock:
                    self._connections.pop(conn.id, None)
                try:
                    sock.close()
                except OSError:
                    pass
                try:
                    self.lock_manager.release_by_conn(conn.id)
                    self.upstream.abort_for_conn(conn.id)
                except Exception as exc:
                    self.log.info(f"cleanup on disconnect failed: {exc}")
                self.log.info(f"client disconnected id={conn.id}")

    def _handle_control_request(self, conn: ClientConn, req: Dict[str, Any]) -> None:
        req_id = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        try:
            ok, payload = self._handle_control(conn, method, params)
        except Exception as exc:
            self.log.info(f"control {method} failed: {exc}\n{traceback.format_exc()}")
            ok = False
            payload = self._context_error(
                make_error("DAEMON_UNAVAILABLE", message=f"Internal daemon error: {exc}", state="ERROR"),
                state="ERROR",
            )
        resp: Dict[str, Any] = {"op": "control", "id": req_id, "ok": ok}
        if ok:
            resp["result"] = payload
        else:
            resp["error"] = payload
        self._send(conn, resp)

    def _start_ipc_server(self) -> int:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(32)
        self._server_sock = server
        self._server_port = int(server.getsockname()[1])
        thread = threading.Thread(target=self._accept_loop, name="cu-ipc-accept", daemon=True)
        thread.start()
        return self._server_port

    def _accept_loop(self) -> None:
        server = self._server_sock
        if server is None:
            return
        while not self._stopping.is_set():
            try:
                sock, addr = server.accept()
            except OSError:
                break
            threading.Thread(
                target=self._client_loop,
                args=(sock, addr),
                name="cu-ipc-client",
                daemon=True,
            ).start()

    def _write_daemon_state_file(self, port: int) -> None:
        _atomic_write_json(self.paths["daemon_state"], {
            "pid": os.getpid(),
            "port": port,
            "token": self._ipc_token,
            "channel": self.channel,
            "version": DAEMON_VERSION,
            "startedAt": self.started_at,
            "runId": self._run_id(),
        })

    def _remove_daemon_state_if_owned(self) -> None:
        if not self._owns_instance:
            return
        state = _read_json_file(self.paths["daemon_state"])
        if state and int(state.get("pid") or 0) == os.getpid():
            _remove_file(self.paths["daemon_state"])

    def _health_loop(self) -> None:
        while not self._stopping.wait(0.25):
            try:
                if os.path.exists(self.paths["daemon_stop"]):
                    self.log.info("daemon stop request file detected")
                    _remove_file(self.paths["daemon_stop"])
                    self.request_shutdown("tray_exit")
                    return
                self.lock_manager.expire_if_needed()
                if self.enable_health_monitor and not self._review_mode and not self._resetting:
                    now = time.monotonic()
                    if now - self._last_component_check >= 1.0:
                        self._last_component_check = now
                        self._check_components()
                self._refresh_status_file()
            except Exception as exc:
                self.log.info(f"health loop error: {exc}")

    def _check_components(self) -> None:
        if self._stopping.is_set():
            return
        with self._ensure_lock:
            if self.enable_float_view and self._tray_expected:
                fv = self._probe_float_view()
                if fv.get("alive"):
                    self._mark_float_view_healthy()
                elif self._float_was_alive and time.monotonic() - self._last_float_restart > 4.0:
                    self.log.info("SeatFloatView exited unexpectedly; attempting restart")
                    self._last_float_restart = time.monotonic()
                    self._float_was_alive = False
                    res = self._start_float_view()
                    if res.get("ok") is False:
                        self._record_error(res)
            probe = self._probe_stream()
            if probe.get("alive"):
                was_alive = self._stream_was_alive
                self._mark_stream_healthy()
                if not was_alive:
                    self.manifest.register_process(
                        "seat-stream",
                        int(probe.get("pid") or 0),
                        os.path.join(SCRIPT_DIR, "SeatStream.exe"),
                    )
            elif self._stream_was_alive and not self._resetting:
                st = self._query_anode_status()
                if st and st.get("state") == "ready" and st.get("loginComplete") is True:
                    if time.monotonic() - self._last_stream_restart > 4.0:
                        self.log.info("SeatStream exited unexpectedly; attempting restart")
                        self._last_stream_restart = time.monotonic()
                        self._stream_was_alive = False
                        res = self._start_stream_via_upstream(int(st.get("session")))
                        if res.get("ok") is False:
                            self._record_error(res)
                else:
                    self._stream_was_alive = False
        if self.upstream_cmd is not None or os.path.exists(self.anode_exe):
            if not self.upstream.is_running() and not self._stopping.is_set():
                self._ensure_upstream(auto_restart=True)

    def start_in_process_background(self) -> int:
        self._single = SingleInstance(self.daemon_mutex_name)
        if not self._single.acquire():
            self.log.info("another cu-seat-daemon instance is already running")
            return 1
        self._owns_instance = True
        _remove_file(self.paths["daemon_stop"])
        self.recover_on_startup()
        port = self._start_ipc_server()
        self._write_daemon_state_file(port)
        if self._review_mode:
            self._refresh_status_file(force=True)
            self._startup_done.set()
            return 0
        if self.manifest.state in (None, "CLEAN_SHUTDOWN", "RECOVERED"):
            self.manifest.new_run("daemon", "cu-seat-daemon")
            self._register_runtime_paths()
        if not self._ensure_managed_job():
            self._review_mode = True
            self._review_error = self._context_error(
                make_error(
                    "COMPONENT_START_FAILED",
                    message="Unable to create the managed Windows Job Object",
                    state="ERROR",
                ),
                state="ERROR",
            )
            self._record_error(self._review_error)
            self._refresh_status_file(force=True)
            self._startup_done.set()
            return 0
        self._ensure_upstream()
        if self.enable_float_view:
            self._executor.submit(self._ensure_tray_only)
        self._health_thread = threading.Thread(target=self._health_loop, name="cu-health", daemon=True)
        self._health_thread.start()
        self._refresh_status_file(force=True)
        self._startup_done.set()
        return 0

    def serve(self) -> int:
        rc = self.start_in_process_background()
        if rc != 0:
            return rc
        try:
            while not self._stopping.wait(0.25):
                pass
        except KeyboardInterrupt:
            pass
        finally:
            self.shutdown()
        return 0

    def request_shutdown(self, reason: str = "requested") -> None:
        if not self._stopping.is_set():
            self.log.info(f"shutdown requested reason={reason}")
            self._request_saved_credential_cancel("daemon_shutdown")
            self._stopping.set()

    def shutdown(self) -> None:
        if not self._owns_instance:
            return
        with self._shutdown_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        self._stopping.set()
        self._request_saved_credential_cancel("daemon_shutdown")
        try:
            if self._server_sock is not None:
                try:
                    self._server_sock.close()
                except OSError:
                    pass
            if not self._review_mode:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and self.lock_manager.current_operation():
                    time.sleep(0.05)
                self._wait_saved_credential_retry_idle(12.0)
                self.lock_manager.set_blocked("shutting_down")
                self.lock_manager.force_recover("daemon_shutdown")
                stop_res = self._stop_desktop_components()
                self.log.info(f"shutdown stop components: {json.dumps(stop_res, ensure_ascii=False)}")
                self._close_managed_job()
                cleanup = self.manifest.cleanup_paths()
                self.log.info(f"shutdown cleanup paths: {json.dumps(cleanup, ensure_ascii=False)}")
                self.manifest.transition("CLEAN_SHUTDOWN", "daemon_shutdown")
            else:
                self.lock_manager.set_blocked("shutting_down_review")
                self.lock_manager.force_recover("daemon_shutdown_review")
            self.upstream.stop()
            self.events.close(timeout=1.0)
            with self._connections_lock:
                for conn in list(self._connections.values()):
                    conn.closed = True
                    try:
                        conn.sock.close()
                    except OSError:
                        pass
                self._connections.clear()
            self._executor.shutdown(wait=False)
            self._remove_daemon_state_if_owned()
            try:
                final = self.get_status(include_urls=True)
                final["daemon"]["running"] = False
                _atomic_write_json(self.paths["daemon_status"], final)
            except Exception:
                pass
        finally:
            if self._single is not None:
                self._single.release()
            self.log.info("cu-seat-daemon stopped")


def _truncate(text: str, limit: int = 40) -> str:
    cleaned = text.replace("\r\n", "↵").replace("\n", "↵").replace("\r", "↵").replace("\t", "⇥")
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "…"


def _short_program_name(path: str) -> str:
    if not path:
        return ""
    base = os.path.basename(path.rstrip("\\/"))
    return base or path


class DaemonClient:
    def __init__(self, sock: socket.socket, client_id: str, hello: Dict[str, Any], initial_buffer: bytes = b"") -> None:
        self.sock = sock
        self._buffer = bytearray(initial_buffer)
        self.client_id = client_id
        self.hello = hello
        self._write_lock = threading.Lock()
        self._control_seq = 0
        self._closed = False

    def send_raw(self, obj: Dict[str, Any]) -> bool:
        if self._closed:
            return False
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        with self._write_lock:
            try:
                self.sock.sendall(data)
                return True
            except OSError:
                self._closed = True
                return False

    def send_mcp(self, msg: Dict[str, Any]) -> bool:
        return self.send_raw({"op": "mcp", "message": msg})

    def read_obj(self, timeout: Optional[float] = None) -> Optional[Dict[str, Any]]:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            idx = self._buffer.find(b"\n")
            if idx >= 0:
                line = bytes(self._buffer[:idx])
                del self._buffer[: idx + 1]
                try:
                    obj = json.loads(line.decode("utf-8", errors="replace"))
                    return obj if isinstance(obj, dict) else None
                except Exception:
                    continue
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("timed out waiting for daemon IPC")
                self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(65536)
            except socket.timeout:
                if deadline is not None:
                    raise TimeoutError("timed out waiting for daemon IPC")
                return None
            except OSError:
                self._closed = True
                return None
            finally:
                if deadline is not None:
                    try:
                        self.sock.settimeout(None)
                    except OSError:
                        pass
            if not chunk:
                self._closed = True
                return None
            self._buffer.extend(chunk)

    def control(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 30.0) -> Dict[str, Any]:
        self._control_seq += 1
        cid = f"ctl_{os.getpid()}_{self._control_seq}"
        if not self.send_raw({"op": "control", "id": cid, "method": method, "params": params or {}}):
            return make_error("DAEMON_UNAVAILABLE", message="Failed to send IPC control request")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                obj = self.read_obj(timeout=max(0.1, deadline - time.monotonic()))
            except TimeoutError:
                continue
            if obj is None:
                return make_error("DAEMON_UNAVAILABLE", message="cu-seat-daemon IPC closed")
            if obj.get("op") == "control" and obj.get("id") == cid:
                if obj.get("ok"):
                    return {"ok": True, **obj.get("result", {})}
                err = obj.get("error") or {}
                return err if isinstance(err, dict) else make_error("DAEMON_UNAVAILABLE", message=str(err))
        return make_error("DAEMON_UNAVAILABLE", message="Timed out waiting for daemon control response")

    def close(self) -> None:
        self._closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def connect_existing_daemon(
    state_dir: str,
    channel: str,
    *,
    client_id: str = "",
    agent_id: str = "",
    agent_name: str = "",
    timeout: float = 2.0,
) -> Optional[DaemonClient]:
    paths = build_paths(state_dir, channel)
    state = _read_json_file(paths["daemon_state"])
    if not state:
        return None
    if str(state.get("channel") or "") != str(channel or "main"):
        return None
    port = int(state.get("port") or 0)
    token = str(state.get("token") or "")
    if not port or not token:
        return None
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    except OSError:
        return None
    try:
        hello = {
            "op": "hello",
            "token": token,
            "clientId": client_id or f"client-{os.getpid()}-{uuid.uuid4().hex[:6]}",
            "agentId": agent_id or os.environ.get("ANODE_AGENT_ID") or f"mcp-{os.getpid()}-{uuid.uuid4().hex[:6]}",
            "agentName": agent_name or os.environ.get("ANODE_AGENT_NAME") or "MCP Agent",
            "pid": os.getpid(),
        }
        sock.sendall((json.dumps(hello, ensure_ascii=False) + "\n").encode("utf-8"))
        sock.settimeout(timeout)
        buf = bytearray()
        while b"\n" not in buf:
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
        sock.settimeout(None)
        idx = buf.find(b"\n")
        line = bytes(buf[:idx]) if idx >= 0 else bytes(buf)
        extra = bytes(buf[idx + 1 :]) if idx >= 0 else b""
        reply = json.loads(line.decode("utf-8", errors="replace")) if line else {}
        if not reply.get("ok"):
            sock.close()
            return None
        return DaemonClient(sock, str(reply.get("clientId") or ""), reply, extra)
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        return None


def _spawn_detached(cmd: List[str]) -> bool:
    try:
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "close_fds": True,
        }
        if os.name == "nt":
            base = 0x00000008 | 0x00000200
            try:
                subprocess.Popen(cmd, creationflags=base | 0x01000000, **kwargs)
                return True
            except OSError:
                subprocess.Popen(cmd, creationflags=base, **kwargs)
                return True
        subprocess.Popen(cmd, start_new_session=True, **kwargs)
        return True
    except Exception:
        return False


def ensure_daemon(
    state_dir: str,
    channel: str,
    anode_exe: str,
    *,
    spawn_options: Optional[List[str]] = None,
    client_id: str = "",
    agent_id: str = "",
    agent_name: str = "",
    timeout: float = 12.0,
) -> Optional[DaemonClient]:
    client = connect_existing_daemon(
        state_dir, channel, client_id=client_id, agent_id=agent_id, agent_name=agent_name
    )
    if client is not None:
        return client
    paths = build_paths(state_dir, channel)
    state = _read_json_file(paths["daemon_state"])
    if state and not _pid_alive(int(state.get("pid") or 0)):
        _remove_file(paths["daemon_state"])
    cmd = [
        sys.executable,
        DAEMON_SCRIPT,
        "serve",
        "--channel",
        channel,
        "--state-dir",
        os.path.abspath(state_dir),
        "--anode-exe",
        os.path.abspath(anode_exe),
    ] + list(spawn_options or [])
    _spawn_detached(cmd)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.1)
        client = connect_existing_daemon(
            state_dir, channel, client_id=client_id, agent_id=agent_id, agent_name=agent_name, timeout=1.0
        )
        if client is not None:
            return client
    return None


def _standalone_status(state_dir: str, channel: str, anode_exe: str) -> Dict[str, Any]:
    st = None
    if os.path.exists(anode_exe):
        creation_flags = 0x08000000 if os.name == "nt" else 0
        try:
            r = subprocess.run(
                [anode_exe, "--channel", channel, "status", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=5, creationflags=creation_flags,
            )
            if r.stdout.strip():
                st = json.loads(r.stdout)
        except Exception:
            st = None
    anode_state = st.get("state") if isinstance(st, dict) else "stopped"
    credential_fields = SeatDaemon._credential_status_fields(st if isinstance(st, dict) else None)
    state = "STOPPED"
    if isinstance(st, dict) and st.get("state") == "ready" and st.get("loginComplete") is True:
        state = "READY"
    elif isinstance(st, dict) and (
        st.get("signInPrompt")
        or str(st.get("state") or "").lower() in ("auth_required", "signin_required", "login", "logon-error")
        or credential_fields["credentialRejected"]
        or str(credential_fields["credentialState"] or "").lower() in ("missing", "invalid", "read-error", "rejected", "failed")
    ):
        state = "AUTH_REQUIRED"
    elif isinstance(st, dict) and str(st.get("state") or "").lower() in ("starting", "starting-agent", "connecting", "signing-in"):
        state = "STARTING"
    elif isinstance(st, dict) and str(st.get("state") or "").lower() in ("error", "detached", "stopping"):
        state = "ERROR"
    return {
        "ok": True,
        "state": state,
        "runId": None,
        "sessionId": st.get("session") if isinstance(st, dict) else None,
        "loginComplete": bool(st.get("loginComplete")) if isinstance(st, dict) else False,
        "anode": {
            "state": anode_state,
            "session": st.get("session") if isinstance(st, dict) else None,
            "uptimeSeconds": st.get("uptimeSeconds") if isinstance(st, dict) else 0,
            "signInPrompt": st.get("signInPrompt") if isinstance(st, dict) else False,
            "loginComplete": st.get("loginComplete") if isinstance(st, dict) else False,
            "lease": (st.get("lease") or {}) if isinstance(st, dict) else {},
            "credentialState": credential_fields["credentialState"],
            "credentialUser": credential_fields["credentialUser"],
            "credentialRejected": credential_fields["credentialRejected"],
            "lastError": credential_fields["lastError"],
        },
        "seatStream": {"alive": False, "reason": "daemon_not_running"},
        "seatFloatView": {"alive": False, "reason": "daemon_not_running"},
        "desktopLock": {"ok": True, "locked": False, "epoch": None},
        "reset": {"state": "IDLE", "steps": []},
        "lastError": None,
        "credential": {
            "state": credential_fields["credentialState"],
            "user": credential_fields["credentialUser"],
            "rejected": credential_fields["credentialRejected"],
            "lastError": credential_fields["lastError"],
        },
        "credentialRetry": SeatDaemon._empty_credential_retry_state(),
        "recovery": {"review": False, "error": None, "last": None},
        "daemon": {"running": False, "channel": channel},
    }


def parse_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--channel", default=os.environ.get("ANODE_CHANNEL") or "main")
    parser.add_argument("--state-dir", default=DEFAULT_STATE_DIR)
    parser.add_argument("--anode-exe", default=DEFAULT_ANODE_EXE)


def parse_serve_args(argv: List[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="seat_daemon.py serve")
    parse_common_args(p)
    p.add_argument("--stream-port", type=int, default=18920)
    p.add_argument("--stream-fps", type=int, default=8)
    p.add_argument("--stream-quality", type=int, default=75)
    p.add_argument("--stream-max-width", type=int, default=1280)
    p.add_argument("--no-stream", action="store_true")
    p.add_argument("--no-float-view", action="store_true")
    p.add_argument("--redact-type", action="store_true")
    p.add_argument("--log-stderr", action="store_true")
    return p.parse_args(argv)


def ctl_main(argv: List[str]) -> int:
    p = argparse.ArgumentParser(prog="seat_daemon.py ctl")
    p.add_argument("command", choices=["status", "ensure", "stop-desktop", "reset", "shutdown"])
    parse_common_args(p)
    p.add_argument("--stream", action="store_true")
    p.add_argument("--float-view", action="store_true")
    auth_group = p.add_mutually_exclusive_group()
    auth_group.add_argument("--allow-sign-in", action="store_true")
    auth_group.add_argument("--use-saved-credential", action="store_true")
    p.add_argument("--no-spawn", action="store_true")
    p.add_argument("--ttl-ms", type=int, default=300000)
    p.add_argument("--owner-name", default="cu-seat-cli")
    p.add_argument("--no-stream", action="store_true")
    p.add_argument("--no-float-view", action="store_true")
    p.add_argument("--redact-type", action="store_true")
    args = p.parse_args(argv)
    state_dir = os.path.abspath(args.state_dir)
    anode_exe = os.path.abspath(args.anode_exe)
    client: Optional[DaemonClient] = None
    if args.command == "status":
        client = connect_existing_daemon(
            state_dir, args.channel, client_id="cu-seat-cli", agent_id="cu-seat-cli", agent_name="cu-seat-cli"
        )
        if client is None:
            print(json.dumps(_standalone_status(state_dir, str(args.channel or "main"), anode_exe), ensure_ascii=False, indent=2))
            return 0
        result = client.control("status")
        client.close()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1
    if args.command == "shutdown":
        client = connect_existing_daemon(
            state_dir, args.channel, client_id="cu-seat-cli", agent_id="cu-seat-cli", agent_name="cu-seat-cli"
        )
        if client is None:
            print(json.dumps({"ok": True, "daemon": {"running": False}}, ensure_ascii=False, indent=2))
            return 0
        result = client.control("shutdown")
        client.close()
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result.get("ok") else 1
    spawn_opts: List[str] = []
    if args.no_stream:
        spawn_opts.append("--no-stream")
    if args.no_float_view:
        spawn_opts.append("--no-float-view")
    if args.redact_type:
        spawn_opts.append("--redact-type")
    client = ensure_daemon(
        state_dir,
        args.channel,
        anode_exe,
        spawn_options=spawn_opts,
        client_id="cu-seat-cli",
        agent_id="cu-seat-cli",
        agent_name=args.owner_name,
    )
    if client is None:
        print(json.dumps(make_error("DAEMON_UNAVAILABLE", message="Unable to connect or start cu-seat-daemon"), ensure_ascii=False, indent=2))
        return 1
    cancelled_ensure_active = False
    if args.command in ("stop-desktop", "reset"):
        cancel_result = client.control("cancel_ensure", {}, timeout=10.0)
        cancelled_ensure_active = bool(cancel_result.get("ok") and cancel_result.get("active"))
    lock = client.control("lock.acquire", {"ownerName": args.owner_name, "ttlMs": args.ttl_ms})
    if (
        not lock.get("ok")
        and cancelled_ensure_active
        and args.command in ("stop-desktop", "reset")
        and lock.get("code") in ("DESKTOP_LOCKED", "LOCK_NOT_OWNER", "LOCK_EXPIRED")
    ):
        lock_deadline = time.monotonic() + 20.0
        while time.monotonic() < lock_deadline:
            time.sleep(0.25)
            lock = client.control("lock.acquire", {"ownerName": args.owner_name, "ttlMs": args.ttl_ms})
            if lock.get("ok") or lock.get("code") not in ("DESKTOP_LOCKED", "LOCK_NOT_OWNER", "LOCK_EXPIRED"):
                break
    result: Dict[str, Any]
    if not lock.get("ok"):
        result = lock
    else:
        token = lock.get("lockToken")
        epoch = lock.get("epoch")
        try:
            if args.command == "ensure":
                result = client.control(
                    "ensure",
                    {
                        "allowSignIn": args.allow_sign_in,
                        "useSavedCredential": args.use_saved_credential,
                        "withStream": args.stream,
                        "withFloatView": args.float_view,
                    },
                    timeout=240.0,
                )
            elif args.command == "stop-desktop":
                result = client.control("stop_desktop", {"lockToken": token, "epoch": epoch}, timeout=120.0)
            elif args.command == "reset":
                result = client.control("reset", {"lockToken": token, "epoch": epoch}, timeout=120.0)
            else:
                result = make_error("INVALID_ARGUMENT", message=f"Unsupported command: {args.command}")
        finally:
            try:
                client.control("lock.release", {"lockToken": token, "epoch": epoch}, timeout=10.0)
            except Exception:
                pass
    client.close()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result.get("ok"):
        return 0
    code = result.get("code")
    if args.command == "ensure" and code in ("AUTH_REQUIRED", "DESKTOP_NOT_READY"):
        return 3
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    args_list = list(argv if argv is not None else sys.argv[1:])
    if not args_list or args_list[0] in ("-h", "--help"):
        print("usage: seat_daemon.py {serve|ctl} ...")
        return 0
    cmd = args_list.pop(0)
    if cmd == "serve":
        args = parse_serve_args(args_list)
        daemon = SeatDaemon(args)
        return daemon.serve()
    if cmd == "ctl":
        return ctl_main(args_list)
    print(f"unknown command: {cmd}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
