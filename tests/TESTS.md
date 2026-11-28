# 测试记录（tests/TESTS.md）

运行方法（仓库根目录，不联网）：

```bash
python3 -m unittest discover -s tests -v
```

最后一次全量运行：2026-11-28，**37 项全部通过**（约 86 秒）。fixtures 全部为
人工构造的测试数据，文件头注明“fixture，非真实数据”；试点复现测试的输入取自
三只试点报告公布的数（nvda-recalc / mu-pilot / intc-pilot），只验证引擎复现
试点结论，不代表 live 取数。

## 1. 回退映射表取数（TestFallbackMapping，4 项）

- **测了什么**：probe 报告第 1 节铁律——`Revenues` 缺失时用
  `RevenueFromContractWithCustomerExcludingAssessedTax`；最新财年 PP&E 标签停用时
  Capex 用 `PaymentsToAcquireProductiveAssets`、旧年仍用 PP&E；OCF 用
  `NetCashProvidedByUsedInOperatingActivities`；现金用 `CashAndCashEquivalentsAtCarryingValue`；
  无 `LongTermDebtNoncurrent` 时债务 = `LongTermDebt` + `DebtCurrent`；季度取累计值
  （最新 10-Q 与一年前同期 10-Q）；INTC FY2023 现金缺失时用 assumptions.py 的 10-K 原文补丁。
- **怎么测**：`tests/fixtures/companyfacts_mini.json`（MU 式收入标签 + NVDA 式 Capex 标签
  的混合 fixture）喂给 `edgar.build_financials`；另用内联最小文档测 INTC 现金补丁。
- **结果**：通过。最新财年营收 133,188、资本开支 30,712、债务 3,283 均与 MU FY2026
  真实值一致（fixture 数值本身取自 MU 真实财年表格式，仅作结构测试）；季度正确取到
  累计值 78,959（2026-05-28）与 26,063（2025-05-29）；INTC FY2023 现金补丁 7,079 生效。
- **INTC 折旧摊销分项标签不用**：`DepreciationAndAmortization` 标签在 INTC 的
  companyfacts 里只有约 2 亿美元的分项值（不是折旧摊销合计），已从回退链移除；
  内联最小文档（只有该标签、无 `DepreciationDepletionAndAmortization`）测得该字段为 null。

## 2. 目标价 30% 分歧规则（TestDivergenceRule，1 项）

- **测了什么**：`divergence_pct` 对 NVDA 式（257.75 对 233.88 → 10.2%）、MU 式
  （84.49 对 62.23 → 35.8%）、INTC 式（50.33 对 47.90 → 5.1%）的计算；边界恰好 30.0%
  给单点（规则是“超 30%”才只给区间）；任一口径缺失返回 null。
- **怎么测**：直接调 `valuations.divergence_pct` 断言数值与边界。
- **结果**：通过。单点/区间的判定另在第 9 项试点复现里端到端验证。

## 3. Damodaran 解析（TestDamodaranParse，2 项）

- **测了什么**：home.htm 里 `Implied ERP on November 1, 2026 </strong>= 4.41%` 的写法——
  日期与等号之间隔着 `</strong>` 标签，直接对原文做正则匹配不到，须先去标签再匹配；
  解析不到抛错。
- **怎么测**：`tests/fixtures/damodaran_home_snippet.html`（含该标签写法）与无 ERP 文本。
- **结果**：通过。解析得 4.41%、日期 2026-11-01；无 ERP 文本抛 ValueError。

## 4. FRED 解析（TestFredParse，3 项）

- **测了什么**：CSV 取最后一行有数值的观测，`.` 视为缺失跳过（fixture 末行 2026-11-26 为 `.`，
  应取 2026-11-25 的 4.85%）；全缺失抛错；API JSON 路径取最新观测、`.` 抛错。
- **怎么测**：`tests/fixtures/fred_dgs10.csv` 与内联 API JSON。
- **结果**：通过。

## 5. beta 回归（TestBetaRegression，3 项）

- **测了什么**：股票收益恒为市场 2 倍时 beta = 2.0、相关系数 = 1.0；两序列长度不等时按尾部
  对齐截断（较长序列多出的点在头部）；样本不足（n < 10）抛错。
- **怎么测**：`tests/fixtures/weekly_returns.json`（12 个点）与内联序列调 `market.ols_beta`。
- **结果**：通过。注意：截断测试曾因把多余点放在尾部而失败——`ols_beta` 按尾部对齐，
  多余点必须在头部（更早日期），已修正测试并在此注明。

## 6. 重试上限与失败保留旧文件（TestRetryAndStatus，4 项）

- **测了什么**：不稳定函数前两次失败、第三次成功 → 成功且恰好调 3 次；一直失败 → 3 次后
  停手并返回错误；某源失败时不覆写上一次好的文件，status 里标 `stale: true`；
  退出码：单源全失败 → 1，一源成功一源失败 → 2。
- **怎么测**：`retry` 直接调桩函数；`Pipeline.mark` 在临时目录测 stale；`Pipeline.execute`
  用 monkeypatch 的 run 方法测退出码。
- **结果**：通过。

## 7. edgartools 调用点（TestEdgartoolsCallpoint，2 项）

- **测了什么**：`fetch_financials` 桩模块按约定签名被调用，返回写入
  `data/financials_edgartools.json`；模块缺失时抛 `SourceNotConfigured`
 （execute 里记 `blocked`、不计入退出码）。
- **怎么测**：`tests/stubs/fetch_financials.py`（只放 tests/stubs/，不进 scripts/）。
- **结果**：通过。真实模块集成后须复测（见 README“集成后复测清单”）。

## 8. ownership 调用点（TestOwnershipCallpoint，4 项）

- **测了什么**：`fetch_ownership` 桩模块按约定签名被调用，三种返回形态——NVDA 正常
  （内部人交易 2 条 + 机构持仓，含 as_of / report_date / source_url）、MU 取不到
  （两字段均为 null，不编数）、INTC 单只失败（error 字典原样保留，不抛错）——全部写入
  `data/ownership.json`，每个记录带 fetched_at 与 source；模块缺失时抛
  `SourceNotConfigured`，execute 里记 `blocked`、不计入退出码统计（同批有源成功则退出码为 0）；
  模块抛错时 execute 记 failed、退出码 2，同一批里其他源照常跑完，不阻塞。
- **怎么测**：`tests/stubs/fetch_ownership.py`（只放 tests/stubs/，不进 scripts/）；
  抛错形态用临时目录里的现场写桩模块测。
- **结果**：通过。真实模块集成后须复测（见 README“集成后复测清单”）。

## 9. 试点复现（TestPilotReproduce，3 项）

- **测了什么**：引擎输入取自试点报告公布的数（年报行、同业倍数、现价、beta、Rf/ERP、
  年末价），输出须与试点逐项一致（±0.02 美元/股，特别注明处除外）。
- **怎么测**：`compute_nvda` / `compute_mu` / `compute_intc` 直接调，断言 headline 数。
- **结果**：通过。
  - NVDA：基础 DCF 226.93、乐观 421.48、悲观 105.60；DCF 口径 257.75、倍数口径 233.88、
    分歧 10.2%、单一目标价 245.81；反向 DCF g5 19.4%、g28-only 1.6%；置信度“低至中等”。
  - MU：主法 55.17（正常化 EPS 4.60 × PE 12）；DCF 三情景 82.14 / 74.74 / 68.35；
    区间 62.23–84.49（分歧 35.8% > 30%，无单点）；历史口径 70.84；EV/EBITDA 交叉 127.87；
    反向 DCF 隐含 EPS 53.91；置信度“低”。
  - INTC：SOTP 57.84 / 44.83 / 31.83；DCF 情景 19.80 / 10.90 / 0.61；SOTP 口径目标价 50.33、
    EV/Sales 地板口径 47.90、单一目标价 49.60（分歧 5.1%，70/30 加权）；P/B 地板口径 19.43；
    EV/Sales 地板 42.67、有形账面 17.31；反向 SOTP 隐含代工成功概率 137.2%；置信度“低”。
  - 已知偏差（只在历史腿，权重为零，不影响目标价）：NVDA PE-history 中位数 51.5 倍
    （试点 51.8 倍）、历史口径目标价 770.69 美元/股（试点 774.71 美元/股）。原因是引擎
    输入用 EDGAR 原始 10-K 的 FY2024 稀释股数 2,494 百万股（拆股前 ×10 = 24,940），
    试点报告写 25,070 百万股（与 FY2023 拆股后重述值相同，疑似转录口径差异）。
    引擎行为正确，测试按引擎值断言并在此注明。

## 10. 集成修复记录（2026-11-28，总协调集成时发现并修复）

- **接口名不一致**：`fetch_all.py` 调 `mod.fetch(...)`，另一路交付的模块主函数名是
  `fetch_financials` / `fetch_ownership`，集成初跑报
  `AttributeError: module 'fetch_ownership' has no attribute 'fetch'`。
  修复：两模块末尾加一行别名 `fetch = fetch_financials` / `fetch = fetch_ownership`
  （原件与 staging 同步）。测试 `TestEdgartoolsCallpoint` / `TestOwnershipCallpoint`
  覆盖调用点。
- **“模块缺失”测试失效**：真实模块进 `scripts/` 后，只 `pop sys.modules` 已不足以模拟
  未就位（import 会从 `scripts/` 重新找到它），3 项测试报错/失败。修复：测试加
  `_hide_scripts()` / `_restore_scripts()`，模拟时把 `scripts/` 移出 `sys.path` 再恢复。
- **financials 单只失败拖垮整源**：`run_financials_edgartools` 原先遇单只 error 记录即抛错，
  与 ownership 源的容忍行为不一致。修复：改为与 ownership 相同处理——error 记录原样保留，
  其他只照常写出；新增测试 `test_single_ticker_error_kept_without_blocking_others`。
- **模块名遮蔽**：`scripts/edgar.py`（本地 EDGAR 取数）遮住了 edgartools 的 import 名
  `edgar`，集成实跑报 `cannot import name 'Company' from 'edgar'`。修复：本地模块改名
  `scripts/sec_edgar.py`（`fetch_all.py`、`test_fetch.py`、README 同步改名），新增回归防护
  测试 `TestNoEdgarShadowing`。
- **13F 覆盖缺口未进数据文件**：先锋领航 13F 停在 2025-12-31 被规则排除，但排除原因只在
  核对报告里、没进 `ownership.json`，空间会误把 4 家 top_holders 当完整持仓。修复：
  `fetch_ownership.py` 在每只 `institutional_holdings` 里加 `excluded_holders`
 （holder_name、latest_report_date、reason）；桩测试覆盖透传；2026-11-28 实跑验证三只
  均含先锋领航排除记录。
- **NVDA FY2024 稀释股数裁决**：试点报告写 25,070 百万股，edgartools 给 24,940 百万股。
  总协调直读 `data/nvda-companyfacts.json` 核实：FY2024（截至 2024-01-28）稀释股数
  2,494,000,000 股（拆股前，×10 = 24,940），25,070,000,000 是 FY2023 的拆股后重述值，
  试点报告系转录错列。采纳 24,940（管线引擎本来就用此值）；只影响历史 PE 腿（权重为零），
  目标价不受影响。
- **集成后测试**：28 项全部通过（26 项原有 + 单只失败容忍 1 项 + 遮蔽回归防护 1 项）。
  本机全量实跑 `--only all`：除 FRED 失败（CSV 超时、未配 key，预期内）外全部 ok，
  退出码 2；目标价 headline 数与试点一致（NVDA 245.81、MU 区间 62.22–84.50、
  INTC 49.59，0.01–0.03 美元 live 漂移见第 4 节）。
- **部分跑抹掉整份 status**：`execute()` 每次重建 `status.json`，只沿用 `review_needed`，
  `--only ownership` 一跑就把其他 7 个源的条目全抹掉；生产上每日定时趟只跑
  price/consensus/valuations，会天天抹掉其他源，空间误判缺失。修复：写盘前把未跑源的
  上次条目原样并回；新增测试 `test_partial_run_kept_other_sources_status`。
  修复后全量重跑验证：status.json 8 源齐全（7 ok、FRED failed），目标价 headline 不变。
## 11. chart v8 限流修复（TestChartRateLimit，6 项）

- **背景**：2026-11-28 Actions 首次运行，price 源在 GitHub 共享出口被 Yahoo
  限流 429；同一趟共识源走 yfinance 正常，证明 yfinance 路在 Actions 里通。
  修复在 `scripts/market.py`：`_chart_json` 做 host 轮换（query2 → query1 →
  query2）+ 429/5xx 退避重试（3 次，5s/10s + 0–2s 抖动）+ 同趟缓存去重
  （同一 (symbol, rng, interval) 只取一次，全趟 chart 请求从 23 次降到 17 次）；
  chart 多次失败时 `fetch_price` / `fetch_beta` / `fetch_year_end_prices`
  走 yfinance history 兜底，返回里 source 标明兜底路线。
- **测了什么**：429 两次后成功（host 轮换顺序与退避时长断言）；404 一次即抛，
  不重试；同一序列同趟只取一次；chart 一律 429 时现价、beta、年末价三路
  均走 yfinance 兜底且 source 标明（beta 仍为 2.0，n=12）。
- **怎么测**：桩 `urlopen`（429/404/成功）与桩 yfinance 模块（`sys.modules`
  注入，history 返回最小替身）；全部离线。
- **结果**：通过。
- **真机 smoke（2026-11-28，/tmp venv，yfinance 1.8.0）**：把 `_chart_json`
  强制 429 后，yfinance 兜底实测 NVDA 现价 150.49 美元（2026-11-27，与试点
  一致）、5 年周 beta 2.0799（试点 2.08）、年末价 187.23 美元
  （2026-01-23）；不强制 429 时 chart 路径给出的三个数与兜底完全一致
  （beta 2.0799574 对 2.0799564），兜底与主路同源。
  另注：年末价 187.23 美元与试点 fixture 的 184.41 美元差 1.5%，只影响
  权重为零的历史 PE 腿；两路 live 数一致，以 live 数为准。

- **集成后测试**：37 项全部通过（35 项 + 共识上下调修复 2 项）。

## 12. 共识上下调 GradeDate 取数修复（TestConsensusUpgradesDowngrades，2 项）

- **背景**：2026-11-28 run #3 的 consensus.json 里三只票
  `upgrades_downgrades_30d` 全是 count 0、latest null，空间因此报“目标价
  可能滞后”。不是 Yahoo 没数据：同版本 yfinance 1.8.0 本地实测三只票各有
  783–980 行。根因是代码 bug——yfinance 的 upgrades_downgrades 里
  GradeDate 是索引（DatetimeIndex）不是列，旧代码 `row.get("GradeDate")`
  永远取不到，每行都被跳过；另 `priceTargetAction` 列名是小写，旧代码大写
  取不到，raises/lowers 恒为 0。
- **测了什么**：GradeDate 在索引时 30 天窗口计数正确（count 4、up 1、down 1、
  maintain 1、reiterate 1、raises 2、lowers 2、latest 2026-11-20）；GradeDate
  在列时同样正确；窗口外记录只计 latest 不计 count。
- **怎么测**：桩 yfinance 模块（`sys.modules` 注入），upgrades_downgrades
  用真 pandas DataFrame（索引版与列版各一）；全部离线。
- **结果**：通过。
- **真机验证（2026-11-28，/tmp venv，yfinance 1.8.0，as_of 2026-11-28）**：
  NVDA count 25、down 9、lowers 16、latest 2026-11-12；MU 窗口内 0 条但
  latest 2026-10-22（该票 30 天内确实无分析师动作，旧数滞后是真的）；
  INTC count 22、down 4、lowers 19、latest 2026-11-12，与试点报告
  “近 30 天目标价下调 19、上调 0”一致。
