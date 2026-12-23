# 安装、部署与使用

本文把 `cu` 当作一个独立项目说明：从环境兼容检查、安装构建、首次凭据准备、启动后台桌面，到状态验证、更新与停止。

核心安装器只负责项目本体的构建和兼容检查。需要同时配置 MCP 和 Skill 时，使用仓库根目录的 `cu.ps1` 交互式安装向导。

## 支持范围

| 项目 | 要求 | 说明 |
| --- | --- | --- |
| 操作系统 | Windows 11 Pro、Enterprise 或 Education x64 | 本项目在 Windows 11 Pro 26H2 build `26300.9974` 上验证 |
| 其他 Windows | Windows 10 Pro 及以上或带 RDP Host 的 Windows Server | 仅尽力兼容，未作为当前版本的回归基线 |
| 不支持 | Windows Home、ARM64、WSL、纯 Linux/macOS、Session 0 服务会话 | Windows Home 通常不能提供 RDP Host；项目不修改系统许可或版本状态 |
| 会话 | 已登录、可交互的桌面用户会话 | 安装、启动和凭据窗口都必须由该用户运行 |
| 权限 | 普通交互用户即可完成安装与运行 | 只有补装 Windows RDP/Child Sessions 前置项时需要用户确认一次 UAC |
| Windows 功能 | Remote Desktop Host、3389 监听、Child Sessions、Classic 本地登录 | 由 `anode doctor --json` 检查；缺失时由用户在 UAC 下运行 `anode setup` |
| 账号 | 当前用户可建立本机 RDP 会话 | 微软账户仅用 PIN 时可能需要一次完整密码登录，见下文 |
| Python | 3.12+ | 已验证 `3.12.15`；脚本不依赖第三方 Python 包 |
| WebView2 | Evergreen Runtime | 已验证 `159.0.4402.72`；托盘和悬浮小窗需要它 |
| 构建工具 | PowerShell 5.1+、.NET Framework 4.x 的 `csc.exe` | Windows 自带；仓库同时包含编译后的必需 WebView2 DLL |
| 可选构建工具 | Git、.NET 10 SDK | 仅从上游源码重建 patched Anode 时需要；已验证 SDK `10.0.405` |
| 网络 | 日常运行不需要本项目的联网服务；源码重建 Anode 时需访问 GitHub | 使用 `-AnodeExe` 提供已构建二进制时可跳过源码下载 |

这里是共享账户的隔离桌面，不是安全沙箱：后台桌面能访问当前用户的文件、网络、应用和登录状态。每个 channel 同时只运行一个 Anode 子会话，多个 MCP 客户端通过桌面锁串行使用它。

系统版本以 Windows 自己报告的 `ProductName` 与 `EditionID` 为准。如果电脑原本是家庭版并已自行升级到受支持版本，需要重启后让安装器预检确认版本已经切换；本项目只检查结果，不修改或验证系统许可来源。

## 安装入口

### 0. 便携安装向导

从压缩包解压后运行：

```powershell
.\cu.ps1
```

也可以直接使用子命令：

```powershell
.\cu.ps1 install
.\cu.ps1 update
.\cu.ps1 status
.\cu.ps1 uninstall
```

向导会扫描 Codex、Claude Code、Claude Desktop、Cursor 和 VS Code/Copilot 的配置位置。检测到的 harness 会进入选择列表。MCP 服务和 `cu-seat-mcp` Skill 会复制到用户配置目录。没有原生 Skill 目录或无法安全修改配置的 harness 使用 `%USERPROFILE%\.agents` 回退目录。

更新会读取上次安装清单并沿用已选择的 harness。卸载只移除安装清单记录的 MCP、Skill 和运行文件，保留用户自己的其他配置。系统级依赖、Windows RDP 设置和 Windows Credential Manager 中的凭据不会自动回滚。

交给 Agent 的固定提示词：

> Read this project's README and run `./cu.ps1` as the interactive installation wizard. Follow the documented checks, ask me before any system-level change, install the MCP server and matching `cu-seat-mcp` skill for the harnesses I choose, and verify the result. Do not bypass Windows security settings.

所有命令从仓库根目录的 PowerShell 运行。

### 1. 只读预检

```powershell
.\Install-ComputerUse.ps1 -Preflight
```

- 只检查，不构建、不复制、不启动桌面。
- 缺少 `SeatStream.exe`、`SeatFloatView.exe`、`ChildSessionStartupGuard.exe` 或 patched Anode 时显示为 `[INFO]`：安装器会在正式安装时补齐。
- 缺少操作系统能力、Python、WebView2、`csc.exe` 或 Anode 构建工具链时显示 `[FAIL]` 并给出修复方向。

### 2. 安装或补齐部署

```powershell
.\Install-ComputerUse.ps1
```

安装器按需执行：

1. 检查系统、解释器和依赖。
2. 缺少或源码更新时编译 `child-session-startup-guard\ChildSessionStartupGuard.exe`。
3. 缺少或源码更新时编译 `seat-stream\SeatStream.exe` 与 `seat-stream\SeatFloatView.exe`。
4. 验证 `work\anode-portable\app\anode.exe` 是否为支持 `--saved-credential` 的补丁版本。
5. 缺少 patched Anode 时，在 `work\anode-src` 按固定上游提交 `a73f5e108fc2c27d148fbfdabda0f2b0d9119be6` 应用 `anode-patch\anode-saved-credential.patch`，发布并安装。
6. 运行 `anode selftest --quick`、`anode doctor --json` 和最终部署检查。

安装器是幂等的：产物已完整且没有更新时不会重建；如果确实需要替换文件，而 daemon、Anode、SeatStream、SeatFloatView 或启动守卫仍在运行，安装器会以退出码 `2` 中止，不会在运行中覆盖文件。

如果需要先停止再更新：

```powershell
.\seat-stream\Ensure-PersistentSeat.ps1 -StopDesktop -ShutdownDaemon
.\Install-ComputerUse.ps1 -ForceBuild
```

Python 的解析顺序是：`-PythonExe`、`COMPUTER_USE_PYTHON`、`PATH`、`%USERPROFILE%\.local\bin\python.exe`、`uv python find 3.12`。`Ensure-PersistentSeat.ps1` 使用同一组来源，只有自动解析失败时才需要显式传入 `-PythonExe`。

## 安装器参数

| 参数 | 用途 |
| --- | --- |
| `-Preflight` | 安装前只读预检，允许构建产物尚不存在 |
| `-CheckOnly` | 检查现有安装是否完整，不等同于安装 |
| `-ForceBuild` | 要求重建 Seat 组件和启动守卫；除非同时给 `-SkipAnodeBuild`，否则也重建 patched Anode |
| `-SkipAnodeBuild` | 复用已有的 patched Anode，只按需构建本地组件 |
| `-SkipAnodeSelfTest` | 跳过约 20 多秒的 `anode selftest --quick`；最终验收不应跳过 |
| `-RunTests` | 安装后运行 Python、PowerShell、C# 原子写和启动守卫测试 |
| `-AnodeExe <路径>` | 使用已有的 patched Anode，并复制到默认安装位置 |
| `-AnodeSourceDir <路径>` | 从指定 Anode 源码目录构建，而不是默认 `work\anode-src` |
| `-DotNetExe <路径>` | 显式指定 .NET 10 SDK；默认自动检查环境变量、`work\dotnet-sdk`、PATH 和 Program Files |
| `-PythonExe <路径>` | 显式指定 Python；默认自动解析 |
| `-AsJson` | 只与 `-Preflight`/`-CheckOnly` 合用，输出机器可读结果 |

独立的只读检查入口：

```powershell
.\Test-ComputerUse.ps1
.\Test-ComputerUse.ps1 -AsJson
```

常用组合：

```powershell
# 只重建 SeatStream、SeatFloatView 与启动守卫，不动现有 patched Anode
.\Install-ComputerUse.ps1 -ForceBuild -SkipAnodeBuild

# 使用另一位构建者提供的 patched anode.exe
.\Install-ComputerUse.ps1 -AnodeExe 'C:\path\to\anode.exe'

# 完整安装并执行自动化测试
.\Install-ComputerUse.ps1 -RunTests
```

## Windows 与账号准备

### 启用 RDP 子会话能力

安装器会运行 `anode doctor --json`。若仍有 `[FAIL]`，在 PowerShell 中执行：

```powershell
.\work\anode-portable\app\anode.exe doctor
.\work\anode-portable\app\anode.exe setup | Out-Host
```

`anode setup` 需要一次 UAC，可能重启 Remote Desktop Services；不要在运行中的会话或任务期间静默执行。重新运行：

```powershell
.\Install-ComputerUse.ps1 -CheckOnly
```

### 保存 Windows 凭据

正常首次启动不需要单独执行凭据命令：使用 `-UseSavedCredential` 启动时，如果 Windows Credential Manager 中还没有凭据，启动流程会先弹出“后台桌面登录凭据”窗口，并且在保存成功前不会连接 Anode。保存成功后窗口自动关闭，流程继续用该凭据启动虚拟桌面。

需要提前保存、检查或更新凭据时，也可以由用户亲自打开：

```powershell
.\seat-stream\SeatFloatView.exe --credential-dialog
```

- 密码只由 Windows Credential Manager 使用当前 Windows 用户上下文加密保存，并在连接时短暂进入 Anode 内存。
- 密码不会写入仓库、日志、命令行、环境变量或状态 JSON。
- 修改账号密码后，必须重新更新该凭据。
- 不要把密码发到聊天、脚本或文件中。

### 微软账户与 PIN

Windows 11 如果平时只用 Windows Hello PIN 登录，当前父会话可能没有可用于 NLA/RDP 的密码材料。即使保存的密码正确，也可能收到 `2055`。

已在本机验证的恢复路径：

1. 在 Windows“登录选项”中确认允许使用密码登录。
2. 用户注销当前会话。
3. 用户使用微软账户密码完成一次完整登录。
4. 再回到桌面执行保存凭据和启动。

锁屏后用 PIN 解锁不改变已建立父会话的登录提供程序。如果之后完整注销或重启并改回 PIN 登录，尚未验证能否继续永久复用同一密码路径；再次出现 `2055` 时先运行：

```powershell
.\seat-stream\Diagnose-RdpLogin.ps1 -AsJson
```

`3335` 表示账户被临时锁定。此时必须停止重试并等待锁定结束，不能循环启动或反复更换凭据。

## 首次使用

### 1. 启动后台桌面

```powershell
.\seat-stream\Ensure-PersistentSeat.ps1 -WithStream -WithFloatView -UseSavedCredential
```

首次执行时若凭据尚不存在，会先显示凭据窗口；只有用户保存成功后才开始连接后台桌面，取消则退出且不启动 Anode。此后启动复用已保存的加密凭据，不再重复弹窗。托盘“启动桌面”按钮使用同一顺序。

只有用户确实需要在系统登录框中手动完成一次登录时，才使用：

```powershell
.\seat-stream\Ensure-PersistentSeat.ps1 -WithStream -WithFloatView -AllowSignInPrompt
```

`-AllowSignInPrompt` 与 `-UseSavedCredential` 互斥。认证被拒或账户锁定后不会继续重放密码。

### 2. 查看状态

```powershell
.\seat-stream\Ensure-PersistentSeat.ps1 -StatusOnly
```

期望看到 `STATE=READY`、非空 `SESSION`、`STREAM_ALIVE=True`、`FLOATVIEW_ALIVE=True`。更完整的机器可读诊断：

```powershell
.\seat-stream\Diagnose-RdpLogin.ps1 -AsJson
```

### 3. 使用界面

- `SeatFloatView` 提供托盘、凭据入口和不抢焦点的后台画面。
- 需要持续可见画面时，可从托盘打开便携控制窗或浏览器查看 `SeatStream` 本地流。
- `SeatStream` 仅绑定 `127.0.0.1`，访问地址包含随机令牌，不能写进日志或仓库。
- 不启用 Codex 时，也可以直接使用 `seat_daemon.py`、`Ensure-PersistentSeat.ps1` 和 `anode.exe` 命令驱动子会话。
- `seat-stream\seat_mcp_server.py` 是标准输入输出 MCP 服务入口，但当前安装流程不会把它注册给任何宿主。

### 4. 日常停止

只关闭后台桌面但保留 daemon：

```powershell
.\seat-stream\Ensure-PersistentSeat.ps1 -StopDesktop
```

彻底关闭 daemon：

```powershell
.\seat-stream\Ensure-PersistentSeat.ps1 -ShutdownDaemon
```

## 更新与重建

1. 停止桌面和 daemon。
2. 更新仓库文件。
3. 运行 `.\Install-ComputerUse.ps1 -ForceBuild`。
4. 运行 `.\Test-ComputerUse.ps1`。
5. 重新保存或启动，不需要重新安装 Python、WebView2 或 .NET。

如果只改了 SeatStream、SeatFloatView 或启动守卫：

```powershell
.\Install-ComputerUse.ps1 -ForceBuild -SkipAnodeBuild
```

如果只改了 Anode 补丁但保留 `work\anode-src`：

```powershell
.\anode-patch\build.ps1 -Install
```

`anode-patch\build.ps1` 会自动优先寻找 `work\dotnet-sdk\dotnet.exe`，其次才是环境变量、PATH 和 Program Files 中的 .NET。`-Install` 发现目标 `anode.exe` 正在运行时会拒绝覆盖。

## 验证与测试

只读检查：

```powershell
.\Test-ComputerUse.ps1
```

完整自动化测试：

```powershell
.\Install-ComputerUse.ps1 -RunTests
```

该选项会运行：

- `seat-stream\tests\test_seat_daemon.py`
- `seat-stream\tests\test_managed_state.ps1`
- `seat-stream\tests\run_atomic_file_test.ps1`
- `child-session-startup-guard\tests\test_startup_guard.ps1`

这些测试使用假上游、临时目录或只读检查，不启动前台桌面。

## 日志与故障定位

主要日志位于 `%LOCALAPPDATA%\Anode`：

- `cu-seat-status.json`：合并状态；可能包含带令牌 URL，不要直接对外粘贴
- `cu-seat-daemon.log`：daemon、锁、恢复与组件监督
- `seat-mcp.log`：MCP 代理
- `anode.log`：Anode 子会话与弹窗清理
- `seat-stream.log`、`seat-floatview.log`：画面流和悬浮窗
- `clean-anode-audit.log`、`clean-anode-last.json`：启动守卫与登录任务暂挂/恢复审计

常见处理：

- `AUTH_REQUIRED`、`2055`：先运行诊断，不要重放密码。
- `3335`：账户锁定，停止并等待。
- `NEEDS_REVIEW`：不要删除 manifest、杀未知 PID 或重复 reset。
- `CrossDeviceResume.exe` 错误框：当前由 patched Anode 在子会话内严格匹配并关闭，不是登录失败。
- `Pipe is broken`：当前 daemon 会回收陈旧上游 MCP，并对已知 `seat_run` 错误最多重试一次；不要重放输入。

## 清理本地部署

项目不安装 Windows 服务、计划任务或开机启动项。需要清理时：

1. 按“日常停止”关闭后台桌面和 daemon。
2. 在托盘凭据窗口清除已保存凭据。
3. 删除仓库生成的编译产物和 `work\`，或直接删除本地仓库副本。

Windows 的系统 RDP、登录任务和证书状态由系统管理；本项目不会在卸载流程中自动回滚这些系统级设置。
