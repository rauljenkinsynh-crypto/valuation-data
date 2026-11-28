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
TICKERS = ("NVDA", "MU", "INTC", "HOOD", "SNDK", "SPCX", "XE")
CIK = {"NVDA": "0001045810", "MU": "0000723125", "INTC": "0000050863",
       "HOOD": "0001783879", "SNDK": "0002023554", "SPCX": "0001181412", "XE": "0002088896"}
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
CONFIDENCE = {"NVDA": "低至中等", "MU": "低", "INTC": "低",
              "HOOD": "低至中等", "SNDK": "低", "SPCX": "低", "XE": "极低"}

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

# ---------------- HOOD（标准路 DCF） ----------------
# 来源：hood-pilot-20261128.md / hood-pilot-20261128.json（试点，2026-11-28）。
# 口径警告（试点报告 §1.1/§1.5/§1.6，代码里同样写清）：
# - 毛利与营业利润标签在 companyfacts 里不存在：毛利记 null；营业利润 = 总净营收 −
#   营业费用总额（推算值，2023–2025 年税前利润逐年勾稽验证通过）。
# - OCF 口径自由现金流对券商不可用（FY2024 净利润 +1,411 但 OCF 为 −157，客户余额摆动）：
#   DCF 一律用 NOPAT − 再投资（收入/资本比 4.0），OCF 数只列示、不代入模型。
# - 净现金只计公司现金，不计隔离的客户现金及证券 13,443 百万美元（2026-09-30）。
HOOD = {
    "tax_rate": 0.20,  # 9M 2026 实际有效税率 20.1%；FY2025 实际 10.7% 受税收优惠扭曲，不用
    "sales_capital_ratio": 4.0,  # 收入/资本比：FY2024–FY2025 两年实测 29.0%/24.4%，合计 26.3% → 取 4.0 倍
    # 基准年 FY2026E（截至 2026 年 12 月）：9M 实际 + Q4 估算（HOOD 不发布营收指引，Q4 为估算值，
    # 已标注；Q4E 营收 = Q3 营收 1,424 × 季节因子 1.0071 = 1,434，Q4E 营业利润率取 9M 实际 44.0%）。
    "fy26e": {"revenue": 5233.06, "operating_income": 2300.40,
              "nopat": 1840.32, "fcf": 1650.30},  # 单位：百万美元
    "discount_years_first": 1.10,  # FY2027 截至 2027-12-31，距估值日 1.10 年，此后每年 +1
    "shares_diluted_m": 911.0,  # Q3 2026 稀释加权平均股数（2026-09-30），百万股
    "shares_outstanding_m": 901.0,  # 2026-09-30 发行股数（A 类 + B 类），百万股
    # 净现金（2026-09-30，Q3 2026 10-Q）：现金 5,829 − 长期借款 2,660（2026 年新发可转债）= 3,169。
    # 隔离的客户现金及证券 13,443 百万美元是客户资金，明确排除；经营租赁负债 217 百万美元未计入债务。
    "net_cash": {"cash": 5829.0, "debt": 2660.0, "total": 3169.0,
                 "as_of": "2026-09-30",
                 "source": "HOOD Q3 2026 10-Q（登记号 0001783879-26-000167，2026-10-28 提交）"},
    "dividend_annual": 0.0,  # 未派息（yfinance dividendRate 为 null）
    "nopat_to_net_factor": 1.05,  # FY2027E 净利润 ≈ NOPAT × 1.05（FY2025 实际 1.01、TTM 实际 1.07）
    "scenarios": {  # (FY2027 增速，FY2028 增速，正常化营业利润率，WACC 口径）
        "optimistic": {"g1": 0.35, "g2": 0.25, "margin_norm": 0.45, "wacc": "blume"},
        "base": {"g1": 0.20, "g2": 0.15, "margin_norm": 0.40, "wacc": "raw"},
        "pessimistic": {"g1": 0.05, "g2": 0.05, "margin_norm": 0.30, "wacc": "raw"},
    },
    # 目标价权重：历史腿不可信（可用年末市盈率只有 2 个观测值，且 FY2025 的 55.2 倍本身就是
    # 高增长预期下的高倍数，乘以 FY2027E 每股收益等于对同一份增长预期数两次钱），权重归零后
    # DCF 与倍数两路各 50%（与 NVDA 重算报告同一处理）。
    "target_weights": {"dcf": 0.5, "multiple": 0.5},
    # 同业前瞻市盈率上一期好值（yfinance，2026-11-27/28 抓取；live 优先取，取不到用此值并标 stale）
    "peers_fwdpe_last_good": {"SCHW": 12.06, "IBKR": 23.58, "COIN": 42.02,
                              "SOFI": 14.86, "MS": 12.53, "GS": 10.93},
    # 自身 5 年年末 trailing 市盈率的财年年末收盘价（Yahoo chart 复权价，试点报告 §6.3；
    # 2022/2023 年末为当年最后一个交易日 12-30/12-29）
    "pe_hist_year_end_price": {"2021-12-31": 17.76, "2022-12-31": 8.14, "2023-12-31": 12.74,
                               "2024-12-31": 37.26, "2025-12-31": 113.10},
    # 8-K 口径复核触发点：净现金快照与 FY2026E 的 Q4 估算来源 10-Q（Q3 2026）的提交日。
    "review_trigger_latest_10q_filing_date": "2026-10-28",
}

# ---------------- SNDK（周期路：正常化 EPS × PE 主法，DCF 辅助） ----------------
# 来源：sndk-pilot-20261128.md / sndk-pilot-20261128.json（试点，2026-11-28）。
# 口径要点：历史只有 4 个财年（FY2023–FY2026），FY2023–FY2025 为分拆前 carve-out 口径；
# 分拆完成 2025-02-21（自西部数据）；8:1 拆股 2026-11-20，全部每股数与股数均为拆股后口径。
SNDK = {
    "tax_norm": 0.15,  # 正常化税率：FY2026 实际 12.2%，Q1 FY2027 实际 13.1%，取 15% 偏保守，与 MU 一致
    "shares_diluted_m": 1240.0,  # FY2026 稀释加权平均股数，拆股后（10-K 拆股前 155 百万股 ×8），百万股
    "shares_outstanding_m": 1171.4,  # dei 流通股 2026-08-07，拆股后（拆股前 146.419001 百万股 ×8）
    # 净现金（FY2026 末，2026-07-03，10-K 原文）：现金 4,762 + 有价权益证券 1,777 − 债务 0 = 6,539。
    # 有价权益证券按账面全额计入，偏乐观（该批股份有 3 年锁定期，变现受限）；剔除则 DCF 基础价值低约 1.44 美元/股。
    "net_cash": {"cash": 4762.0, "marketable_equity_securities": 1777.0, "debt": 0.0,
                 "total": 6539.0, "as_of": "2026-07-03",
                 "source": "SNDK FY2026 10-K（登记号 0001628280-26-057406，2026-08-17 提交）"},
    "dividend_annual": 0.0,  # 未派息（yfinance dividendRate 为 null）
    "pe_target": 12.0, "pe_low": 10.0, "pe_high": 14.0,
    # 目标 PE 取 12 倍（与 MU 相同）：介于同业 trailing 中值 9.58 倍与自身唯一可用年末 PE 23.66 倍之间，向同业中值靠。
    # 同业前瞻市盈率中位数 3.16 倍是峰值盈利下的倍数，不可直接乘正常化 EPS（会把周期数两次），只作峰值证据。
    "dcf": {"discount_years_first": 0.60,  # FY2027 末距估值日 0.60 年，此后每年 +1
            "scenarios": {  # (FCF0 口径，FY2027 增速，FY2028 增速，WACC 口径）
                # 注意：SNDK 的周期中值 FCF 为负（−297.5），若按 MU 字面公式套用，“悲观”档会高于“基础”档；
                # 三档公式不变、按值重排：乐观 824 / 基础 573 / 悲观 −297.5（试点报告 §5.3）。
                "optimistic": {"fcf0": "mean_rate_x_mean_rev", "g1": 0.12, "g2": 0.09, "wacc": "blume"},
                "base": {"fcf0": "mean_rate_x_median_rev", "g1": 0.08, "g2": 0.06, "wacc": "raw"},
                "pessimistic": {"fcf0": "median_fcf", "g1": 0.03, "g2": 0.025, "wacc": "month"},
            }},
    # 同业上一期好值（yfinance，2026-11-27/28；三星/海力士为 KRW 计价，PE 为当地口径）
    "peers_last_good": {
        "Samsung": {"ticker": "005930.KS", "fwdPE": 2.31, "trailPE": None, "ev_ebitda": 3.03, "pb": 2.80, "roe": 0.4158},
        "Hynix": {"ticker": "000660.KS", "fwdPE": 2.06, "trailPE": None, "ev_ebitda": 3.21, "pb": 6.46, "roe": 0.9254},
        "WDC": {"ticker": "WDC", "fwdPE": 7.34, "trailPE": 9.58, "ev_ebitda": 17.26, "pb": 11.69, "roe": 1.2960},
        "STX": {"ticker": "STX", "fwdPE": 7.80, "trailPE": 26.73, "ev_ebitda": 20.18, "pb": 33.91, "roe": 2.5935},
        "MU": {"ticker": "MU", "fwdPE": 3.16, "trailPE": 8.09, "ev_ebitda": 6.37, "pb": 5.29, "roe": 0.8826},
    },
    # 周期均值口径（与 MU 相同的方法）：四年算术均值（FY2023–FY2026），不是加总口径；
    # 加总口径营业利润率 22.9% 基本等于把 FY2026 峰值年份的权重直接外推，故不用。
    # 正常化 EPS = 周期均值营业利润率 × 周期中值营收 × (1 − 15%) ÷ 稀释股数。
    # 周期只有 4 年（不是 MU 的 5 年），7 年交叉核对无数据、记 null，不编数。
    # FY2025 营业亏损含商誉减值 1,830 百万美元（10-K 利润表与现金流量表均列示）；
    # 剔除后 FY2025 营业利润为 +453 百万美元、营业利润率 +6.2%，只作乐观交叉核对（主法用报表口径，与 MU 方法一致）。
    "goodwill_impairment_fy2025": 1830.0,
    "cycle_years": 4, "cycle_years_7": None,
    # 自身财年年末收盘价（Yahoo chart 复权价，拆股后口径，试点报告 §7.2）
    "pe_hist_year_end_price": {"2025-06-27": 5.89, "2026-07-02": 218.12},
    # 周期中值折旧摊销（FY2023–FY2026 D&A 中值 193.5，用于正常化 EBITDA 的 EV/EBITDA 交叉检验）：
    # 取自 DepreciationAndAmortization 标签值（448/224/163/149）；按铁律，管线口径的 canonical D&A
    #（DepreciationDepletionAndAmortization 标签）在 SNDK 的 companyfacts 里不存在，记 null，此处只用于交叉检验。
    "da_median_last_good": 193.5,
    "review_trigger_latest_10k_filing_date": "2026-08-17",  # 净现金快照来源 10-K 的提交日
    "spinoff_date": "2025-02-21",  # 自西部数据分拆独立上市
    "split": {"ratio": "8:1", "date": "2026-11-20"},  # 拆股后口径：每股收益 ÷8，股数 ×8
}

# ---------------- SPCX（亏损路：SOTP 主法，DCF 只当情景） ----------------
# 来源：spcx-pilot-20261128.md / spcx-pilot-20261128.json（试点，2026-11-28）。
# 身份已核实：CIK 0001181412 = SPACE EXPLORATION TECHNOLOGIES CORP，Nasdaq SPCX（SEC submissions 接口，2026-11-28）。
# 结构性限制：至今无 10-K（首份 10-K 为 FY2026，2027 年初提交）；年报数取自 S-1（2026-05-20 提交）F 页审计报表。
SPCX = {
    "tax_rate": 0.21,  # 美国法定税率；实际有效税率因亏损与估值备抵失真，不用
    "shares_m": 13581.063709,  # 流通股：Class A 8,246,541,218 + Class B 5,334,522,491（Q3 10-Q 封面，截至 2026-10-15），百万股
    # 注意：Yahoo 的 sharesOutstanding 字段只显示 Class A 的 8,246,541,218 股，市值口径用的却是全股数——
    # 用 Yahoo 市值时无此问题，用其股数字段时会少算 39.3% 的股数，记为取数陷阱。
    # 净现金（2026-09-30，Q3 10-Q）：现金 51,294 + 有价证券 38,561 − 债务与融资租赁 38,844（短期 2,698 + 长期 36,146）。
    "net_cash": {"cash": 51294.0, "marketable_securities": 38561.0, "debt": 38844.0,
                 "total": 51011.0, "as_of": "2026-09-30",
                 "source": "SPCX Q3 2026 10-Q（登记号 0001628280-26-066880，2026-10-22 提交）"},
    "nci_total": 0.0,  # 无非控制权益；优先股已全部转为普通股（2026-09-30 为 0）
    "dividend_annual": 0.0,  # 无分红（yfinance dividendYield 0.0，dividendRate null）
    # 分部数据（TTM 至 2026-09-30，单位：百万美元）。只写从 S-1/10-Q 分部披露直接取到的数。
    # TTM = FY2025 − 2025 年前 9 个月 + 2026 年前 9 个月；分部营业利润之和等于合并营业利润，无公司未分配行。
    # 分部数不在 companyfacts 里；新 10-K/10-Q 提交时须人工复核（见 review_trigger_*）。
    "segments_ttm": {
        "Space": {"revenue": 4157.0, "operating_income": -1687.0},
        "Connectivity": {"revenue": 16024.0, "operating_income": 6487.0},
        "SI": {"revenue": 11862.0, "operating_income": -5468.0},
    },
    "segments_as_of": "2026-09-30",
    "segments_source": "S-1 分部附注 + Q3 2026 10-Q Note 18（重述后口径；SI 即原 xAI 业务，含 Grok、Cursor、X 平台与算力基础设施）",
    "review_trigger_latest_10q_filing_date": "2026-10-22",  # 分部 TTM 与净现金来源 10-Q 的提交日
    "ttm_revenue": 32043.0,  # TTM 合并收入（截至 2026-09-30）；与 Yahoo totalRevenue 32,043 百万美元一致
    # SOTP 倍数（试点报告 §5.2，yfinance，2026-11-28 抓取，价格为 2026-11-27 收盘）：
    # Space 锚定 LUNR 3.76 / AVAV 2.56（RKLB 31.38 倍为登月式定价，不作锚）；
    # Connectivity 锚定 IRDM 7.49（唯一盈利的卫星运营商可比），VSAT 3.06 为下限（ASTS 68.80 / GSAT 40.71 为投机倍数，不作锚）；
    # SI 锚定 CRWV 8.75（最接近的新云厂商），五家 EV/Sales 中位数 8.75。
    "sotp": {
        "multiples": {
            "Space": {"optimistic": 5.0, "base": 3.5, "pessimistic": 2.5},
            "Connectivity": {"optimistic": 10.0, "base": 7.5, "pessimistic": 5.0},
            "SI": {"optimistic": 12.0, "base": 9.0, "pessimistic": 6.0},
        },
        "evs_floor_multiple": 5.0,  # 合并 EV/Sales 地板：低于 SOTP 混合倍数 7.54 倍，高于 Space 基础倍数 3.5 倍
    },
    # 目标价权重：试点只定义了区间结论（SOTP 与地板口径差 38.5% > 30%，只给区间、不给单点），未定义加权权重；
    # 若未来两口径收敛至 30% 以内，暂按 INTC 亏损路先例（SOTP 70% + EV/Sales 地板 30%）加权，届时须人工复核权重。
    "target_weights": {"sotp": 0.70, "evs_floor": 0.30},
    "tangible_book_value": 121991.0,  # 有形账面价值（2026-09-30）：股东权益 176,768 − 商誉 48,423 − 无形资产 6,354
    "equity": 176768.0,
    # DCF 基准年直接用 TTM（截至 2026-09-30）：公司未发布任何 Q4 2026 指引，不编 FY2026E。
    "dcf": {"discount_years_first": 1.09,
            "da_first_year": 12000.0, "da_growth": 0.05,  # 折旧摊销 FY2027 为 12,000，之后每年 +5%
            "wc_pct_revenue_increase": 0.005,  # 营运资本变动为收入增量的 0.5%
            "scenarios": {
                "optimistic": {"g1": 0.60, "g2": 0.45, "margin_norm": 0.25, "wacc": "blume",
                               "capex_pct": [0.50, 0.45, 0.40, 0.35, 0.30, 0.28, 0.26, 0.25, 0.24, 0.23]},
                "base": {"g1": 0.45, "g2": 0.35, "margin_norm": 0.18, "wacc": "raw",
                         "capex_pct": [0.55, 0.50, 0.45, 0.40, 0.35, 0.32, 0.30, 0.28, 0.26, 0.25]},
                "pessimistic": {"g1": 0.20, "g2": 0.12, "margin_norm": 0.08, "wacc": "raw",
                                "capex_pct": [0.65, 0.60, 0.55, 0.50, 0.45, 0.42, 0.40, 0.38, 0.36, 0.35]},
            }},
    # 同业 EV/Sales 上一期好值（yfinance，2026-11-27/28；live 优先取，取不到用此值并标 stale；只作 SOTP 交叉核对，不驱动倍数）
    "peers_evs_last_good": {"LUNR": 3.76, "AVAV": 2.56, "IRDM": 7.49, "VSAT": 3.06,
                            "CRWV": 8.75, "NBIS": 15.93, "MSFT": 10.77, "GOOGL": 6.97, "META": 6.79},
}

# ---------------- XE（亏损路变体：EV/Sales 交叉主法，SOTP 不适用，DCF 只当情景） ----------------
# 来源：xe-pilot-20261128.md / xe-pilot-20261128.json（试点，2026-11-28）。
# 口径要点：2026-04-24 上市，至今无 10-K（首份 10-K 为 FY2026，2027 年初提交）；
# 年报数取自 424B4 招股书（2026-04-27 提交）内 XERC 审计报表；单一经营分部（Q3 10-Q 附注原文），SOTP 不适用。
XE = {
    "tax_rate_profit": 0.21,  # 盈利年份按美国法定税率 21%
    "tax_rate_loss": 0.0,  # 亏损年份无应税所得、估值备抵，税率 0%
    "shares_m": 406.206066,  # 流通股合计：Class A 297.495177 + Class B 108.710889（Q3 10-Q 封面，截至 2026-11-09），百万股
    # 口径陷阱（试点报告 §1/§2.3/§6.2）：Yahoo 的 sharesOutstanding 字段只含 Class A（287.459M，且滞后于封面的
    # 297.495M），不可直接用；Yahoo 市值 ÷ 现价 = 406.37M 股，与封面合计一致，市值口径已含 A+B 两类股份。
    # Yahoo 的 totalRevenue 175.439M 只含服务收入、不含政府补助收入 25.288M；本管线 EV/Sales 用总收入 200.727M 为主口径。
    # 净现金（2026-09-30，Q3 10-Q）：现金及投资 1,805.515 − 经营租赁负债 27.360 = 1,778.155。
    # 租赁负债合计用 2026-03-31 companyfacts 总值 27.360M（2026-09-30 合计值未在已查摘要中单独披露）。
    # 权益桥不扣减 NCI 552.559M：市值已含 A+B 全部股份，再扣 NCI 等于把同一批权益算两次。
    "net_cash": {"cash_and_investments": 1805.515, "lease": 27.36, "debt": 0.0,
                 "total": 1778.155, "as_of": "2026-09-30",
                 "source": "XE Q3 2026 10-Q（登记号 0001193125-26-456659，2026-11-12 提交）"},
    "dividend_annual": 0.0,  # 未派息、无分红政策，且处于累计亏损状态
    # 基准年 FY2026E（截至 2026 年 12 月）：9M 实际 + Q4 估算（公司无指引，Q4 为假设值，已标注：
    # 收入 70.0、营业亏损 −110.0、OCF −60.0、毛资本开支 40.0，均按 Q3 实际节奏延续）。
    "fy26e": {"revenue": 234.364, "operating_income": -389.742, "op_margin": -1.6624},
    "ttm_revenue": 200.727,  # TTM 总收入（截至 2026-09-30；服务收入 175.439 + 政府补助收入 25.288）
    "ttm_revenue_services": 175.439,  # TTM 服务收入（Yahoo totalRevenue 口径，备忘）
    "discount_years_first": 1.08,  # FY2027 末距估值日 1.08 年，此后每年 +1
    "shares_class_a_m": 297.495177, "shares_class_b_m": 108.710889,
    "tangible_book_value": 1485.344,  # 有形账面价值（2026-09-30）：归属权益；资产负债表无商誉/无形资产单独列示，故等于归属权益
    # 现金跑道（算术，不含未来融资；2026 年前 9 个月烧钱 = 经营现金流出 215.778 + 扣除 DOE 报销后的净资本开支 98.075）：
    # 现金加短期投资 1,558.402M 支撑约 44.7 个月，全部现金及投资支撑约 51.8 个月；管理层称亏损与负现金流可能继续扩大，跑道只作算术参考。
    "burn_9m": 313.853, "burn_monthly": 34.87,
    "cash_plus_short_term_investments": 1558.402,
    "dcf": {"da_pct_revenue": 0.02,  # 折旧摊销占收入比（FY2025 实际 1.27%，2026 年前 9 个月实际 1.15%）
            "wc_pct_revenue_increase": 0.10,  # 营运资本变动为收入增量的 10%（合同资产占比高）
            "scenarios": {  # (FY2027 增速，FY2028 增速，正常化营业利润率，WACC 口径，资本开支占收入比 FY2027→FY2036）
                "optimistic": {"g1": 0.40, "g2": 0.30, "margin_norm": 0.25, "wacc": "blume",
                               "capex_pct": (0.70, 0.20)},
                "base": {"g1": 0.25, "g2": 0.20, "margin_norm": 0.10, "wacc": "raw",
                         "capex_pct": (0.90, 0.25)},
                "pessimistic": {"g1": 0.10, "g2": 0.05, "margin_norm": -0.10, "wacc": "raw",
                                "capex_pct": (1.10, 0.40)},
            }},
    # 同业 EV/Sales 上一期好值（yfinance，2026-11-27/28；live 优先取，取不到用此值并标 stale）。
    # 同类 SMR 开发商 OKLO 512.66 / SMR 165.75 倍分母接近零（收入仅 3.07M/2.73M 美元），NNE 的 EV 为负——
    # 三家只列示、不参与中位数；中位数取自四家有真实收入的核燃料/核能公司（CCJ/LEU/UUUU/BWXT）。
    "peers_evs_last_good": {"CCJ": 8.05, "LEU": 1.55, "UUUU": 11.47, "BWXT": 3.37},
    "review_trigger_latest_10q_filing_date": "2026-11-12",  # 股数与净现金来源 10-Q 的提交日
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
