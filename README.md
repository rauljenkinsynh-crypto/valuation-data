# 估值空间试点 — 数据仓库（valuation-data）

三只股票（NVDA / MU / INTC）的估值取数管线：GitHub Actions 定时跑
`scripts/fetch_all.py`，把结果写进 `data/`，供估值空间（Space）展示。
本仓库只存数据与取数代码，不含任何 key、token、密码。依赖只有 Python 标准库、
yfinance 与 edgartools，不引入其他第三方数据终端。

## 仓库结构

```text
.github/workflows/valuation-fetch.yml   定时取数（见“定时表”）
scripts/
  fetch_all.py        编排器：分源取数，各源独立、任一失败不阻塞其他源
  assumptions.py      全部 pinned 假设（逐项注明来源与日期）与 SEC 回退映射表
  sec_edgar.py        SEC EDGAR companyfacts + submissions（纯标准库 urllib）
  market.py           Yahoo chart v8 现价/beta + yfinance 共识/同业
  rates.py            FRED DGS10 + Damodaran 隐含 ERP（纯标准库 urllib）
  valuations.py       三只估值引擎（NVDA 标准 DCF / MU 强周期 / INTC SOTP）
  fetch_financials.py 另一路交付（edgartools 三表），未就位时该源记 failed
  fetch_ownership.py  另一路交付（内部人交易与机构持仓），未就位时该源记 failed
tests/
  test_fetch.py       Python 标准库 unittest，离线测试（见 tests/TESTS.md）
  fixtures/           测试用 fixture（文件头注明“非真实数据”）
  stubs/              edgartools 调用点测试桩（不进 scripts/）
data/
  valuations.json           三只估值结果（目标价、三情景、反向推断、WACC、beta）
  consensus.json            Yahoo/yfinance 共识（目标价、分析师家数、评级、近 30 天变动）
  consensus_history.json    共识历史序列：每只票每天一行（中位数/均值/最高/最低、现价、分析师家数、买/持/卖、最新上下调记录日）；run_consensus 成功后追加，同日重复跑更新不重复记；首行 2026-11-28 为种子点（见行内 seed_note）
  financials.json           EDGAR 历史财年表 + 最近季度（companyfacts）
  financials_edgartools.json  edgartools 三表（另一路交付后才有）
  ownership.json            内部人交易与机构持仓（另一路交付后才有）
  filings.json              最新 10-K/10-Q 链接与提交日期（submissions 接口）
  rates.json                FRED DGS10 与 Damodaran 隐含 ERP 的最新好值
  status.json               每源状态（见“失败处理”）
```

## 每源口径与来源

| 源 | 取数方式 | 口径（用户已定，一个字不改） | 输出 |
|---|---|---|---|
| price | Yahoo chart v8（标准库 urllib） | NVDA/MU/INTC 收盘价 + ^GSPC；5 年周收益率对数回归 beta（与试点脚本一致）；`--as-of` 可指定估值日 | valuations.json 里的现价与 beta |
| consensus | yfinance（workflow pip 安装） | 目标价中位数/均值/最高/最低、分析师家数、评级、近 30 天上下调次数与最新记录日期；取不到的字段记 null，不编数。只用 Yahoo，TipRanks/MarketBeat/Zacks 不进管线；每次成功后把当天每只票追加进共识历史序列（同日重复跑更新不重复记） | consensus.json、consensus_history.json |
| edgar | companyfacts JSON（raw urllib，不走 edgartools）+ submissions 接口 | 按 probe 报告第 1 节回退映射表重建历史财年表（最近 8 个财年）+ 最近季度（最新 10-Q 累计 + 一年前同期）；原文链接走 submissions 接口 | financials.json、filings.json |
| fred | 免 key CSV `https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10` 优先；不通则记 failed；API 路径须配 key（见 Secrets） | DGS10（10 年期国债收益率），Rf。2026-11-25 为 4.85% | rates.json 里的 fred |
| damodaran | plain urllib 取 home.htm，每月更新一次 | 解析 `Implied ERP on <日期>` 的百分比（先去 HTML 标签再匹配）。2026-11-01 为 4.41% | rates.json 里的 damodaran |
| valuations | 本地重算，不联网 | WACC 按实测算，不封顶（Rf + beta × ERP）；NVDA 标准 DCF、MU 正常化 EPS × PE（主法，DCF 辅助）、INTC SOTP（主法，DCF 只当情景）；12 个月目标价 30% 分歧规则：DCF 口径与倍数口径差超 30% 只给区间、不给单点；置信度 NVDA 低至中等、MU 低、INTC 低 | valuations.json |
| financials_edgartools | `fetch_financials.fetch(tickers)`（edgartools 6.4.0 / SEC EDGAR） | 另一路交付的模块：年报 5 年 + 最近季度三表，金额统一百万美元、利润率为小数、缺失记 null | financials_edgartools.json |
| ownership | `fetch_ownership.fetch(tickers)`（edgartools 6.4.0 / SEC EDGAR） | 另一路交付的模块：内部人交易（最近 90 天 Form 4，含 source_url）与机构持仓（as_of、n_holders、pct_held、top_holders、excluded_holders）；取不到记 null，单只失败返回 `{"ticker": ..., "error": "...原文..."}` 不抛错。13F 只取 BlackRock、State Street、FMR、Geode、Vanguard 五家候选管理人的最新 13F-HR，报告期落后最新季度一季以上（>120 天）的管理人跳过，跳过原因记在 `excluded_holders` 里——先锋领航 13F 最新报告期停在 2025-12-31，已被排除，top_holders 只有 4 家，这是已知覆盖缺口，空间展示时须原样标出，不得当作完整持仓。13F 报告期恒滞后约一季度（2026-11-28 取数时最新为 2026-09-30） | ownership.json |

每个 JSON 里的每个数带日期和来源（`source` + `as_of` / `fetched_at` 字段）。

### 假设集中地

情景增长率/利润率、同业倍数、INTC 分部数据（CCPG/DCAI/IFS 等不在 companyfacts 里）
等全部假设集中写在 `scripts/assumptions.py`，逐项注明来源与日期。INTC 分部数据只作配置；
检测到新 10-K/10-Q 提交时，`status.json` 里写一条 `review_needed` 提醒（人工复核分部数），
管线不自动改假设。

### 已知口径偏差（与试点报告相比，只在展示格，不影响 headline）

- **NVDA FY2024 稀释股数**：引擎用 EDGAR 原始 10-K 的 2,494 百万股（拆股前 ×10），
  试点报告写 25,070 百万股（与 FY2023 拆股后重述值相同，疑似转录口径差异）。
  历史市盈率中位数因此为 51.5 倍（试点 51.8 倍）、历史口径目标价 770.69 美元/股
  （试点 774.71 美元/股）；历史腿权重为零，不影响目标价。
- **INTC FY2021 经营现金流**：引擎用原始 FY2021 10-K 的 29,991 百万美元，
  试点报告用 FY2022 10-K 重述比较数的 29,456 百万美元；自由现金流 11,258 对 10,723。
  只影响历史表展示，INTC 的 DCF 用 FY2026E 假设、SOTP 不用经营现金流。
- **MU 季度债务**：2026-05-28 的 10-Q 里 `LongTermDebt` 与 `LongTermDebtNoncurrent`
  均无条目，引擎用后备标签 `LongTermDebtAndCapitalLeaseObligations`（5,140）+
  `DebtCurrent`（582）= 5,722 百万美元。季度债务只作展示，估值用 assumptions 的净现金快照。
- **INTC 折旧摊销**：companyfacts 里 `DepreciationDepletionAndAmortization` 标签缺失；
  `DepreciationAndAmortization` 标签在 INTC 的 companyfacts 里只有约 2 亿美元的分项值
  （10-K 原文的折旧摊销合计为 117 亿美元量级），已从回退链移除；`Depreciation` 标签
  只有折旧（不含摊销），未接入。故该字段记 null，不编数；估值不依赖它
  （INTC 的 DCF 用 assumptions 里的折旧摊销 12,000 百万美元）。

## Secrets 清单（只写名字，不写值）

| Secret | 用途 | 状态 |
|---|---|---|
| `FRED_API_KEY` | FRED API 备选路径（CSV 不通时用）。目前未配；CSV 优先，缺 key 时 API 路径跳过、不阻塞其他源 | 未配——用户在仓库 Settings → Secrets → Actions 里加 |

本仓库任何文件都不含 key 值；`FRED_API_KEY` 只以环境变量经 workflow 传入脚本，
脚本不把它写进输出、日志或 URL。

## 定时表（UTC；ET = UTC-5 EST / UTC-4 EDT）

| 触发 | 时间 | 跑的源 |
|---|---|---|
| 每交易日收盘后 | 周二至周六 02:00 UTC（周一至周五 21:00 EST） | price, consensus, valuations |
| 每周 | 周日 13:00 UTC（08:00 EST） | edgar, financials_edgartools, ownership, valuations |
| 每月 | 1 日 13:00 UTC | fred, damodaran, valuations |
| 手动 | workflow_dispatch（可指定 sources，默认 all） | 指定源 |
| 首次运行 | push 只限 `.github/workflows/valuation-fetch.yml` 本身有改动时 | all |

每月 1 日若恰逢周日，两趟都会跑（concurrency 排队串行，不冲突）。
每次触发只跑当次对应的源（幂等）：各源独立写各自文件，未跑的源沿用上一次好值
（valuations.json 里标 stale）。

## 部署步骤

1. 在 GitHub 新建仓库，把本目录全部内容 push 上去。
2. （可选）在仓库 Settings → Secrets → Actions 里加 `FRED_API_KEY`（目前未配也可跑，
   CSV 路径优先）。
3. Actions 里手动触发 workflow_dispatch（sources 默认 all），跑一次全量。
4. 看 `data/status.json`：每源 `status` 为 ok/failed/blocked，`error`、`last_ok`、
   `fetched_at`；再看 `data/valuations.json` 的 headline 数是否与试点报告一致
   （NVDA 基础 226.93、目标价 245.81；MU 主法 55.17、区间 62.23–84.49；
   INTC SOTP 基础 44.83、目标价 49.60）。
5. 之后定时任务自动跑；每次运行只提交 `data/`（commit 信息
   `data: valuation fetch <UTC 时间> [skip ci]`），并上传一份 data 快照 artifact（保留 30 天）。

## 失败处理

- 每源独立 try/except + 最多 3 次重试（指数退避 2s/4s/8s），不无限循环。
- 某源失败时保留上一次好的文件（不覆写空文件），`status.json` 里该源标
  `status: failed`、`stale: true`（有上次好文件时），并记 `error` 原文。
- 退出码：0 全成功；2 部分成功；1 全部失败。**未配置的源不计入**：依赖模块尚未就位
  （`fetch_financials` / `fetch_ownership` 未交付）时对应源记 `blocked`，不重试、
  不计入退出码统计；只有本次实际尝试的源全失败时才返回 1。
- FRED CSV 超时记 failed 是预期结果（沙箱与部分网络环境下 CSV 端点不通），如实记录，
  不编数；Rf 沿用上一次好值并标 stale。

## 集成后复测清单（另一路模块放进来之后）

`scripts/fetch_financials.py` 与 `scripts/fetch_ownership.py` 由另一路并行交付，
文件放进 `scripts/` 即可接入（`fetch_all.py` 里已留调用点，懒加载 import）。
放进来之后须复测：

1. `python3 -m unittest discover -s tests -v` 仍全过（桩测试不依赖真实模块）。
2. 本机实跑 `python3 scripts/fetch_all.py --only financials_edgartools,ownership`，
   检查 `data/financials_edgartools.json` 与 `data/ownership.json` 的结构与
   `fetch_all.py` 头部文档约定的签名一致（字段名、金额单位百万美元、缺失为 null、
   单只失败为 error 字典不抛错）。
3. 跑一次全量 `--only all`，确认 `status.json` 里两源为 ok、退出码符合实际
   （FRED 失败时为 2），`valuations.json` headline 数不变。
4. 真实模块的行为若与约定签名有出入（例如字段名不同），先改调用点与测试桩，
   再重跑本清单；不许直接改 `data/` 输出文件凑数。

## 新闻

暂不加。新闻源不在本管线范围内，不要做。
