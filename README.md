# TPC — M11 可复现版本

IJCAI 2026 Travel Planning Competition（中国旅行规划）参赛系统的 **M11 冻结版本**。

- 题集：官方**赛后公开** Phase 2 100 题（`competition_test`）
- 官方评分器（本地复现口径）：**总分 36.192045**
  - MicEPR 100 · MacEPR 100 · C-LPR 61.0182% · FPR 2/100 · DAV 0.75 · ATT 2.0 · DDR 0
  - Schema 100/100 · 环境整题 100/100 · 逻辑子约束 839/1375 · 完全通过 2/100
- 模型：云端 `qwen3.8-flash`（扩展模型条件下的赛后复现，**非官方排名**）
- 搜索配置：种子 271 · 4 个单线程工作进程 · 每题 180 秒 · 批次 5 小时硬限
- 参照：与历史榜首 37.039466 相差 −0.847421

本仓库只包含 **M11 这一个版本**，不含 M0–M9 的开发过程脚本、历史提交或状态目录。

## 目录

| 路径 | 内容 |
|---|---|
| `package/` | 可运行的 M11 提交包（118 个文件）：`agent_env/`、`chinatravel/`、`frozen/`（E03/E09 冻结求解器 + M10 R3 解析器）、`m6_release/`、`supervisor/`、`wheels/`（22 个离线轮子）、`harness-config.json`、`release.json`、`wheel-lock.json` |
| `evidence/` | 正式批次 100 题的 `tasks` `responses` `parses` `solver` `outputs` `layout` `launches` `logs` 各 100 份、`integrity.json`、`formal100-visible.json`、批次登记 JSON、`reports/e17-m11` 的 8 个评测结果 JSON |
| `docs/` | M11 复现报告（Markdown）、4 页英文技术报告（PDF） |
| `original-manifest/` | 原提交包 `M11-SUB-4c75f06b8cdf9e24.zip` 的逐成员 SHA-256 清单 |

## 运行

```bash
cd package
python agent_env/scripts/solve_script_with_harness.py --method <method> --split <split>
```

- 目标环境：Debian 12 + Python 3.12.13（离线，无外网）。
- `wheels/` 为离线依赖，入口 `m6_release/bootstrap.py` 按 `wheel-lock.json` 校验后安装。
- M11 的解析层在 `frozen/`：`m10_r1/model_ir.py`、`m10_r2/repair.py`、`m10_r3/parser.py`、`m10_r3/provider.py`、`m11/provider.py`、`search_hooks.py`、`search_instrument.py`。
- 云端解析参数（`model`、`base_url`、`startup_allowance`、`batch_seconds`）由 `supervisor/guest_run.py` 在运行时覆写，不要预先修改 `harness-config.json`（其摘要被校验）。

## 一致性

- 原提交包 `M11-SUB-4c75f06b8cdf9e24.zip` 的 SHA-256：`4c75f06b8cdf9e2486bee21c6dee3cd67147a55bf6d92740449d318a123543e5`
- `package/` 内每个文件的哈希见 `original-manifest/`，逐项一致。
- `evidence/`、`docs/` 与 `README.md` 不参与运行。

## 未验证声明

未在目标环境（Debian 12 / Python 3.12.13）冷启动，未做 100 题完整重跑与判分，未调用真实模型。
本仓库是 M11 冻结版本的源码与证据快照，不作为官方榜单成绩声明。
