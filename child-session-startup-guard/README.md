# ChildSessionStartupGuard

零外部依赖的 Windows 子会话 Explorer 自启阻断工具，基于 `.NET Framework` 自带 `csc.exe` 编译，无需安装 SDK，也无需管理员权限。

## 构建

正常安装优先运行仓库根目录的 `Install-ComputerUse.ps1`；安装器会检查源码时间并在需要时编译本组件。只重建启动守卫时：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\child-session-startup-guard\build.ps1
```

构建脚本会自动查找 `Framework64` 或 `Framework` 下的 .NET Framework 4.x `csc.exe`，编译后立即执行 `ChildSessionStartupGuard.exe --check`。产物为同目录的 `ChildSessionStartupGuard.exe`，不需要管理员权限。完整的项目兼容条件与安装流程见根目录 [docs/installation-and-compatibility.md](../docs/installation-and-compatibility.md)。

## 原理

工具在父会话（主桌面）运行并按 `15 ms` 间隔监听 `WTSGetChildSessionId` 与 `WTSEnumerateSessions`。一旦发现新的子会话编号（严格跳过会话 `0`、无效值 `0xFFFFFFFF` 以及父会话本身），立即通过 `RegCreateKeyExW` 加 `REG_OPTION_VOLATILE` 在 `HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\SessionInfo\<childId>` 下预创建以下易失子键。

- `RunStuffHasBeenRun`
- `StartupHasBeenRun`
- `LogonSoundHasBeenPlayed`

该工具不会触碰 `UserInitHasBeenRun`，因此 `explorer.exe` 与 `ctfmon.exe` 仍能正常启动。同时不会修改 `HKCU\Run`、`HKLM\Run` 或主桌面会话的状态。

## 常用命令

```powershell
# 只读查看当前会话、SM_REMOTESESSION 与已有 SessionInfo 子键
.\ChildSessionStartupGuard.exe --check

# 在父会话后台挂起监听（建议在启动子会话之前启动）
.\ChildSessionStartupGuard.exe --watch --log guard.log --poll-ms 15 --max-seconds 600 --stop-file guard.stop

# 手动对指定子会话编号执行一次预创建（拒绝 0 与当前父会话）
.\ChildSessionStartupGuard.exe --protect-once 5
```

## 拦截范围与边界

- **可拦截** 全部由 `explorer.exe` 读取的自启入口，包括 `HKCU/HKLM Run`、`WOW6432Node\Run`、`RunOnce` 以及用户和公共 `Startup` 文件夹（例如 `Steam`、`GameViewer.exe`、`tailscale-ipn.exe`、`RtkAudUService64.exe`、`Pebrel.lnk`）。
- **脚本层额外拦截** `Start-CleanAnode.ps1` 会暂挂并恢复当前用户可写的非微软 `Limited` 登录任务。2026-12-22 的真实启动中，`\PowerToys\Autorun for example-user` 与 `\GoogleUser\GoogleUpdater\...` 均在子会话启动窗口内暂挂，并在就绪缓冲期后成功恢复。
- **仍不会拦截** Highest 任务、任务文件 ACL 不允许当前用户写入的任务以及服务注入的会话代理，例如 `\ASUS\ledcontrolservice3_sdk`、`\WSLDashboard\WSLDashboardTask`、`RtkAudUService64_BG`、`GameViewerService` 和 `\Microsoft\Office\...`。这些入口可能让 `RtkAudUService64`、`ledcontrolservice3`、`GameViewerServer` 或短暂 `opushutil` 进入子会话；当前实测它们没有抢占主桌面焦点。若要求会话内绝对零第三方自启动，才需要用户知情后的管理员级策略。
- **UWP 错误框不在此工具范围** `sihost.exe` 启动 `CrossDeviceResume.exe` 时可能因同一账户的主/子会话 AppX 容器冲突弹出错误框。它由 Anode 子会话宿主的严格匹配清理器处理，不修改系统包或全局策略。

## 一键干净启动 `Start-CleanAnode.ps1`

`Start-CleanAnode.ps1` 把易失键拦截与登录计划任务暂挂结合在一起，无需管理员权限，也不永久改动任何系统设置。

- 自动发现所有当前用户可写的非微软 `MSFT_TaskLogonTrigger` 任务（使用纯 `.NET` `[System.IO.File]::GetAccessControl()` 判断权限，不受 `pwsh` 与 `powershell.exe` 间 `PSModulePath` 差异影响）。
- 暂挂前将任务清单写入同目录临时文件，`Flush(true)` 后通过 `File.Replace`/`File.Move` 原子替换 `%LOCALAPPDATA%\Anode\suspended-logon-tasks.json`，不存在先删除旧清单的崩溃窗口；若中途崩溃或强杀，下次启动或执行 `-RestoreOnly` 时会自动恢复。
- 子会话就绪后等待 `PostReadyBufferSeconds`（默认 `8` 秒）跳过延迟触发窗口，再于 `finally` 块恢复全部暂挂任务并退出监听。恢复失败会按退避间隔重试 3 次；仍失败时保留恢复清单，并在 `GUARD_AUDIT_WARNING`、标准警告、`clean-anode-last*.json` 与 `LAUNCH_RESULT` 中明确标记，不会把已经 `ready` 的会话误判为登录失败。
- 启动前发现遗留恢复清单时，会先重试恢复；仍有剩余项则记录审计并中止本次新启动（退出码 `2`），避免在旧任务未复位时继续暂挂任务或拉起新会话。

```powershell
# 只读预览将会暂挂和跳过的任务
.\Start-CleanAnode.ps1 -DryRun

# 仅执行崩溃恢复
.\Start-CleanAnode.ps1 -RestoreOnly

# 干净启动 Anode（需要亲自输入凭据时加 -SignIn）
.\Start-CleanAnode.ps1 -SignIn -ReadyWaitSeconds 300

# 使用托盘保存在 Windows 凭据管理器中的后台桌面凭据（无原生凭据弹框）
.\Start-CleanAnode.ps1 -UseSavedCredential -Hidden -ReadyWaitSeconds 45

# 隔离测试（只读 DryRun、临时目录、模拟任务命令，不操作真实桌面或计划任务）
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\tests\test_startup_guard.ps1
```

`-SignIn` 与 `-UseSavedCredential` 互斥。保存凭据模式只把非秘密开关 `--saved-credential` 传给 Anode；密码由 Anode 进程直接读取，不会经过本脚本的命令行、环境变量、管道或日志。脚本会尽早识别 `error`、`logon-error`、`credentialRejected` 和缺失凭据并返回非零退出码，同时仍在 `finally` 中恢复暂挂的登录任务并停止 guard。若本轮失败，会主动执行 `anode quit`，让上层可以干净地重试。

脚本最后输出单行 `LAUNCH_RESULT=<JSON>`，顶层包含 `ready`、`cancelled`、`error`、`restoreWarning`、`warnings`，`status` 仅包含白名单状态字段（`state`、`session`、`loginComplete`、`signInPrompt`、`credentialState`、`credentialUser`、`credentialRejected`、`lastError`），不包含密码或凭据 blob。

### 持久审计与通道隔离

- 每次启动向 `%LOCALAPPDATA%\Anode\clean-anode-audit.log` 追加 JSONL 事件，并将最后状态写入 `clean-anode-last.json`（均为 UTF-8 无 BOM）。记录内容包括运行与通道标识、起止时间、阶段、发现/暂挂/跳过任务（名称、路径、RunLevel、delay、reason）、Anode/guard PID、恢复结果、guard 日志路径，以及从本轮新增 guard 日志解析出的 `detectedSession`、`protectionStarted`、`explorerSeen`、`protectedCount`。
- `main` 通道保留原有默认文件名：`suspended-logon-tasks.json`、`startup-guard.log`、`startup-guard.stop`、`clean-anode-stdout.log`、`clean-anode-stderr.log`。非 `main` 通道使用稳定且无碰撞的后缀，保留可读前缀并附加通道哈希，例如 `alpha/beta:01` 会生成 `alpha_beta_01--<16位哈希>`。默认恢复清单、guard 日志、stop 文件、stdout/stderr、audit 和 last 全部按通道隔离。显式传入 `-RecoveryFile` 或 `-GuardLog` 时仍尊重调用者路径。
- 当前跳过的登录任务会在审计中记录直接原因：`requires-admin-runlevel-highest`（当前非管理员无法暂挂 Highest 任务，即使传 `-IncludeElevated`）或 `not-user-writable`（任务文件 ACL 不允许当前用户修改）。脚本暂不自动提权或创建服务。
- `-DryRun` 保持只读：不会恢复或改写已有 recovery 文件，只报告 `RECOVERY_PENDING <path>` 与任务发现结果，并在 `StateDir` 写入本轮 audit/last 供验收。

### 2026-12-22 真实验收

- 会话 `13` 与 `14` 的 `clean-anode-last.json` 均为 `phase=completed`、`ready=true`、`recoveryPending=false`、`warnings=[]`，`credentialState=accepted`。
- `startup-guard.log` 显示 guard 先创建三个易失键，约 `1.6` 秒后才看到 Explorer；两轮都得到 `protectedCount=1`。
- `clean-anode-audit.log` 记录了发现、暂挂、guard 启动、Anode 启动、就绪、恢复完成、guard 停止和 `run_finished` 全链路。临时恢复清单已经清空。
- 复查 `clean-anode-last.json`、`clean-anode-audit.log`、`startup-guard.log` 和 `suspended-logon-tasks.json` 即可判断是“暂挂失败”“恢复未完成”还是高权限任务漏入；发现遗留恢复清单时先运行 `-RestoreOnly`，不要继续叠加启动。

守护进程的 `Ensure-PersistentSeat.ps1 -UseSavedCredential` 会在约 170 秒窗口内按 3、6、12、24、30 秒退避重试瞬态故障；如果 Windows 明确拒绝登录（`2055`）或账户因失败次数过多被临时锁定（`3335`），则立即停止，不再消费登录次数。`stop-desktop`、`reset`、退出守护进程或写入取消文件会立即中止等待并恢复现场。

Windows 11 的微软账户如果平时只用 PIN 登录，需要先在“登录选项”中允许密码登录，并由用户注销后用微软账户密码完成一次完整登录，为当前父会话建立可供 NLA/RDP 使用的密码路径。此后普通锁屏再以 PIN 解锁不会切换该提供程序；若后续完整注销或重启并改回 PIN 登录后再次出现 `2055`，先运行 `seat-stream/Diagnose-RdpLogin.ps1`，再决定是否需要重新进行密码登录。此准备与保存凭据缺一不可。
