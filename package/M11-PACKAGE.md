# M11 提交成品包说明

本包由 **M6 R2 冻结包（fixed-4）** 继承而来，叠加 M11 的**运行时层**（模型解析 + 打点注入 + 监督器）。内核 108 个成员保持逐字节不变。

## 1. 口径

| 项 | 值 |
|---|---|
| 题集 | 官方赛后公开 Phase 2 决赛 100 题（`competition_test`） |
| 模型 | 云端 `qwen3.8-flash`（经白名单网关），温度 0，关闭思考 |
| 搜索 | 冻结 E03 + E09 偏好臂 C，种子 271，每题 180 秒上限 |
| 并发 | 4 个单线程工作进程 |
| 批次 | 单批 100 题，硬限 5 小时（18000 秒） |
| 参考成绩 | 最终冻结运行的官方总分 36.192045（本地复现口径，非官方排名） |

## 2. 继承与叠加

- **父包**：`E03-M6-R2-fixed-4-7119f50bddec.zip`，108 个成员，含 `wheels/` 22 个离线轮子。
- **叠加 7 个模块到 `frozen/`**（`engine.py` 会把 `frozen/` 放进 `sys.path`，因此这些模块以裸名或 `m10_*/...` 正常导入）：
  - `m10_r1/model_ir.py`：解析提示词与读取契约
  - `m10_r2/repair.py`：单节点修复
  - `m10_r3/parser.py`：分组恢复与预算/交通回填（冻结解析器）
  - `m10_r3/provider.py`：离线回执投递与全字段绑定
  - `m11/provider.py`：云端传输适配（Unix 套接字）
  - `search_hooks.py`：把外部约束树装入 E03 的 `Bound`
  - `search_instrument.py`：对冻结源码注入打点，返回逐处改动的摘要
- **叠加 2 个文件到 `supervisor/`**：`guest_run.py`（隔离批次监督器）与 `search_instrument.py`（副本，保证监督器自包含）。该目录**不是官方入口**，仅记录 M11 的实际运行方式。

## 3. 运行

官方入口（在包根执行）：

```
python agent_env/scripts/solve_script_with_harness.py --method <method> --split <split>
```

M11 实际运行时的前置步骤由 `supervisor/guest_run.py` 完成：

1. 调用 `search_instrument.install(root)`，对 `frozen/` 打点并记录每处改动的摘要；
2. 写 `m10-arm.txt`（B 臂）、`m10-parser.txt`、`model-socket.txt`；
3. 覆写 `harness-config.json` 的 `model`、`base_url`、`startup_allowance`、`batch_seconds`；
4. 启动官方入口，收卷后按 `traces/`、`logs/`、`parses/`、`responses/` 归档。

**`harness-config.json` 未做任何预改**：监督器会校验其摘要等于冻结常量，预改会导致校验失败。

## 4. 未验证声明

本包**未**在目标环境验证。以下项目均未执行：

- Debian 12 + Python 3.12.13 的冷启动；
- 官方 100 题完整运行与判分；
- 真实模型调用与网关连通性；
- 5 小时批次时限下的端到端耗时。

本地只做了静态保证：成员集合与哈希可核、全部 Python 文件语法可编译、7 个叠加模块在 `frozen/` 布局下可导入、无禁用成员、解压体积远低于 500MB 上限。

## 5. 已知偏差

- 现仓库的 `tpc-lab/m6_release/` 已与包内版本漂移（`engine.py`、`runner.py` 大小不同，且缺 `scheduler.py`）。本包一律以**父包内版本**为准，不从现源码重建。
- `sandbox.zip`（运行环境资产）不属于本提交包，未包含。

## 6. 文件

- 本说明
- 同级 `M11-SUB-<hash>.manifest.json`：父包哈希、逐成员 SHA-256、体积、未验证项清单
