# 协议规范与接口契约

## 1. NDJSON 工具调用流线协议

输入流为按行分隔的 UTF-8 编码 JSON 对象流（允许首部包含 UTF-8 BOM `\xef\xbb\xbf`，行尾兼容 `\n` 与 `\r\n`）。每行表示一条压气站阀组切换票工步指令：

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `step_id` | `string` | 是 | 工步编号（如 `TK-ZW-01-S04`） |
| `stage` | `string` | 是 | 阶段标识：`PREPARE` / `DEPRESSURIZE` / `SWITCH` / `VERIFY` |
| `tool` | `string` | 是 | 工具调用名称 |
| `station_id` | `string` | 否 | 站场编号，缺省继承会话绑定站场 |
| `station_name` | `string` | 否 | 站场中文名称（可含多字节符号与 Emoji） |
| `valve_id` | `string` | 按工具 | 目标阀门编号（如 `MV-IN-101`、`BV-101`、`VV-103`） |
| `target_pos` | `string` | 否 | 目标阀位：`OPEN` / `CLOSED` / `PARTIAL` / `LOCKED_OPEN` / `LOCKED_CLOSED` |
| `upstream_mpa` | `number` | 按工具 | 上游管段压力（MPa） |
| `downstream_mpa` | `number` | 按工具 | 下游管段压力（MPa） |
| `leak_ppm` | `number` | 否 | 气密性检定微漏读数（ppm） |
| `operator` | `string` | 签认必填 | 操作员/复核人姓名 |
| `remark` | `string` | 否 | 巡检或复核备注 |
| `idem_key` | `string` | 推荐 | 幂等去重键，缺省为 `<session_id>:<step_id>` |
| `hold_for_confirm` | `boolean` | 否 | 为 `true` 时将动作工步暂存于缓冲队列，等待显式 `flush` |
| `expected_revision` | `integer` | 否 | 可选的乐观锁期望阀位修订号 |

### 工具分类与通道分配

- **早吐巡检通道（`EARLY_INSPECTION`）**：`inspect_pressure`、`read_valve_pos`、`check_seal_sensor`、`station_memo`。解析并通过基础安全校验后立即输出事件，不修改 SQLite 阀位快照。
- **缓冲联锁提交通道（`INTERLOCK_COMMITTED`）**：`open_bypass`、`close_bypass`、`equalize_pressure`、`vent_segment`、`open_main_valve`、`close_main_valve`、`lock_valve_group`、`sign_off_ticket`。必须通过四阶段状态机校验、联锁矩阵核验及 SQLite WAL 事务提交后输出回执。

## 2. 四阶段状态机与联锁约束

1. **合法阶段迁移**：
   - `INIT -> PREPARE`
   - `PREPARE -> PREPARE | DEPRESSURIZE`
   - `DEPRESSURIZE -> DEPRESSURIZE | SWITCH`
   - `SWITCH -> SWITCH | VERIFY`
   - `VERIFY -> VERIFY | CLOSED`（执行 `sign_off_ticket` 后进入 `CLOSED`）
2. **联锁矩阵校验规则**：
   - **版本绑定**：会话绑定的 `matrix_version` 必须等于站场当前 `is_active = 1` 的矩阵版本。
   - **阀号白名单**：`valve_id` 必须位于当前矩阵 `allowed_valves` 列表中；处于 `LOCKED_OPEN` 或 `LOCKED_CLOSED` 态的阀门禁止再次驱动。
   - **工作管压包络**：常规工步要求 `min_pipe_pressure_mpa <= P <= max_pipe_pressure_mpa`；放空工步允许管段压力降至 `0.0 MPa`。
   - **旁通均压联锁**：开启受控主阀（`open_main_valve`）前，配对旁通阀必须处于 `OPEN`（或 `LOCKED_OPEN`），且 `|upstream_mpa - downstream_mpa| <= max_diff_pressure_mpa`。
   - **放空隔离联锁**：驱动放空阀（`vent_segment`）前，`vent_isolation_map` 中列出的全部隔离主阀必须为 `CLOSED` 或 `LOCKED_CLOSED`，且残余压力不得超过 `vent_max_upstream_mpa`。

## 3. CLI 子命令契约

运行目录只读安全：所有命令默认将持久化数据写入 `DATA_DIR` 环境变量或系统临时目录，绝不向源码目录写入文件。

- `python3 -m gas_valve_ticket.cli demo [--data-dir PATH]`：运行完整倒阀演示、分块等价核验与矩阵回滚隔离，输出包含 `"ok": true` 的 JSON。
- `python3 -m gas_valve_ticket.cli bench [--items 600] [--data-dir PATH]`：运行性能基准并输出 `wall_seconds`、`throughput_frames_per_sec`、`p95_frame_latency_ms`、`peak_memory_kb` 及 `"ok": true`。
- `python3 -m gas_valve_ticket.cli fuzz [--seed 42] [--iterations 40] [--data-dir PATH]`：执行随机切分对拍与畸形输入对抗测试，输出各故障码统计与 `"ok": true`。
- `python3 -m gas_valve_ticket.cli serve [--host 0.0.0.0] [--port 8000] [--data-dir PATH]`：启动标准库多线程 HTTP 服务。

## 4. HTTP API 契约

| 方法与路径 | 说明 |
| --- | --- |
| `GET /healthz` | 探活接口，返回服务标识与 WAL 数据库路径 |
| `GET /routes` | 返回全部已注册路由清单 |
| `GET /api/v1/stations/{station_id}/state` | 查询站场阀位快照、修订号及联锁矩阵版本列表 |
| `POST /api/v1/stations/{station_id}/matrix` | 发布新联锁矩阵版本并失效陈旧活跃会话 |
| `POST /api/v1/stations/{station_id}/matrix/rollback` | 回滚至指定联锁矩阵版本并隔离陈旧会话未提交工步 |
| `POST /api/v1/sessions` | 开启新的管段切换票流会话 |
| `GET /api/v1/sessions/{session_id}` | 查询会话进度、已输出事件、已提交工步与隔离故障 |
| `POST /api/v1/sessions/{session_id}/chunks` | 投喂文本或 Base64 字节分片，支持可选 `flush` / `finish` |
| `GET /api/v1/faults` | 查询全局或指定会话（`?session_id=...`）的隔离故障列表 |
