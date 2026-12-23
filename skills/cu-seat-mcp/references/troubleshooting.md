# cu-seat-mcp troubleshooting

Read the error code from `structuredContent` when present; some upstream tools return
their JSON only in `content[0].text`. Prefer `cu_preview_status` for state inspection
because its structured response is stable.

## Lock and readiness failures

### `DESKTOP_LOCKED`

Another connection owns the daemon lock. Query `cu_desktop_lock action="status"` and wait
until it is idle. Respect `retryAfterMs`. A disconnected owner, a dead client process, or
an expired TTL releases the lock automatically. Do not reuse another owner's token, kill
the owner, or invoke reset to take over.

### `LOCK_NOT_OWNER` or `LOCK_EXPIRED`

The supplied daemon `lockToken` and `epoch` do not belong to the current connection, or
the lock expired or was released. An in-flight action may have been aborted or may have
partly completed. Stop and observe visible state; never replay uncertain input.

Recover with `cu_preview_status`, `cu_desktop_lock action="status"`, and
`seat_status`. When the lock is idle and the seat is still ready, acquire a fresh daemon
lock, then acquire or renew the Anode lease as appropriate, observe again, and continue.
If the Anode lease is still owned, do not start a second desktop.

### `DESKTOP_NOT_READY`

`STARTING` is transient; wait and query `cu_preview_status` again without opening a
foreground fallback. If the state is `STOPPED`, MCP will not start the child session.
Use `Ensure-PersistentSeat.ps1 -WithStream -WithFloatView -UseSavedCredential` only after
the user authorized background desktop work and a credential is already saved.

## Authentication failures

### `AUTH_REQUIRED`, RDP `2055`, or `credentialRejected: true`

Stop. Do not retry the password, open a foreground prompt, or ask the user to paste a
password into chat.

Run the read-only diagnostic first from the repository root:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\seat-stream\Diagnose-RdpLogin.ps1 -AsJson
```

Check `accountLocked`, `daemon.coreSessionReady`, `logonProviderName`, and
`rdpListener.certHashMatches` before concluding that the saved password is wrong.
`2055` can occur when the current Windows logon provider cannot supply password
material to the child session, or when the RDP listener certificate/trust path is
invalid. A complete Windows password sign-in by the user may be required for a
Microsoft account whose console session was established with PIN/NGC. The agent must
not sign out, lock, or change the logon provider.

If the credential is missing or was changed, the user updates it through the tray
credential dialog:

```powershell
.\seat-stream\SeatFloatView.exe --credential-dialog
```

Do not operate that dialog or type into it.

### RDP `3335` or `accountLocked: true`

Windows has locked the account after repeated failed attempts. Stop all retries and
wait for the account lock period to expire. Do not change credentials or loop the
startup command while locked.

### `CrossDeviceResume.exe` access-denied dialog

On Windows 11, this can be a desktop AppX container conflict between the console and
child sessions, not an authentication failure. Current Anode builds dismiss only the
matching `sihost` dialog inside the child session. Check
`seat_windows(query="CrossDeviceResume")` and `anode.log` for `dismissed startup failure
dialog`. Do not modify the system package, global policy, or console desktop to clear it.

## Recovery and transport failures

### `NEEDS_REVIEW` or `RECOVERY_REQUIRES_REVIEW`

Stop all mutating calls. Read `recovery` from `cu_preview_status`, plus
`%LOCALAPPDATA%\Anode\managed-run.json` and the daemon log. Do not delete state or
manifest files, kill guessed PIDs, or repeat reset when ownership is uncertain. Report the
exact uncertain resource and request human review.

### `DAEMON_UNAVAILABLE`

The MCP proxy lost its local IPC connection. The daemon may still be running with the
session intact. Query `cu_preview_status` again after `retryAfterMs`; if the MCP process
cannot reconnect, reopen the MCP connection or use a new thread. Do not reset the desktop
or replay a command that may have started.

### `Pipe is broken` or `connection lost during 'run'`

This is the known stale upstream `anode.exe mcp` pipe after a desktop stop/restart.
Current daemon code recycles that upstream MCP and safely retries only the known
`seat_run` failure once. For other uncertain operations, inspect
`seat_job(action="list")` and `cu_preview_status` first. Never blindly replay input.

### Snapshot or element reference rejected

Observe the window again. Snapshots and element IDs are single-use and expire after any
action, including an action that fails. Do not mix IDs from different observations.

### State shows `LOCKED` while working

`cu_preview_control action="status"` can report overall state `LOCKED` while your own
daemon lock is held. This is expected; inspect `desktopLock`, `anode.lease`, and
`lastError` instead of treating the overall label as a failure.

## Read-only local evidence

These files live under `%LOCALAPPDATA%\Anode`:

- `cu-seat-status.json`: merged daemon state. Non-default channels add a channel suffix.
  The file can contain authenticated local SeatStream URLs, so do not attach raw contents
  or print token values.
- `cu-seat-daemon.log`: daemon lifecycle, locks, recovery, and component supervision.
- `seat-mcp.log`: stdio proxy and IPC events.
- `anode.log`: child-session startup and dialogs.
- `seat-stream.log`, `seat-floatview.log`: preview component logs.
- `managed-run.json`: owned process and path manifest used for recovery.

To verify focus behavior, inspect `seat-floatview.log` for
`SHOW_NOACTIVATE ... fgUnchanged=True` and the matching `HIDE` entry. Do not judge focus
only by comparing a foreground-window snapshot before and after a test: the user may
change their own active window while the background task runs.

Local checks from the repository root:

```powershell
.\seat-stream\Ensure-PersistentSeat.ps1 -StatusOnly
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\seat-stream\Diagnose-RdpLogin.ps1 -AsJson
```

Do not use destructive reset, process killing, registry edits, startup-entry changes, or
the archived Win32 desktop fallback as an automatic response to an unknown error.
