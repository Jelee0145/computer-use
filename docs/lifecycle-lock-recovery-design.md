# 后台托盘、MCP 生命周期、桌面锁与异常重置设计

状态：已实现（daemon、manifest、桌面锁、异常恢复与 reset 状态机已落地；预置 APP 与可选隔离仍属后续阶段）

## 目标

让 Agent 在后台 Anode 子桌面操作电脑，同时保持主桌面的键鼠、焦点和窗口不受影响。MCP 启动时自动启动或复用后台托盘服务，托盘服务拥有桌面生命周期。预置 APP 与可选隔离属于后续阶段，本阶段只处理生命周期、并发锁和恢复。

## 进程关系

```text
MCP Host
  └─ cu-seat-mcp
       └─ 本机 IPC
            └─ cu-seat-daemon
                 ├─ 托盘 UI
                 ├─ Anode 会话控制器
                 ├─ SeatStream
                 ├─ SeatFloatView
                 ├─ Desktop Lock Manager
                 └─ Recovery Manager
```

`cu-seat-mcp` 只负责 MCP 协议、状态查询和 IPC 转发。`cu-seat-daemon` 是 Anode、SeatStream、SeatFloatView、桌面锁和恢复流程的唯一所有者。MCP 客户端断开默认不销毁后台桌面。

## 生命周期

MCP 启动后查找 daemon。daemon 不存在时启动唯一托盘实例，然后返回状态。MCP 启动不自动弹出登录框，也不在单次工具调用中偷偷创建会话。

状态包括 `STOPPED`、`STARTING`、`AUTH_REQUIRED`、`READY`、`LOCKED`、`RESETTING`、`ERROR`、`RECOVERING` 和 `NEEDS_REVIEW`。

桌面未达到 `READY` 时，桌面操作返回结构化错误 `DESKTOP_NOT_READY`、`AUTH_REQUIRED` 或 `DESKTOP_RESETTING`。托盘负责显式启动桌面和处理登录。

正常停止顺序如下：阻止新锁、等待当前操作、关闭本轮受管程序、停止 SeatFloatView、停止 SeatStream、退出 Anode、删除受管状态和临时目录、释放锁、写入 `CLEAN_SHUTDOWN`。

## 桌面锁

锁由 daemon 统一维护，不能只存在于单个 MCP Python 进程内。锁记录包含 `ownerAgentId`、`ownerName`、`lockToken`、单调递增的 `epoch`、获取时间、最后心跳、过期时间和当前操作。

Agent 先调用 `desktop_lock.acquire`，随后所有会改变桌面状态的操作都携带 `lockToken` 与 `epoch`。`seat_click`、`seat_move`、`seat_drag`、`seat_type`、`seat_key`、`seat_element`、`seat_run`、`seat_browser`、`seat_window`、程序启停和 reset 都必须受锁保护。只读状态和窗口观察可以不占锁。

第二个调用者不能排队后直接插入输入，应立即收到 `DESKTOP_LOCKED`，附带当前所有者和建议重试时间。Agent 通过心跳续租。锁归属于具体 IPC 连接。连接断开或 TTL 超时后进入 `ABORTING → DRAINING`，取消并等待未完成的上游请求结束，排空完成后才允许新的调用者获取锁。锁释放默认不复位桌面，任务需要清理时显式使用 `resetDesktop=true` 或 `cu_desktop_reset`。握手中的 agentId 和 PID 是诊断字段，不能用于跨连接继承锁或授权。

## 异常恢复

每次使用建立受管运行清单 manifest。SQLite WAL 文件是权威状态源，记录 `runId`、所有者、sessionId、受管 PID、启动时间、可执行文件、角色、受管临时目录、状态和转换历史；JSON 文件保留为兼容镜像。启动恢复优先读取已提交的 SQLite snapshot，旧 JSON 只在没有数据库时迁移。恢复时只处理 manifest 明确拥有的进程和目录。 每个 run 还拥有一个 Windows Job Object。Anode MCP 和 daemon 直接启动的辅助进程加入该 Job，Anode 创建的后代进程继承 Job。正常 reset 或 daemon shutdown 会关闭 Job，作为 manifest 之外的进程树清理兜底。

daemon 启动发现 `RUNNING` 或 `RESETTING` manifest 时，验证用户、session、PID、启动时间和完整路径，随后停止受管进程、停止画面流和悬浮窗、清理受管目录、释放锁并写入 `RECOVERED`。

如果 PID 已复用、manifest 损坏或资源所有权无法确认，不强杀、不删除，进入 `NEEDS_REVIEW` 并返回 `RECOVERY_REQUIRES_REVIEW`。此状态提供 `inspect`、`confirm`、`abandon`、`resume` 闭环：`confirm` 只处理全部可验证的资源，`abandon` 保留不确定资源并记录决定，`resume` 在处理完成后创建新的 managed run。 每次状态转换还会追加到 `managed-run-audit.jsonl`。SQLite 损坏诊断包含 integrity check 结果和可用备份，`restore_backup` 恢复后不会绕过 review gate。 备份保留最新版本和最近 5 个 generation，`cu_audit`/`audit.query` 可以按时间、runId、状态查询转换记录。

Agent 崩溃、MCP 被杀、托盘崩溃、Anode 断开、SeatStream 崩溃、系统注销和 reset 中途退出都必须进入同一套恢复流程。

## 浏览器行为

“打开链接”默认交给系统现有默认浏览器处理，不强制 Chrome、不强制新窗口、不启动浏览器服务器。明确要求在后台子桌面中启动浏览器时，才调用 Anode 的后台浏览器能力。两者使用不同的工具名称。

## 后续阶段

预置 APP 和可选隔离不属于本阶段。未来可通过 `desktop.prepare` 提供程序清单，默认 `isolate=false`，仅在单实例冲突、配置目录锁、干净测试或用户明确要求时创建隔离 profile。

## 实现顺序

1. 将 Anode、SeatStream、SeatFloatView 的所有权收拢到唯一 daemon。
2. MCP 自动拉起或复用 daemon，但不从普通工具调用触发登录。
3. 实现 daemon 级桌面锁、心跳、epoch 和崩溃释放。
4. 实现 manifest、正常退出和异常 reset。
5. 修复默认浏览器打开链接和错误日志保留。
6. 再进入预置 APP 和可选隔离设计。

## 实现落点

- `seat-stream/seat_daemon.py`：daemon 主实现，提供本机 IPC、上游 `anode.exe mcp` 多路复用、daemon 级桌面锁、受管运行清单、启动恢复与 reset 状态机。
- `seat-stream/seat_mcp_server.py`：stdio ↔ daemon IPC 薄代理；IPC 断开时对未完成请求返回结构化 `DAEMON_UNAVAILABLE`。
- `seat-stream/Ensure-PersistentSeat.ps1`：通过 `seat_daemon.py ctl` 进入 daemon 生命周期。
- `seat-stream/SeatFloatView.cs`：状态快照优先读取 daemon 合并状态文件；托盘退出写 daemon 停止标记，停止桌面走 `-StopDesktop`。
- `seat-stream/tests/`：假 Anode MCP 上游与 daemon/锁/恢复/reset/代理自动化测试。
