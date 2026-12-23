# SeatStream

零外部依赖的后台桌面画面抓取与本机 HTTP 流服务，基于 `.NET Framework` 自带 `csc.exe` 编译（`SeatStream.exe`，`/target:winexe` 无控制台闪烁），无需安装 SDK 或管理员权限。

浏览器标签页、侧边栏网页和 WebView2 悬浮小窗都可以共用同一套本机地址观察画面与操作轨迹，避免多个前端各自调用 `anode shot` 争抢独占租约。

完整安装、兼容、部署和首次使用流程见 [../docs/installation-and-compatibility.md](../docs/installation-and-compatibility.md)。

## 目录结构

- `Models.cs` 配置、帧快照、事件结构和无 BOM JSON/日志工具
- `CaptureSources.cs` 可插拔抓帧接口，已实现会话屏幕 `ScreenBitBltSource`（`--source screen`）和 Win32 独立桌面 `IsolatedDesktopSource`（`--source desktop --desktop NAME`）
- `EventBus.cs` 线程安全事件队列，支持实时 `GetCursorPos` 采样和兼容 `DeskLiveView.cs` 的 `cursorFile`（`kind|x|y|label`）增量读取
- `HttpStreamServer.cs` 仅绑定 `127.0.0.1` 的 `TcpListener` HTTP/1.1 服务，内置常量时间令牌校验和 `Host` 校验
- `ViewerHtml.cs` 离线可用的 HTML5 查看页，支持常规模式（右侧事件记录）、`?compact=1` 精简模式和 `?bare=1` 纯画面模式（供原生标题栏外壳嵌入）
- `Program.cs` 抓帧主循环、DPI 感知、随机 128 位令牌生成、状态文件写出和优雅退出
- `DesktopCredential.cs` 直接调用 Windows 凭据 API 保存、读取状态和清除后台桌面凭据；密码只在 UI 内存与 Credential Manager 中流转
- `Diagnose-RdpLogin.ps1` 只读诊断账户锁定、当前登录提供程序、RDP 证书 `CertHash`、daemon 凭据状态和最近的客户端事件，并输出下一步动作
- `SeatFloatView.cs`、`SeatTray.cs` / `SeatFloatView.exe` 集成系统托盘图标、便携控制窗和不抢焦点的 WebView2 置顶悬浮小窗，依赖随目录附带的 `lib/`（`Microsoft.Web.WebView2.Core.dll`、`Microsoft.Web.WebView2.WinForms.dll`、`WebView2Loader.dll`）
- `Preview-TrayPanel.png` 托盘便携控制窗实机截图
- `anode_traced.py` 可复用的 Python 包装库与 CLI（`TracedAnode`），调用 `anode` 动作时同步向 `/api/event` 上报轨迹、点击波纹和操作文字
- `seat_daemon.py` 每个 channel 唯一的 `cu-seat-daemon`：本机 127.0.0.1 IPC、上游 `anode.exe mcp` 多路复用、daemon 级桌面锁、受管运行清单 manifest、异常恢复、reset 状态机与合并状态源
- `seat_mcp_server.py` 零额外依赖的 stdio MCP 薄代理（`cu-seat-mcp`），只负责连接或拉起 daemon，并在 stdio JSON-RPC 与 daemon IPC 之间转发
- `../skills/cu-seat-mcp` 与 `cu_seat` MCP 配套的 Codex skill，包含双重锁操作顺序、预览控制、安全边界与按需加载的故障恢复手册
- `Ensure-PersistentSeat.ps1` 生命周期入口，通过 `seat_daemon.py ctl` 复用或启动 Anode、SeatStream 与 SeatFloatView；首次凭据缺失时先弹凭据窗口，保存后才继续连接
- `tests/` 假 Anode MCP 上游与 daemon、锁、manifest 恢复、reset、代理自动化测试
- `build.ps1`、`Start-SeatStream.ps1`、`Stop-SeatStream.ps1` 编译和跨会话启停脚本
- `Start-SeatFloatView.ps1`、`Stop-SeatFloatView.ps1` 悬浮小窗启停脚本
- `Preview-FloatView.png` 会话 `6` 实时联动验证截图（基于真实屏幕 `CopyFromScreen` 截取）

## daemon 架构与桌面锁

```text
MCP Host ── stdio ── seat_mcp_server.py ── 本机 IPC ── seat_daemon.py（每 channel 唯一）
                                                      ├── 上游 anode.exe mcp（多客户端共享）
                                                      ├── Desktop Lock Manager
                                                      ├── Manifest / Recovery
                                                      ├── Reset 状态机
                                                      ├── SeatStream
                                                      └── SeatFloatView
```

- MCP 客户端退出或 IPC 断开不会销毁 daemon；断开连接拥有的桌面锁会立即释放，未完成请求返回结构化 `LOCK_EXPIRED` / `DAEMON_UNAVAILABLE`。锁归属于具体 IPC 连接，不会因为新连接自报相同 `agentId` 而继承。
- 会改变桌面的上游工具（click/move/drag/scroll/key/type/element/run/browser/exec/window/start 等）必须先通过 `cu_desktop_lock(action="acquire")` 获取锁，并在调用时携带返回的 `lockToken` 与 `epoch`；同一连接持有锁时可省略。第二个 Agent 立即收到 `DESKTOP_LOCKED`；旧 token/epoch 返回 `LOCK_NOT_OWNER` 或 `LOCK_EXPIRED`。
- 锁由 daemon 维护，带 TTL 与心跳；持有连接断开或 TTL 过期时进入 `ABORTING → DRAINING`，向上游发送取消并等待 pending 请求结束，排空完成后才回到 `FREE`。排空期间新 Agent 收到 `DESKTOP_DRAINING`。握手中的客户端 PID 只作为诊断信息，不作为授权或存活判断。长任务按时调用 `cu_desktop_lock(action="heartbeat")` 续租。锁释放默认保留桌面现场，需要任务结束时清理可调用 `cu_desktop_lock(action="release", resetDesktop=true)`，它会先执行完整 reset 再释放锁。
- `cu_desktop_reset` 走 `READY → RESETTING → CLEANING → STOPPED` 状态机：期间阻止新锁与桌面动作，逐步骤记录诊断，无法确认所有权时进入 `NEEDS_REVIEW` 并返回 `RECOVERY_REQUIRES_REVIEW`，不误删用户资源。
- 受管运行清单以 `%LOCALAPPDATA%\Anode\managed-run.sqlite3` 作为 SQLite WAL 权威源，并保留 `managed-run.json` 作为兼容镜像。SQLite 记录 `runId`、`sessionId`、`managedProcesses`（PID、启动时间、完整路径、sessionId、用户 SID）与 `managedPaths`，以及状态转换历史；daemon 启动优先读取 WAL，JSON 只用于旧版本迁移。每个 daemon run 同时创建 Windows Job Object；daemon 直接启动的 Anode MCP 和凭据启动脚本加入 Job，Anode 继承该 Job 的 `seat_run`、浏览器和脚本子进程也归入同一进程树。reset 或 daemon 退出时关闭 Job，清理未被 manifest 单独记录的后代进程。
- daemon 合并状态写入 `cu-seat-status.json`，其他 channel 使用带通道后缀的状态文件。`SeatFloatView` 优先读取对应文件；退出托盘会写停止标记并由 daemon 统一收回受管组件。

常用 daemon 管理命令：

```powershell
python .\seat-stream\seat_daemon.py ctl status
python .\seat-stream\seat_daemon.py ctl ensure --stream --float-view
python .\seat-stream\seat_daemon.py ctl stop-desktop
python .\seat-stream\seat_daemon.py ctl reset
python .\seat-stream\seat_daemon.py ctl shutdown
```

## 常用命令

以下命令从仓库根目录运行：

```powershell
# 重新编译 SeatStream.exe 与 SeatFloatView.exe
.\seat-stream\build.ps1

# 查看后台桌面、画面流、悬浮小窗状态
.\seat-stream\Ensure-PersistentSeat.ps1 -StatusOnly

# 只读诊断登录失败、PIN 会话与 RDP 证书是否匹配
.\seat-stream\Diagnose-RdpLogin.ps1
.\seat-stream\Diagnose-RdpLogin.ps1 -AsJson

# 打开“后台桌面登录凭据”窗口，保存或更新 Windows 账号密码
.\seat-stream\SeatFloatView.exe --credential-dialog

# 使用凭据管理器中的保存凭据启动（无原生密码框）
.\seat-stream\Ensure-PersistentSeat.ps1 -WithStream -WithFloatView -UseSavedCredential

# 复用已运行的会话，同时拉起画面流与自动弹出悬浮小窗
.\seat-stream\Ensure-PersistentSeat.ps1 -WithStream -WithFloatView

# 仅当整机重启或会话已退出时，允许弹一次 Windows 登录框
.\seat-stream\Ensure-PersistentSeat.ps1 -WithStream -WithFloatView -AllowSignInPrompt

# 通过包装器执行动作并同步推送事件
python .\seat-stream\anode_traced.py click 480 269 --label "聚焦输入框"

# 单独停止悬浮小窗或画面流（不会退出持久化的 Anode 会话）
.\seat-stream\Stop-SeatFloatView.ps1
.\seat-stream\Stop-SeatStream.ps1
```

## MCP 服务接入（`cu-seat-mcp`）

`seat_mcp_server.py` 以 stdio JSON-RPC 方式运行，只负责连接或拉起 `cu-seat-daemon` 并转发消息；客户端退出不会关闭 daemon 及其管理的 `Anode`、`SeatStream` 或 `SeatFloatView`。它只在标准输出发送 JSON-RPC 消息，运行日志写入 `%LOCALAPPDATA%\Anode\seat-mcp.log`，daemon 日志写入 `cu-seat-daemon.log`（不包含画面流令牌）。

当前版本不会自动注册任何 MCP 客户端，Codex 集成处于停用状态。`seat_mcp_server.py` 仍作为独立 stdio 接口保留，以后手工接入时使用实际的 Python 3.12+ 路径和本仓库 `seat_mcp_server.py`：

```json
{
  "mcpServers": {
    "cu-seat": {
      "command": "C:\\path\\to\\python.exe",
      "args": [
        "D:\\path\\to\\computer-use\\seat-stream\\seat_mcp_server.py",
        "--agent-name",
        "CU Agent"
      ]
    }
  }
}
```

以上为通用结构，不是当前自动安装结果；安装器不会修改任何宿主配置。客户端配置必须写入绝对路径，不要在独立部署和兼容检查完成前启用，也不要把仓库内的相对路径、临时 Python 路径或带令牌 URL 写入配置。

```toml
[mcp_servers.cu_seat]
command = "C:\\path\\to\\python.exe"
args = [
  "D:\\path\\to\\computer-use\\seat-stream\\seat_mcp_server.py",
  "--agent-name",
  "Codex"
]
```

常用启动参数包含 `--channel`、`--stream-port`（默认 `18920`）、`--stream-fps`（默认 `8`）、`--agent-id`、`--agent-name`、`--no-stream`、`--no-float-view`、`--redact-type`（隐藏输入正文）和 `--log-stderr`。

在 `anode.exe mcp` 原有 `41` 个工具之外，额外暴露 `5` 个辅助工具（共 `46` 个），并为受锁保护的工具 schema 增加 `lockToken` 与 `epoch`。daemon 启动或新 MCP 客户端接入时会自动拉起或复用 `SeatFloatView` 托盘。桌面未 ready 时，普通桌面工具不会继续转发到上游，因此不会由工具调用偷偷触发登录。

| 工具 | 说明 |
| --- | --- |
| `cu_preview_status` | 只读查询持久化会话、`SeatStream` 健康状态、`SeatFloatView` 状态和快照缓存数，默认隐藏带令牌的本地地址（传入 `includeUrls=true` 才返回） |
| `cu_preview_control` | 支持 `status`、`ensure`、`start_stream`、`stop_stream`、`start_float_view`、`stop_float_view`；非 status 动作需要桌面锁，全程不影响已登录的子会话 |
| `cu_preview_event` | 向悬浮小窗和事件列表发送自定义标注（`kind`、`x`、`y`、`label`） |
| `cu_desktop_lock` | daemon 级桌面锁：`acquire` 返回 `lockToken`/`epoch`，支持 `heartbeat`、`status`、`release`；连接断开或 TTL 过期自动释放 |
| `cu_desktop_reset` | 持锁执行 reset 状态机：阻止新锁/动作，停止 SeatFloatView、SeatStream 与 Anode，清理受管状态；所有权不确定时进入 `NEEDS_REVIEW` |
| `cu_recovery` | `inspect` 查看资源验证结果；`confirm` 清理已确认归属的资源；`abandon` 记录人工放弃清理决定；`resume` 创建新的 managed run |

### 配套 Skill（`cu-seat-mcp`）

- 当前停用 Codex 接入：仓库保留 `skills/cu-seat-mcp/` 源文件，但安装器不会把它复制到 `~/.codex/skills`，也不会注册 `cu_seat` MCP。
- `SKILL.md` 规定“先 `cu_desktop_lock`、再 `seat_lease`”的双重所有权顺序，并要求所有状态变更调用携带 daemon 的 `lockToken` 与 `epoch`；同时区分只读状态查询、预览控制、共享桌面停止和安全收尾。
- 复杂错误按需读取 `references/troubleshooting.md`，覆盖 `DESKTOP_LOCKED`、`LOCK_EXPIRED`、`AUTH_REQUIRED`、`2055`/`3335`、`NEEDS_REVIEW`、`DAEMON_UNAVAILABLE`、`Pipe is broken`、启动弹框和只读证据路径。
- 技能元数据位于 `agents/openai.yaml`。以后重新接入前可单独验证：

  ```powershell
  uv run --with pyyaml python "<skill-creator>\scripts\quick_validate.py" .\skills\cu-seat-mcp
  ```

### 2026-12-22 历史验收（当时已接入 Codex；当前集成已停用）

- `quick_validate.py` 返回 `Skill is valid!`；验收当时仓库源文件与安装副本的三个文件哈希一致。
- 独立 stdio 客户端完成 `initialize` 与 `tools/list`，确认 `46` 个工具；`cu_preview_status`、`seat_status` 与 `seat_capabilities` 返回 `READY`、会话 `14`、`loginComplete=true`、`agentReady=true`、`credentialState=accepted`、捕获可用且 `viewerVisible=false`。
- 按技能顺序取得 daemon 锁（`ttlMs=120000`）和 Anode 租约后，第二个 MCP 连接争锁返回结构化 `DESKTOP_LOCKED`；`cu_preview_control(status)` 在持锁期间返回 `LOCKED`，属于预期状态。
- `seat_exec` 在子会话执行 PowerShell 并输出 `CU_SKILL_TEST_OK`，返回 `jobId`、`state=completed`、`finished=true`、`exitCode=0`、`session=14`；`seat_job` 增量读取成功。`cu_preview_event` 也正常返回。
- 释放后桌面锁与 Anode 租约均为空闲，`viewerVisible=false`；`SeatFloatView` 按设计无焦点显示后在约 `4.78` 秒自动隐藏并恢复 `floatViewVisible=false`，对应日志为 `SHOW_NOACTIVATE ... fgUnchanged=True` 与 `HIDE`。`SeatStream` 仍在线（约 `7.32 fps`），会话 `14` 保持 `READY`。
- 独立前向测试通过：新子代理仅依据已安装的 `cu-seat-mcp` 技能，通过已注册 stdio 服务完成双重锁取得（`epoch=37`），`seat_exec` 在会话 `14` 输出 `CU_SKILL_FORWARD_TEST_OK`、`exitCode=0`，并用 `seat_job` 复核完成；最终锁与租约均空闲、viewer/floatview 隐藏，未发现技能阻塞性错误。该子代理运行时尚未刷新原生 MCP 工具，因此未回退前台或改用主桌面。

进入 `NEEDS_REVIEW` 后，使用 `cu_recovery(action="inspect")` 查看每个进程和路径的验证结果。只有 `uncertain` 为空时才能 `confirm`；`abandon` 不删除不确定资源，只记录人工决定；随后使用 `resume` 创建新的 run。 状态转换同时追加到 `managed-run-audit.jsonl`，SQLite 损坏时 `inspect` 会返回 integrity check、数据库路径、备份路径和审计日志路径。若主库无法替换，`restore_backup` 会使用 `.recovered` 数据库并写入 restore marker，恢复后仍必须重新 inspect 和 confirm。 系统保留最新备份和最近 5 代 generation 备份。`cu_audit` 支持按时间、runId、目标状态和数量查询审计事件；恢复备份可传入 `generation` 选择具体版本。

## 保存凭据与自动启动

托盘“启动桌面”和 `Ensure-PersistentSeat.ps1 -UseSavedCredential` 在凭据缺失时会先弹出“后台桌面登录凭据”窗口，保存成功前不会连接 Anode；保存后窗口自动关闭并继续直接使用保存的凭据启动。`SeatFloatView.exe --credential-ensure` 是该启动前置步骤的独立入口，凭据已存在时立即成功退出，缺失时等待用户保存或取消。托盘菜单和 `SeatFloatView.exe --credential-dialog` 仍可用于提前保存或更新凭据。

账号自动预填为当前微软账户的 `MicrosoftAccount\...` 形式；密码框只写入 Windows Credential Manager（由 Windows 按当前用户加密保存），随后立即清除输入缓冲，不写入项目文件、状态 JSON、日志、命令行或环境变量。

`Ensure-PersistentSeat.ps1 -WithStream -UseSavedCredential` 会启动一个带开始清理守卫的 Anode 子会话，并在每次连接前自动信任当前 RDP 监听器证书。认证失败 `2055` 或账户锁定 `3335` 会立即停止；只有连接尚未建立等瞬态错误才在 170 秒窗口内退避重试，避免反复尝试把账号锁住。`stop-desktop` 会同时关闭托盘；从命令行重新启动并使用托盘时加 `-WithFloatView`。

微软账户若此前只使用 Windows Hello PIN，Windows 11 可能尚未建立 NLA/RDP 需要的密码登录路径。此时应先确保“允许密码登录”，再由用户注销并用微软账户密码完成一次完整登录；锁屏后以 PIN 解锁不会改变当前完整登录提供程序。2026-12-22 只实证了密码父会话周期内可自动重建子会话，尚未做“注销后改回 PIN 完整登录再启动”的对照实验。再次出现 `2055` 时先运行 `Diagnose-RdpLogin.ps1`，不要把它直接判成密码错误；若修改账户密码，需在托盘更新保存的凭据并重新完成一次密码登录。

### 遇到登录或状态报错时

1. 出现 `2055`、`credentialRejected=true` 或 `3335` 后先停止自动重试。
2. 运行 `.\Diagnose-RdpLogin.ps1 -AsJson`，先看 `accountLocked`、`daemon.coreSessionReady`、`logonProviderName` 和 `rdpListener.certHashMatches`。
3. 核心子会话已就绪但顶层为 `ERROR` 时只排查组件监督，不调用 `anode quit`、reset 或重启整套桌面。
4. `windows-hello/ngc` 父会话返回 `2055` 时，由用户完成一次完整密码登录；Agent 不自动注销、锁屏或收集密码。
5. 只有锁定、登录提供程序与证书均排除后，才检查保存凭据是否过期。
6. 子会话已 `READY`，但出现 `C:\Windows\SystemApps\MicrosoftWindows.Client.CBS_...\CrossDeviceResume.exe` 的“Windows 无法访问指定设备、路径或文件”时，那是 Windows 同账号双会话的 AppX 容器冲突，不是登录失败。检查 `anode.log` 的 `dismissed startup failure dialog` 日志；Anode 宿主只在当前子会话内清理该 `sihost` 错误框，不注入键鼠、不抢焦点。

### `stop-desktop` 后的上游 MCP 复用

`stop-desktop` 与 reset 现在会关闭 Anode、SeatStream、SeatFloatView，并回收长期复用的 `anode.exe --channel ... mcp`；新会话就绪后改用新 MCP 管道。若旧实现曾返回 `connection lost during 'run': Pipe is broken`，当前代码只回收已知失效的 MCP 并对 `seat_run` 最多重试一次，不会重放任意输入操作，也不会终止新 Anode 会话。`34/34` 自动化测试覆盖该路径。

## `seat_mcp_server.py` 端到端实测（2026-12-19 晚，会话 `6`）

- **工具透传与缓存** `initialize` 返回 `cu-seat-mcp 0.11.5+cu1`，`tools/list` 返回 `44` 个工具（`41` 个上游工具与 `3` 个辅助工具），`prompts/list` 返回 `4` 个提示词。`seat_windows` 缓存窗口中心坐标，`seat_observe` 解析快照和控件边界并缓存，随后的 `seat_element` 将点击波纹和输入提示直接定位在对应控件中心
- **完整动作轨迹与错误透传** 以 `25 ms` 频率监测 `GetForegroundWindow()`，经历启动、获取租约自动弹出（`owner=MCP 实测代理`）、`note`/`run`/`observe`/`move`/`click`/`type`/`element`/`scroll`/`key`、快照失效错误提示、释放租约自动收起，全程 `CHANGES: 0`（焦点始终停留在 `0xb107e` `ChatGPT`）。另行用新快照复核 `seat_element(set_value)` 与 `seat_element(invoke)`，窗口文本更新为 `完成: Element OK` 且主桌面焦点未变
- **持久化复用** 重启全新的 `seat_mcp_server.py` 后调用 `cu_preview_status`，直接复用会话 `6`、原 `SeatStream` 进程与原 `SeatFloatView` 进程，`signInPrompt=False`，退出码 `0`
- **画面流自愈** 执行 `Stop-SeatStream.ps1` 停止画面流后，新建 MCP 会话调用 `seat_lease(acquire)` 自动通过上游 `seat_run` 在会话 `6` 内拉起新 `SeatStream` 进程（PID `25292`），无租约冲突且随后事件推送正常
- **日志与凭据检查** 确认 `seat-mcp.log` 无 `SeatStream` 令牌泄漏
- **边界说明** 该代理不会弹出 Windows 登录框，也不会绕过系统重启或注销后的首次登录要求。若 `Anode` 守护进程已退出，需先运行 `Ensure-PersistentSeat.ps1 -WithStream -WithFloatView -AllowSignInPrompt` 完成一次登录。

## HTTP 接口

默认所有路由都要求通过查询参数 `?token=<token>` 或请求头 `X-Stream-Token` 携带随机令牌，未携带或令牌不匹配返回 `403`，非法 `Host` 头返回 `403`，响应不添加通配符 CORS。

| 路径 | 方法 | 说明 |
| --- | --- | --- |
| `/` | `GET` | 内置 HTML5 查看页，支持 `&compact=1` 精简布局 |
| `/stream.mjpg` | `GET` | `multipart/x-mixed-replace` MJPEG 实时画面流 |
| `/frame.jpg` | `GET` | 最新单帧 JPEG 图片 |
| `/api/state` | `GET` | 运行状态 JSON（会话编号、分辨率、实测帧率、光标位置、最新事件） |
| `/api/events` | `GET` | SSE（`text/event-stream`）实时事件流，支持 `&after=<seq>` |
| `/api/event` | `POST` | 写入动作事件 JSON（`kind`、`x`、`y`、`label`），UTF-8 原样透传 |
| `/api/stop` | `POST` | 请求服务优雅退出 |

## 安全边界

- 仅监听 `127.0.0.1`，不向局域网或公网开放
- 每次启动自动生成 128 位随机访问令牌
- 启动时仅写入 `%LOCALAPPDATA%\Anode\seat-stream-state.json`，退出时自动删除该文件

## 会话 `6` 实测记录（2026-12-19）

- 隐藏查看窗（`viewerVisible=false`、`viewOnly=true`）且 `Anode` 租约空闲的情况下，跨会话启动并立即释放租约成功
- `GET /api/state` 报告 `sessionId=6`、`1280x720`、`fps=7.31`（目标 `8` fps），光标坐标与 `anode status --json` 一致（`1101, 291`）
- 静态桌面帧 `17157` 字节，打开子会话测试窗口后动态帧 `32220` 字节，视觉检查确认中文文字和窗口画面清晰，主桌面焦点窗口未变化（`FG_UNCHANGED=True`）
- `MJPEG` 连续读取 `8` 帧耗时 `0.805` 秒，无令牌请求和伪造 `Host` 请求均返回 `403`
- `POST /api/event` 中文事件 UTF-8 回传正常，SSE 实时收到事件
- 抓帧进程在会话 `6` 内占 `40.4 MB` 工作集、`29.4 MB` 私有内存、测试期间 CPU `0.2` 秒
- 通过 `Stop-SeatStream.ps1` 停止成功，日志无 UTF-8 BOM

## 尚未验证的项

- `--source desktop`（Win32 独立桌面模式）已通过编译，尚未单独连接真实独立桌面跑完画面测试
- 尚未测试高帧率（如 `15` 到 `30` fps）或硬件加速游戏画面下的 `BitBlt` 表现
- 悬浮小窗的「固定/收起」按钮和标题栏拖拽尚未做人工鼠标交互验收（已通过代码级 `WM_MOUSEACTIVATE` 与 `SWP_NOACTIVATE` 防抢焦点处理，且 `webView.Enabled=false` 屏蔽了网页区抢焦点）
- 托盘按钮「启动桌面」「关闭桌面」「打开浏览器」的真实点击链路尚未完成人工交互验收（已通过编译、单实例互斥、托盘状态写入和便携控制窗真实屏幕像素截图验证）
- 当前没有向 Codex 注册 `cu_seat`，也没有在活动技能目录启用 `cu-seat-mcp`。此前独立 stdio、双重锁、技能源静态校验和前向测试均已通过；这些结果保留为 MCP 模块自身的历史验收，不代表当前宿主已启用集成。
- 尚未验证 `Anode` 会话重启切换为新会话编号时 `seat_mcp_server.py` 的自动 `session_mismatch` 重启路径
- daemon/锁/manifest/恢复/reset/代理/保存凭据重试/组件监督/上游 MCP 回收已通过 `34` 项自动化测试、PowerShell 状态与 Mutex 测试、`1500` 次原子写压测与 C# 编译验证；保存凭据真实启动已验收会话 `8`、`12`、`13` 与 `14`，组件监督真实运行态 E2E 已完成

## 保存凭据实测（2026-12-22，会话 `8`）

- 微软账户在此前仅用 PIN 登录时，RDP 的 NLA 登录被 Windows 拒绝；允许密码登录并注销后使用微软账户密码登录一次，保存凭据随即一次成功，没有再次要求输入密码
- 启动结果：`sessionId=8`、`loginComplete=true`、`agentReady=true`、`credentialState=accepted`、`credentialRetry.attempts=1`
- `qwinsta` 同时显示主控制台会话 `7` 与子会话 `8` 为 `Active`；Anode 日志确认 `viewerVisible=false`
- `SeatStream` 持续抓取子会话画面（约 `7.1–7.5 fps`）；`SeatFloatView` 仅在租约有效时无焦点显示，日志为 `SHOW_NOACTIVATE ... fgUnchanged=True`，租约过期后自动 `HIDE`
- 独立 stdio MCP 客户端完成 `initialize`、`tools/list`（`46` 个工具）、`cu_preview_status` 与 `seat_status`；结果为 `READY`、会话 `8`、`viewerConnection=1`、`pointerGuard.installed=true`
- Anode 日志记录自动证书信任为 `trusted Remote Desktop certificate for localhost (32-byte DER SHA-256)`

### 同轮组件监督误报修复

会话已为 `ready` 时，顶层状态曾因 SeatFloatView 状态文件被非原子覆盖而产生一次 `ERROR / COMPONENT_START_FAILED`。根因是半截 JSON 被误判成进程退出，启动脚本删除状态后又因原实例持有单实例 Mutex 而启动失败。

- `AtomicFile.cs`：SeatStream 与 SeatFloatView 状态改为同目录临时文件加 `MoveFileEx` 原子替换；`1500` 次并发写压测在普通与严格共享读取下均无半截文件。
- `seat_daemon.py`：缓存并按 PID、启动时间、完整路径和 manifest 校验存活实例；瞬时状态缺失继续接管；恢复后只清除匹配组件的 `COMPONENT_START_FAILED`，不误伤其他组件。
- `Start-SeatFloatView.ps1` / `Start-SeatStream.ps1`：统一通道名、校验完整路径与启动时间、启动 Mutex 与健康实例复用；SeatStream 复用前还校验端口、来源、Anode `ready` 状态与 session。
- 当轮自动化结果为 Python `32/32`、PowerShell 状态/Mutex 测试、C# 原子写与编译通过；随后新增 MCP 与弹窗回归后为 `34/34`，真实运行态 E2E 已在会话 `13`、`14` 补完。

### 2026-12-22 会话 `13` 与 `14` 复验

- 新保存凭据启动与保持同一 daemon 的二次启动均一次成功：`credentialState=accepted`、`loginComplete=true`、`agentReady=true`、`viewerVisible=false`，主控制台会话 `7` 保持 Active，子会话分别为 `13` 与 `14`。
- 每轮 `anode.log` 都记录一次 `dismissed startup failure dialog ... CrossDeviceResume.exe; method=WM_CLOSE`；`seat_windows(query="CrossDeviceResume")` 返回 `0` 个窗口，SeatStream 截图无弹框，约 `7.5 fps`。
- `stop-desktop` 回收旧 MCP（PID `46500`），保持 daemon（PID `20404`）不变后启动会话 `14`，新 MCP（PID `43848`）通过 `seat_run` 成功拉起 SeatStream，`seat_windows` 与 `seat_status` 正常；修复前的 `Pipe is broken` 不再复现。
- `SeatFloatView` 恢复后日志为 `SHOW_NOACTIVATE ... fgUnchanged=True`，未抢占主桌面焦点。

## `SeatFloatView` 与持久化实测（2026-12-19 晚，会话 `6`）

- **黑屏根因与修复** 早期版本直接调用底层 `ShowWindow(SW_HIDE)` 与 `SetWindowPos(SWP_SHOWWINDOW)`，绕过了 WinForms 的 `Show()` 和 `Hide()` 可见性状态机，导致 `EnumChildWindows` 检查下顶栏 `_header` 未创建子窗口句柄，`Chrome_WidgetWin_0` 与 `Chrome_RenderWidgetHostHWND` 的 `WS_VISIBLE` 全为 `False`，真实屏幕呈现纯深色无画面。早期截图因为调用了离屏 `DrawToBitmap` 和 `CapturePreviewAsync`，没有暴露这个问题。修复后改用 WinForms 原生 `Show()` 与 `Hide()`（保留 `ShowWithoutActivation` 与 `WS_EX_NOACTIVATE`），实测顶栏、`WebView2`、`Chrome_WidgetWin_0`、`Chrome_RenderWidgetHostHWND` 全部为 `WS_VISIBLE=True`，并用 `CopyFromScreen` 验证了真实屏幕像素（已更新至 `Preview-FloatView.png`）
- **不抢焦点验证** 以 `25 ms` 频率全程监控 `GetForegroundWindow()`，经历启动、WebView2 初始化（`159.0.4402.55`）、加载 `?bare=1` 流页、获取租约自动弹出（`1422, 766`，`480x296`）、执行 `move`/`click`/`type` 真实动作、合成截图、释放租约 `2.5` 秒后自动收起全流程，`FG_CHANGES_COUNT=0`，焦点全程停留在原窗口 `0xb107e`（`ChatGPT`）
- **动作事件联动验证** 修复后通过 `cu-seat-mcp` 驱动会话 `6` 内的 `CU Live Showcase` 窗口输入 `Hello lyzi! FloatView Fixed` 并点击「提交并计数」，真实屏幕截图 `Preview-FloatView.png` 可见顶部状态栏（`会话 6 · 实时演示`、`固定`、`收起`）、窗口文字更新为 `已提交 1 次 / 内容: Hello lyzi! FloatView Fixed`、蓝色光标轨迹与左下角 `click 点击 (407,354)` 提示，实测 `7.53 fps`、`FG_FINAL_SAME=True`、`CHANGES=0`，释放租约后自动隐藏
- **资源占用** 宿主进程 `SeatFloatView.exe` 占 `48.5 MB` 工作集 / `27.1 MB` 私有内存，`6` 个 `msedgewebview2.exe` 子进程合计 `342.5 MB` 工作集 / `166.5 MB` 私有内存，整机剩余可用内存约 `3701.5 MB`
- **MCP 会话复用与持久化边界** `anode.exe` 守护进程与会话 `6` 已持续运行超过 `2` 小时（`7823` 秒），实测启动 `anode.exe mcp` 完成 `initialize`、`tools/list`（`41` 个工具）与 `seat_status`（返回 `session=6`、`ready`）后退出（退出码 `0`），守护进程和会话 `6` 保持运行且 `signInPrompt=False`。同一 Windows 启动周期内重启 MCP 无需再输密码，但整机重启、系统注销、`anode quit` 或 `anode kill` 后 Windows 无法保留子会话，届时仍需登录一次
