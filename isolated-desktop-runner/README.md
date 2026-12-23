# Isolated Desktop Runner

本目录提供一套零外部依赖的 Windows 隔离桌面执行层，使用系统内置的 .NET Framework 编译器构建。它将隔离 Win32 桌面、`cua-driver 0.76.8` 直连进程（`mcp --direct`）、VS Code 本机回环 CDP 通道和带虚拟光标轨迹的实时预览小窗整合为统一的 JSON 行协议。

## 文件说明

- `IsoDesktop.cs` 与 `IsoDesktop.exe` 负责创建隔离桌面与 Job Object、在隔离桌面内启动应用和 `cua-driver`、执行隔离校验、转发 MCP 工具调用、提供 Excel 编辑栏安全写入与 VS Code CDP 编辑保存，并输出主桌面干扰统计。
- `DeskLiveView.cs` 与 `DeskLiveView.exe` 运行在主桌面，通过独立线程绑定隔离桌面并用 `PrintWindow` 合成实时画面（约 `6.5 fps`），以 `WS_EX_NOACTIVATE`、`WS_EX_TOPMOST` 和 `WS_EX_TOOLWINDOW` 属性避免抢占焦点，同时独立刷新虚拟光标、渐隐轨迹、点击波纹和动作标签。
- `LivePreview-Excel.png` 与 `LivePreview-VSCode.png` 记录本次端到端验证中的预览小窗实拍画面。

## 编译命令

```powershell
$csc = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
& $csc /nologo /t:winexe /r:System.Windows.Forms.dll /r:System.Drawing.dll /out:DeskLiveView.exe DeskLiveView.cs
& $csc /nologo /t:exe /r:System.Web.Extensions.dll /r:System.Net.dll /out:IsoDesktop.exe IsoDesktop.cs
```

## 启动参数

```powershell
.\IsoDesktop.exe serve --preview --preview-width 640 --preview-height 410 --run-dir <运行目录> --cua-path <cua-driver.exe路径>
```

- 省略 `--preview` 可在无预览窗模式下运行。
- 省略 `--run-dir` 时会自动使用系统临时目录并在 `shutdown` 时尝试清理。
- 省略 `--cua-path` 时默认读取 `<cua-driver>\bin\cua-driver.exe`。
- 传入 `--self-capture <目录>` 时会按间隔保存预览窗自身截图和 `preview_summary.txt`。

## JSON 行协议命令

通过标准输入每行发送一个 JSON 对象（含 `id`、`cmd`、`params`），标准输出每行返回一个 JSON 对象（含 `id`、`ok`、`result` 或 `error`）。

| 命令 | 主要参数 | 作用 |
| --- | --- | --- |
| `info` | 无 | 返回隔离桌面名、`cua-driver` 版本与 PID、预览窗状态 |
| `launch` | `exe`、`args`、`cwd`、`titleContains`、`timeoutMs` | 在隔离桌面与 Job Object 内启动目标程序并等待主窗口 |
| `launch_vscode` | `file`、`enableCdp`、`profileDir`、`extDir`、`timeoutMs` | 使用独立配置和 `--force-renderer-accessibility` 启动 VS Code，并自动连接本机回环 CDP 端口 |
| `cua` | `tool`、`arguments`、`cursorLabel` | 直连转发任意 `cua-driver 0.76.8` 工具调用，并解析点击屏幕坐标同步到虚拟光标 |
| `excel_write_cell` | `pid`、`windowId`、`cell`、`text`、`clearFirst` | 通过 `element_token` 点击单元格与编辑栏，用 `home`/`delete`/`end`/`backspace` 批量清空原值后输入并回读校验 |
| `excel_save_and_close` | `pid`、`windowId`、`saveOnClose` | 点击工具栏保存按钮并发送 `WM_CLOSE`，必要时处理 `NUIDialog` 退出确认对话框 |
| `cdp_eval` | `expression` | 在已连接的 VS Code 渲染页面中执行表达式并返回结果值 |
| `cdp_edit_and_save` | `text`、`mode`、`charDelayMs` | 定位编辑器坐标并触发虚拟光标点击，向 `native-edit-context` 写入文本后发送 CDP `Ctrl+S` 保存 |
| `status` | `text` | 更新预览小窗底部状态文字 |
| `cursor` | `kind`、`x`、`y`、`label` | 手动写入虚拟光标事件（`click` 或 `move`） |
| `list_windows` | 无 | 列出隔离桌面上的可见窗口 |
| `close_window` | `pid`、`windowId`、`timeoutMs` | 向隔离窗口发送 `WM_CLOSE` 并等待退出 |
| `metrics` | 无 | 返回采样次数、输入桌面切换、被测进程抢焦点、预览窗抢焦点、鼠标与剪贴板变化统计 |
| `shutdown` | 无 | 关闭 CDP、驱动进程、预览窗、Job Object 与桌面句柄 |

## 已知边界

- Excel 单元格直接调 UIA `ValuePattern` 不会提交到工作表，且 `XLMAIN` 拒绝后台 `ctrl+s` 组合键，因此应统一使用 `excel_write_cell` 和 `excel_save_and_close`。
- VS Code 的 `Chrome_WidgetWin_1` 拒绝后台 `type_text`、`hotkey` 以及非输入桌面下的 `invoke_menu`，因此正文编辑和保存应统一走 `launch_vscode`（开启 `enableCdp`）加 `cdp_edit_and_save`。
- `IsoDesktop` 在 `Start` 阶段通过 `cua-driver` 的 `list_windows` 与主桌面窗口句柄交叉比对来验证隔离状态，并在每次调用前校验 `InputDesktop` 为 `Default` 且驱动未在主桌面创建窗口。
- 本机当前屏幕为 `1920x1080` 且系统 DPI 为 `96`，在多屏混合 DPI 环境中建议先核对虚拟光标像素对齐。
