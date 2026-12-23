# Anode saved-credential patch

This directory makes the Anode changes reproducible from the upstream source.

## Baseline

- Repository: `https://github.com/skulitom/Anode.git`
- Commit: `a73f5e108fc2c27d148fbfdabda0f2b0d9119be6`
- Patch: `anode-saved-credential.patch`
- SDK: .NET SDK 10.0.14 or newer 10.x

The patch adds:

- `anode up --hidden --saved-credential`
- direct `CredReadW` access to the tray's Windows Credential Manager entry
- password injection through `IMsTscNonScriptable.put_ClearTextPassword`
- password clearing with `ResetPassword` after disconnect or startup failure
- redacted status fields for saved, accepted, rejected, locked, missing, invalid, read-error and transient states
- explicit `localhost` RDP certificate trust based on the listener's actual certificate
- distinct handling for disconnect reason `2055` (sign-in rejection) and `3335` (temporary SAM account lockout)
- removal of the exact `CrossDeviceResume.exe` AppX-container error dialog that `sihost` can show in a same-user child session

Passwords never enter command-line arguments, environment variables, pipes, logs or JSON status files. Anode reads the existing Computer Use credential directly, injects it into the ActiveX control, and wipes its temporary buffers.

## Build and install

Prefer the root installer for a normal installation. It resolves Python, the
.NET SDK, Git, and the portable Anode target automatically:

```powershell
.\Install-ComputerUse.ps1

# Rebuild only Anode after stopping the desktop and daemon
.\Install-ComputerUse.ps1 -ForceBuild
```

For direct control of the patch build, run from the repository root:

```powershell
# Clone the pinned upstream commit if work\anode-src is absent, then build
.\anode-patch\build.ps1 -CloneIfMissing

# Publish and replace the portable executable used by the tray/daemon
.\anode-patch\build.ps1 -Install
```

`build.ps1` automatically searches `COMPUTER_USE_DOTNET`, `work\dotnet-sdk`,
`PATH`, and `Program Files` for a .NET 10 SDK. Pass `-DotNetExe <path>` only
when the host has an unusual layout. Git is required because the script checks
the pinned upstream commit and applies the patch.

The script verifies the upstream commit, applies the patch only once, publishes
a self-contained single-file executable, runs `selftest --quick`, and prints
its SHA-256. `-Install` refuses to overwrite an `anode.exe` currently running
from the portable target.

If this computer will not rebuild from source, pass a prebuilt patched binary
to the root installer instead:

```powershell
.\Install-ComputerUse.ps1 -AnodeExe 'C:\path\to\anode.exe'
```

## Windows prerequisites

The RDP host must use the Windows-managed certificate in `LocalMachine\Remote Desktop`. The patched viewer writes that certificate's DER SHA-256 into:

```text
HKCU\Software\Microsoft\Terminal Server Client\Servers\localhost
CertHash = REG_BINARY
```

When a Microsoft account has only been used with a Windows Hello PIN, Windows 11 may reject the otherwise-correct password over NLA. One interactive full sign-in with the Microsoft account password after enabling password sign-in establishes the password logon provider for the current parent session; subsequent child launches can reuse the saved password. Locking and unlocking with PIN does not change that parent provider. A later full sign-out/restart followed by PIN-only sign-in has not yet been regression-tested, so if `2055` returns, run `seat-stream/Diagnose-RdpLogin.ps1` before retrying or changing the saved credential. If the password changes, update both the Microsoft account and the tray credential.

The daemon stops immediately after an authentication rejection instead of replaying the password. This avoids the workstation policy of 10 failed attempts in 10 minutes locking the account (`3335`).

On Windows 11 build `26300.9974`, a child session can start correctly while `sihost` shows an error box for `MicrosoftWindows.Client.CBS\CrossDeviceResume.exe`: the process cannot join the desktop AppX container already owned by the parent session (AppModel-Runtime events `208`/`212`, `0x80070005`). This is not an authentication, password or RDP-certificate failure. `StartupFailureDialogCleanup` runs inside the seat host for `45` seconds and only touches a visible top-level `sihost` `#32770` window in the verified child session whose title contains both `MicrosoftWindows.Client.CBS` and `CrossDeviceResume.exe`. It posts `WM_CLOSE` first; after `750 ms` it may activate only the default IDOK `Button` if `DM_GETDEFID` agrees. It never injects mouse or keyboard input, changes focus, touches the parent desktop, or edits system packages and policies.

## Verification

Verified on 2026-12-22 with Windows build 26300:

- Release build: 0 warnings, 0 errors
- `anode.exe selftest --quick`: all checks passed
- real saved-credential launch: one attempt
- child session: `8`
- `loginComplete=true`, `agentReady=true`
- `credentialState=accepted`
- console session `7` remained Active
- `viewerVisible=false`; `SeatFloatView` showed with `fgUnchanged=true`
- SeatStream captured session `8` frames at about 7 fps
- MCP `seat_status` and `cu_preview_status` succeeded; `tools/list` returned 46 tools
- sessions `13` and `14` each logged exactly one `dismissed startup failure dialog ... CrossDeviceResume.exe` action, had no remaining matching window, kept console session `7` Active, and ran SeatStream at about `7.5 fps`
- with the same daemon PID kept alive across `stop-desktop` and a new saved-credential ensure, the old upstream MCP PID was reaped, a new MCP PID was started, `seat_run` launched SeatStream for session `14`, and `seat_windows` returned successfully
- installed Release SHA-256: `D6BB60051CBD65977C8E11CE7DBDA3C1AA95D96A0CD4440563FEFB2899B8C5F3`
