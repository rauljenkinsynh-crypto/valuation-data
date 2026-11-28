# -*- coding: utf-8 -*-
"""估值管线全部固定假设（pinned assumptions）。

本文件是试点脚本里写死的数集中存放处：情景增长率/利润率、目标倍数、
资产负债表快照（8-K/10-K/10-Q 原文数）、INTC 分部数据、同业倍数上一期好值、
以及 companyfacts 取不到的现金数补丁。每个值都注明来源与日期。

规则：
- 假设值只在有明确来源（试点报告/10-K/10-Q/8-K 原文/yfinance 2026-11-27）
  时才写进本文件；没有来源的值不许出现。
- 实时取数（现价、beta、同业倍数、共识）优先走 live 源；live 取不到时才用
  本文件的“上一期好值”（LAST_GOOD），并在输出里标 stale=true。
- INTC 分部数据不在 companyfacts 里：检测到新 10-K/10-Q 提交时，
  fetch_all.py 在 status.json 里写 review_needed 提醒人工复核。
- 本文件不含任何 key、token、密码。
"""

# ---------------- 通用 ----------------
TICKERS = ("NVDA", "MU", "INTC")
CIK = {"NVDA": "0001045810", "MU": "0000723125", "INTC": "0000050863"}
VALUATION_DATE = "2026-11-27"  # 试点估值日；三只试点报告的共同口径日

# 无风险利率与 ERP 的上一期好值（live 源失败时的 fallback，不编新数）
RF_LAST_GOOD = {"value": 0.0485, "as_of": "2026-11-25",
                "source": "FRED DGS10（10 年期国债市场收益率），美联储 H.15 发布页核对通过",
                "note": "toolbox-retry-20261127.md 已核对；probe 路本机 CSV 三次超时是沙箱出口问题"}
ERP_LAST_GOOD = {"value": 0.0441, "as_of": "2026-11-01",
                 "source": "Damodaran NYU Stern 主页 home.htm，Implied ERP（Trailing 12 month, with adjusted payout）",
                 "note": "toolbox-retry-20261127.md 已从主页原文直接核对；probe 路 ctryprem.html 的 4.46% 是 2026-01-05 旧快照，不用"}
COD_PRE_TAX = 0.055  # 税前债务成本假设：无风险利率 + 约 0.65 个百分点利差（试点三只通用，已标注为假设）
TERMINAL_G = 0.025   # 终值增速 g（试点给定）
TERMINAL_ROIC_FIXED = 0.15  # 终值 ROIC 对照口径（固定 15%，只用于 g 的敏感性对照）
BLUME_A, BLUME_B = 0.67, 0.33  # Blume 调整：beta_adj = 0.67 * beta + 0.33

# 30% 分歧规则（用户已定，一个字不改）：
# DCF 口径与倍数口径差超 30%（以较小值为基数）只给区间、不给单点。
DIVERGENCE_THRESHOLD = 0.30
CONFIDENCE = {"NVDA": "低至中等", "MU": "低", "INTC": "低"}

# ---------------- NVDA（标准路 DCF） ----------------
# 财务基准年 FY2027E（截至 2027 年 1 月）：9M 实际 + Q4 指引中值。
# 来源：nvda-recalc-20261128.md §1.3；Q4 营业利润 81,950 为按指引推算的估算值。
NVDA = {
    "tax_rate": 0.17,  # 公司 FY2027 指引 16.0%–18.0% 的中值
    "sales_capital_ratio": 6.0,  # 收入/资本比：FY2025 边际 7.1 倍、FY2026 边际 6.1 倍的下沿，偏保守
    "fy27e": {"revenue": 423681.0, "operating_income": 276740.0,
              "nopat": 229694.0, "fcf": 195070.0},  # 单位：百万美元
    "discount_years_first": 1.17,  # FY2028 距估值日 1.17 年，此后每年 +1
    "shares_diluted_m": 24186.0,  # Q3 FY2027 稀释加权平均股数（2026-10-25），百万股
    # 净现金（2026-10-25，8-K 补充财务信息，2026-11-17 提交）：
    # 现金 29,089 + 有价债务证券 24,423 + 有价权益证券 44,219 − 长期债务 32,371 = 65,360。
    # 有价权益证券按账面全额计入，偏乐观；剔除则每股低 1.83 美元（试点报告已披露）。
    "net_cash": {"cash": 29089.0, "debt_securities": 24423.0, "equity_securities": 44219.0,
                 "debt": 32371.0, "total": 65360.0,
                 "as_of": "2026-10-25",
                 "source": "NVDA Q3 FY2027 8-K 补充财务信息（登记号 0001045810-26-000088，2026-11-17 提交）"},
    "dividend_annual": 1.00,  # Q3 FY2027 年化分红 1.00 美元/股（季度 0.25 美元/股）
    "nopat_to_net_factor": 1.05,  # FY2028E 净利润 ≈ NOPAT × 1.05（FY2024–FY2026 实际比值 1.03–1.09）
    "ebitda_da_pct_revenue": 0.013,  # FY2028E 折旧摊销按营收 1.3% 估（FY2026 实际占营收 1.32%）
    "scenarios": {  # (FY2028 增速，FY2029 增速，正常化营业利润率，WACC 口径）
        "optimistic": {"g1": 0.70, "g2": 0.40, "margin_norm": 0.60, "wacc": "blume"},
        "base": {"g1": 0.55, "g2": 0.30, "margin_norm": 0.55, "wacc": "raw"},
        "pessimistic": {"g1": 0.30, "g2": 0.15, "margin_norm": 0.45, "wacc": "raw"},
    },
    # 目标价权重：历史腿不可信（FY2023 失真值 + 峰值利润率下 EPS × 历史高倍数 = 同一份乐观预期数两次钱），
    # 权重归零后 DCF 与倍数两路各 50%。EV/EBITDA 交叉检验（样本离散 6.37–61.90 倍）不纳入加权。
    "target_weights": {"dcf": 0.5, "multiple": 0.5},
    # 同业前瞻市盈率上一期好值（yfinance，2026-11-27/28 抓取；live 优先取，取不到用此值并标 stale）
    "peers_fwdpe_last_good": {"AMD": 24.11, "AVGO": 16.16, "TSM": 15.09, "MU": 3.16},
    # 同业 EV/EBITDA 上一期好值；TSM 的 EV/EBITDA 在 Yahoo 上不可用（ADR 美元价与新台币财报币种口径不一致，
    # Yahoo 显示 3.27 倍严重低估），记为取不到，不参与中位数。
    "peers_evebitda_last_good": {"AMD": 61.90, "AVGO": 29.21, "MU": 6.37, "TSM": None},
    # 自身 5 年年末 trailing 市盈率的财年年末收盘价（Yahoo chart 复权价，拆股调整后；试点报告 §6.3）
    "pe_hist_year_end_price": {"2022-01-30": 21.85, "2023-01-29": 19.74, "2024-01-28": 61.44,
                               "2025-01-26": 146.84, "2026-01-25": 184.41},
    # 8-K 口径复核触发点：Q3 FY2027 的 10-Q 尚未提交（最新 10-Q 为 Q2 FY2027，2026-08-26 提交）。
    # 新 10-Q 提交后，上面 net_cash 与 fy27e 的 8-K 口径数须人工复核。
    "review_trigger_latest_10q_filing_date": "2026-08-26",
}

# ---------------- MU（强周期路：正常化 EPS × PE 主法，DCF 辅助） ----------------
MU = {
    "tax_norm": 0.15,  # 正常化税率：FY2026 实际 14.8%，取 15%
    "shares_diluted_m": 1143.0,  # FY2026 稀释加权平均股数，百万股
    "shares_outstanding_m": 1131.4,  # dei EntityCommonStockSharesOutstanding，2026-10-02，百万股
    # 净现金（FY2026 末，2026-09-03，10-K 原文）：现金 38,364 + 有价债务证券 35,089 − 债务及资本租赁 5,179。
    # 债务及资本租赁 5,179 = 长期债 2,792 + 流动债 491 + 资本租赁约 1,896。
    "net_cash": {"cash": 38364.0, "afs_debt_securities": 35089.0, "debt_and_leases": 5179.0,
                 "total": 68274.0, "as_of": "2026-09-03",
                 "source": "MU FY2026 10-K（登记号 0000723125-26-000023，2026-10-09 提交）"},
    "dividend_annual": 0.53,  # FY2026 已宣告每股分红 0.53 美元（10-K；Yahoo 前瞻 dividendRate 0.60 另注）
    "pe_target": 12.0, "pe_low": 10.0, "pe_high": 14.0,
    # 目标 PE 取 12 倍：介于 MU 自身历史中值 13.65 倍与同业 trailing 中值 10.27 倍之间，向同业略靠。
    # 同业前瞻市盈率中位数 2.38 倍是峰值盈利下的倍数，不可直接乘正常化 EPS（会把周期数两次），只作峰值证据。
    "dcf": {"discount_years_first": 0.76,  # FY2027 末距估值日 0.76 年，此后每年 +1
            "scenarios": {  # (FCF0 口径，FY2027 增速，FY2028 增速，WACC 口径）
                "optimistic": {"fcf0": "mean_rate_x_mean_rev", "g1": 0.12, "g2": 0.09, "wacc": "blume"},
                "base": {"fcf0": "median_fcf", "g1": 0.08, "g2": 0.06, "wacc": "raw"},
                "pessimistic": {"fcf0": "mean_rate_x_median_rev", "g1": 0.03, "g2": 0.025, "wacc": "month5"},
            }},
    # 同业上一期好值（yfinance，2026-11-27/28；三星/海力士为 KRW 计价，PE 为当地口径）
    "peers_last_good": {
        "Samsung": {"ticker": "005930.KS", "fwdPE": 2.31, "trailPE": None, "ev_ebitda": 3.03, "pb": 2.80, "roe": 0.4158},
        "Hynix": {"ticker": "000660.KS", "fwdPE": 2.06, "trailPE": None, "ev_ebitda": 3.21, "pb": 6.46, "roe": 0.9254},
        "WDC": {"ticker": "WDC", "fwdPE": 7.34, "trailPE": 10.27, "ev_ebitda": 17.26, "pb": 11.69, "roe": 1.2960},
        "STX": {"ticker": "STX", "fwdPE": 7.92, "trailPE": 26.73, "ev_ebitda": 20.18, "pb": 33.91, "roe": 2.5935},
        "SNDK": {"ticker": "SNDK", "fwdPE": 2.38, "trailPE": 5.46, "ev_ebitda": 4.35, "pb": 5.42, "roe": 1.4117},
    },
    # 周期均值口径（用户已定）：五年算术均值（FY2022–FY2026），不是加总口径；
    # 加总口径营业利润率 47.3% 基本等于 FY2026 峰值权重，等于把峰值直接外推，故不用。
    # 正常化 EPS = 周期均值营业利润率 × 周期中值营收 × (1 − 15%) ÷ 稀释股数。
    "cycle_years_5": 5, "cycle_years_7": 7,
    # 自身财年年末收盘价（Yahoo chart 复权价，试点报告 §6.2；live 优先取，取不到用此值并标 stale）
    "pe_hist_year_end_price": {"2019-08-29": 44.67, "2020-09-03": 46.33, "2021-09-02": 73.99,
                               "2022-09-01": 57.31, "2023-08-31": 69.94, "2024-08-29": 95.57,
                               "2025-08-28": 122.00, "2026-09-03": 958.16},
    # 周期中值折旧摊销（FY2022–FY2026 D&A 中值，用于正常化 EBITDA）；live 优先从 companyfacts 取，取不到用此值。
    "da_median_last_good": 7780.0,
    "review_trigger_latest_10k_filing_date": "2026-10-09",  # 净现金快照来源 10-K 的提交日
}

# ---------------- INTC（亏损路：SOTP 主法，DCF 只当情景） ----------------
INTC = {
    "tax_rate": 0.21,  # 美国法定税率；实际有效税率因亏损与估值备抵失真，不用
    "shares_m": 5315.0,  # dei EntityCommonStockSharesOutstanding，2026-10-23（Q3 10-Q 封面），百万股
    # 净现金（2026-09-26，Q3 10-Q）：现金 21,846 + 短期投资 32,159 − 债务 50,134（短期 3,817 + 长期 46,317）。
    "net_cash": {"cash": 21846.0, "short_term_investments": 32159.0, "debt": 50134.0,
                 "total": 3871.0, "as_of": "2026-09-26",
                 "source": "INTC Q3 2026 10-Q（登记号 0000050863-26-000191，2026-10-30 提交）"},
    "nci_total": 16642.0,  # 非控制权益合计（Arizona SCIP 14,372 + Mobileye 2,129 + IMS 141）
    "nci_scip_ims": 14513.0,  # Arizona SCIP 14,372 + IMS 141（Mobileye 的 NCI 已在持股 76% 中扣除，不重复扣）
    "dividend_annual": 0.0,  # 自 2024 年 Q4 起停派季度股息；CHIPS 协议禁止两年内派息
    # 分部数据（TTM 至 2026-09-26，单位：百万美元）。只写从 10-K/10-Q 分部披露直接取到的数。
    # 来源：FY2025 10-K Note 3（重述口径）+ Q3 2026 10-Q Note 2；TTM = FY2025 − 2025 年前 9 个月 + 2026 年前 9 个月。
    # 分部数不在 companyfacts 里；新 10-K/10-Q 提交时须人工复核（见 review_trigger_*）。
    "segments_ttm": {
        "CCPG": {"revenue": 32894.0, "operating_income": 9353.0},
        "DCAI": {"revenue": 23369.0, "operating_income": 8305.0},
        "Products": {"revenue": 56263.0, "operating_income": 17658.0},
        "IFS": {"revenue": 22390.0, "operating_income": -8888.0, "external_revenue": 1100.0},
        "AllOther": {"revenue": 2595.0, "operating_income": 503.0},
        "Corp": {"operating_income": -8275.0},  # 公司未分配（股权激励、重组、收购相关等）
        "Elim": {"revenue": -21356.0, "operating_income": 764.0},
    },
    "segments_as_of": "2026-09-26",
    "segments_source": "FY2025 10-K Note 3 + Q3 2026 10-Q Note 2（分部间收入按约市场价结算）",
    "review_trigger_latest_10q_filing_date": "2026-10-30",  # 分部 TTM 来源 10-Q 的提交日
    "review_trigger_latest_10k_filing_date": "2026-01-23",  # 分部 FY2025 来源 10-K 的提交日
    # SOTP 倍数与概率（试点报告 §4.2）：设计业务锚定 QCOM 4.64 倍与成熟半导体中位数 4.64 倍，基础取 4.5 倍；
    # 代工锚定唯一干净可比公司 GFS 2.87 倍；TSM 的 EV/Sales 因 ADR 币种口径失真，记为取不到，不用。
    "sotp": {
        "design_evs": {"optimistic": 5.5, "base": 4.5, "pessimistic": 3.5},
        "ifs_success_prob": {"optimistic": 0.50, "base": 0.30, "pessimistic": 0.10},
        "gfs_evs_last_good": 2.87,  # live 优先取 yfinance GFS enterpriseToRevenue，取不到用此值并标 stale
        "corp_recurring_annual": 3300.0,  # FY2025 公司未分配经常性部分：股权激励 2,434 + 收购相关 505 + 其他 388（重组 2,191 剔除）
        "mbly_mcap": 3809.0, "mbly_intel_pct": 0.76,  # Mobileye 市值（Yahoo，2026-11-27）× Intel 持股约 76%
        "altera_book": 3200.0,  # 保留的 49% Altera 股权法投资账面值（FY2025 10-K，2025-12-27）
        "evs_floor_multiple": 4.0,  # 合并 EV/Sales 地板：低于成熟中位数 4.64 倍（合并口径含亏损代工），高于 GFS 2.87 倍
    },
    # 目标价权重：SOTP 70% + EV/Sales 地板 30%（两者分歧 5.1% ≤ 30% 时）；有形账面价值地板为下限，不参与加权。
    "target_weights": {"sotp": 0.70, "evs_floor": 0.30},
    "tangible_book_value": 92005.0,  # 有形账面价值（2026-09-26）：Intel 股东权益 114,914 − 商誉 20,465 − 无形资产 2,444
    "equity": 114914.0,
    # DCF 基准年 FY2026E（截至 2026 年 12 月）：9M 实际 + Q4 指引中值；Q4 营业利润 1,150 与 OCF/capex 为估算（已标注）。
    "fy26e": {"revenue": 61718.0, "operating_income": 2332.0, "fcf": 4268.0},
    "dcf": {"discount_years_first": 1.08,
            "da_first_year": 12000.0, "da_growth": 0.02,  # 折旧摊销 FY2027 为 12,000，之后每年 +2%
            "wc_pct_revenue_increase": 0.005,  # 营运资本变动为收入增量的 0.5%
            "scenarios": {
                "optimistic": {"g1": 0.12, "g2": 0.10, "margin_norm": 0.20,
                               "capex_pct": [0.18, 0.17, 0.16, 0.15, 0.15, 0.15, 0.15, 0.15, 0.15, 0.15]},
                "base": {"g1": 0.08, "g2": 0.07, "margin_norm": 0.15,
                         "capex_pct": [0.20, 0.19, 0.18, 0.18, 0.18, 0.18, 0.18, 0.18, 0.18, 0.18]},
                "pessimistic": {"g1": 0.03, "g2": 0.02, "margin_norm": 0.08,
                                "capex_pct": [0.24] * 10},
            }},
    # 托管股份衍生负债 13,705 百万美元（2026-09-26，Q3 10-Q）：基础处理是不当作债务扣除
    # （托管股份已计入股数 5,315 百万股，重复扣除等于同一批股份算两次）；反向处理低 2.58 美元/股，见试点报告 §1.4。
    # 另有一笔未解勾稽：132 百万股未释放托管股份按现价计约 7,577 百万美元，低于负债账面值，差额约 6,128 百万美元未解。
    "escrow_derivative_liability": 13705.0,
    # 同业 EV/Sales 上一期好值（yfinance，2026-11-27/28；live 优先取，取不到用此值并标 stale）
    "peers_evs_last_good": {"QCOM": 4.64, "GFS": 2.87, "MU": 5.21, "AMD": 15.18, "AVGO": 17.13, "NVDA": 9.86},
    "peers_fwdpe_last_good": {"AMD": 24.11, "AVGO": 16.16, "TSM": 15.09, "QCOM": 14.72,
                              "GFS": 14.55, "MU": 3.16, "NVDA": 9.06},
}

# ---------------- companyfacts 取不到的现金数补丁 ----------------
# INTC 的 CashAndCashEquivalentsAtCarryingValue 标签在 companyfacts 里缺 FY2021–FY2023：
# FY2021 4,827 为 FY2022 10-K 现金流量表期初数；FY2022 11,144 为 FY2023 10-K 现金流量表期初数；
# FY2023 7,079 取自 FY2024 10-K 资产负债表原文；FY2024 8,249 同样取自 FY2024 10-K 原文（标签有值则优先用标签）。
# 补丁只在标签取不到该财年时生效，来源见试点报告 intc-pilot-20261128.md §1.1。
CASH_OVERRIDES = {
    "INTC": {"2021-12-25": {"value": 4827.0, "source": "FY2022 10-K 现金流量表期初数"},
             "2022-12-31": {"value": 11144.0, "source": "FY2023 10-K 现金流量表期初数"},
             "2023-12-30": {"value": 7079.0, "source": "FY2024 10-K 资产负债表原文"}},
}

# SEC 标签回退映射表（probe-report-20261127.md 第 1 节，铁律）。
# 每财年按顺序试：该财年有 10-K 记录的第一个标签为准；全部没有记 null，不编数。
TAG_FALLBACK = {
    "revenue": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"],
    "gross_profit": ["GrossProfit"],
    "operating_income": ["OperatingIncomeLoss"],
    "net_income": ["NetIncomeLoss"],
    "ocf": ["NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByOperatingActivities"],
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquireProductiveAssets"],
    "cash": ["CashAndCashEquivalentsAtCarryingValue", "Cash"],
    # 债务 = 短期债务 + 长期债务非流动部分；长期债务非流动部分缺失时用 LongTermDebt 标签。
    # 注意：NVDA/INTC 的 LongTermDebt 标签本身即债务合计（短期 + 长期），故优先用分项相加，LongTermDebt 只作后备。
    "debt_current": ["DebtCurrent"],
    "debt_long_noncurrent": ["LongTermDebtNoncurrent"],
    "debt_long_any": ["LongTermDebt", "LongTermDebtAndCapitalLeaseObligations"],
    "shares_diluted": ["WeightedAverageNumberOfDilutedSharesOutstanding"],
    "equity": ["StockholdersEquity"],
    # 折旧摊销：只用 DepreciationDepletionAndAmortization。DepreciationAndAmortization
    # 不进回退链——INTC 的 companyfacts 里该标签只有约 2 亿美元的分项值（10-K 原文的
    # 折旧摊销合计为 117 亿美元量级），接进来会把字段标错；取不到时记 null，不编数。
    "depreciation_amortization": ["DepreciationDepletionAndAmortization"],
}

# 最近季度：最新 10-Q 累计值 + 一年前同期 10-Q 累计值（用于 TTM 与同比）。
QUARTERLY_YEARS_BACK = 1
ANNUAL_YEARS = 8  # 历史财年表取最近 8 个财年（MU 的 7 年周期交叉核对需要 FY2020–FY2026）
