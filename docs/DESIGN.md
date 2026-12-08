# 系统架构与模块设计

## 1. 设计目标与运行边界

`gas_valve_ticket` 面向长输天然气管道压气站（如中卫、榆林、霍尔果斯等干线枢纽站场）的倒阀切换票流式解析与联锁执行场景。上游模型或调度代理通过 NDJSON 字节流连续输出巡检、均压、泄压、倒阀与复核工具调用，传输层可能在任意字节边界（含 2/3/4 字节 UTF-8 中文站名、Emoji、JSON 转义符或数值中间）切分数据包。

系统在纯 Python 3.11 标准库约束下完成以下工程目标：

1. **分块不变性**：同一字节流按 1 字节、随机 1–17 字节或单块整体投喂时，产出的事件顺序、原始字符偏移、隔离故障列表和 SQLite 阀位终态完全等价。
2. **有界内存与背压**：采用 `bytearray` 与 `collections.deque` 管理行缓冲及暂存块，杜绝 $O(N^2)$ 字符串拼接；对单会话滞留字节、单行字节和全局待处理字节设置明确上限。
3. **两阶段状态推进与安全裁决**：巡检类只读工步即时早吐；阀门开闭、均压、放空、锁闭与签认工步先缓冲再统一通过四阶段状态机、联锁矩阵和 SQLite WAL 乐观锁提交。
4. **跨子系统版本传播与隔离**：站场联锁矩阵变更或回滚时，陈旧会话自动失效，未提交的缓冲工步集中隔离，防止脏提交写入阀位快照。

## 2. 物理子包分层与无环依赖（DAG）

项目内部 8 个业务子包按严格单向分层组织，跨包只经 `contracts.py`、`service.py` 或 `__init__.py` 暴露的公开契约交互，无任何循环依赖：

- **基础层（零跨子包依赖）**
  - `station_ticket_ledger`：SQLite WAL 事务账本，负责联锁矩阵版本库、站场阀位快照（带 `state_revision` 乐观锁）、切换票会话断点、工步幂等回执与故障审计表。
  - `utf8_line_stitcher`：字节级增量 UTF-8 自动机与行拼接器，负责跨块 BOM 探测与剥离、多字节字符校验、可选 GB18030 回退、超长行丢弃恢复与精确 `[byte_start, byte_end)` / `[char_start, char_end)` 偏移维护。
  - `ndjson_char_lexer`：字符级增量 JSON 词法与显式容器栈解析器，处理字符串转义、UTF-16 代理对拼接、严格数字语法、嵌套深度上限、对象键上限与顶层字段精确字符跨度记录。
- **接入与规则层**
  - `compressor_pipe_intake`（依赖 `station_ticket_ledger`、`utf8_line_stitcher`）：将管段会话绑定至当前生效联锁矩阵版本，提供多会话物理隔离与分片暂存/有界背压控制。
  - `interlock_rule_guard`（依赖 `station_ticket_ledger`）：执行联锁矩阵版本一致性、阀号白名单、锁闭态保护、管压工作包络、旁通先开后开主阀、上下游压差上限及放空隔离校验。
- **状态机与隔离层**
  - `valve_sequence_fsm`（依赖 `ndjson_char_lexer`、`station_ticket_ledger`）：维护 `INIT -> PREPARE -> DEPRESSURIZE -> SWITCH -> VERIFY -> CLOSED` 四阶段转移矩阵、阶段工具白名单与防死循环计数，采用 `preview_frame` / `commit_transition` 两阶段语义。
  - `interlock_fault_bay`（依赖 `station_ticket_ledger`、`valve_sequence_fsm`、`interlock_rule_guard`）：对编码异常、词法截断、非法状态跃迁、联锁违规、乐观锁冲突与版本漂移进行分类隔离，并给出恢复指令以保证同流后续合法帧继续可用。
- **裁决与编排层**
  - `step_release_policy`（依赖 `station_ticket_ledger`、`valve_sequence_fsm`、`interlock_rule_guard`、`interlock_fault_bay`）：区分只读早吐通道与受联锁门控的缓冲提交通道，处理幂等重放去重与矩阵回滚时的未提交工步清理。
  - `coordinator.py`：聚合 8 个子包提供多会话生命周期管理、矩阵发布/回滚联动以及三态分块等价核验器。

## 3. 跨子包状态与版本传播链路

```text
station_ticket_ledger (保存联锁矩阵版本 v1/v2 与阀位快照 state_revision)
        │
        ▼ 绑定会话版本
compressor_pipe_intake ──▶ utf8_line_stitcher ──▶ ndjson_char_lexer
                                                          │
                                                          ▼ ParsedJsonFrame + field_spans
                                              step_release_policy
                                                ├──▶ valve_sequence_fsm (preview/commit)
                                                ├──▶ interlock_rule_guard (压差/旁通/隔离/版本)
                                                ├──▶ station_ticket_ledger (BEGIN IMMEDIATE 乐观锁 + 幂等键)
                                                └──▶ interlock_fault_bay (违规/截断/版本漂移隔离)
```

当运维通过 `publish_matrix_version` 或 `rollback_matrix_version` 切换站场联锁矩阵时：

1. `station_ticket_ledger` 在单事务内切换 `is_active` 标记、刷新 `valve_snapshots.active_matrix_version`，并将绑定旧版本的 `ACTIVE` 会话置为 `STALE_INVALIDATED`。
2. `step_release_policy` 接收失效会话列表，同步标记 `valve_sequence_fsm` 中对应会话为陈旧态，并清空其待提交缓冲队列。
3. 所有被清除的未提交工步统一转入 `interlock_fault_bay` 以 `STALE_MATRIX_VERSION` 留痕，后续针对该会话的新增动作提交一律被拒绝，而新开启的会话自动绑定至最新生效版本。

## 4. 故障隔离与流恢复策略

| 故障类别 | 典型场景 | 恢复指令 | 对后续流的影响 |
| --- | --- | --- | --- |
| 编码异常 | 混入 GB18030 中文行 | `RECORD_WARNING_CONTINUE` | 记录回退告警并继续解析该行 |
| 编码损坏 | 非法 UTF-8 续字节 / 超长行 | `RESYNC_NEXT_LINE` | 丢弃当前坏行并在下一个 `\n` 重新同步 |
| 词法/截断 | 未闭合字符串、超深嵌套、EOF 半帧 | `RESYNC_NEXT_LINE` / `DROP_FRAME_CONTINUE` | 隔离当前帧，已提交工步保持不变 |
| 状态机违规 | 越级切换阶段、同工具死循环、未知工具 | `DROP_FRAME_CONTINUE` | 状态机停留原阶段，后续合法帧可继续推进 |
| 联锁冲突 | 未开旁通强开主阀、超压差、未知阀号、未隔离放空 | `DROP_FRAME_CONTINUE` | 阀位快照不变，纠正后同会话可继续执行 |
| 并发冲突 | 过期的 `expected_revision` | `DROP_FRAME_CONTINUE` | 拒绝覆盖新阀位，调用方需刷新快照重试 |
| 版本漂移 | 联锁矩阵升级或回滚导致旧会话失效 | `QUARANTINE_PENDING_AND_HALT_COMMITS` | 隔离旧会话未提交工步并终止旧会话提交 |
