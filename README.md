> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 天然气压气站阀组切换票工具调用流式解析与联锁校核 (`gas_valve_ticket`)

面向长输天然气管道压气站的阀组切换票流式工具调用解析与安全联锁校核系统。系统以纯 Python 3.11 标准库实现，将任意字节切分的 NDJSON 混合工具调用流（含多字节中文站名、转义字符、组合字符与嵌套参数）增量解析为经上下游压差联锁校核、四阶段顺序锁定与 SQLite WAL 持久化的安全倒阀执行单。

## 核心能力

- **任意切分增量解析**：无论按单字节、随机分片还是整包投喂，均保持字节偏移、字符偏移、输出事件序列与最终阀位快照严格一致。
- **编码与边界鲁棒性**：增量剥离首部 UTF-8 BOM，自动识别多字节跨块切分、非法 UTF-8 续字节、旧终端 GB18030 回退、超长行截断与 EOF 半帧。
- **四阶段操作票状态机**：强制按 `PREPARE -> DEPRESSURIZE -> SWITCH -> VERIFY -> CLOSED` 顺序推进，阻断越级倒阀、重复死循环与关单后追加操作。
- **压差与旁通联锁矩阵**：校验旁通阀先开后开主阀、上下游压差上限、管线工作压力包络、放空泄压隔离条件、阀号白名单与锁闭态保护。
- **早吐巡检与整步提交双轨裁决**：只读巡检/测压/气密检查工步即时早吐；阀门开闭与签认工步缓冲并经联锁校验、乐观锁修订号与幂等键核验后原子写入 SQLite WAL。
- **版本传播与故障隔离**：联锁矩阵升级或回滚时自动失效陈旧活跃会话并隔离未提交工步；畸形帧与联锁违规局部隔离，不破坏同一流内后续合法工步。

## 项目结构

```text
config/defaults.json              默认压气站联锁矩阵与流控参数
docs/DESIGN.md                    系统分层架构、DAG 依赖与状态传播设计
docs/SPEC.md                      NDJSON 线协议、联锁矩阵与 CLI/HTTP 接口契约
src/gas_valve_ticket/
  compressor_pipe_intake/         流接入、管段会话隔离与有界背压队列
  utf8_line_stitcher/             跨块 UTF-8/BOM 解码、GB18030 回退与行偏移记录
  ndjson_char_lexer/              字符级增量 JSON 词法与栈式帧解析器
  valve_sequence_fsm/             准备/泄压/切换/复核四阶段状态机
  interlock_rule_guard/           旁通-主阀联锁矩阵、管压上下限与版本校核
  step_release_policy/            只读早吐 vs 阀门开闭整步联锁提交裁决
  interlock_fault_bay/            异常帧/联锁冲突/陈旧版本隔离与续流恢复
  station_ticket_ledger/          SQLite WAL 断点、阀位快照与矩阵版本回滚
  coordinator.py                  端到端流式编排与切分等价核验
  cli.py                          demo / bench / fuzz / serve 命令行入口
  http_api.py                     标准库 ThreadingHTTPServer 诊断与业务 API
tests/                            各子包独立单元测试与 CLI/HTTP 端到端测试
```

## 快速运行

全部依赖均为 Python 3.11 标准库，无需联网安装第三方包：

```bash
# 运行全部单元测试
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# 运行端到端压气站倒阀演示（含切分等价核验与矩阵回滚演示）
PYTHONPATH=src python3 -m gas_valve_ticket.cli demo

# 运行吞吐、P95 时延与峰值内存基准
PYTHONPATH=src python3 -m gas_valve_ticket.cli bench --items 600

# 运行随机切分与畸形流对抗测试
PYTHONPATH=src python3 -m gas_valve_ticket.cli fuzz --seed 42 --iterations 40

# 启动 HTTP 服务（默认 0.0.0.0:8000，容器映射宿主机 18335 端口）
PYTHONPATH=src python3 -m gas_valve_ticket.cli serve --host 0.0.0.0 --port 8000
```

## Docker Compose 部署

```bash
docker compose up -d --build
curl http://127.0.0.1:18335/healthz
curl http://127.0.0.1:18335/routes
```
