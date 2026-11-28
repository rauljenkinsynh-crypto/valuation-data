# 测试记录（tests/TESTS.md）

运行方法（仓库根目录，不联网）：

```bash
python3 -m unittest discover -s tests -v
```

最后一次全量运行：2026-11-28，**78 项全部通过**（约 86 秒）。fixtures 全部为
人工构造的测试数据，文件头注明“fixture，非真实数据”；试点复现测试的输入取自
七只试点报告公布的数（nvda-recalc / mu-pilot / intc-pilot / hood、sndk、spcx、xe
四只 2026-11-28 试点），只验证引擎复现试点结论，不代表 live 取数。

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

## 9. 试点复现（TestPilotReproduce，7 项）

- **测了什么**：引擎输入取自试点报告公布的数（年报行、同业倍数、现价、beta、Rf/ERP、
  年末价），输出须与试点逐项一致（±0.02 美元/股，特别注明处除外）。
- **怎么测**：`compute_nvda` / `compute_mu` / `compute_intc` / `compute_hood` /
  `compute_sndk` / `compute_spcx` / `compute_xe` 直接调，断言 headline 数。
- **结果**：通过。
  - NVDA：基础 DCF 226.93、乐观 421.48、悲观 105.60；DCF 口径 257.75、倍数口径 233.88、
    分歧 10.2%、单一目标价 245.81；反向 DCF g5 19.4%、g28-only 1.6%；置信度“低至中等”。
  - MU：主法 55.17（正常化 EPS 4.60 × PE 12）；DCF 三情景 82.14 / 74.74 / 68.35；
    区间 62.23–84.49（分歧 35.8% > 30%，无单点）；历史口径 70.84；EV/EBITDA 交叉 127.87；
    反向 DCF 隐含 EPS 53.91；置信度“低”。
  - INTC：SOTP 57.84 / 44.83 / 31.83；DCF 情景 19.80 / 10.90 / 0.61；SOTP 口径目标价 50.33、
    EV/Sales 地板口径 47.90、单一目标价 49.60（分歧 5.1%，70/30 加权）；P/B 地板口径 19.43；
    EV/Sales 地板 42.67、有形账面 17.31；反向 SOTP 隐含代工成功概率 137.2%；置信度“低”。
  - HOOD：DCF 三情景 52.31 / 28.41 / 16.67；DCF 口径 32.51、倍数口径 34.23、分歧 5.3%、
    单一目标价 33.37；FY2027E 每股收益 2.50、同业前瞻市盈率中位数 13.70 倍、自身历史
    市盈率中位数 39.56 倍（历史口径 98.87，权重为零）；WACC 14.02%；反向 DCF 5 年恒定
    收入增速 34.4%、只动 FY2027 单年增速无内点解（null）；置信度“低至中等”。
  - SNDK：主法 0.29（正常化 EPS 0.02 × PE 12）；DCF 三情景 12.96 / 9.27 / 4.22；
    区间 0.34–10.79（分歧 30.74，对应报告“差 3,074%”，> 30%，无单点）；历史口径 0.66；
    EV/EBITDA 交叉 7.51；P/B–ROE 回归系数 −2.1619 / 9.9119、正常化价值 −19.04；
    反向 DCF 隐含 FCF0 11,491、隐含 EPS 7.11；置信度“低”。
  - SPCX：SOTP 27.57 / 21.54 / 15.66；DCF 情景 14.35 / 3.79 / 1.00（只当情景）；
    EV/Sales 地板 15.55、有形账面 8.98；SOTP 口径目标价 24.31、EV/Sales 地板口径 17.56、
    区间 17.56–24.31（分歧 38.5% > 30%，无单点）；反向 SOTP 现价隐含混合 EV/Sales 55.03
    倍、SI 137.29 倍、Connectivity 102.47 倍；反向 DCF 5 年增速 126.9%、正常化利润率
    234.1%；置信度“低”。
  - XE：EV/Sales 交叉 10.05 / 7.20 / 5.14；DCF 三情景 −3.77 / −2.94 / −1.68（全为负，
    不参与区间）；有形账面地板 3.66；EV/Sales 口径目标价 11.75 / 8.42 / 6.02、
    DCF 基础口径 −3.44；区间 6.02–11.75、divergence null（DCF 腿为负，分母无意义）、
    无单点；置信度“极低”。
  - 已知偏差（只在历史腿，权重为零，不影响目标价）：NVDA PE-history 中位数 51.5 倍
    （试点 51.8 倍）、历史口径目标价 770.69 美元/股（试点 774.71 美元/股）。原因是引擎
    输入用 EDGAR 原始 10-K 的 FY2024 稀释股数 2,494 百万股（拆股前 ×10 = 24,940），
    试点报告写 25,070 百万股（与 FY2023 拆股后重述值相同，疑似转录口径差异）。
    引擎行为正确，测试按引擎值断言并在此注明。
  - SNDK 分歧率口径：引擎分歧率按已公布（四舍五入到分）的目标价腿算——(10.79 − 0.34) /
    0.34 = 30.74，与试点公布值一致；按未舍入腿算会得 31.09。倍数腿只有 0.34 美元/股，
    舍入对百分比影响约 0.35 个百分点；阈值判定两种口径一致（都远大于 30%），只给区间。
    SNDK FY2026 年末价日期 2026-07-02 与财年截止日 2026-07-03 差一天（7 月 3 日为节假日
    休市）：引擎匹配财年行时，精确匹配不到则取截止日在价格日之后 7 天内的最近一行。
  - SPCX 反向 SOTP 口径：现价隐含的 Connectivity 倍数按 SI 基础倍数 9.0 倍算（试点脚本
    与 JSON 口径）；试点报告 §8.1 正文写“SI 按乐观 12 倍”与脚本/JSON 的算术不一致，
    以脚本/JSON 为准，测试按 102.47 断言。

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

## 13. 四只新票接入（2026-11-28，HOOD / SNDK / SPCX / XE）

- **assumptions.py**：`TICKERS` 扩到 7 只；CIK 加四只（HOOD 0001783879、SNDK 0002023554、
  SPCX 0001181412、XE 0002088896）；`CONFIDENCE` 加四只（HOOD 低至中等、SNDK 低、
  SPCX 低、XE 极低）；每只一块参数（对标、股数、净现金快照、路由参数、review trigger），
  每个值注明来源与日期，只写试点报告里有的数。SNDK 块另含 FY2025 商誉减值 1,830 百万美元
  （10-K 利润表与现金流量表均列示），只作乐观交叉核对（主法用报表口径）。
- **valuations.py**：新增通用 `_fcf_dcf`（正常化 FCF 口径 DCF，MU 的 `_mu_dcf_fcf` 不动）
  与 `_bisect_bounded`（解不在区间内时返回 None，供 HOOD 只动 FY2027 单年增速的反向 DCF 用）；
  新增 `compute_hood`（标准 DCF，NOPAT − 再投资、收入/资本比 4.0，净现金不含隔离的客户现金）、
  `compute_sndk`（周期平均法，4 年周期，`_cycle_stats(annual[-4:])`，7 年交叉记 null）、
  `compute_spcx`（SOTP 主法 + EV/Sales 地板 + 有形账面地板，DCF 只当情景，TTM 作基准年）、
  `compute_xe`（EV/Sales 交叉主法 + 有形账面地板 + 现金跑道，DCF 只当情景，10 年利润率线性
  收敛，亏损年税率 0%、租赁负债无税盾）。复用已有的 median / divergence_pct / fade /
  margin_path / capm / blume_beta / wacc / _ols_1var。XE 的 DCF 为负、divergence 分母无意义时
  single=null、只给区间；SNDK 与 SPCX 同理按 30% 规则只给区间。
- **fetch_all.py**：`HOOD_PEER_SYMBOLS`（SCHW/IBKR/COIN/SOFI/MS/GS）、`SPCX_PEER_SYMBOLS`
  （LUNR/AVAV/IRDM/VSAT/CRWV/NBIS/MSFT/GOOGL/META）、`XE_PEER_SYMBOLS`（CCJ/LEU/UUUU/BWXT）；
  SNDK 同业复用 MU 的取数逻辑，抽成共用 `_mu_style_peers`（MU 与 SNDK 各取各的
  `peers_last_good`）；`run_price` 加 HOOD 财年年末价；review trigger 加四只（HOOD 10-Q
  2026-10-28、SNDK 10-K 2026-08-17、SPCX 10-Q 2026-10-22、XE 10-Q 2026-11-12）；
  `_market_cap_m` 备用股数加四只（HOOD 901.0、SNDK 1171.4、SPCX 13581.06、XE 406.206）；
  `run_valuations` 加四只的 compute_* 调用；`_last_good_rf_erp` 改为从 `TICKERS` 里任一只票
  的记录取 Rf/ERP（不再写死 NVDA）；“三只”文案改为“七只”。
- **fetch_financials.py / fetch_ownership.py**：默认 ticker 元组扩到 7 只（签名与 `__main__`
  兜底两处）。
- **待人工复核（试点未定义、沿用先例，见代码注释）**：SPCX 若将来分歧 ≤ 30%，目标价按 SOTP 70% +
  EV/Sales 地板 30% 加权——权重为 INTC 亏损路先例，试点未定义；当前分歧 38.5%，只给区间，
  权重未实际启用。
- **集成后测试**：41 项全部通过（37 项原有 + 四只复现测试 4 项），见第 9 项。

## 14. 管线日志：每源 [start] / 耗时（TestExecuteLogging，4 项）

- **背景**：2026-11-28 全量重跑 run 46155737052（09:38 EST，7 只票）在 19 分 50 秒时
  被工作流 `timeout-minutes: 20` 掐掉，日志只有 3 行——`fetch_all.py` 只在每源完成后
  才 print，且无 flush、无 `-u`，Actions 非终端输出下是块缓冲，进度随进程被杀全丢，
  死在哪只源、每源各花多久全无从查。超时值本身不动（20→60 的改动在工作流文件里，
  走浏览器网页改）；本次只修日志。
- **改了什么**：`scripts/fetch_all.py` 加 `log()` 助手（UTC 时间戳 + 内容，`flush=True`）；
  `Pipeline.execute()` 里每个源开始前打 `[start] <源名>`，完成行改成带耗时秒数
  （`[ok] price in 123.4s` / `[failed] … in …s: …` / `[blocked] … in …s: …`），
  `[ok]` / `[failed]` / `[blocked]` 标记词不变；`main()` 开头加
  `sys.stdout.reconfigure(line_buffering=True)`（try/except 包住，防旧解释器）。
  重试、失败保留旧文件、退出码逻辑一律未动。
- **测了什么**：`log()` 输出 `2026-11-28T…Z <内容>` 格式；`execute()` 对每个尝试的源
  都打出 `[start]` 行且在同源完成行之前，完成行带 `in <数字>.<一位>s` 耗时（ok / failed /
  blocked 三种结局各一测；failed 测用真实 retry 但退避归零，否则一次失败要等 2s+4s
  真实退避）。
- **怎么测**：monkeypatch 的 run 方法 + `contextlib.redirect_stdout` 捕获 stdout，
  正则断言行格式；全部离线。
- **结果**：通过。
- **集成后测试**：45 项全部通过（41 项原有 + 本节 4 项）。

## 15. 价格与 beta 拆开 + beta 回退链（TestPriceBetaIsolation 2 项、TestBetaFallbackChain 9 项、TestValuationsSkipsTickerWithoutPrice 1 项、TestWaccEstimatedFlag 3 项）

- **背景**：2026-11-28 run #6 全量重跑，price 源失败 2,065.2 秒（34 分钟），
  `ValueError('beta 回归样本不足：n=4')`；valuations 连带失败（SNDK 无现价）；
  其余 6 源 ok。根因链：`run_price` 任一只票 beta 失败即整源失败，且 `retry()`
  整源重跑最多 3 次（每次 7 只票 × 4 次 Yahoo 取数，SPCX 的 chart 调用挂住/超时
  反复烧时间）。沙箱本地 SPCX beta n=4、XE n=6（Yahoo 截断数据）、SNDK n=92；
  试点里 SPCX beta 用的是 24 周数据 1.82，完整历史约 24 周。诊断另确认 n=4 是
  SPCX、属 Yahoo 瞬时截断（事后复测两路都已恢复），且 `_series` 只在 chart 抛
  异常时才走 yfinance 兜底、chart 以 200 返回 5 根 K 线时兜底一次也不触发
  （见 hidden_files/rerun6-diagnosis-20261128.md §1）。
- **改了什么**：
  - `scripts/market.py`：`fetch_beta` 改成六档回退链（主口径不变：5 年周回归优先，
    对标 ^GSPC；`ols_beta` 仍要求 n>=10）。1）主口径 rng + freq 回归（chart v8，
    失败走 yfinance）；2）chart 返回截断数据（n<10）时改走 yfinance history 同窗口
    周线取更长的序列；3）akshare 周线回归（仅周频，Yahoo 两路之后第三级）：同花顺
    开源 akshare 的 `stock_us_hist_sina`，底层为新浪静态数据接口
    `finance.sina.com.cn/staticdata/us/{代码}`，日线合成周线、前复权 qfq（与 Yahoo
    adjclose 的调整口径对齐），XE 断档先截断（只取 2026-04-24 之后）；只补历史、
    不取现价；4）日频回归（同窗口日线，仍不足改 1 年窗口日线，freq 标 1d）；
    5）Yahoo info 自身 beta（`fetch_consensus` 已读 `beta_yahoo` 的路子）；
    6）行业 beta（同业 info beta 中位数，`peer_symbols` 参数传入）。都取不到才抛
    单只 ValueError。每档的 `source` 写清实际口径，`basis` 三档标明实测还是回退/
    估算（measured / fallback_regression / estimated），估算档另有 `estimated: true`
    （info beta、行业 beta）；回归档 `estimated: false`。2026-11-28 补：akshare 档
    的 source 里须带国内来源标注“经新浪财经静态接口中转，上游行情商未核实”
    （用户立规：新浪端点是国内静态接口、上游行情商未核实，见诊断 §6.1；
    `test_fallback_to_akshare_weekly` 断言该标注在 source 里）。新增 `_align_and_regress` /
    `_regression_beta` / `_industry_beta` / `_akshare_daily_bars` /
    `_truncate_daily_gaps` / `_weekly_bars_from_daily` / `_akshare_weekly_bars`
    （同趟缓存）助手；旧 `fetch_beta` 的对齐与 as_of 逻辑原样移入助手，主口径返回
    值除新增字段外不变。akshare 懒导入：未安装时抛错、自动走下一档，不阻塞管线。
  - `scripts/fetch_all.py`：`run_price` 里每只票的价格单独 try/except 取，三个 beta
    各自单独 try/except 取；beta 全失败也不影响该只的价格落盘，更不杀整源；失败
    的调用记该只的 error 记录（写清哪个调用、什么错）。新增 `TICKER_PEER_SYMBOLS`
    （行业 beta 回退档用的同业清单，与 valuations 同业取数口径一致）。
    `_price_beta` 价格与 beta 分开回退：价格取到了、某档 beta 缺时只回退该档到上次
    好值（标 stale），不丢价格；价格没取到且无上次好值才抛错；上次记录本身是 error
    记录（无 price/beta）时同样视为无好值。`run_valuations` 七只票各自 try/except，
    某只无现价（且无上次好值）或计算失败时只记该只 error，不杀死其余票；共识数据
    `cons` 提到七个块之前，避免 NVDA 块失败导致 `cons` 未定义拖垮其余块。
  - `scripts/valuations.py`：新增 `_beta_estimated(beta)`；七只 `compute_*` 输出里
    加 `wacc_estimated`（该票主 WACC 所用的周 beta 是不是回退/估算口径）；MU/SNDK
    的月 beta 腿另记 `wacc_month5_estimated` / `wacc_month_estimated`。beta 记录
    本身（`beta` 字段）已带 source / estimated / basis，进 valuations.json 即带口径。
  - 工作流文件本地副本：`.github/workflows/valuation-fetch.yml` 的 timeout-minutes
    由 20 同步成 60（只改这一行；远端 main 已是 60，见提交 7535cca；本次不推工作流文件）。
  - akshare 生效条件（未竟事，须另案经浏览器改工作流）：Actions 工作流目前只装
    yfinance / edgartools，未装 akshare——本档在 Actions 里会因 ImportError 直接
    走下一档（已用桩覆盖该路径，不阻塞）；要让它在 Actions 里真正生效，须在工作流
    pip install 里加 akshare。本地真机冒烟（/tmp/akvenv，akshare 1.20.70）已验证
    本档可用：SPCX 周线 25 根、beta 1.7445（n=24，与诊断 Yahoo 实测 1.74/n=24 一致）、
    XE 截断后 32 根周线、beta 2.7556（n=31，与诊断 2.76/n=31 一致）、.INX 5 年周线
    261 根。
- **测了什么**：
  - 价格/beta 隔离：SPCX 三个 beta 全失败时该只价格照常落盘、beta 记 None + error
    （写清 `fetch_beta` 与 n=4），其余票不受影响；XE 价格失败时该只 price 记 None +
    error，beta 照常取，其余票不受影响；两次 `run_price` 均不抛错。
  - 回退链每一档（桩 `_series` / `_yf_closes` / `_akshare_weekly_bars` /
    `_yf_ticker` / `fetch_peer_info`，全部离线）：chart 周线截断（n=5）→ yfinance
    周线重取得 n=12、beta 2.0、basis fallback_regression；Yahoo 两路都短 →
    akshare 周线取到 n=12、beta 2.0、source 标 akshare；周线三路都短 → 日频回归、
    freq 标 1d、beta 2.0；回归四路都短 → info beta 1.5、estimated true；info 也无 →
    同业 info beta 中位数 2.0（1.0/2.0/3.0 三只有效，peers_n 3）、source 标“行业 beta”；
    六档全空 → 抛 ValueError（含“全部回退失败”），由 `run_price` 接住。
  - akshare 助手：XE 式断档（2016 年 3 根、断约 3400 天、2026 年 5 根）截断后只剩
    2026 段 5 根，连续交易日不触发截断；日线合成周线（10 个交易日 → 2 根周线，
    时间戳为周一、收盘为周五收盘）；月频调用不走 akshare 档（被调即失败）。
  - valuations 跳过无现价票：`_price_beta` 对 SNDK 抛错时，SNDK 记 error、其余六只
    照常出值（桩 compute_*），valuations.json 正常落盘且与返回值一致。
  - WACC 估算标注：NVDA 实测 beta → `wacc_estimated` False；info beta（估算）
    → True；MU 周 beta 实测、月 beta 估算 → `wacc_estimated` False、
    `wacc_month5_estimated` True。
- **怎么测**：桩 `market.fetch_price` / `fetch_beta` / `fetch_year_end_prices`、
  桩 `_series`（按 freq 分发短/长序列）与 `_yf_closes`、桩 `_akshare_weekly_bars`、
  桩 `_yf_ticker` 的 info、桩 `fetch_peer_info`；试点复现的 fixture 输入复用
  （`_nvda_fin` / `_mu_fin` / `_rf_erp`）；全部离线。
- **结果**：通过。
- **集成后测试**：60 项全部通过（45 项原有 + 本节 15 项）。

## 16. 拆股后收盘断档修复（TestFetchPriceSplitGap，12 项）

- **背景**：2026-11-28 数据核对（`hidden_files/data-check-20261128-7tickers.md`
  §1c，SNDK 不通过）：SNDK 8:1 拆股（2026-11-20）后 Yahoo chart v8 日线
  11-20/23/24/25/27 五根收盘全为 null，`_closes` 丢 null 行后 `fetch_price`
  静默取了 11-19 的 94.39 美元，估值日被悄悄写成 2026-11-19；且同一趟
  consensus.json 用 85.36、valuations.json 用 94.39，两个现价。
- **改了什么**：
  - `scripts/market.py`：`fetch_price` 在估值日收盘取不到时不得静默取旧价——
    优先用 Yahoo info 现价补齐（`_yf_info_price`，须核对 `regularMarketTime`
    日期与估值日一致），补不到抛错（由 `run_price` 记该只 price_error、
    `_price_beta` 走上次 valuations.json 并标 stale）。`as_of` 给定时严格核对
    交易日（对不上或 info 取不到都抛错）；`as_of=None` 时最新日线比今天旧
    超过 4 天（任何正常休市间隔的上限，周五→节后周二）才强制核对、补不到抛错，
    ≤4 天时 info 取不到沿用日线（无法证实断档，不为一次 info 抖动杀死周末趟），
    info 交易日更新则补齐。返回新增 `price_filled_from_info` 与
    `chart_last_close_date`，source 写清补齐口径与日期。`_today_utc()` 抽出
    供测试桩日期。
  - `scripts/fetch_all.py`：`run_consensus` 在 `run_price` 已取到现价时用
    run_price 的价覆盖共识 info 价（记 `price_source`“与 valuations 同一现价”），
    同一趟只剩一个现价；run_price 未跑时保留共识自己的 info 价。`run_valuations`
    收尾补 `price_source`：模型未写的票补 live 取数来源，info 补齐的票一律以
    补齐来源为准（SNDK 的补齐标注由此进 valuations.json）。
- **测了什么**：SNDK 式断档 fixture（11-19 收盘 94.39、之后五根 null）下
  as_of=2026-11-27 补齐 85.36（日期 2026-11-27、filled 标志、source 含“补齐”
  与 11-19）；info 交易日 11-25 对不上估值日时抛错（含“不静默取旧价”）；
  info 无现价时抛错；估值日收盘正常时一次也不碰 info；as_of=None 周六断档
  补齐、周末无断档不补齐；间隔 ≤4 天 info 取不到沿用日线、间隔 >4 天 info
  无 regularMarketTime 抛错；共识用 run_price 价覆盖（94.39→85.36）与无
  run_price 时保留自有价；valuations 补齐来源进文件。
- **怎么测**：桩 `urlopen`（chart 断档文档）与桩 yfinance info（`sys.modules`
  注入）、桩 `_today_utc`；Pipeline 级用桩 `fetch_consensus` /
  `_price_beta` / `compute_*` 测共识统价与 price_source 落盘；全部离线。
- **结果**：通过。
- **集成后测试**：72 项全部通过（60 项原有 + 本节 12 项）。
- **重跑后复核（待 parent 触发重跑）**：SNDK 现价应为 85.36 美元左右、
  估值日回 2026-11-27、反向 DCF 回试点口径附近（隐含 EPS 7.11 / 中值营收口径
  148.1% / 峰值营收口径 51.2%）；七只无回归（目标价 headline 与核对清单一致）。

## 17. 共识历史序列（TestConsensusHistory，6 项）

- **背景**：consensus.json 每次被覆盖，没有历史序列；每晚 21:00 定时趟跑
  price + consensus + valuations。本节让 run_consensus 在写完 consensus.json
  后把当天每只票追加进 `data/consensus_history.json`（顶层 source / note /
  tickers，每只票一个日期升序行数组）。
- **改了什么**：
  - `scripts/fetch_all.py`：新增 `build_consensus_history_row`（一只票的共识记录
    → 一行：date 取该票 as_of；median / mean / high / low、price、n_analysts；
    buy = strong_buy + buy、sell = sell + strong_sell（当期 0m 分布，某一项缺失
    时按其余可取项加总、两项都缺才记 null）；hold；latest_record_date 取
    upgrades_downgrades_30d 的 latest_record_date；source Yahoo、seed False；
    取不到的字段记 null，不编数）与 `Pipeline.append_consensus_history`
    （旧文件先读后追加：`Pipeline.__init__` 的 prev 加载加 consensus_history，
    无旧文件或旧文件损坏时从空序列起步；同一天重复跑时同 date 的行更新为最新
    一趟，不产生两行；无 as_of 的票跳过；行按 date 升序排）；`run_consensus`
    写完 consensus.json 后调用追加。consensus 源失败（fetch 抛错）时追加不跑，
    旧历史文件原样不动。
  - `data/consensus_history.json`（新文件）：种子点，2026-11-28 一行 × 七只票，
    取自远端 main 四次提交的 consensus.json（见下“种子点核对”），行里 seed True、
    seed_note 注明四个提交与核对结论；此后每晚定时趟追加。
  - 工作流文件不用改：远端 `.github/workflows/valuation-fetch.yml` 的 Commit
    步骤是 `git add data/`（第 97 行，2026-11-28 读回核实），新文件自动进提交。
- **种子点核对（2026-11-28，raw.githubusercontent.com 按 SHA 取四份 consensus.json）**：
  四份的 as_of **均为 2026-11-28**（同一估值日，不是 2026-11-27），故只合成每只票
  一个种子点，取最新 run #9（9d00295）的值，绝不把同一天的四次提交编成四个不同
  日期的点。四份中位数**全部一致**：NVDA 240.0、MU 1540.0、INTC 85.0、HOOD 120.0、
  SNDK 250.0、SPCX 247.5、XE 25.0 美元/股；均值/最高/最低亦一致。差异只有两处：
  （1）run #3（cdd175b，fetched_at 2026-11-28T06:18:39Z）只有 NVDA/MU/INTC 三只，
  且三只的 upgrades_downgrades_30d 全为 count 0、latest null（GradeDate 取数 bug
  修复前，见第 12 项）；（2）run #9 的 price 为 float32 残值（NVDA 150.49000549316406、
  MU 646.9500122070312、INTC 57.400001525878906、HOOD 67.91999816894531、
  SPCX 133.58999633789062、XE 8.3100004196167，对 run #5/#8 的 150.49 等四舍五入值），
  其余字段与 run #5/#8 相同，种子行按 run #9 原值照录。run #5（d35e8fb）与 run #8
  （78853de）除 fetched_at（16:32:47Z 对 18:11:24Z）外内容完全相同。
- **测了什么**：新文件首次创建（7 只票各一行，字段与 buy/hold/sell 口径断言，
  seed False）；同一天重复跑更新不重复（median 100→120，仍一行）；旧文件读后
  追加不断链（预置 2026-11-28 种子行，新跑 2026-11-30 追加为第二行，旧行含 seed
  标记与 seed_note 原样保留）；取不到的字段记 null（distribution 与
  upgrades_downgrades_30d 整体缺失时 buy/hold/sell/latest 全 null）；consensus
  源失败时不追加、不覆盖旧文件（预置旧文件字节，fetch 抛错后字节原样不动；
  无旧文件时也不凭空建文件）；已提交的种子文件结构（7 只票各一行、date 全为
  2026-11-28、seed 全 True、seed_note 含四个提交 SHA、中位数与 run #9 一致）。
- **怎么测**：桩 `market.fetch_consensus`（正常记录桩与抛错桩）；种子文件测试读
  仓库内已提交的 `data/consensus_history.json`；全部离线。
- **结果**：通过。
- **集成后测试**：78 项全部通过（72 项原有 + 本节 6 项）。
