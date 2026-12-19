# M10 R3 冻结版：官方公开 Phase 2 100 题赛后复现

结论：M11-REPRODUCTION-VALID。本轮只生成一批正式 100 题，没有依据决赛得分修改候选或重新生成。

## 分数

| 指标 | M9 同公开版本 | 本次 R3 + qwen3.8-flash |
|---|---:|---:|
| Schema | 100/100 | 100/100 |
| 环境整题 | 100/100 | 100/100 |
| 逻辑子约束 | 740/1375 | 839/1375 |
| 完全通过 | 1/100 | 2/100 |
| 官方总分 | 33.917045 | 36.192045 |

官方总分较 M9 增加 2.275000 分；相对历史榜首 37.039466，差值 -0.847421 分。本次使用公开赛后数据、云端更强模型和本地计算资源，不能认定为官方排名。

七项官方指标及权重：

| 指标 | 数值 | 权重 |
|---|---:|---:|
| MicEPR | 100.00000000 | 10% |
| MacEPR | 100.00000000 | 10% |
| C-LPR | 61.01818182 | 25% |
| FPR | 2.00000000 | 40% |
| DAV | 0.75000000 | 5% |
| ATT | 2.00000000 | 5% |
| DDR | 0.00000000 | 5% |

未经修改的 eval_tpc.py 与独立重算最大差值：0。分母固定为全部 100 题。

## 耗时与费用

- 正式生成墙钟：4197.362 秒；引擎批次：4196.328 秒；单题服务时间 P95：201.101 秒。
- 正式 API：100 次，每题最多实际 1 次；额度上限每题 10 次，传输重试策略实际最多 2 次。
- 输入 101,019 tokens（其中缓存 0）；输出 88,273；总计 189,292。
- 正式预估费用 ¥0.319152；10 题接线小样 ¥0.009815；本轮合计 ¥0.328968。未知计费调用 0 次。
- 费用按北京地域公开原价估算，未计免费额度、活动优惠，账单以百炼为准。
- 搜索仍为每题 180 秒上限、4 workers、seed 271。新增 140 秒调用等待余量；API、重试、装载、搜索和交付均计入整批 5 小时。

## 剩余失败证据

- 环境通过但逻辑不全通过：98 题；外层搜索超时：88 题。
- 含未解析原子：94 题，共 342 个；其中未完全通过 94 题。
- 本地生成约束全满足但官方仍失败：1 题。
以下为失败条款的自动分类，可重叠；它们不能单独证明是解析遗漏、搜索不足或官方题面差异。

| 类别 | 失败条款 | 涉及题数 |
|---|---:|---:|
| other | 205 | 92 |
| specified POI | 109 | 70 |
| specified POI and schedule | 100 | 64 |
| named entity set | 84 | 55 |
| total trip budget | 28 | 26 |
| hotel feature or room type | 6 | 6 |
| restaurant cuisine | 2 | 2 |
| attraction category | 1 | 1 |
| meal budget | 1 | 1 |

## 冻结与复现

- 解析：M10 R3 原文件；搜索：冻结 E03/E09；提示词：M10 R1 固定零样本 JSON 提示。
- 生成器仅获得 uid、nature_language、days、people_number、start_city、target_city；标签保留在主机独立评分目录。
- guest 无外网，仅通过 Unix 套接字调用固定白名单代理；云端凭据未进入 guest。
- 官方查询 Git 版本：a7d893afb628af6ca181625b6c7cca2d60a6bccb；CSV Git blob：871f12254ffc629903b2f3428add5926a995b6e0。
- 官方评分器 Git 版本：f445e0011f42594fcc29b8c752ece06ded9a8218；沙盒版本：2026.08.2。
- R3 冻结 SHA-256：87f04cb4cc30972ec6ec1cd3a6d8e1e78622d8e1feb45bdf87060d6c32eb3688；本次完整发布冻结 SHA-256：4d610c7d62244bbe366a57639e92ba3c4e2a937db226610bfab07b929b168105。

文件：本目录 summary.json、acceptance.json、score-formal100.json；实验目录 state/experiments/e17-m11，含 release-source.zip、freeze.json、正式 ticket、outputs、原始模型回执和独立判分绑定。

参考：[官方评分说明](https://chinatravel-competition.github.io/IJCAI2026/evaluation.html)、[模型价格](https://help.aliyun.com/zh/model-studio/qwen3-8-flash)。
