# -*- coding: utf-8 -*-
"""估值引擎：三只试点模型的纯标准库移植（不用 numpy）。

- NVDA：标准路 DCF（三情景 + 反向 DCF + 目标价），移植自 scripts/nvda_model_v2.py。
- MU：强周期路，主法 = 正常化 EPS × 周期中值 PE，DCF 只作辅助，移植自 scripts/mu_model.py。
- INTC：亏损路，主法 = SOTP，DCF 只当情景，移植自 scripts/intc_model.py。

公式与假设与试点脚本逐行一致；固定假设全部来自 assumptions.py，
实时输入（现价、beta、Rf、ERP、同业倍数、市值）由 fetch_all.py 传入，
每个数在输出里都带 source + as_of。

终值公式（价值驱动公式）：TV = NOPAT × (1 − g ÷ ROIC) ÷ (WACC − g)；
基础规则令终值 ROIC = WACC，此时 TV 恒等于 NOPAT ÷ WACC，与 g 无关——
这是公式的数学恒等式，不是计算错误（试点报告已说明）；g 的敏感性另算
终值 ROIC 固定 15% 的对照。
"""
import math
import statistics

from assumptions import (BLUME_A, BLUME_B, COD_PRE_TAX, CONFIDENCE,
                         DIVERGENCE_THRESHOLD, INTC, MU, NVDA,
                         TERMINAL_G, TERMINAL_ROIC_FIXED)

SPLIT_DATE = "2024-06-10"  # NVDA 10:1 拆股生效日；此前财年的股数为拆股前口径，算 EPS 时 ×10


def median(values):
    vals = [v for v in values if v is not None]
    if not vals:
        return None
    return float(statistics.median(vals))


def divergence_pct(a, b):
    """两口径分歧（以较小值为基数）。任一为空返回 None。"""
    if a is None or b is None or min(a, b) == 0:
        return None
    return abs(a - b) / min(a, b)


def fade(g1, g2, n_years=10, gT=TERMINAL_G):
    """第 1、2 年给定，第 3–10 年线性衰减至终值增速。返回 n_years 个年增速。"""
    gs = [g1, g2]
    step = (g2 - gT) / 8
    for i in range(8):
        gs.append(g2 - step * (i + 1))
    gs[-1] = gT
    return gs


def margin_path(norm, base_opm, n=10, conv_years=5):
    """营业利润率从 base_opm 起按 conv_years 年线性收敛至 norm。"""
    out = []
    for i in range(n):
        t = min(i + 1, conv_years) / conv_years
        out.append(base_opm + (norm - base_opm) * t)
    return out


def capm(rf, erp, beta):
    return rf + beta * erp


def blume_beta(beta):
    return BLUME_A * beta + BLUME_B


def wacc(mktcap_m, debt_m, ke, tax_rate):
    """WACC = 股权权重 × 股权成本 + 债务权重 × 税后债务成本（税后 = 5.5% × (1 − 税率））。"""
    cod_after_tax = COD_PRE_TAX * (1 - tax_rate)
    total = mktcap_m + debt_m
    w_e = mktcap_m / total if total else 1.0
    w_d = debt_m / total if total else 0.0
    return w_e * ke + w_d * cod_after_tax


def _round2(v):
    return round(v, 2) if v is not None else None


def _round0(v):
    return round(v) if v is not None else None


# ---------------- NVDA ----------------

def _nvda_dcf(growths, margins, wacc_v, gT=TERMINAL_G, roic_term=None, t0=None):
    fy27 = NVDA["fy27e"]
    tax = NVDA["tax_rate"]
    sc = NVDA["sales_capital_ratio"]
    t0 = NVDA["discount_years_first"] if t0 is None else t0
    rev = fy27["revenue"]
    revs, nopats, fcfs = [], [], []
    for g, m in zip(growths, margins):
        prev = rev
        rev = rev * (1 + g)
        revs.append(rev)
        nopat = rev * m * (1 - tax)
        nopats.append(nopat)
        fcfs.append(nopat - (rev - prev) / sc)
    roic_term = wacc_v if roic_term is None else roic_term
    tv = nopats[-1] * (1 - gT / roic_term) / (wacc_v - gT)
    pv = (sum(f / ((1 + wacc_v) ** (t0 + i)) for i, f in enumerate(fcfs))
          + tv / ((1 + wacc_v) ** (t0 + 9)))
    eq = pv + NVDA["net_cash"]["total"]
    return {"revs": revs, "nopats": nopats, "fcfs": fcfs, "tv": tv, "pv": pv,
            "eq": eq, "ps": eq / NVDA["shares_diluted_m"]}


def compute_nvda(price, price_date, beta, beta_meta, rf, erp, mktcap_m,
                 peers_fwdpe, peers_evebitda, fin, year_end_prices,
                 trailing_eps=None):
    """peers_fwdpe / peers_evebitda：{symbol: value-or-None}（已取 live 或上一期好值）。

    fin：financials.json 里的 NVDA 记录（annual + quarterly）。
    year_end_prices：{fiscal_year_end: {"price", "trade_date"} 或 None}。
    trailing_eps：Yahoo trailing EPS（用于当前 TTM 市盈率；试点用 8-K 口径 TTM，
    本管线用 Yahoo trailing EPS 9.31 美元/股，两者一致）。
    """
    ke_raw = capm(rf["value"], erp["value"], beta["beta"])
    ke_blume = capm(rf["value"], erp["value"], blume_beta(beta["beta"]))
    debt = NVDA["net_cash"]["debt"]
    wacc_raw = wacc(mktcap_m, debt, ke_raw, NVDA["tax_rate"])
    wacc_blume = wacc(mktcap_m, debt, ke_blume, NVDA["tax_rate"])
    wacc_by_kind = {"raw": wacc_raw, "blume": wacc_blume}
    fy27 = NVDA["fy27e"]
    base_opm = fy27["operating_income"] / fy27["revenue"]

    scenarios = {}
    for name, s in NVDA["scenarios"].items():
        gs = fade(s["g1"], s["g2"])
        ms = margin_path(s["margin_norm"], base_opm)
        r = _nvda_dcf(gs, ms, wacc_by_kind[s["wacc"]])
        scenarios[name] = {
            "ps": _round2(r["ps"]), "ps_raw": r["ps"],
            "ev": _round0(r["pv"]), "eq": _round0(r["eq"]), "tv": _round0(r["tv"]),
            "wacc": wacc_by_kind[s["wacc"]],
            "growths": [round(g, 4) for g in gs], "margins": [round(m, 4) for m in ms],
            "revs": [_round0(x) for x in r["revs"]],
            "nopats": [_round0(x) for x in r["nopats"]],
            "fcfs": [_round0(x) for x in r["fcfs"]],
        }
    base = scenarios["base"]

    # 反向 DCF：5 年恒定收入增速 / 只动 FY2028 单年增速
    def value_with_g5(g5, wacc_v=None):
        wacc_v = wacc_raw if wacc_v is None else wacc_v
        gs = [g5] * 5
        step = (g5 - TERMINAL_G) / 5
        for i in range(5):
            gs.append(g5 - step * (i + 1))
        gs[-1] = TERMINAL_G
        return _nvda_dcf(gs, margin_path(0.55, base_opm), wacc_v)["ps"]

    def value_with_g28(g28, wacc_v=None):
        wacc_v = wacc_raw if wacc_v is None else wacc_v
        gs = [g28, 0.30]
        step = (0.30 - TERMINAL_G) / 8
        for i in range(8):
            gs.append(0.30 - step * (i + 1))
        gs[-1] = TERMINAL_G
        return _nvda_dcf(gs, margin_path(0.55, base_opm), wacc_v)["ps"]

    g5_imp = _bisect(value_with_g5, price, 0.0, 1.0)
    gs_imp = [g5_imp] * 5
    step = (g5_imp - TERMINAL_G) / 5
    for i in range(5):
        gs_imp.append(g5_imp - step * (i + 1))
    gs_imp[-1] = TERMINAL_G
    r_imp = _nvda_dcf(gs_imp, margin_path(0.55, base_opm), wacc_raw)
    fcf5_cagr = (r_imp["fcfs"][4] / fy27["fcf"]) ** (1 / 5) - 1
    g28_imp = None
    if value_with_g28(0.0) <= price:
        g28_imp = _bisect(value_with_g28, price, 0.0, 1.0)

    # 敏感性：WACC × g（终值 ROIC = WACC 时 g 无价值效应；另算 ROIC 固定 15% 对照）
    wacc_centre = round(wacc_raw, 4)
    sens, sens_roic15 = {}, {}
    for w in [0.12, 0.13, wacc_centre, 0.14, 0.15, 0.16]:
        sens[str(w)] = {str(g): _round2(_nvda_dcf(base["growths"], base["margins"], w, gT=g)["ps"])
                        for g in [0.015, 0.025, 0.035]}
        sens_roic15[str(w)] = {str(g): _round2(_nvda_dcf(
            base["growths"], base["margins"], w, gT=g, roic_term=TERMINAL_ROIC_FIXED)["ps"])
            for g in [0.015, 0.025, 0.035]}

    # 同业倍数（前瞻市盈率取 2 位小数后求中位数，与试点报告口径一致）
    fwdpe_vals = [round(v, 2) for v in peers_fwdpe.values() if v is not None]
    med_fwdpe = median(fwdpe_vals)
    evebitda_vals = [round(v, 2) for v in peers_evebitda.values() if v is not None]
    med_evebitda = median(evebitda_vals)
    eps28 = base["nopats"][0] * NVDA["nopat_to_net_factor"] / NVDA["shares_diluted_m"]
    tp_dcf = base["ps_raw"] * (1 + ke_raw) - NVDA["dividend_annual"]
    tp_mult = eps28 * med_fwdpe if med_fwdpe else None
    ebitda28 = (base["revs"][0] * base["margins"][0]
                + base["revs"][0] * NVDA["ebitda_da_pct_revenue"])
    tp_evebitda = ((ebitda28 * med_evebitda + NVDA["net_cash"]["total"])
                   / NVDA["shares_diluted_m"]) if med_evebitda else None

    # 自身 5 年年末 trailing 市盈率（财年年末收盘价 ÷ 当财年稀释 EPS；拆股前股数 ×10）
    pe_hist = {}
    annual_by_end = {r["fiscal_year_end"]: r for r in fin["annual"]}
    for end, px in sorted(NVDA["pe_hist_year_end_price"].items()):
        row = annual_by_end.get(end)
        if row is None or row["net_income"] is None or row["shares_diluted"] is None:
            pe_hist[end] = None
            continue
        shares = row["shares_diluted"] * (10 if end < SPLIT_DATE else 1)
        eps = row["net_income"] / shares
        pe_hist[end] = px / eps if eps else None
    pe_hist_med = median(list(pe_hist.values()))
    # 当前 TTM 市盈率：现价 ÷ Yahoo trailing EPS（试点报告的 16.1 倍用 8-K 口径 TTM EPS 9.35 美元/股，
    # Yahoo trailing EPS 9.31 美元/股，两者一致；不用 EDGAR 季度推算的 TTM，因为最新 10-Q 只到 Q2 FY2027）。
    pe_now = (price / trailing_eps) if trailing_eps else None
    tp_hist = eps28 * pe_hist_med if pe_hist_med else None

    div = divergence_pct(tp_dcf, tp_mult)
    if div is not None and div <= DIVERGENCE_THRESHOLD:
        tp_single = (NVDA["target_weights"]["dcf"] * tp_dcf
                     + NVDA["target_weights"]["multiple"] * tp_mult)
        tp_range = None
    else:
        tp_single = None
        tp_range = sorted([_round2(tp_dcf), _round2(tp_mult)])
    return {
        "ticker": "NVDA", "method": "标准路 DCF",
        "valuation_date": price_date,
        "price": price, "price_date": price_date,
        "price_source": "Yahoo chart v8（2026-11-27 收盘）" if price_date == "2026-11-27" else "Yahoo chart v8",
        "beta": beta, "beta_crosscheck": beta_meta,
        "rf": rf, "erp": erp,
        "ke_raw": ke_raw, "ke_blume": ke_blume,
        "wacc_raw": wacc_raw, "wacc_blume": wacc_blume,
        "market_cap_m": mktcap_m, "debt_m": debt,
        "net_cash": NVDA["net_cash"],
        "shares_diluted_m": NVDA["shares_diluted_m"],
        "scenarios": scenarios,
        "reverse_dcf": {"g5_revenue": g5_imp, "fcf5_cagr_at_solution": fcf5_cagr,
                        "g28_only": g28_imp},
        "sensitivity": sens, "sensitivity_roic15": sens_roic15,
        "peers": {"forward_pe": peers_fwdpe, "median_forward_pe": med_fwdpe,
                  "ev_ebitda": peers_evebitda, "median_ev_ebitda": med_evebitda,
                  "note": "TSM 的 EV/EBITDA 在 Yahoo 上不可用（ADR 美元价与新台币财报币种口径不一致），不参与中位数"},
        "pe_history": {"year_end_price": NVDA["pe_hist_year_end_price"],
                       "pe_by_year": {k: (_round2(v) if v else None) for k, v in pe_hist.items()},
                       "median": _round2(pe_hist_med), "current_ttm": _round2(pe_now),
                       "note": ("FY2024 稀释股数用 EDGAR 原始 10-K 的 2,494 百万股（拆股前）×10 = 24,940 百万股；"
                                "试点报告写 25,070 百万股（与 FY2023 拆股后重述值相同），历史市盈率中位数因此为 51.5 倍"
                                "（试点 51.8 倍），历史口径目标价 770.69 美元/股（试点 774.71 美元/股）；"
                                "历史腿权重为零，不影响目标价。")},
        "target_price": {"dcf": _round2(tp_dcf), "multiple": _round2(tp_mult),
                         "evebitda_crosscheck": _round2(tp_evebitda),
                         "hist_crosscheck": _round2(tp_hist),
                         "eps_fy28e": _round2(eps28),
                         "single": _round2(tp_single), "range": tp_range,
                         "divergence_pct": div,
                         "rule": ("DCF 口径与倍数口径差 %.1f%%（以较小值为基数），%s 30%% 阈值，%s"
                                  % (div * 100 if div is not None else float("nan"),
                                     "≤" if (div is not None and div <= DIVERGENCE_THRESHOLD) else ">",
                                     "给单一目标价（DCF 与倍数各 50%，历史腿权重归零）"
                                     if (div is not None and div <= DIVERGENCE_THRESHOLD)
                                     else "只给区间、不给单点"))},
        "confidence": CONFIDENCE["NVDA"],
    }


def _ttm_value(fin, field):
    """TTM = 最近财年 − 一年前同期季度累计 + 最近季度累计（只用于 pe_now 的 TTM 净利润）。"""
    annual = fin.get("annual") or []
    quarterly = fin.get("quarterly") or []
    if not annual or len(quarterly) < 2:
        return None
    fy = annual[-1].get(field)
    q_prior, q_latest = quarterly[0].get(field), quarterly[1].get(field)
    if fy is None or q_prior is None or q_latest is None:
        return None
    return fy - q_prior + q_latest


def _bisect(func, target, lo, hi, iters=80):
    for _ in range(iters):
        mid = (lo + hi) / 2
        if func(mid) < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


# ---------------- MU ----------------

def _mu_dcf_fcf(fcf0, growths, wacc_v, gT=TERMINAL_G, roic_term=None, t0=None):
    t0 = MU["dcf"]["discount_years_first"] if t0 is None else t0
    fcfs = []
    f = fcf0
    for g in growths:
        f = f * (1 + g)
        fcfs.append(f)
    roic_term = wacc_v if roic_term is None else roic_term
    tv = fcfs[-1] * (1 - gT / roic_term) / (wacc_v - gT)
    pv = (sum(cf / ((1 + wacc_v) ** (t0 + i)) for i, cf in enumerate(fcfs))
          + tv / ((1 + wacc_v) ** (t0 + 9)))
    eq = pv + MU["net_cash"]["total"]
    return {"fcfs": fcfs, "tv": tv, "pv": pv, "eq": eq,
            "ps": eq / MU["shares_diluted_m"]}


def _cycle_stats(rows):
    """rows：年报行 list（已算好 margin 字段）。返回各口径的均值/中值。"""
    def vals(field):
        return [r[field] for r in rows if r.get(field) is not None]
    revs = vals("revenue")
    return {
        "gpm_mean": _mean(vals("gross_margin")), "gpm_med": median(vals("gross_margin")),
        "opm_mean": _mean(vals("operating_margin")), "opm_med": median(vals("operating_margin")),
        "netm_mean": _mean(vals("net_margin")), "netm_med": median(vals("net_margin")),
        "fcfm_mean": _mean([r["fcf"] / r["revenue"] for r in rows
                            if r.get("fcf") is not None and r.get("revenue")]),
        "fcfm_med": median([r["fcf"] / r["revenue"] for r in rows
                            if r.get("fcf") is not None and r.get("revenue")]),
        "rev_mean": _mean(revs), "rev_med": median(revs),
        "net_mean": _mean(vals("net_income")), "net_med": median(vals("net_income")),
        "fcf_mean": _mean(vals("fcf")), "fcf_med": median(vals("fcf")),
        "roe_mean": _mean([r["net_income"] / r["equity"] for r in rows
                           if r.get("net_income") is not None and r.get("equity")]),
        "roe_med": median([r["net_income"] / r["equity"] for r in rows
                           if r.get("net_income") is not None and r.get("equity")]),
    }


def _mean(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def compute_mu(price, price_date, beta, beta_monthly, beta_meta, rf, erp, mktcap_m,
               peers_live, fin, year_end_prices):
    """peers_live：{name: {"forward_pe","trail_pe","ev_ebitda","pb","roe","fetched"}}，
    live 取不到的字段已由 fetch_all 用上一期好值补齐（标 stale）。"""
    ke_raw = capm(rf["value"], erp["value"], beta["beta"])
    ke_blume = capm(rf["value"], erp["value"], blume_beta(beta["beta"]))
    ke_m5 = capm(rf["value"], erp["value"], beta_monthly["beta"]) if beta_monthly else None
    debt = MU["net_cash"]["debt_and_leases"]
    wacc_raw = wacc(mktcap_m, debt, ke_raw, MU["tax_norm"])
    wacc_blume = wacc(mktcap_m, debt, ke_blume, MU["tax_norm"])
    wacc_m5 = wacc(mktcap_m, debt, ke_m5, MU["tax_norm"]) if ke_m5 is not None else None
    wacc_by_kind = {"raw": wacc_raw, "blume": wacc_blume, "month5": wacc_m5}

    annual = fin["annual"]
    c5 = _cycle_stats(annual[-5:])
    c7 = _cycle_stats(annual[-7:])
    sh = MU["shares_diluted_m"]
    tax = MU["tax_norm"]
    norm_op_base = c5["opm_mean"] * c5["rev_med"]
    norm_eps_base = norm_op_base * (1 - tax) / sh
    norm_eps_7y = c7["opm_mean"] * c7["rev_med"] * (1 - tax) / sh
    norm_eps_mednet = c5["net_med"] / sh
    norm_eps_meannet = c5["net_mean"] / sh

    # DCF（辅助，正常化 FCF）
    fcf0_map = {"median_fcf": c5["fcf_med"],
                "mean_rate_x_mean_rev": c5["fcfm_mean"] * c5["rev_mean"],
                "mean_rate_x_median_rev": c5["fcfm_mean"] * c5["rev_med"]}
    scenarios = {}
    for name, s in MU["dcf"]["scenarios"].items():
        gs = fade(s["g1"], s["g2"])
        r = _mu_dcf_fcf(fcf0_map[s["fcf0"]], gs, wacc_by_kind[s["wacc"]])
        scenarios[name] = {"ps": _round2(r["ps"]), "ps_raw": r["ps"],
                           "ev": _round0(r["pv"]), "eq": _round0(r["eq"]), "tv": _round0(r["tv"]),
                           "fcf0": fcf0_map[s["fcf0"]], "wacc": wacc_by_kind[s["wacc"]],
                           "growths": [round(g, 4) for g in gs],
                           "fcfs": [_round0(x) for x in r["fcfs"]]}
    base = scenarios["base"]

    # 反向 DCF：只动正常化 FCF0
    def value_with_fcf0(fcf0):
        return _mu_dcf_fcf(fcf0, fade(0.08, 0.06), wacc_raw)["ps"]
    fcf0_implied = _bisect(value_with_fcf0, price, 0.0, 200000.0, iters=100)
    eps_implied = price / MU["pe_target"]
    opm_implied_medrev = (eps_implied * sh / (1 - tax)) / c5["rev_med"]
    opm_implied_currev = (eps_implied * sh / (1 - tax)) / annual[-1]["revenue"]

    # 敏感性（WACC × g；终值 ROIC = WACC 时 g 无价值效应，另算 ROIC 固定 15% 对照）
    base_growths = fade(0.08, 0.06)
    sens = {}
    for w in [0.11, 0.12, round(wacc_raw, 3), 0.15, 0.16]:
        sens[str(w)] = {str(g): _round2(_mu_dcf_fcf(c5["fcf_med"], base_growths, w, gT=g)["ps"])
                        for g in [0.015, 0.025, 0.035]}
    sens_roic15 = {str(wacc_raw): {str(g): _round2(_mu_dcf_fcf(
        c5["fcf_med"], base_growths, wacc_raw, gT=g, roic_term=TERMINAL_ROIC_FIXED)["ps"])
        for g in [0.015, 0.025, 0.035]}}

    # 同业倍数（中位数；三星/海力士 trailing PE 取不到，不参与）。
    # 注意：中位数只算 5 家同业（Samsung/Hynix/WDC/STX/SNDK），不含 MU 自身。
    peer_names = ("Samsung", "Hynix", "WDC", "STX", "SNDK")

    def _peer_vals(field):
        return [peers_live[n][field] for n in peer_names
                if isinstance(peers_live.get(n), dict)
                and peers_live[n].get(field) is not None]
    med_fwdpe = median(_peer_vals("forward_pe"))
    med_fwdpe_core3 = median([peers_live[n]["forward_pe"] for n in ("Samsung", "Hynix", "WDC")
                              if peers_live.get(n, {}).get("forward_pe") is not None])
    med_trailpe = median(_peer_vals("trail_pe"))
    med_evebitda = median(_peer_vals("ev_ebitda"))
    med_pb = median(_peer_vals("pb"))

    # 自身历史市盈率（财年年末收盘价 ÷ 当财年稀释 EPS；剔除 EPS 为负与 PE > 100 的失真值）
    annual_by_end = {r["fiscal_year_end"]: r for r in annual}
    pe_hist = {}
    for end, px in sorted(MU["pe_hist_year_end_price"].items()):
        row = annual_by_end.get(end)
        if row is None or row["net_income"] is None or row["shares_diluted"] is None:
            pe_hist[end] = None
            continue
        eps = row["net_income"] / row["shares_diluted"]
        pe_hist[end] = px / eps if eps else None
    pe_usable = [v for v in pe_hist.values() if v is not None and 0 < v <= 100]
    pe_hist_med = median(pe_usable)

    # P/B ~ ROE 回归交叉验证（4 家存储同业，STX 剔除：纯 HDD 离群值）
    reg_names = ["Samsung", "Hynix", "WDC", "SNDK"]
    xs = [peers_live[n]["roe"] for n in reg_names
          if peers_live.get(n, {}).get("roe") is not None]
    ys = [peers_live[n]["pb"] for n in reg_names
          if peers_live.get(n, {}).get("roe") is not None
          and peers_live.get(n, {}).get("pb") is not None]
    pb_reg = None
    if len(xs) == len(ys) and len(xs) >= 3:
        coef, r2 = _ols_1var(xs, ys)
        bvps = annual[-1]["equity"] / MU["shares_outstanding_m"] if annual[-1].get("equity") else None
        roe_peak = peers_live.get("MU", {}).get("roe")
        pb_reg = {"coef": [round(c, 4) for c in coef], "r2": round(r2, 4),
                  "roe_norm": c5["roe_mean"], "roe_peak": roe_peak,
                  "pb_pred_norm": coef[0] + coef[1] * c5["roe_mean"] if c5["roe_mean"] is not None else None,
                  "pb_pred_peak": (coef[0] + coef[1] * roe_peak) if roe_peak is not None else None,
                  "bvps": bvps,
                  "value_norm": ((coef[0] + coef[1] * c5["roe_mean"]) * bvps
                                 if (c5["roe_mean"] is not None and bvps) else None),
                  "value_peak": ((coef[0] + coef[1] * roe_peak) * bvps
                                 if (roe_peak is not None and bvps) else None)}

    mult_base = norm_eps_base * MU["pe_target"]
    mult_pes = norm_eps_7y * MU["pe_low"]
    mult_opt = norm_eps_mednet * MU["pe_high"]
    hist_leg = norm_eps_base * pe_hist_med if pe_hist_med else None
    da_vals = [r["depreciation_amortization"] for r in annual[-5:]
               if r.get("depreciation_amortization") is not None]
    da_med = median(da_vals) if len(da_vals) == 5 else MU["da_median_last_good"]
    ebitda_norm = norm_op_base + da_med
    tp_dcf = base["ps_raw"] * (1 + ke_raw) - MU["dividend_annual"]
    tp_mult = mult_base * (1 + ke_raw) - MU["dividend_annual"]
    tp_hist = hist_leg * (1 + ke_raw) - MU["dividend_annual"] if hist_leg else None
    tp_evebitda = (((ebitda_norm * med_evebitda + MU["net_cash"]["total"]) / sh)
                   * (1 + ke_raw) - MU["dividend_annual"]) if med_evebitda else None
    div = divergence_pct(tp_dcf, tp_mult)
    if div is not None and div <= DIVERGENCE_THRESHOLD:
        tp_single = 0.4 * tp_dcf + 0.4 * tp_mult + 0.2 * tp_hist
        tp_range = None
    else:
        tp_single = None
        tp_range = sorted([_round2(tp_dcf), _round2(tp_mult)])
    return {
        "ticker": "MU", "method": "强周期路：正常化 EPS × PE（主法），DCF 辅助",
        "valuation_date": price_date,
        "price": price, "price_date": price_date,
        "beta": beta, "beta_monthly_5y": beta_monthly, "beta_crosscheck": beta_meta,
        "rf": rf, "erp": erp,
        "ke_raw": ke_raw, "ke_blume": ke_blume, "ke_month5": ke_m5,
        "wacc_raw": wacc_raw, "wacc_blume": wacc_blume, "wacc_month5": wacc_m5,
        "market_cap_m": mktcap_m, "debt_m": debt,
        "net_cash": MU["net_cash"],
        "shares_diluted_m": sh, "shares_outstanding_m": MU["shares_outstanding_m"],
        "cycle5": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in c5.items()},
        "cycle7": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in c7.items()},
        "normalized_eps": {"base": _round2(norm_eps_base), "eps_7y": _round2(norm_eps_7y),
                           "eps_median_net": _round2(norm_eps_mednet),
                           "eps_mean_net": _round2(norm_eps_meannet),
                           "note": "基础 = 周期均值营业利润率 × 周期中值营收 × (1 − 15%) ÷ 稀释股数；"
                                   "均值净利润口径 17.00 美元/股被 FY2026 峰值主导，不采用"},
        "multiple": {"base": _round2(mult_base), "pessimistic": _round2(mult_pes),
                     "optimistic": _round2(mult_opt), "hist_leg": _round2(hist_leg),
                     "pe_target": MU["pe_target"], "pe_range": [MU["pe_low"], MU["pe_high"]]},
        "scenarios_dcf": scenarios,
        "reverse_dcf": {"fcf0_implied": _round0(fcf0_implied),
                        "eps_implied": _round2(eps_implied),
                        "opm_implied_median_rev": opm_implied_medrev,
                        "opm_implied_current_rev": opm_implied_currev},
        "sensitivity": sens, "sensitivity_roic15": sens_roic15,
        "peers": {"forward_pe_median": med_fwdpe, "forward_pe_core3_median": med_fwdpe_core3,
                  "trailing_pe_median": med_trailpe, "ev_ebitda_median": med_evebitda,
                  "pb_median": med_pb,
                  "note": "同业前瞻市盈率中位数是峰值盈利下的倍数，不可直接乘正常化 EPS（会把周期数两次），只作峰值证据"},
        "pe_history": {"pe_by_year": {k: (_round2(v) if v else None) for k, v in pe_hist.items()},
                       "median_usable": _round2(pe_hist_med)},
        "pb_roe_regression": pb_reg,
        "target_price": {"dcf": _round2(tp_dcf), "multiple": _round2(tp_mult),
                         "hist": _round2(tp_hist), "evebitda_crosscheck": _round2(tp_evebitda),
                         "ebitda_norm": _round0(ebitda_norm), "da_median": da_med,
                         "single": _round2(tp_single), "range": tp_range,
                         "divergence_pct": div,
                         "rule": ("DCF 口径与倍数口径差 %.1f%%（以较小值为基数），%s 30%% 阈值，%s"
                                  % (div * 100 if div is not None else float("nan"),
                                     "≤" if (div is not None and div <= DIVERGENCE_THRESHOLD) else ">",
                                     "给单一目标价（DCF 40% + 倍数 40% + 历史 20%）"
                                     if (div is not None and div <= DIVERGENCE_THRESHOLD)
                                     else "只给区间、不给单点"))},
        "confidence": CONFIDENCE["MU"],
    }


def _ols_1var(xs, ys):
    """一元 OLS：y = a + b*x。返回 ([a, b], R²)。"""
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    b = sxy / sxx if sxx else 0.0
    a = my - b * mx
    yhat = [a + b * x for x in xs]
    ss_res = sum((y - yh) ** 2 for y, yh in zip(ys, yhat))
    ss_tot = sum((y - my) ** 2 for y in ys)
    r2 = 1 - ss_res / ss_tot if ss_tot else 0.0
    return [a, b], r2


# ---------------- INTC ----------------

def _intc_dcf(growths, margins, wacc_v, capex_pct_path, gT=TERMINAL_G, roic_term=None, t0=None):
    fy26 = INTC["fy26e"]
    tax = INTC["tax_rate"]
    t0 = INTC["dcf"]["discount_years_first"] if t0 is None else t0
    rev = fy26["revenue"]
    revs, nopats, fcfs = [], [], []
    da = INTC["dcf"]["da_first_year"]
    for i, (g, m) in enumerate(zip(growths, margins)):
        prev = rev
        rev = rev * (1 + g)
        revs.append(rev)
        nopat = rev * m * (1 - tax)
        nopats.append(nopat)
        capex = rev * capex_pct_path[i]
        dwc = (rev - prev) * INTC["dcf"]["wc_pct_revenue_increase"]
        fcfs.append(nopat + da - capex - dwc)
        da = da * (1 + INTC["dcf"]["da_growth"])
    roic_term = wacc_v if roic_term is None else roic_term
    tv = nopats[-1] * (1 - gT / roic_term) / (wacc_v - gT)
    pv = (sum(f / ((1 + wacc_v) ** (t0 + i)) for i, f in enumerate(fcfs))
          + tv / ((1 + wacc_v) ** (t0 + 9)))
    # DCF 预测合并口径现金流（含 Mobileye 与 SCIP 全额），权益桥扣减全部非控制权益。
    eq = pv + INTC["net_cash"]["total"] - INTC["nci_total"]
    return {"revs": revs, "nopats": nopats, "fcfs": fcfs, "tv": tv, "pv": pv,
            "eq": eq, "ps": eq / INTC["shares_m"]}


def _intc_sotp(prod_evs, p_ifs, ifs_success_ev, wacc_v):
    sotp = INTC["sotp"]
    corp_pv = sotp["corp_recurring_annual"] / wacc_v
    all_other = (sotp["mbly_mcap"] * sotp["mbly_intel_pct"] + sotp["altera_book"])
    ev = prod_evs + p_ifs * ifs_success_ev + all_other - corp_pv
    eq = ev + INTC["net_cash"]["total"] - INTC["nci_scip_ims"]
    return {"prod_ev": prod_evs, "ifs_ev": p_ifs * ifs_success_ev, "all_other": all_other,
            "corp_pv": corp_pv, "ev": ev, "eq": eq, "ps": eq / INTC["shares_m"]}


def compute_intc(price, price_date, beta, beta_meta, rf, erp, mktcap_m,
                 gfs_evs, fin):
    ke_raw = capm(rf["value"], erp["value"], beta["beta"])
    ke_blume = capm(rf["value"], erp["value"], blume_beta(beta["beta"]))
    debt = INTC["net_cash"]["debt"]
    wacc_v = wacc(mktcap_m, debt, ke_raw, INTC["tax_rate"])
    wacc_blume = wacc(mktcap_m, debt, ke_blume, INTC["tax_rate"])
    seg = INTC["segments_ttm"]
    prod_rev = seg["Products"]["revenue"]
    ifs_success_ev = seg["IFS"]["revenue"] * gfs_evs

    sotp_scen = {}
    for name in ("optimistic", "base", "pessimistic"):
        s = _intc_sotp(prod_rev * INTC["sotp"]["design_evs"][name],
                       INTC["sotp"]["ifs_success_prob"][name], ifs_success_ev, wacc_v)
        sotp_scen[name] = {k: (_round2(v) if k == "ps" else _round0(v)) for k, v in s.items()}
    sotp_base = sotp_scen["base"]

    # 地板交叉：合并 EV/Sales 4.0 倍（TTM 合并收入）；有形账面价值 1.0 倍
    ttm_rev = _ttm_value(fin, "revenue")
    evs_floor_ev = ttm_rev * INTC["sotp"]["evs_floor_multiple"] if ttm_rev else None
    evs_floor_eq = (evs_floor_ev + INTC["net_cash"]["total"] - INTC["nci_total"]) if evs_floor_ev else None
    evs_floor_ps = evs_floor_eq / INTC["shares_m"] if evs_floor_eq else None
    pb_floor_ps = INTC["tangible_book_value"] / INTC["shares_m"]
    book_ps = INTC["equity"] / INTC["shares_m"]

    # DCF（只当情景）
    fy26 = INTC["fy26e"]
    base_opm = fy26["operating_income"] / fy26["revenue"]
    scenarios = {}
    for name, s in INTC["dcf"]["scenarios"].items():
        gs = fade(s["g1"], s["g2"])
        ms = margin_path(s["margin_norm"], base_opm)
        r = _intc_dcf(gs, ms, wacc_v, s["capex_pct"])
        scenarios[name] = {"ps": _round2(r["ps"]), "ps_raw": r["ps"],
                           "ev": _round0(r["pv"]), "eq": _round0(r["eq"]), "tv": _round0(r["tv"]),
                           "wacc": wacc_v,
                           "growths": [round(g, 4) for g in gs],
                           "margins": [round(m, 4) for m in ms],
                           "revs": [_round0(x) for x in r["revs"]],
                           "nopats": [_round0(x) for x in r["nopats"]],
                           "fcfs": [_round0(x) for x in r["fcfs"]]}
    base = scenarios["base"]

    # 反向 SOTP：现价隐含的分部倍数与代工成功概率
    ev_now = mktcap_m - INTC["net_cash"]["total"] + INTC["nci_total"]
    corp_pv = INTC["sotp"]["corp_recurring_annual"] / wacc_v
    all_other = (INTC["sotp"]["mbly_mcap"] * INTC["sotp"]["mbly_intel_pct"]
                 + INTC["sotp"]["altera_book"])
    implied_prod_plus_ifs = ev_now - all_other + corp_pv
    imp_ifs_ev_at_prod45 = implied_prod_plus_ifs - prod_rev * 4.5
    imp_p_ifs = imp_ifs_ev_at_prod45 / ifs_success_ev if ifs_success_ev else None
    imp_prod_evs_at_p30 = ((implied_prod_plus_ifs - 0.30 * ifs_success_ev) / prod_rev
                           if prod_rev else None)
    imp_prod_evs_at_success = ((implied_prod_plus_ifs - ifs_success_ev) / prod_rev
                               if prod_rev else None)

    # 反向 DCF：基础利润率路径与 WACC 不变，FY2027–FY2031 收入恒定增速求解现价
    def value_with_g5(g5, wacc_x=None):
        wacc_x = wacc_v if wacc_x is None else wacc_x
        gs = [g5] * 5
        step = (g5 - TERMINAL_G) / 5
        for i in range(5):
            gs.append(g5 - step * (i + 1))
        gs[-1] = TERMINAL_G
        return _intc_dcf(gs, margin_path(0.15, base_opm), wacc_x,
                         INTC["dcf"]["scenarios"]["base"]["capex_pct"])["ps"]
    g5_imp = _bisect(value_with_g5, price, -0.20, 0.60, iters=100)
    gs_imp = [g5_imp] * 5
    step = (g5_imp - TERMINAL_G) / 5
    for i in range(5):
        gs_imp.append(g5_imp - step * (i + 1))
    gs_imp[-1] = TERMINAL_G
    r_imp = _intc_dcf(gs_imp, margin_path(0.15, base_opm), wacc_v,
                      INTC["dcf"]["scenarios"]["base"]["capex_pct"])
    fcf5_cagr = None
    if fy26["fcf"] > 0 and r_imp["fcfs"][4] > 0:
        fcf5_cagr = (r_imp["fcfs"][4] / fy26["fcf"]) ** (1 / 5) - 1

    # 敏感性（基础 DCF，WACC × g；终值 ROIC = WACC 时 g 无价值效应，另算 ROIC 固定 15% 对照）
    sens = {}
    for w in [0.09, 0.10, round(wacc_v, 4), 0.12, 0.13, 0.14]:
        sens[str(w)] = {str(g): _round2(_intc_dcf(
            base["growths"], base["margins"], w, INTC["dcf"]["scenarios"]["base"]["capex_pct"],
            gT=g)["ps"]) for g in [0.015, 0.025, 0.035]}
    sens_roic15 = {str(wacc_v): {str(g): _round2(_intc_dcf(
        base["growths"], base["margins"], wacc_v,
        INTC["dcf"]["scenarios"]["base"]["capex_pct"], gT=g,
        roic_term=TERMINAL_ROIC_FIXED)["ps"]) for g in [0.015, 0.025, 0.035]}}

    tp_sotp = sotp_base["ps"] * (1 + ke_raw) - INTC["dividend_annual"]
    tp_evsfloor = evs_floor_ps * (1 + ke_raw) if evs_floor_ps else None
    tp_pbfloor = pb_floor_ps * (1 + ke_raw)
    tp_sotp_opt = sotp_scen["optimistic"]["ps"] * (1 + ke_raw)
    tp_sotp_pes = sotp_scen["pessimistic"]["ps"] * (1 + ke_raw)
    div = divergence_pct(tp_sotp, tp_evsfloor)
    if div is not None and div <= DIVERGENCE_THRESHOLD:
        tp_single = (INTC["target_weights"]["sotp"] * tp_sotp
                     + INTC["target_weights"]["evs_floor"] * tp_evsfloor)
        tp_range = None
    else:
        tp_single = None
        tp_range = sorted([_round2(tp_sotp), _round2(tp_evsfloor)])
    return {
        "ticker": "INTC", "method": "亏损路：SOTP（主法），DCF 只当情景",
        "valuation_date": price_date,
        "price": price, "price_date": price_date,
        "beta": beta, "beta_crosscheck": beta_meta,
        "rf": rf, "erp": erp,
        "ke_raw": ke_raw, "ke_blume": ke_blume,
        "wacc": wacc_v, "wacc_blume": wacc_blume,
        "market_cap_m": mktcap_m, "debt_m": debt,
        "net_cash": INTC["net_cash"],
        "nci_total": INTC["nci_total"], "nci_scip_ims": INTC["nci_scip_ims"],
        "shares_m": INTC["shares_m"],
        "segments_ttm": seg, "segments_as_of": INTC["segments_as_of"],
        "segments_source": INTC["segments_source"],
        "ttm_revenue": ttm_rev,
        "sotp": sotp_scen,
        "ifs_success_ev": ifs_success_ev, "gfs_ev_sales": gfs_evs,
        "floors": {"ev_sales": {"multiple": INTC["sotp"]["evs_floor_multiple"],
                                "ev": _round0(evs_floor_ev), "eq": _round0(evs_floor_eq),
                                "ps": _round2(evs_floor_ps)},
                   "tangible_book": {"ps": _round2(pb_floor_ps), "book_ps": _round2(book_ps)}},
        "scenarios_dcf": scenarios,
        "reverse_sotp": {"ev_now": _round0(ev_now),
                         "implied_prod_plus_ifs": _round0(implied_prod_plus_ifs),
                         "implied_ifs_ev_at_design_4_5x": _round0(imp_ifs_ev_at_prod45),
                         "implied_ifs_success_prob": imp_p_ifs,
                         "implied_design_ev_sales_at_p30": imp_prod_evs_at_p30,
                         "implied_design_ev_sales_at_success": imp_prod_evs_at_success},
        "reverse_dcf": {"g5_revenue": g5_imp, "fcf5_cagr_at_solution": fcf5_cagr},
        "sensitivity": sens, "sensitivity_roic15": sens_roic15,
        "target_price": {"sotp": _round2(tp_sotp), "sotp_optimistic": _round2(tp_sotp_opt),
                         "sotp_pessimistic": _round2(tp_sotp_pes),
                         "evs_floor": _round2(tp_evsfloor), "pb_floor": _round2(tp_pbfloor),
                         "single": _round2(tp_single), "range": tp_range,
                         "divergence_pct": div,
                         "rule": ("SOTP 口径与 EV/Sales 地板口径差 %.1f%%（以较小值为基数），%s 30%% 阈值，%s"
                                  % (div * 100 if div is not None else float("nan"),
                                     "≤" if (div is not None and div <= DIVERGENCE_THRESHOLD) else ">",
                                     "按 SOTP 70% + EV/Sales 地板 30% 加权（有形账面价值地板为下限，不参与加权）"
                                     if (div is not None and div <= DIVERGENCE_THRESHOLD)
                                     else "只给区间、不给单点"))},
        "confidence": CONFIDENCE["INTC"],
        "notes": ("托管股份衍生负债 13,705 百万美元（2026-09-26）基础处理是不当作债务扣除"
                  "（托管股份已计入股数 5,315 百万股）；反向处理低 2.58 美元/股。"
                  "132 百万股未释放托管股份按现价计约 7,577 百万美元，与负债账面值差额约 6,128 百万美元未解。"),
    }
