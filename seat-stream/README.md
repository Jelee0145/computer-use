# SeatStream

SeatStream captures the managed Windows desktop and exposes a local HTTP viewer. SeatFloatView provides a tray icon and a non-activating WebView2 overlay. Both components are owned and supervised by `cu-seat-daemon`.

## Components

| File | Purpose |
| --- | --- |
| `seat_daemon.py` | Daemon lifecycle, IPC, operation lease, recovery, Job Object, and component supervision |
| `seat_mcp_server.py` | stdio MCP proxy to the daemon |
| `Program.cs` | SeatStream capture loop and local HTTP server |
| `HttpStreamServer.cs` | Loopback HTTP server with token authentication and Host validation |
| `ViewerHtml.cs` | Offline viewer page and event timeline |
| `SeatFloatView.cs` | WebView2 overlay and tray integration |
| `SeatTray.cs` | Portable tray controls and credential entry point |
| `DesktopCredential.cs` | Windows Credential Manager integration |
| `Start-SeatStream.ps1` | Safe stream start and process identity checks |
| `Start-SeatFloatView.ps1` | Safe overlay start and process identity checks |
| `tests/` | Daemon, lock, recovery, process tree, SQLite WAL, and launcher tests |

## Runtime model

```text
MCP host
  → cu-seat-mcp
  → cu-seat-daemon
      ├─ Anode child desktop
      ├─ Windows Job Object
      ├─ SQLite WAL manifest
      ├─ SeatStream
      └─ SeatFloatView
```

The daemon owns the desktop lifecycle. MCP clients share one daemon and one Anode MCP upstream. Mutating actions require a connection-bound operation lease.

```text
ACTIVE → ABORTING → DRAINING → FREE
```

A released or expired lease does not automatically reset a persistent desktop. Use `cu_desktop_reset` or `resetDesktop=true` when the task must leave a clean desktop.

## Local HTTP security

- The server binds to `127.0.0.1`
- Every request requires the generated stream token
- Tokens are accepted from `X-Stream-Token` or the viewer URL
- Invalid tokens and invalid Host headers return `403`
- The public release has no unauthenticated `--no-token` mode

The state file contains local viewer metadata and a bearer token. Treat it as a local secret and do not copy it into logs, tickets, screenshots, or public documentation.

## MCP helper tools

The daemon adds lifecycle tools beside the upstream Anode tools.

| Tool | Purpose |
| --- | --- |
| `cu_desktop_lock` | Acquire, heartbeat, inspect, or release the operation lease |
| `cu_desktop_reset` | Stop the managed desktop and clean its resources |
| `cu_recovery` | Inspect, confirm, abandon, restore, or resume a recovery state |
| `cu_audit` | Query state-transition audit events |
| `cu_preview_status` | Read merged desktop and component status |
| `cu_preview_control` | Start, stop, or inspect SeatStream and SeatFloatView |
| `cu_preview_event` | Send a local viewer annotation |

## Build

```powershell
.\seat-stream\build.ps1
```

The build uses the Windows .NET Framework compiler and the WebView2 assemblies under `lib/`. The installer can rebuild the components when needed.

## Run

```powershell
.\seat-stream\Ensure-PersistentSeat.ps1 -WithStream -WithFloatView -UseSavedCredential
.\seat-stream\Ensure-PersistentSeat.ps1 -StatusOnly
```

The first saved-credential start opens the user-operated credential dialog when necessary. The password is stored by Windows Credential Manager and does not enter command arguments, environment variables, logs, or repository files.

## Tests

```powershell
uv run --with pytest pytest seat-stream/tests -q
```

The suite covers lease concurrency, DRAINING, reset, manifest recovery, Job Object cleanup, SQLite WAL recovery, backup rotation, audit queries, and abrupt process termination at the SQLite commit boundary.

## Related documentation

- [Installation and compatibility](../docs/installation-and-compatibility.md)
- [Lifecycle, lock, recovery, and reset design](../docs/lifecycle-lock-recovery-design.md)
- [Startup guard](../child-session-startup-guard/README.md)
- [Anode patch](../anode-patch/README.md)