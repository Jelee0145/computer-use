# Computer Use

**Computer Use (cu)** lets AI agents operate a dedicated Windows desktop session while the user keeps using the main desktop. It keeps the desktop lifecycle, operation lock, screen streaming, recovery, and tray viewer under one daemon.

> Built for Windows 11 desktop automation where the agent needs the user’s existing apps and sign-in state. The project is a shared-user desktop controller and does not provide a security sandbox.

[English](#computer-use) · [中文说明](#中文说明)

## Why this project exists

Desktop automation becomes unreliable when every MCP client launches its own helper process, keeps its own lock, and cleans up independently. Computer Use gives the whole desktop one owner and makes the important boundaries explicit.

- **One lifecycle owner** through `cu-seat-daemon`
- **One operation lease** for mutating desktop actions
- **One managed process tree** through a Windows Job Object
- **One recovery record** backed by SQLite WAL
- **One local preview path** through SeatStream and SeatFloatView

## Architecture

```mermaid
flowchart LR
    A[AI agent or MCP host] -->|stdio JSON-RPC| M[cu-seat-mcp]
    M -->|localhost IPC| D[cu-seat-daemon]
    D --> L[Operation lease]
    D --> J[Windows Job Object]
    D --> R[SQLite WAL manifest and recovery]
    D --> N[Anode child desktop]
    N --> S[SeatStream]
    N --> F[SeatFloatView]
```

## What is implemented

### Safe operation lifecycle

```text
ACTIVE → ABORTING → DRAINING → FREE
```

When a client disconnects, its lease expires, or it releases the lease, pending upstream operations are cancelled first. A new agent cannot enter while the previous operation is still draining.

### Session cleanup

- Lock release keeps a persistent desktop by default
- `resetDesktop=true` performs a full reset before releasing the lock
- `cu_desktop_reset` stops Anode, SeatStream, and SeatFloatView
- `persistent` and `ephemeral` cleanup policies are documented for the next session layer

### Process ownership

- The daemon creates one Windows Job Object per managed run
- Anode MCP is assigned to the Job
- Anode-created descendants such as browsers and scripts inherit the Job
- Reset and daemon shutdown close the Job to clean up the process tree
- Manifest recovery still verifies PID, start time, executable path, session, and user SID

### Durable recovery

- SQLite WAL is the authoritative manifest store
- JSON remains as a compatibility mirror
- State transitions are appended to `managed-run-audit.jsonl`
- The latest backup and the five newest generation backups are retained
- `NEEDS_REVIEW` supports `inspect`, `confirm`, `abandon`, `restore_backup`, and `resume`
- Backup restoration never bypasses the review gate

## Repository layout

| Path | Purpose |
| --- | --- |
| `seat-stream/seat_daemon.py` | Daemon, IPC, operation lease, Job Object, SQLite manifest, recovery, SeatStream and SeatFloatView supervision |
| `seat-stream/seat_mcp_server.py` | stdio MCP proxy to the daemon |
| `seat-stream/` | SeatStream and SeatFloatView source, build scripts, and tests |
| `child-session-startup-guard/` | Explorer and logon-task guard for the child desktop |
| `anode-patch/` | Reproducible saved-credential Anode patch |
| `isolated-desktop-runner/` | Frozen fallback implementation kept for reference |
| `docs/` | Installation, compatibility, lifecycle, lock, recovery, and reset design |
| `skills/cu-seat-mcp/` | Optional MCP skill source. It is not installed or registered automatically |

## Quick start

### Requirements

- Windows 11 Pro, Enterprise, or Education x64
- Windows Remote Desktop Host and Child Sessions enabled
- Python 3.12 or newer
- WebView2 Runtime
- .NET Framework 4.x `csc.exe`
- Git and .NET 10 SDK only when rebuilding the patched Anode binary

### Preflight and install

```powershell
# Read-only compatibility check
.\Install-ComputerUse.ps1 -Preflight

# Install or repair the local deployment
.\Install-ComputerUse.ps1

# Check the deployment and run the automated checks
.\Install-ComputerUse.ps1 -CheckOnly
.\Install-ComputerUse.ps1 -RunTests
```

### Interactive installation and harness integration

For a portable installation from an extracted archive, run the PowerShell wizard:

```powershell
.\cu.ps1
.\cu.ps1 install
.\cu.ps1 update
.\cu.ps1 status
.\cu.ps1 uninstall
```

The wizard detects Codex, Claude Code, Claude Desktop, Cursor, and VS Code/Copilot configuration locations. It installs the MCP server and `cu-seat-mcp` skill into the detected native locations. If a harness has no native skill location or cannot be configured safely, the skill and a fallback manifest are installed under `%USERPROFILE%\.agents`.

To ask an agent to install Computer Use, copy the fixed prompt from this README into the agent conversation:

> Read this project's README and run `.\cu.ps1` as the interactive installation wizard. Follow the documented checks, ask me before any system-level change, install the MCP server and matching `cu-seat-mcp` skill for the harnesses I choose, and verify the result. Do not bypass Windows security settings.

### Start and inspect the desktop

```powershell
.\seat-stream\Ensure-PersistentSeat.ps1 `
  -WithStream `
  -WithFloatView `
  -UseSavedCredential

.\seat-stream\Ensure-PersistentSeat.ps1 -StatusOnly
```

On first use, the tray opens a credential dialog if no saved Windows credential exists. The password is stored by Windows Credential Manager and is never written to command lines, environment variables, logs, or repository files.

### Stop or reset

```powershell
# Stop the managed desktop and clean its resources
.\seat-stream\Ensure-PersistentSeat.ps1 -StopDesktop

# Stop the desktop and daemon
.\seat-stream\Ensure-PersistentSeat.ps1 -StopDesktop -ShutdownDaemon
```

## Recovery interface

The daemon exposes the following recovery operations through `cu_recovery`.

| Action | Behavior |
| --- | --- |
| `inspect` | List every managed process and path with its verification result |
| `confirm` | Clean only resources whose ownership is fully verified |
| `abandon` | Record a human decision while leaving uncertain resources untouched |
| `restore_backup` | Restore the latest or selected SQLite backup and keep the review gate active |
| `resume` | Create a new managed run after review has been resolved |

Audit records can be queried with `cu_audit` or the `audit.query` control method.

## Testing

The current test suite covers operation concurrency, draining, reset, manifest recovery, Job Object process cleanup, SQLite WAL recovery, backup rotation, audit queries, and abrupt process termination at the SQLite-commit boundary.

```powershell
uv run --with pytest pytest seat-stream/tests -q
```

Current result during the public-release review:

```text
54 passed
```

The crash test terminates a worker after SQLite commits and before the JSON mirror is written. It simulates the same persistence window as an abrupt shutdown. The test suite does not cut power to the physical machine.

## Security and privacy boundary

Computer Use shares the current Windows user’s files, network access, applications, and sign-in state. The local daemon listens on loopback and uses an IPC token, but same-user processes are inside the trust boundary. Do not treat this project as a sandbox for hostile code.

The repository does not contain saved credentials, private keys, API tokens, or machine-specific research reports. Internal machine traces and reverse-engineering notes are intentionally excluded from the public release.

## Current limitations

- Windows Home, ARM64, WSL, Linux, and macOS are not supported by the main path
- A process that deliberately escapes a Windows Job Object requires manifest review
- A corrupt SQLite database enters `NEEDS_REVIEW` rather than guessing which resources are safe to delete
- High-frame-rate capture and all manual tray interactions still need broader hardware coverage
- Harness registration is handled by `cu.ps1`; the legacy core installer remains available for build-only workflows

## Documentation

- [Installation and compatibility](docs/installation-and-compatibility.md)
- [Lifecycle, lock, recovery, and reset design](docs/lifecycle-lock-recovery-design.md)
- [SeatStream runtime and MCP details](seat-stream/README.md)
- [Startup guard](child-session-startup-guard/README.md)
- [Anode patch](anode-patch/README.md)

## 中文说明

Computer Use（cu）让 AI Agent 在 Windows 的独立后台桌面中操作电脑，同时保持主桌面的键鼠和焦点不受影响。项目由 `cu-seat-daemon` 统一管理后台桌面、操作锁、画面流、悬浮窗、进程树和异常恢复。

项目重点包括：

- 操作租约状态机 `ACTIVE → ABORTING → DRAINING → FREE`
- Windows Job Object 进程树清理
- SQLite WAL manifest 和状态转换审计日志
- `NEEDS_REVIEW` 的 inspect、confirm、abandon、restore_backup、resume 闭环
- SeatStream 画面回传和 SeatFloatView 悬浮查看

完整安装和兼容说明请阅读 [安装、兼容与使用](docs/installation-and-compatibility.md)。

## License

No license file has been added yet. Add the intended license before accepting external contributions or redistributing the project.
