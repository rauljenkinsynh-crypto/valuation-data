# -*- coding: utf-8 -*-
"""估值引擎：七只试点模型的纯标准库移植（不用 numpy）。

- NVDA：标准路 DCF（三情景 + 反向 DCF + 目标价），移植自 scripts/nvda_model_v2.py。
- MU：强周期路，主法 = 正常化 EPS × 周期中值 PE，DCF 只作辅助，移植自 scripts/mu_model.py。
- INTC：亏损路，主法 = SOTP，DCF 只当情景，移植自 scripts/intc_model.py。
- HOOD：标准路 DCF，移植自 hidden_files/scripts/hood_model.py。
- SNDK：周期路，主法 = 正常化 EPS × 周期中值 PE，DCF 只作辅助，移植自 hidden_files/scripts/sndk_model.py。
- SPCX：亏损路，主法 = SOTP，DCF 只当情景，移植自 hidden_files/scripts/spcx_model.py。
- XE：亏损路变体，主法 = EV/Sales 交叉 + 有形账面地板，SOTP 不适用，DCF 只当情景，
  移植自 hidden_files/scripts/xe_model.py。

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
                         DIVERGENCE_THRESHOLD, HOOD, INTC, MU, NVDA, SNDK,
                         SPCX, TERMINAL_G, TERMINAL_ROIC_FIXED, XE)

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


def _beta_estimated(beta):
    """该 beta 是不是回退/估算口径（market.fetch_beta 的 estimated 标志）。

    用回退/估算 beta 算出的 WACC 也要标估算：各 compute_* 在输出里记
    wacc_estimated（MU/SNDK 的月 beta 腿另记 wacc_month5_estimated /
    wacc_month_estimated）。beta 为 None 或无标志时按实测计（False）。
    """
    return bool(isinstance(beta, dict) and beta.get("estimated"))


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
        "wacc_estimated": _beta_estimated(beta),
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
        "wacc_estimated": _beta_estimated(beta),
        "wacc_month5_estimated": _beta_estimated(beta_monthly),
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
        "wacc_estimated": _beta_estimated(beta),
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


def _bisect_bounded(func, target, lo, hi, iters=80):
    """二分求解；解不在 [lo, hi] 内时返回 None。

    HOOD 只动 FY2027 单年增速时无内点解（即使 FY2027 收入翻倍，价值也只有 44.20 美元/股，
    仍低于现价）：此时 func(hi) <= target，直接返回 None，不硬凑一个边界值。
    """
    if func(lo) >= target or func(hi) <= target:
        return None
    for _ in range(iters):
        mid = (lo + hi) / 2
        if func(mid) < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


def _fcf_dcf(fcf0, growths, wacc_v, net_cash, shares, t0, gT=TERMINAL_G, roic_term=None):
    """正常化 FCF 口径的通用 DCF（SNDK 用；MU 的 _mu_dcf_fcf 保持原样不动）。"""
    fcfs = []
    f = fcf0
    for g in growths:
        f = f * (1 + g)
        fcfs.append(f)
    roic_term = wacc_v if roic_term is None else roic_term
    tv = fcfs[-1] * (1 - gT / roic_term) / (wacc_v - gT)
    pv = (sum(cf / ((1 + wacc_v) ** (t0 + i)) for i, cf in enumerate(fcfs))
          + tv / ((1 + wacc_v) ** (t0 + 9)))
    eq = pv + net_cash
    return {"fcfs": fcfs, "tv": tv, "pv": pv, "eq": eq, "ps": eq / shares}


# ---------------- HOOD ----------------

def _hood_dcf(growths, margins, wacc_v, gT=TERMINAL_G, roic_term=None, t0=None):
    # 与 _nvda_dcf 同构，HOOD 特有的口径差异见模块注释与 assumptions.py：
    # 自由现金流 = NOPAT − 再投资（收入/资本比 4.0），不用 OCF − 资本开支；
    # 净现金不含隔离的客户现金 13,443 百万美元。
    fy26 = HOOD["fy26e"]
    tax = HOOD["tax_rate"]
    sc = HOOD["sales_capital_ratio"]
    t0 = HOOD["discount_years_first"] if t0 is None else t0
    rev = fy26["revenue"]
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
    eq = pv + HOOD["net_cash"]["total"]
    return {"revs": revs, "nopats": nopats, "fcfs": fcfs, "tv": tv, "pv": pv,
            "eq": eq, "ps": eq / HOOD["shares_diluted_m"]}


def compute_hood(price, price_date, beta, beta_meta, rf, erp, mktcap_m,
                 peers_fwdpe, fin, year_end_prices, trailing_eps=None):
    """peers_fwdpe：{symbol: 前瞻市盈率或 None}（已取 live 或上一期好值）。

    fin：financials.json 里的 HOOD 记录（annual + quarterly）。
    year_end_prices：{fiscal_year_end: {"price", "trade_date"} 或 None}。
    trailing_eps：Yahoo trailing EPS（用于当前 TTM 市盈率；试点用 TTM 归属净利润 ÷
    稀释股数 911 百万股 = 2.18 美元/股，Yahoo trailing EPS 2.24 美元/股，两者原样并列，不调和）。
    """
    ke_raw = capm(rf["value"], erp["value"], beta["beta"])
    ke_blume = capm(rf["value"], erp["value"], blume_beta(beta["beta"]))
    debt = HOOD["net_cash"]["debt"]
    wacc_raw = wacc(mktcap_m, debt, ke_raw, HOOD["tax_rate"])
    wacc_blume = wacc(mktcap_m, debt, ke_blume, HOOD["tax_rate"])
    wacc_by_kind = {"raw": wacc_raw, "blume": wacc_blume}
    fy26 = HOOD["fy26e"]
    base_opm = fy26["operating_income"] / fy26["revenue"]

    scenarios = {}
    for name, s in HOOD["scenarios"].items():
        gs = fade(s["g1"], s["g2"])
        ms = margin_path(s["margin_norm"], base_opm)
        r = _hood_dcf(gs, ms, wacc_by_kind[s["wacc"]])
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

    # 反向 DCF：5 年恒定收入增速 / 只动 FY2027 单年增速（后者无内点解时为 None）
    def value_with_g5(g5, wacc_v=None):
        wacc_v = wacc_raw if wacc_v is None else wacc_v
        gs = [g5] * 5
        step = (g5 - TERMINAL_G) / 5
        for i in range(5):
            gs.append(g5 - step * (i + 1))
        gs[-1] = TERMINAL_G
        return _hood_dcf(gs, margin_path(0.40, base_opm), wacc_v)["ps"]

    def value_with_g27(g27, wacc_v=None):
        wacc_v = wacc_raw if wacc_v is None else wacc_v
        gs = [g27, 0.15]
        step = (0.15 - TERMINAL_G) / 8
        for i in range(8):
            gs.append(0.15 - step * (i + 1))
        gs[-1] = TERMINAL_G
        return _hood_dcf(gs, margin_path(0.40, base_opm), wacc_v)["ps"]

    g5_imp = _bisect_bounded(value_with_g5, price, 0.0, 1.0)
    fcf5_cagr = None
    if g5_imp is not None:
        gs_imp = [g5_imp] * 5
        step = (g5_imp - TERMINAL_G) / 5
        for i in range(5):
            gs_imp.append(g5_imp - step * (i + 1))
        gs_imp[-1] = TERMINAL_G
        r_imp = _hood_dcf(gs_imp, margin_path(0.40, base_opm), wacc_raw)
        fcf5_cagr = (r_imp["fcfs"][4] / fy26["fcf"]) ** (1 / 5) - 1
    g27_imp = _bisect_bounded(value_with_g27, price, 0.0, 1.0)

    # 敏感性：WACC × g（终值 ROIC = WACC 时 g 无价值效应；另算 ROIC 固定 15% 对照）
    wacc_centre = round(wacc_raw, 4)
    sens, sens_roic15 = {}, {}
    for w in [0.12, 0.13, wacc_centre, 0.14, 0.15, 0.16]:
        sens[str(w)] = {str(g): _round2(_hood_dcf(base["growths"], base["margins"], w, gT=g)["ps"])
                        for g in [0.015, 0.025, 0.035]}
        sens_roic15[str(w)] = {str(g): _round2(_hood_dcf(
            base["growths"], base["margins"], w, gT=g, roic_term=TERMINAL_ROIC_FIXED)["ps"])
            for g in [0.015, 0.025, 0.035]}

    # 同业倍数（前瞻市盈率取 2 位小数后求中位数，与试点报告口径一致）
    fwdpe_vals = [round(v, 2) for v in peers_fwdpe.values() if v is not None]
    med_fwdpe = median(fwdpe_vals)
    eps27 = base["nopats"][0] * HOOD["nopat_to_net_factor"] / HOOD["shares_diluted_m"]
    tp_dcf = base["ps_raw"] * (1 + ke_raw) - HOOD["dividend_annual"]
    tp_mult = eps27 * med_fwdpe if med_fwdpe else None

    # 自身 5 年年末 trailing 市盈率（财年年末收盘价 ÷ 当财年稀释 EPS；EPS 为负的年份剔除）
    pe_hist = {}
    annual_by_end = {r["fiscal_year_end"]: r for r in fin["annual"]}
    for end, px in sorted(HOOD["pe_hist_year_end_price"].items()):
        row = annual_by_end.get(end)
        if row is None or row["net_income"] is None or row["shares_diluted"] is None:
            pe_hist[end] = None
            continue
        eps = row["net_income"] / row["shares_diluted"]
        pe_hist[end] = px / eps if eps and eps > 0 else None
    pe_hist_med = median([v for v in pe_hist.values() if v is not None])
    pe_now = (price / trailing_eps) if trailing_eps else None
    tp_hist = eps27 * pe_hist_med if pe_hist_med else None

    div = divergence_pct(tp_dcf, tp_mult)
    if div is not None and div <= DIVERGENCE_THRESHOLD:
        tp_single = (HOOD["target_weights"]["dcf"] * tp_dcf
                     + HOOD["target_weights"]["multiple"] * tp_mult)
        tp_range = None
    else:
        tp_single = None
        tp_range = sorted([_round2(tp_dcf), _round2(tp_mult)])
    return {
        "ticker": "HOOD", "method": "标准路 DCF",
        "valuation_date": price_date,
        "price": price, "price_date": price_date,
        "price_source": "Yahoo chart v8（2026-11-27 收盘）" if price_date == "2026-11-27" else "Yahoo chart v8",
        "beta": beta, "beta_crosscheck": beta_meta,
        "rf": rf, "erp": erp,
        "ke_raw": ke_raw, "ke_blume": ke_blume,
        "wacc_raw": wacc_raw, "wacc_blume": wacc_blume,
        "wacc_estimated": _beta_estimated(beta),
        "market_cap_m": mktcap_m, "debt_m": debt,
        "net_cash": HOOD["net_cash"],
        "shares_diluted_m": HOOD["shares_diluted_m"],
        "shares_outstanding_m": HOOD["shares_outstanding_m"],
        "scenarios": scenarios,
        "reverse_dcf": {"g5_revenue": g5_imp, "fcf5_cagr_at_solution": fcf5_cagr,
                        "g27_only": g27_imp},
        "sensitivity": sens, "sensitivity_roic15": sens_roic15,
        "peers": {"forward_pe": peers_fwdpe, "median_forward_pe": med_fwdpe,
                  "median_ev_ebitda": None,
                  "note": ("同业 EV/EBITDA 在 Yahoo 上基本缺失（6 家同业中只有 COIN 有值 97.26 倍），"
                           "中位数无法形成，EV/EBITDA 交叉检验做不了，不编数；"
                           "同业前瞻市盈率对营收增速与净利润率的 OLS 回归跑不通（样本 6 个、系数符号与经济直觉相反），"
                           "改用中位数作备用")},
        "pe_history": {"year_end_price": HOOD["pe_hist_year_end_price"],
                       "pe_by_year": {k: (_round2(v) if v else None) for k, v in pe_hist.items()},
                       "median": _round2(pe_hist_med), "current_ttm": _round2(pe_now),
                       "note": ("可用年末市盈率只有 2 个观测值（FY2024 23.9 倍、FY2025 55.2 倍），"
                                "历史口径不可信（权重归零）；Yahoo trailing EPS 2.24 美元对应的股数约 886 百万股，"
                                "与本报告的 Q3 稀释股数 911 百万股不同，两个数字原样并列，不自行调和。")},
        "target_price": {"dcf": _round2(tp_dcf), "multiple": _round2(tp_mult),
                         "hist_crosscheck": _round2(tp_hist),
                         "eps_fy27e": _round2(eps27),
                         "single": _round2(tp_single), "range": tp_range,
                         "divergence_pct": div,
                         "rule": ("DCF 口径与倍数口径差 %.1f%%（以较小值为基数），%s 30%% 阈值，%s"
                                  % (div * 100 if div is not None else float("nan"),
                                     "≤" if (div is not None and div <= DIVERGENCE_THRESHOLD) else ">",
                                     "给单一目标价（DCF 与倍数各 50%，历史腿权重归零）"
                                     if (div is not None and div <= DIVERGENCE_THRESHOLD)
                                     else "只给区间、不给单点"))},
        "confidence": CONFIDENCE["HOOD"],
        "notes": ("毛利与营业利润标签在 companyfacts 里不存在：毛利记 null，营业利润 = 总净营收 − 营业费用总额（推算值）；"
                  "OCF 口径自由现金流对券商不可用，DCF 一律用 NOPAT − 再投资；"
                  "净现金 3,169 百万美元不含隔离的客户现金及证券 13,443 百万美元（2026-09-30）。"),
    }


# ---------------- SNDK ----------------

def compute_sndk(price, price_date, beta, beta_monthly, beta_meta, rf, erp, mktcap_m,
                 peers_live, fin, year_end_prices):
    """周期路，主法 = 正常化 EPS × 周期中值 PE，DCF 只作辅助（与 compute_mu 同构，周期为 4 年）。

    peers_live：{name: {"forward_pe","trail_pe","ev_ebitda","pb","roe","fetched"}}，
    live 取不到的字段已由 fetch_all 用上一期好值补齐（标 stale）。
    beta_monthly：月贝塔 dict（SNDK 只有 21 个月价格历史，月贝塔 5.28 不稳定，只用于悲观情景 WACC）。
    fin：financials.json 里的 SNDK 记录（annual 只有 FY2023–FY2026 四年，拆股后口径股数）。
    """
    ke_raw = capm(rf["value"], erp["value"], beta["beta"])
    ke_blume = capm(rf["value"], erp["value"], blume_beta(beta["beta"]))
    ke_m = capm(rf["value"], erp["value"], beta_monthly["beta"]) if beta_monthly else None
    debt = SNDK["net_cash"]["debt"]
    wacc_raw = wacc(mktcap_m, debt, ke_raw, SNDK["tax_norm"])
    wacc_blume = wacc(mktcap_m, debt, ke_blume, SNDK["tax_norm"])
    wacc_m = wacc(mktcap_m, debt, ke_m, SNDK["tax_norm"]) if ke_m is not None else None
    wacc_by_kind = {"raw": wacc_raw, "blume": wacc_blume, "month": wacc_m}

    annual = fin["annual"]
    c4 = _cycle_stats(annual[-4:])
    c7 = None  # 只有 4 年历史，7 年交叉核对无数据、记 null，不编数
    sh = SNDK["shares_diluted_m"]
    tax = SNDK["tax_norm"]
    norm_op_base = c4["opm_mean"] * c4["rev_med"]
    norm_eps_base = norm_op_base * (1 - tax) / sh
    # 剔除 FY2025 商誉减值口径（乐观锚）：四年均值营业利润率按 FY2025 营业利润 +1,830 百万美元重算。
    opm_eximp = []
    for r in annual[-4:]:
        op = r["operating_income"]
        if r["fiscal_year_end"] == "2025-06-27":
            op = op + SNDK["goodwill_impairment_fy2025"]
        opm_eximp.append(op / r["revenue"] if r["revenue"] else None)
    opm_eximp_mean = _mean(opm_eximp)
    norm_eps_eximp = opm_eximp_mean * c4["rev_med"] * (1 - tax) / sh
    norm_eps_mednet = c4["net_med"] / sh
    norm_eps_meannet = c4["net_mean"] / sh

    # DCF（辅助，正常化 FCF）
    fcf0_map = {"median_fcf": c4["fcf_med"],
                "mean_rate_x_mean_rev": c4["fcfm_mean"] * c4["rev_mean"],
                "mean_rate_x_median_rev": c4["fcfm_mean"] * c4["rev_med"]}
    scenarios = {}
    for name, s in SNDK["dcf"]["scenarios"].items():
        gs = fade(s["g1"], s["g2"])
        r = _fcf_dcf(fcf0_map[s["fcf0"]], gs, wacc_by_kind[s["wacc"]],
                     SNDK["net_cash"]["total"], sh, SNDK["dcf"]["discount_years_first"])
        scenarios[name] = {"ps": _round2(r["ps"]), "ps_raw": r["ps"],
                           "ev": _round0(r["pv"]), "eq": _round0(r["eq"]), "tv": _round0(r["tv"]),
                           "fcf0": fcf0_map[s["fcf0"]], "wacc": wacc_by_kind[s["wacc"]],
                           "growths": [round(g, 4) for g in gs],
                           "fcfs": [_round0(x) for x in r["fcfs"]]}
    base = scenarios["base"]

    # 反向 DCF：只动正常化 FCF0
    def value_with_fcf0(fcf0):
        return _fcf_dcf(fcf0, fade(0.08, 0.06), wacc_raw,
                        SNDK["net_cash"]["total"], sh,
                        SNDK["dcf"]["discount_years_first"])["ps"]
    fcf0_implied = _bisect(value_with_fcf0, price, 0.0, 200000.0, iters=100)
    eps_implied = price / SNDK["pe_target"]
    opm_implied_medrev = (eps_implied * sh / (1 - tax)) / c4["rev_med"]
    opm_implied_currev = (eps_implied * sh / (1 - tax)) / annual[-1]["revenue"]

    # 敏感性（WACC × g；终值 ROIC = WACC 时 g 无价值效应，另算 ROIC 固定 15% 对照）
    base_growths = fade(0.08, 0.06)
    sens = {}
    for w in [0.12, 0.14, round(wacc_raw, 3), 0.18, 0.20]:
        sens[str(w)] = {str(g): _round2(_fcf_dcf(c4["fcf_med"], base_growths, w,
                                                 SNDK["net_cash"]["total"], sh,
                                                 SNDK["dcf"]["discount_years_first"], gT=g)["ps"])
                        for g in [0.015, 0.025, 0.035]}
    sens_roic15 = {str(wacc_raw): {str(g): _round2(_fcf_dcf(
        c4["fcf_med"], base_growths, wacc_raw, SNDK["net_cash"]["total"], sh,
        SNDK["dcf"]["discount_years_first"], gT=g, roic_term=TERMINAL_ROIC_FIXED)["ps"])
        for g in [0.015, 0.025, 0.035]}}

    # 同业倍数（中位数；三星/海力士 trailing PE 取不到，不参与）。
    # 中位数只算 5 家同业（Samsung/Hynix/WDC/STX/MU），不含 SNDK 自身。
    peer_names = ("Samsung", "Hynix", "WDC", "STX", "MU")

    def _peer_vals(field):
        return [peers_live[n][field] for n in peer_names
                if isinstance(peers_live.get(n), dict)
                and peers_live[n].get(field) is not None]
    med_fwdpe = median(_peer_vals("forward_pe"))
    med_trailpe = median(_peer_vals("trail_pe"))
    med_evebitda = median(_peer_vals("ev_ebitda"))
    med_pb = median(_peer_vals("pb"))

    # 自身历史市盈率（财年年末收盘价 ÷ 当财年稀释 EPS，拆股后口径；EPS 为负的年份剔除）。
    # 财年截止日与最后一个交易日可能差几天（FY2026 截止 2026-07-03 为节假日休市，年末价取 2026-07-02）：
    # 精确匹配不到时，取截止日在价格日之后 7 天内的最近一行。
    import datetime as _dt
    annual_by_end = {r["fiscal_year_end"]: r for r in annual}
    pe_hist = {}
    for end, px in sorted(SNDK["pe_hist_year_end_price"].items()):
        row = annual_by_end.get(end)
        if row is None:
            d0 = _dt.date.fromisoformat(end)
            cands = [r for r in annual
                     if d0 <= _dt.date.fromisoformat(r["fiscal_year_end"]) <= d0 + _dt.timedelta(days=7)]
            row = cands[0] if cands else None
        if row is None or row["net_income"] is None or row["shares_diluted"] is None:
            pe_hist[end] = None
            continue
        eps = row["net_income"] / row["shares_diluted"]
        pe_hist[end] = px / eps if eps and eps > 0 else None
    pe_usable = [v for v in pe_hist.values() if v is not None and 0 < v <= 100]
    pe_hist_med = median(pe_usable)

    # P/B ~ ROE 回归交叉验证（4 家存储同业，STX 剔除：纯 HDD 离群值；SNDK 本身是估值对象，不进回归）
    reg_names = ["Samsung", "Hynix", "WDC", "MU"]
    xs = [peers_live[n]["roe"] for n in reg_names
          if peers_live.get(n, {}).get("roe") is not None]
    ys = [peers_live[n]["pb"] for n in reg_names
          if peers_live.get(n, {}).get("roe") is not None
          and peers_live.get(n, {}).get("pb") is not None]
    pb_reg = None
    if len(xs) == len(ys) and len(xs) >= 3:
        coef, r2 = _ols_1var(xs, ys)
        bvps = annual[-1]["equity"] / SNDK["shares_outstanding_m"] if annual[-1].get("equity") else None
        roe_peak = peers_live.get("SNDK", {}).get("roe")
        pb_reg = {"coef": [round(c, 4) for c in coef], "r2": round(r2, 4),
                  "roe_norm": c4["roe_mean"], "roe_peak": roe_peak,
                  "pb_pred_norm": coef[0] + coef[1] * c4["roe_mean"] if c4["roe_mean"] is not None else None,
                  "pb_pred_peak": (coef[0] + coef[1] * roe_peak) if roe_peak is not None else None,
                  "bvps": bvps,
                  "value_norm": ((coef[0] + coef[1] * c4["roe_mean"]) * bvps
                                 if (c4["roe_mean"] is not None and bvps) else None),
                  "value_peak": ((coef[0] + coef[1] * roe_peak) * bvps
                                 if (roe_peak is not None and bvps) else None)}

    mult_base = norm_eps_base * SNDK["pe_target"]
    mult_pes = norm_eps_base * SNDK["pe_low"]
    mult_opt = norm_eps_eximp * SNDK["pe_high"]
    hist_leg = norm_eps_base * pe_hist_med if pe_hist_med else None
    da_vals = [r["depreciation_amortization"] for r in annual[-4:]
               if r.get("depreciation_amortization") is not None]
    da_med = median(da_vals) if len(da_vals) == 4 else SNDK["da_median_last_good"]
    ebitda_norm = norm_op_base + da_med
    tp_dcf = base["ps_raw"] * (1 + ke_raw) - SNDK["dividend_annual"]
    tp_mult = mult_base * (1 + ke_raw) - SNDK["dividend_annual"]
    tp_hist = hist_leg * (1 + ke_raw) - SNDK["dividend_annual"] if hist_leg else None
    tp_evebitda = (((ebitda_norm * med_evebitda + SNDK["net_cash"]["total"]) / sh)
                   * (1 + ke_raw) - SNDK["dividend_annual"]) if med_evebitda else None
    # 分歧率按已公布（四舍五入到分）的目标价腿算：试点公布的分歧率 30.74 即 (10.79 − 0.34) / 0.34；
    # 倍数腿只有 0.34 美元/股，未舍入的 0.3373 会把分歧率漂到 31.09，与试点公布值对不上。
    # 阈值判定两种口径一致（都远大于 30%），只给区间。
    div = divergence_pct(_round2(tp_dcf), _round2(tp_mult))
    if div is not None and div <= DIVERGENCE_THRESHOLD:
        tp_single = 0.4 * tp_dcf + 0.4 * tp_mult + 0.2 * tp_hist
        tp_range = None
    else:
        tp_single = None
        tp_range = sorted([_round2(tp_dcf), _round2(tp_mult)])
    return {
        "ticker": "SNDK", "method": "强周期路：正常化 EPS × PE（主法），DCF 辅助",
        "valuation_date": price_date,
        "price": price, "price_date": price_date,
        "beta": beta, "beta_monthly": beta_monthly, "beta_crosscheck": beta_meta,
        "rf": rf, "erp": erp,
        "ke_raw": ke_raw, "ke_blume": ke_blume, "ke_month": ke_m,
        "wacc_raw": wacc_raw, "wacc_blume": wacc_blume, "wacc_month": wacc_m,
        "wacc_estimated": _beta_estimated(beta),
        "wacc_month_estimated": _beta_estimated(beta_monthly),
        "market_cap_m": mktcap_m, "debt_m": debt,
        "net_cash": SNDK["net_cash"],
        "shares_diluted_m": sh, "shares_outstanding_m": SNDK["shares_outstanding_m"],
        "cycle4": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in c4.items()},
        "cycle7": c7,
        "opm_eximp_mean": _round2(opm_eximp_mean) if opm_eximp_mean is not None else None,
        "normalized_eps": {"base": _round2(norm_eps_base), "eps_eximp": _round2(norm_eps_eximp),
                           "eps_median_net": _round2(norm_eps_mednet),
                           "eps_mean_net": _round2(norm_eps_meannet),
                           "note": ("基础 = 周期均值营业利润率 × 周期中值营收 × (1 − 15%) ÷ 稀释股数；"
                                    "周期只有 4 年（FY2023–FY2026），FY2023–FY2025 为分拆前 carve-out 口径；"
                                    "均值净利润口径 1.41 美元/股被 FY2026 峰值主导，不采用；"
                                    "中值净利润口径 −0.93 美元/股为负，不可用")},
        "multiple": {"base": _round2(mult_base), "pessimistic": _round2(mult_pes),
                     "optimistic": _round2(mult_opt), "hist_leg": _round2(hist_leg),
                     "pe_target": SNDK["pe_target"], "pe_range": [SNDK["pe_low"], SNDK["pe_high"]]},
        "scenarios_dcf": scenarios,
        "reverse_dcf": {"fcf0_implied": _round0(fcf0_implied),
                        "eps_implied": _round2(eps_implied),
                        "opm_implied_median_rev": opm_implied_medrev,
                        "opm_implied_current_rev": opm_implied_currev},
        "sensitivity": sens, "sensitivity_roic15": sens_roic15,
        "peers": {"forward_pe_median": med_fwdpe,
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
        "confidence": CONFIDENCE["SNDK"],
        "notes": ("历史只有 4 个财年（FY2023–FY2026），FY2023–FY2025 为分拆前 carve-out 口径；"
                  "8:1 拆股 2026-11-20，全部每股数与股数均为拆股后口径；"
                  "净现金含 1,777 百万美元有价权益证券（3 年锁定期，变现受限），剔除则 DCF 基础价值低约 1.44 美元/股。"),
    }


# ---------------- SPCX ----------------

def _spcx_dcf(growths, margins, wacc_v, capex_pct, gT=TERMINAL_G, roic_term=None, t0=None):
    # 基准年直接用 TTM（公司未发布 Q4 指引，不编 FY2026E）；折旧摊销 FY2027 为 12,000，之后每年 +5%；
    # 资本开支占收入比按情景给定的 10 年路径；营运资本变动为收入增量的 0.5%。
    t0 = SPCX["dcf"]["discount_years_first"] if t0 is None else t0
    rev = SPCX["ttm_revenue"]
    revs, nopats, fcfs = [], [], []
    da = SPCX["dcf"]["da_first_year"]
    for i, (g, m) in enumerate(zip(growths, margins)):
        prev = rev
        rev = rev * (1 + g)
        revs.append(rev)
        nopat = rev * m * (1 - SPCX["tax_rate"])
        nopats.append(nopat)
        capex = rev * capex_pct[i]
        dwc = (rev - prev) * SPCX["dcf"]["wc_pct_revenue_increase"]
        fcfs.append(nopat + da - capex - dwc)
        da = da * (1 + SPCX["dcf"]["da_growth"])
    roic_term = wacc_v if roic_term is None else roic_term
    tv = nopats[-1] * (1 - gT / roic_term) / (wacc_v - gT)
    pv = (sum(f / ((1 + wacc_v) ** (t0 + i)) for i, f in enumerate(fcfs))
          + tv / ((1 + wacc_v) ** (t0 + 9)))
    eq = pv + SPCX["net_cash"]["total"] - SPCX["nci_total"]
    return {"revs": revs, "nopats": nopats, "fcfs": fcfs, "tv": tv, "pv": pv,
            "eq": eq, "ps": eq / SPCX["shares_m"]}


def _spcx_sotp(ev):
    # SOTP：分部 EV 加总 + 净现金；无非控制权益；无公司未分配行（分部营业利润之和 = 合并营业利润）。
    eq = ev + SPCX["net_cash"]["total"] - SPCX["nci_total"]
    return {"ev": ev, "eq": eq, "ps": eq / SPCX["shares_m"]}


def compute_spcx(price, price_date, beta, beta_meta, rf, erp, mktcap_m,
                 peers_evs=None, fin=None):
    """peers_evs：{symbol: EV/Sales 或 None}（已取 live 或上一期好值），只作 SOTP 交叉核对，不驱动倍数；
    SOTP 倍数取自 assumptions.py 的试点锚定值。fin 暂不用（分部数不在 companyfacts 里）。"""
    ke_raw = capm(rf["value"], erp["value"], beta["beta"])
    ke_blume = capm(rf["value"], erp["value"], blume_beta(beta["beta"]))
    debt = SPCX["net_cash"]["debt"]
    wacc_v = wacc(mktcap_m, debt, ke_raw, SPCX["tax_rate"])
    wacc_blume = wacc(mktcap_m, debt, ke_blume, SPCX["tax_rate"])
    wacc_by_kind = {"raw": wacc_v, "blume": wacc_blume}
    seg = SPCX["segments_ttm"]
    ttm_rev = SPCX["ttm_revenue"]
    base_opm = (seg["Space"]["operating_income"] + seg["Connectivity"]["operating_income"]
                + seg["SI"]["operating_income"]) / ttm_rev

    sotp_scen = {}
    for name in ("optimistic", "base", "pessimistic"):
        mults = SPCX["sotp"]["multiples"]
        ev = sum(seg[s]["revenue"] * mults[s][name] for s in ("Space", "Connectivity", "SI"))
        r = _spcx_sotp(ev)
        sotp_scen[name] = {"ps": _round2(r["ps"]), "ps_raw": r["ps"],
                           "ev": _round0(r["ev"]), "eq": _round0(r["eq"]),
                           "multiples": {s: mults[s][name] for s in ("Space", "Connectivity", "SI")},
                           "segment_ev": {s: _round0(seg[s]["revenue"] * mults[s][name])
                                          for s in ("Space", "Connectivity", "SI")}}
    sotp_base = sotp_scen["base"]

    # 地板交叉：合并 EV/Sales 5.0 倍（TTM 合并收入）；有形账面价值 1.0 倍
    evs_floor_ev = ttm_rev * SPCX["sotp"]["evs_floor_multiple"]
    evs_floor_eq = evs_floor_ev + SPCX["net_cash"]["total"] - SPCX["nci_total"]
    evs_floor_ps = evs_floor_eq / SPCX["shares_m"]
    pb_floor_ps = SPCX["tangible_book_value"] / SPCX["shares_m"]
    book_ps = SPCX["equity"] / SPCX["shares_m"]

    # DCF（只当情景）
    scenarios = {}
    for name, s in SPCX["dcf"]["scenarios"].items():
        gs = fade(s["g1"], s["g2"])
        ms = margin_path(s["margin_norm"], base_opm)
        r = _spcx_dcf(gs, ms, wacc_by_kind[s["wacc"]], s["capex_pct"])
        scenarios[name] = {"ps": _round2(r["ps"]), "ps_raw": r["ps"],
                           "ev": _round0(r["pv"]), "eq": _round0(r["eq"]), "tv": _round0(r["tv"]),
                           "wacc": wacc_by_kind[s["wacc"]],
                           "growths": [round(g, 4) for g in gs],
                           "margins": [round(m, 4) for m in ms],
                           "revs": [_round0(x) for x in r["revs"]],
                           "nopats": [_round0(x) for x in r["nopats"]],
                           "fcfs": [_round0(x) for x in r["fcfs"]]}
    base = scenarios["base"]

    # 反向 SOTP：现价隐含的分部倍数
    ev_now = mktcap_m - SPCX["net_cash"]["total"] + SPCX["nci_total"]
    mults_base = SPCX["sotp"]["multiples"]
    imp_si_ev = (ev_now - seg["Space"]["revenue"] * mults_base["Space"]["base"]
                 - seg["Connectivity"]["revenue"] * mults_base["Connectivity"]["base"])
    imp_si_evs = imp_si_ev / seg["SI"]["revenue"] if seg["SI"]["revenue"] else None
    # 注意：现价隐含的 Connectivity 倍数按 SI 基础倍数 9.0 倍算（试点脚本与 JSON 口径）；
    # 试点报告 §8.1 正文写“SI 按乐观 12 倍”与脚本/JSON 的算术不一致，以脚本/JSON 为准。
    imp_conn_ev = (ev_now - seg["Space"]["revenue"] * mults_base["Space"]["base"]
                   - seg["SI"]["revenue"] * mults_base["SI"]["base"])
    imp_conn_evs = imp_conn_ev / seg["Connectivity"]["revenue"] if seg["Connectivity"]["revenue"] else None
    imp_blended_evs = ev_now / ttm_rev if ttm_rev else None

    # 反向 DCF：基础利润率路径与 WACC 不变，FY2027–FY2031 收入恒定增速 / 正常化利润率求解现价
    base_capex = SPCX["dcf"]["scenarios"]["base"]["capex_pct"]

    def value_with_g5(g5, wacc_x=None):
        wacc_x = wacc_v if wacc_x is None else wacc_x
        gs = [g5] * 5
        step = (g5 - TERMINAL_G) / 5
        for i in range(5):
            gs.append(g5 - step * (i + 1))
        gs[-1] = TERMINAL_G
        return _spcx_dcf(gs, margin_path(0.18, base_opm), wacc_x, base_capex)["ps"]

    def value_with_margin(mn, wacc_x=None):
        wacc_x = wacc_v if wacc_x is None else wacc_x
        gs = fade(0.45, 0.35)
        return _spcx_dcf(gs, margin_path(mn, base_opm), wacc_x, base_capex)["ps"]

    g5_imp = _bisect(value_with_g5, price, -0.5, 2.0, iters=100)
    margin_imp = _bisect(value_with_margin, price, -0.5, 5.0, iters=100)
    ps_at_margin_100 = value_with_margin(1.0)

    # 敏感性（基础 DCF，WACC × g；终值 ROIC = WACC 时 g 无价值效应，另算 ROIC 固定 15% 对照）
    sens = {}
    for w in [0.09, 0.10, 0.11, round(wacc_v, 4), 0.13, 0.14]:
        sens[str(w)] = {str(g): _round2(_spcx_dcf(
            base["growths"], base["margins"], w, base_capex, gT=g)["ps"])
            for g in [0.015, 0.025, 0.035]}
    sens_roic15 = {str(wacc_v): {str(g): _round2(_spcx_dcf(
        base["growths"], base["margins"], wacc_v, base_capex, gT=g,
        roic_term=TERMINAL_ROIC_FIXED)["ps"]) for g in [0.015, 0.025, 0.035]}}

    tp_sotp = sotp_base["ps_raw"] * (1 + ke_raw) - SPCX["dividend_annual"]
    tp_evsfloor = evs_floor_ps * (1 + ke_raw) if evs_floor_ps else None
    tp_pbfloor = pb_floor_ps * (1 + ke_raw)
    tp_sotp_opt = sotp_scen["optimistic"]["ps_raw"] * (1 + ke_raw)
    tp_sotp_pes = sotp_scen["pessimistic"]["ps_raw"] * (1 + ke_raw)
    div = divergence_pct(tp_sotp, tp_evsfloor)
    if div is not None and div <= DIVERGENCE_THRESHOLD:
        tp_single = (SPCX["target_weights"]["sotp"] * tp_sotp
                     + SPCX["target_weights"]["evs_floor"] * tp_evsfloor)
        tp_range = None
    else:
        tp_single = None
        tp_range = sorted([_round2(tp_sotp), _round2(tp_evsfloor)])
    return {
        "ticker": "SPCX", "method": "亏损路：SOTP（主法），DCF 只当情景",
        "valuation_date": price_date,
        "price": price, "price_date": price_date,
        "beta": beta, "beta_crosscheck": beta_meta,
        "rf": rf, "erp": erp,
        "ke_raw": ke_raw, "ke_blume": ke_blume,
        "wacc": wacc_v, "wacc_blume": wacc_blume,
        "wacc_estimated": _beta_estimated(beta),
        "market_cap_m": mktcap_m, "debt_m": debt,
        "net_cash": SPCX["net_cash"],
        "nci_total": SPCX["nci_total"],
        "shares_m": SPCX["shares_m"],
        "segments_ttm": seg, "segments_as_of": SPCX["segments_as_of"],
        "segments_source": SPCX["segments_source"],
        "ttm_revenue": ttm_rev,
        "sotp": sotp_scen,
        "sotp_blended_evs_base": sotp_base["ev"] / ttm_rev if ttm_rev else None,
        "peers_ev_sales": peers_evs,
        "floors": {"ev_sales": {"multiple": SPCX["sotp"]["evs_floor_multiple"],
                                "ev": _round0(evs_floor_ev), "eq": _round0(evs_floor_eq),
                                "ps": _round2(evs_floor_ps)},
                   "tangible_book": {"ps": _round2(pb_floor_ps), "book_ps": _round2(book_ps)}},
        "scenarios_dcf": scenarios,
        "reverse_sotp": {"ev_now": _round0(ev_now),
                         "implied_blended_ev_sales": imp_blended_evs,
                         "implied_si_ev_sales": imp_si_evs,
                         "implied_connectivity_ev_sales": imp_conn_evs},
        "reverse_dcf": {"g5_revenue": g5_imp, "normalized_margin": margin_imp,
                        "ps_at_margin_100pct": _round2(ps_at_margin_100)},
        "sensitivity": sens, "sensitivity_roic15": sens_roic15,
        "target_price": {"sotp": _round2(tp_sotp), "sotp_optimistic": _round2(tp_sotp_opt),
                         "sotp_pessimistic": _round2(tp_sotp_pes),
                         "evs_floor": _round2(tp_evsfloor), "pb_floor": _round2(tp_pbfloor),
                         "single": _round2(tp_single), "range": tp_range,
                         "divergence_pct": div,
                         "rule": ("SOTP 口径与 EV/Sales 地板口径差 %.1f%%（以较小值为基数），%s 30%% 阈值，%s"
                                  % (div * 100 if div is not None else float("nan"),
                                     "≤" if (div is not None and div <= DIVERGENCE_THRESHOLD) else ">",
                                     "按 SOTP 70% + EV/Sales 地板 30% 加权（有形账面价值地板为下限，不参与加权；"
                                     "权重为 INTC 亏损路先例，试点未定义，届时须人工复核）"
                                     if (div is not None and div <= DIVERGENCE_THRESHOLD)
                                     else "只给区间、不给单点"))},
        "confidence": CONFIDENCE["SPCX"],
        "notes": ("至今无 10-K，年报数取自 S-1 F 页审计报表；TTM 经营利润为负，走亏损路，"
                  "但 Q3 2026 单季经营利润 +2,791 百万美元为 2025 年以来已披露季度中最高，路由按 TTM 口径判定，不偷偷改路由；"
                  "Yahoo sharesOutstanding 只含 Class A 股，市值口径用全股数 13,581.06 百万股。"),
    }


# ---------------- XE ----------------

def _xe_margin_path(margin0, margin_norm, n=10):
    """营业利润率从 margin0 起按 n 年线性收敛至 margin_norm（XE 用 10 年，不是标准 5 年）。"""
    return [margin0 + (margin_norm - margin0) * (i + 1) / n for i in range(n)]


def _xe_capex_pct_path(c0, c9, n=10):
    """资本开支占收入比从 c0 线性走到 c9。"""
    return [c0 + (c9 - c0) * i / (n - 1) for i in range(n)]


def _xe_dcf(growths, margins, wacc_v, capex_pct, gT=TERMINAL_G, roic_term=None, t0=None):
    # 基准年 FY2026E（9M 实际 + Q4 估算，公司无指引）；折旧摊销按收入 2.0% 计；
    # 营运资本变动为收入增量的 10.0%；税率：亏损年份 0%，盈利年份 21%。
    # 终值口径断点（试点报告 §7.2）：终值公式假设终值再投资率 = g ÷ ROIC，而 FY2036 自由现金流仍为负，
    # 两者之间存在口径断点，本模型照试点公式原样计算，不自行修补。
    fy26 = XE["fy26e"]
    t0 = XE["discount_years_first"] if t0 is None else t0
    rev = fy26["revenue"]
    revs, nopats, fcfs = [], [], []
    for i, (g, m) in enumerate(zip(growths, margins)):
        prev = rev
        rev = rev * (1 + g)
        revs.append(rev)
        op = rev * m
        tax = XE["tax_rate_profit"] if op > 0 else XE["tax_rate_loss"]
        nopat = op * (1 - tax)
        nopats.append(nopat)
        da = rev * XE["dcf"]["da_pct_revenue"]
        capex = rev * capex_pct[i]
        dwc = (rev - prev) * XE["dcf"]["wc_pct_revenue_increase"]
        fcfs.append(nopat + da - capex - dwc)
    roic_term = wacc_v if roic_term is None else roic_term
    tv = nopats[-1] * (1 - gT / roic_term) / (wacc_v - gT)
    pv = (sum(f / ((1 + wacc_v) ** (t0 + i)) for i, f in enumerate(fcfs))
          + tv / ((1 + wacc_v) ** (t0 + 9)))
    eq = pv + XE["net_cash"]["total"]
    return {"revs": revs, "nopats": nopats, "fcfs": fcfs, "tv": tv, "pv": pv,
            "eq": eq, "ps": eq / XE["shares_m"]}


def compute_xe(price, price_date, beta, beta_meta, rf, erp, mktcap_m,
               peers_evs, fin=None):
    """亏损路变体：EV/Sales 交叉（主法）+ 有形账面地板 + 现金跑道，DCF 只当情景；SOTP 不适用（单一分部）。

    peers_evs：{symbol: EV/Sales 或 None}（已取 live 或上一期好值）；中位数/上下限由本函数现算。
    fin 暂不用（年报数取自招股书，不在 companyfacts 里）。
    DCF 三情景全为负值时 single=null、只给 EV/Sales 区间——divergence 的分母（较小值）为负数，
    百分比无意义，divergence_pct 记为 None，不硬算。
    """
    ke_raw = capm(rf["value"], erp["value"], beta["beta"])
    ke_blume = capm(rf["value"], erp["value"], blume_beta(beta["beta"]))
    lease = XE["net_cash"]["lease"]
    # WACC：亏损期无应税所得、不存在税盾，租赁负债税后成本即税前成本 5.50%（不用 wacc() 的税后口径）。
    eq_w = mktcap_m / (mktcap_m + lease) if (mktcap_m + lease) else 1.0
    debt_w = 1.0 - eq_w
    wacc_raw = eq_w * ke_raw + debt_w * COD_PRE_TAX
    wacc_blume = eq_w * ke_blume + debt_w * COD_PRE_TAX
    wacc_by_kind = {"raw": wacc_raw, "blume": wacc_blume}

    # EV/Sales 交叉（TTM 总收入为主口径；服务收入口径作备忘）
    evs_vals = [v for v in peers_evs.values() if v is not None]
    evs_med = median(evs_vals)
    evs_low = min(evs_vals) if evs_vals else None
    evs_high = max(evs_vals) if evs_vals else None
    ttm_rev = XE["ttm_revenue"]
    evs_scen = {}
    for name, mult in (("optimistic", evs_high), ("base", evs_med), ("pessimistic", evs_low)):
        ev = mult * ttm_rev if mult is not None else None
        eq = ev + XE["net_cash"]["total"] if ev is not None else None
        evs_scen[name] = {"multiple": mult, "ev": _round0(ev), "eq": _round0(eq),
                          "ps": _round2(eq / XE["shares_m"]) if eq is not None else None,
                          "ps_raw": eq / XE["shares_m"] if eq is not None else None}
    evs_base = evs_scen["base"]
    evs_services_ev = evs_med * XE["ttm_revenue_services"] if evs_med is not None else None
    evs_services_ps = ((evs_services_ev + XE["net_cash"]["total"]) / XE["shares_m"]
                       if evs_services_ev is not None else None)

    # 有形账面价值地板与现金
    pb_floor_ps = XE["tangible_book_value"] / XE["shares_m"]
    cash_ps = XE["net_cash"]["cash_and_investments"] / XE["shares_m"]
    net_cash_ps = XE["net_cash"]["total"] / XE["shares_m"]

    # DCF（只当情景）
    fy26 = XE["fy26e"]
    scenarios = {}
    for name, s in XE["dcf"]["scenarios"].items():
        gs = fade(s["g1"], s["g2"])
        ms = _xe_margin_path(fy26["op_margin"], s["margin_norm"])
        cp = _xe_capex_pct_path(*s["capex_pct"])
        r = _xe_dcf(gs, ms, wacc_by_kind[s["wacc"]], cp)
        scenarios[name] = {"ps": _round2(r["ps"]), "ps_raw": r["ps"],
                           "ev": _round0(r["pv"]), "eq": _round0(r["eq"]), "tv": _round0(r["tv"]),
                           "wacc": wacc_by_kind[s["wacc"]],
                           "growths": [round(g, 4) for g in gs],
                           "margins": [round(m, 4) for m in ms],
                           "capex_pct": [round(c, 4) for c in cp],
                           "revs": [_round0(x) for x in r["revs"]],
                           "nopats": [_round0(x) for x in r["nopats"]],
                           "fcfs": [_round0(x) for x in r["fcfs"]]}
    base = scenarios["base"]

    # 现金跑道（算术，不含未来融资）
    burn_monthly = XE["burn_monthly"]
    runway_cash_st = XE["cash_plus_short_term_investments"] / burn_monthly if burn_monthly else None
    runway_all = XE["net_cash"]["cash_and_investments"] / burn_monthly if burn_monthly else None

    # 敏感性（基础 DCF，WACC × g；终值 ROIC = WACC 时 g 无价值效应，另算 ROIC 固定 15% 对照）
    wacc_centre = round(wacc_raw, 4)
    base_capex = _xe_capex_pct_path(*XE["dcf"]["scenarios"]["base"]["capex_pct"])
    base_margins = _xe_margin_path(fy26["op_margin"],
                                   XE["dcf"]["scenarios"]["base"]["margin_norm"])
    sens, sens_roic15 = {}, {}
    for w in [0.12, 0.14, wacc_centre, 0.18, 0.20]:
        sens[str(w)] = {str(g): _round2(_xe_dcf(base["growths"], base_margins, w, base_capex, gT=g)["ps"])
                        for g in [0.015, 0.025, 0.035]}
        sens_roic15[str(w)] = {str(g): _round2(_xe_dcf(
            base["growths"], base_margins, w, base_capex, gT=g,
            roic_term=TERMINAL_ROIC_FIXED)["ps"]) for g in [0.015, 0.025, 0.035]}

    # 目标价：DCF 腿为负值，30% 分歧规则的分母无意义 → 只给 EV/Sales 区间，不给单点
    tp_dcf = {name: scenarios[name]["ps_raw"] * (1 + ke_raw) - XE["dividend_annual"]
              for name in ("optimistic", "base", "pessimistic")}
    tp_evs = {name: evs_scen[name]["ps_raw"] * (1 + ke_raw) - XE["dividend_annual"]
              for name in ("optimistic", "base", "pessimistic")}
    tp_pbfloor = pb_floor_ps * (1 + ke_raw)
    div = None  # DCF 基础口径为负值，divergence_pct 的分母无意义，记 null（试点 JSON 口径）
    tp_single = None
    tp_range = sorted([_round2(tp_evs["pessimistic"]), _round2(tp_evs["optimistic"])])
    return {
        "ticker": "XE", "method": "亏损路变体：EV/Sales 交叉（主法），SOTP 不适用，DCF 只当情景",
        "valuation_date": price_date,
        "price": price, "price_date": price_date,
        "beta": beta, "beta_crosscheck": beta_meta,
        "rf": rf, "erp": erp,
        "ke_raw": ke_raw, "ke_blume": ke_blume,
        "wacc": wacc_raw, "wacc_blume": wacc_blume,
        "wacc_estimated": _beta_estimated(beta),
        "market_cap_m": mktcap_m, "lease_m": lease,
        "net_cash": XE["net_cash"],
        "shares_m": XE["shares_m"],
        "shares_class_a_m": XE["shares_class_a_m"],
        "shares_class_b_m": XE["shares_class_b_m"],
        "ttm_revenue": ttm_rev, "ttm_revenue_services": XE["ttm_revenue_services"],
        "ev_sales": {"peers": peers_evs, "median": evs_med, "low": evs_low, "high": evs_high,
                     "scenarios": evs_scen,
                     "base_services_only_ps": _round2(evs_services_ps),
                     "note": ("中位数取自四家有真实收入的核燃料/核能公司（CCJ/LEU/UUUU/BWXT）；"
                              "同类 SMR 开发商 OKLO/SMR 的 EV/Sales 分母接近零、NNE 的 EV 为负，只列示、不参与中位数；"
                              "Yahoo totalRevenue 只含服务收入、不含政府补助收入，主口径用总收入，服务收入口径作备忘")},
        "floors": {"tangible_book": {"ps": _round2(pb_floor_ps)},
                   "cash_ps": _round2(cash_ps), "net_cash_ps": _round2(net_cash_ps)},
        "scenarios_dcf": scenarios,
        "burn_runway": {"burn_9m": XE["burn_9m"], "burn_monthly": burn_monthly,
                        "runway_months_cash_plus_short_term": _round2(runway_cash_st) if runway_cash_st else None,
                        "runway_months_all_cash_investments": _round2(runway_all) if runway_all else None,
                        "note": "按 2026 年前 9 个月烧钱速度算术推算，不含未来融资；管理层称亏损与负现金流可能继续扩大，跑道只作算术参考"},
        "sensitivity": sens, "sensitivity_roic15": sens_roic15,
        "target_price": {"dcf": {k: _round2(v) for k, v in tp_dcf.items()},
                         "evs": {k: _round2(v) for k, v in tp_evs.items()},
                         "pb_floor": _round2(tp_pbfloor),
                         "single": tp_single, "range": tp_range,
                         "divergence_pct": div,
                         "rule": ("DCF 口径为负值（基础 −3.44 美元/股），EV/Sales 口径 8.42 美元/股；"
                                  "两者分歧无法用“以较小值为基数的百分比”度量，"
                                  "按规则只给区间、不给单点（区间仅来自 EV/Sales 交叉）")},
        "confidence": CONFIDENCE["XE"],
        "notes": ("单一经营分部，SOTP 不适用；至今无 10-K，年报数取自 424B4 招股书内 XERC 审计报表；"
                  "Yahoo sharesOutstanding 只含 Class A 股，市值与每股价值均用 A+B 合计 406.206066 百万股；"
                  "Yahoo totalRevenue 不含政府补助收入，EV/Sales 主口径用总收入 200.727 百万美元；"
                  "DCF 三情景全为负值，且三情景倒挂（乐观 −3.77 < 基础 −2.94 < 悲观 −1.68）："
                  "负利润率下增长越快烧钱越多，不是算错。"),
    }




