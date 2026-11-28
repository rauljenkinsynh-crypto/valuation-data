"""用 edgartools（SEC EDGAR）取上市公司财报底表。

只依赖 edgartools，不依赖 yfinance / raw urllib / 其他数据源。
本模块不写任何 key：SEC 身份是公开业务联系（非密钥），代理地址（如需）
只从环境变量 HTTPS_PROXY / HTTP_PROXY 读取，不硬编码。

口径（写死在代码里，调用方不要猜）：
- 金额单位：百万美元；股数单位：百万股；利润率与同比增速：小数。
- 取不到的字段记 null，绝不编数、绝不拿 0 填充。
- 年报：最近 5 个财年，取自最近 4 份 10-K（每份 10-K 的利润表/现金流量表
  有 3 个财年列、资产负债表有 2 个时点列，4 份拼起来才能覆盖 5 年的
  资产负债表项目与最早一年的同比基数）。同一财年出现在多份 10-K 时，
  以最新一份 10-K 的值为准（重述以后份为准）。
- 季度：最新一份 10-Q。利润表/股数用单季列（形如 "2026-07-26 (Q2)"）；
  现金/债务用最新资产负债表时点列。10-Q 的现金流量表只有累计列（Q1
  文件标 "(Q1)"，Q2/Q3 文件标 "(YTD)"）、没有单季列，因此经营现金流
  与资本开支默认按“本季累计减上季累计”折算成单季值；上季 10-Q 找不
  到或期间不衔接时退回累计值，字段 cash_flow_basis 会写明是 "Q3M"
  （单季）还是 "YTD"（累计）。
- 股数取最新一份 10-K 的重述值（拆股后口径）；未被重述覆盖的最早年份
  （如 NVDA FY2022）仍为拆股前口径，核对报告里逐项写清。
- 债务 = 短期债务 DebtCurrent + 长期债务（优先 LongTermDebtNoncurrent；
  MU 的报表长期债务行是 LongTermDebtAndCapitalLeaseObligations，含资本
  租赁，因此模块对 MU 的债务是“债务及资本租赁合计”，与试点底表列的
  “长期+流动（不含租赁）”不同，见核对报告）。经营租赁负债不计入债务。
- 净利润优先用归属母公司口径 NetIncomeLossAttributableToParent（有
  非控制权益的公司，如 INTC，合并净利润与归属净利润不同），没有该行时
  回落到合并口径 NetIncomeLoss。
- 营收标签按公司不同：NVDA 用 Revenues，MU / INTC 用
  RevenueFromContractWithCustomerExcludingAssessedTax；代码按候选顺序
  逐个试，取第一个取得到的。
- 资本开支：优先 PaymentsToAcquirePropertyPlantAndEquipment，没有时用
  PaymentsToAcquireProductiveAssets（NVDA 近年只用后者）；报表里是现金
  流出负数，模块取绝对值记为正数。
- 自由现金流 = 经营现金流 - 资本开支。

网络说明（本机实测）：
- edgartools 不读 HTTP_PROXY / HTTPS_PROXY 环境变量，代理必须经
  configure_http(proxy=...) 显式传入；模块在环境变量存在时才这样做，
  没有代理变量时走默认直连。
- 首次访问某份文件时 edgartools 会下载整份 10-K/10-Q 原文（NVDA 10-K
  约 11 MB），单只股票全量约 1 分钟；重复跑会命中 edgartools 自带缓存。
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone

EDGARTOOLS_VERSION = "6.4.0"
IDENTITY = "Stellaria USA Research info@stellariausa.com"
SOURCE = "edgartools 6.4.0 / SEC EDGAR"

# 金额：美元 -> 百万美元；股数：股 -> 百万股
_USD_TO_M = 1_000_000.0

# 概念候选（按优先顺序）。匹配时用 concept 字符串的后缀比对。
_REVENUE_CONCEPTS = [
    "Revenues",
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "SalesRevenueNet",
    "SalesRevenueGoodsNet",
    "RevenueFromContractWithCustomerIncludingAssessedTax",
]
_GROSS_PROFIT_CONCEPTS = ["GrossProfit"]
_OPERATING_INCOME_CONCEPTS = ["OperatingIncomeLoss"]
_NET_INCOME_CONCEPTS = [
    "NetIncomeLossAttributableToParent",  # 归属母公司口径优先（INTC 有 NCI）
    "NetIncomeLoss",
]
_OCF_CONCEPTS = ["NetCashProvidedByUsedInOperatingActivities"]
_CAPEX_CONCEPTS = [
    "PaymentsToAcquirePropertyPlantAndEquipment",
    "PaymentsToAcquireProductiveAssets",
]
_CASH_CONCEPTS = [
    "CashAndCashEquivalentsAtCarryingValue",
    # INTC 的 FY2023/FY2024 10-K 资产负债表现金行用此概念（含受限现金，
    # 标签 "Cash, Cash Equivalents, Restricted Cash and Restricted Cash
    # Equivalents"），值与试点报告从 10-K 原文取的数一致。
    "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
    "Cash",
]
_DEBT_CURRENT_CONCEPTS = ["DebtCurrent"]
_DEBT_LONG_CONCEPTS = [
    "LongTermDebtNoncurrent",
    # MU 的资产负债表长期债务行用此概念，且包含资本租赁（FY2026：
    # 4,688 = 长期债务 2,792 + 资本租赁 1,896）。模块的债务口径因此
    # 对 MU 是“债务及资本租赁合计”，与试点底表列的“长期+流动（不含
    # 租赁）”不同，见核对报告。
    "LongTermDebtAndCapitalLeaseObligations",
    "LongTermDebt",
]
_SHARES_DILUTED_CONCEPTS = ["WeightedAverageNumberOfDilutedSharesOutstanding"]

_PERIOD_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) \((FY|Q[1-4]|YTD)\)$")
_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})$")

_configured = False


def _ensure_edgar_ready() -> None:
    """设 SEC 身份；有代理环境变量时显式交给 edgartools。只配一次。"""
    global _configured
    if _configured:
        return
    try:
        from edgar import configure_http, set_identity
    except ImportError as exc:  # pragma: no cover - 依赖缺失时报清错
        raise RuntimeError(
            "edgartools 未安装或无法导入：请先 pip install edgartools==6.4.0。"
            f"原始错误：{exc}"
        ) from exc
    set_identity(IDENTITY)
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("HTTP_PROXY")
    if proxy:
        # edgartools 不读代理环境变量，必须显式传入；本机出口走代理时必需。
        # use_system_certs 不动（默认 certifi）；代理地址本身不写进代码。
        configure_http(proxy=proxy, timeout=300.0)
    else:
        configure_http(timeout=300.0)
    _configured = True


def _main_rows(df):
    """只要非分部拆分的主表行（dimension == False 的行）。"""
    if df is None or "concept" not in df.columns or "dimension" not in df.columns:
        return None
    try:
        return df[df["dimension"].astype(str) == "False"]
    except Exception:
        return df


def _lookup(df, concepts, column):
    """在主表行里按概念候选顺序取第一个非空值；取不到返回 None。"""
    main = _main_rows(df)
    if main is None or column not in main.columns:
        return None
    for concept in concepts:
        try:
            rows = main[main["concept"].astype(str).str.endswith(concept)]
        except Exception:
            continue
        for _, row in rows.iterrows():
            try:
                value = row[column]
            except Exception:
                continue
            try:
                import math

                if value is None or (isinstance(value, float) and math.isnan(value)):
                    continue
            except Exception:
                pass
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return None


def _flow_columns(df):
    """利润表/现金流量表的期间列：{date: {kind: column}}，kind 为 FY/Q1-4/YTD。"""
    out = {}
    if df is None:
        return out
    for col in df.columns:
        m = _PERIOD_RE.match(str(col))
        if m:
            out.setdefault(m.group(1), {})[m.group(2)] = col
    return out


def _date_columns(df):
    """资产负债表的时点列：[date, ...]。"""
    out = []
    if df is None:
        return out
    for col in df.columns:
        m = _DATE_RE.match(str(col))
        if m:
            out.append(m.group(1))
    return sorted(out)


def _round(value, ndigits=2):
    if value is None:
        return None
    try:
        return round(float(value), ndigits)
    except (TypeError, ValueError):
        return None


def _millions(usd_value):
    """美元 -> 百万美元（保留 2 位小数）；None 保持 None。"""
    if usd_value is None:
        return None
    return _round(usd_value / _USD_TO_M, 2)


def _extract_flow(financials, statement_fn):
    """从一份 financials 的某张流量表抽全部期间的原始值（美元）。"""
    try:
        stmt = statement_fn()
    except Exception:
        return {}
    try:
        df = stmt.to_dataframe()
    except Exception:
        return {}
    cols = _flow_columns(df)
    # 真正取值按概念逐项抽
    result = {}
    for date, kinds in cols.items():
        for kind, col in kinds.items():
            result[(date, kind)] = {
                "revenue": _lookup(df, _REVENUE_CONCEPTS, col),
                "gross_profit": _lookup(df, _GROSS_PROFIT_CONCEPTS, col),
                "operating_income": _lookup(df, _OPERATING_INCOME_CONCEPTS, col),
                "net_income": _lookup(df, _NET_INCOME_CONCEPTS, col),
                "ocf": _lookup(df, _OCF_CONCEPTS, col),
                "capex_raw": _lookup(df, _CAPEX_CONCEPTS, col),
                "shares_diluted": _lookup(df, _SHARES_DILUTED_CONCEPTS, col),
            }
    return result


def _extract_balance(financials):
    """从一份 financials 的资产负债表抽各时点的现金与债务（美元）。"""
    try:
        df = financials.balance_sheet().to_dataframe()
    except Exception:
        return {}
    result = {}
    for date in _date_columns(df):
        # 资产负债表列名就是日期本身
        cash = _lookup(df, _CASH_CONCEPTS, date)
        debt_current = _lookup(df, _DEBT_CURRENT_CONCEPTS, date)
        debt_long = _lookup(df, _DEBT_LONG_CONCEPTS, date)
        if debt_current is None and debt_long is None:
            debt = None
        else:
            debt = (debt_current or 0.0) + (debt_long or 0.0)
        result[date] = {"cash": cash, "debt": debt}
    return result


def _financials_of_filing(filing):
    """10-K / 10-Q filing 对象 -> Financials（obj().financials 是属性）。"""
    obj = filing.obj()
    fin = obj.financials
    if callable(fin):
        fin = fin()
    return fin


def _build_annual_rows(year_data):
    """year_data: {fiscal_year_end: {字段: 百万美元或 None}} -> 5 年行（含利润率与同比）。"""
    dates = sorted(year_data)
    rows = []
    for i, date in enumerate(dates):
        d = year_data[date]
        rev = d.get("revenue")
        gp = d.get("gross_profit")
        op = d.get("operating_income")
        net = d.get("net_income")
        ocf = d.get("ocf")
        capex = d.get("capex")
        fcf = None
        if ocf is not None and capex is not None:
            fcf = _round(ocf - capex, 2)
        row = {
            "fiscal_year_end": date,
            "revenue": rev,
            "gross_profit": gp,
            "operating_income": op,
            "net_income": net,
            "ocf": ocf,
            "capex": capex,
            "fcf": fcf,
            "cash": d.get("cash"),
            "debt": d.get("debt"),
            "shares_diluted": d.get("shares_diluted"),
            "gross_margin": _round(gp / rev, 4) if gp is not None and rev else None,
            "operating_margin": _round(op / rev, 4) if op is not None and rev else None,
            "net_margin": _round(net / rev, 4) if net is not None and rev else None,
            "revenue_yoy": None,
        }
        if i > 0:
            prev_rev = year_data[dates[i - 1]].get("revenue")
            if rev is not None and prev_rev:
                row["revenue_yoy"] = _round(rev / prev_rev - 1, 4)
        rows.append(row)
    return rows


def _fetch_annual(company, n_years=5):
    """最近 n_years 个财年。返回 (rows, extra_years_for_yoy)。"""
    filings = list(company.get_filings(form="10-K"))
    filings = [f for f in filings if str(getattr(f, "form", "")).strip() == "10-K"]
    filings = sorted(filings, key=lambda f: str(getattr(f, "filing_date", "")), reverse=True)
    if not filings:
        raise RuntimeError("EDGAR 上没有找到 10-K")
    year_data = {}
    for filing in filings[:4]:
        fin = _financials_of_filing(filing)
        is_vals = _extract_flow(fin, fin.income_statement)
        cf_vals = _extract_flow(fin, fin.cash_flow_statement)
        bs_vals = _extract_balance(fin)
        for (date, kind), vals in is_vals.items():
            if kind != "FY":
                continue
            row = year_data.setdefault(date, {})
            # 先写先赢：同一财年出现在多份 10-K 时，以最新一份为准
            # （重述以后份为准；例如 NVDA FY2023 稀释股数在 FY2025 10-K
            # 里已按 10:1 拆股重述为 25,070 百万股，不再用 FY2023 10-K 的 2,507）。
            if row.get("revenue") is None and vals.get("revenue") is not None:
                row["revenue"] = _millions(vals["revenue"])
            if row.get("gross_profit") is None and vals.get("gross_profit") is not None:
                row["gross_profit"] = _millions(vals["gross_profit"])
            if row.get("operating_income") is None and vals.get("operating_income") is not None:
                row["operating_income"] = _millions(vals["operating_income"])
            if row.get("net_income") is None and vals.get("net_income") is not None:
                row["net_income"] = _millions(vals["net_income"])
            if row.get("shares_diluted") is None and vals.get("shares_diluted") is not None:
                row["shares_diluted"] = _round(vals["shares_diluted"] / _USD_TO_M, 2)
        for (date, kind), vals in cf_vals.items():
            if kind != "FY":
                continue
            row = year_data.setdefault(date, {})
            if row.get("ocf") is None and vals.get("ocf") is not None:
                row["ocf"] = _millions(vals["ocf"])
            if row.get("capex") is None and vals.get("capex_raw") is not None:
                row["capex"] = _millions(abs(vals["capex_raw"]))
        for date, vals in bs_vals.items():
            row = year_data.setdefault(date, {})
            if row.get("cash") is None and vals.get("cash") is not None:
                row["cash"] = _millions(vals["cash"])
            if row.get("debt") is None and vals.get("debt") is not None:
                row["debt"] = _millions(vals["debt"])
        if len(year_data) >= n_years + 1:
            break
    dates = sorted(year_data)
    if not dates:
        raise RuntimeError("10-K 里没有取到任何财年数据")
    keep = dates[-n_years:] if len(dates) > n_years else dates
    # 同比基数：最早一年若有前一年数据，用它算同比（否则同比记 null）
    base = {}
    if keep and keep[0] in dates and dates.index(keep[0]) > 0:
        prev_date = dates[dates.index(keep[0]) - 1]
        base = {prev_date: year_data[prev_date]}
    merged = dict(base)
    merged.update({d: year_data[d] for d in keep})
    rows = _build_annual_rows(merged)
    # 只保留最近 n_years 行（基数年只用来算同比，不输出）
    rows = [r for r in rows if r["fiscal_year_end"] in keep]
    return rows


def _fetch_quarterly(company):
    """最新一份 10-Q 的单季行（1 行）。"""
    filings = list(company.get_filings(form="10-Q"))
    filings = [f for f in filings if str(getattr(f, "form", "")).strip() == "10-Q"]
    filings = sorted(filings, key=lambda f: str(getattr(f, "filing_date", "")), reverse=True)
    if not filings:
        raise RuntimeError("EDGAR 上没有找到 10-Q")
    latest = filings[0]
    fin = _financials_of_filing(latest)
    is_vals = _extract_flow(fin, fin.income_statement)
    cf_vals = _extract_flow(fin, fin.cash_flow_statement)
    bs_vals = _extract_balance(fin)

    # 单季列：最新日期的 Q1-Q4 列（不要 YTD 列）
    q_keys = sorted(
        [(d, k) for (d, k) in is_vals if k in ("Q1", "Q2", "Q3", "Q4")],
        reverse=True,
    )
    if not q_keys:
        raise RuntimeError("最新 10-Q 的利润表里没有单季列")
    q_date, q_kind = q_keys[0]
    q = is_vals[(q_date, q_kind)]
    # 去年同期单季列（同一份 10-Q 里有去年同季列），用来算同比
    prior_q = None
    for (d, k) in q_keys:
        if k == q_kind and d != q_date:
            prior_q = is_vals[(d, k)]
            break

    rev = _millions(q.get("revenue"))
    gp = _millions(q.get("gross_profit"))
    op = _millions(q.get("operating_income"))
    net = _millions(q.get("net_income"))
    shares = _round(q["shares_diluted"] / _USD_TO_M, 2) if q.get("shares_diluted") is not None else None

    # 现金流量表只有累计列：Q1 文件里标 "(Q1)"（3 个月就是累计），Q2/Q3
    # 文件里标 "(YTD)"（6/9 个月累计）。单季值 = 本季累计减上季累计；
    # 上季 10-Q 找得到且期间衔接（两份报告期相差不到 120 天）才减，
    # 否则退回累计值，cash_flow_basis 写明。
    cf_keys = sorted(
        [(d, k) for (d, k) in cf_vals if k in ("Q1", "Q2", "Q3", "Q4", "YTD")],
        reverse=True,
    )
    ocf = capex = None
    cash_flow_basis = "YTD"
    if cf_keys:
        cf_date, cf_kind = cf_keys[0]
        cum = cf_vals[(cf_date, cf_kind)]
        ocf = _millions(cum.get("ocf"))
        capex = _millions(abs(cum["capex_raw"])) if cum.get("capex_raw") is not None else None
        if cf_kind == "Q1":
            cash_flow_basis = "Q3M"  # Q1 的累计就是单季
        else:
            for prev_filing in filings[1:]:
                prev_period = str(getattr(prev_filing, "period_of_report", "") or "")
                if not prev_period or prev_period >= q_date:
                    continue
                try:
                    from datetime import date as _date

                    _d0 = _date.fromisoformat(prev_period)
                    _d1 = _date.fromisoformat(q_date)
                except ValueError:
                    continue
                if (_d1 - _d0).days >= 120:
                    continue  # 期间不衔接（不是上一季），不减
                try:
                    prev_fin = _financials_of_filing(prev_filing)
                    prev_cf = _extract_flow(prev_fin, prev_fin.cash_flow_statement)
                except Exception:
                    continue
                prev_keys = sorted(
                    [(d, k) for (d, k) in prev_cf if k in ("Q1", "Q2", "Q3", "Q4", "YTD")],
                    reverse=True,
                )
                if not prev_keys or prev_keys[0][0] >= cf_date:
                    continue
                prev_cum = prev_cf[prev_keys[0]]
                prev_ocf = _millions(prev_cum.get("ocf"))
                prev_capex = (
                    _millions(abs(prev_cum["capex_raw"]))
                    if prev_cum.get("capex_raw") is not None
                    else None
                )
                if ocf is not None and prev_ocf is not None:
                    ocf = _round(ocf - prev_ocf, 2)
                if capex is not None and prev_capex is not None:
                    capex = _round(capex - prev_capex, 2)
                cash_flow_basis = "Q3M"
                break
    fcf = _round(ocf - capex, 2) if ocf is not None and capex is not None else None

    # 资产负债表：最新时点
    cash = debt = None
    bs_dates = sorted(bs_vals)
    if bs_dates:
        latest_bs = bs_vals[bs_dates[-1]]
        cash = _millions(latest_bs.get("cash"))
        debt = _millions(latest_bs.get("debt"))

    rev_yoy = None
    if prior_q is not None:
        prior_rev = _millions(prior_q.get("revenue"))
        if rev is not None and prior_rev:
            rev_yoy = _round(rev / prior_rev - 1, 4)

    row = {
        "fiscal_year_end": q_date,
        "revenue": rev,
        "gross_profit": gp,
        "operating_income": op,
        "net_income": net,
        "ocf": ocf,
        "capex": capex,
        "fcf": fcf,
        "cash": cash,
        "debt": debt,
        "shares_diluted": shares,
        "gross_margin": _round(gp / rev, 4) if gp is not None and rev else None,
        "operating_margin": _round(op / rev, 4) if op is not None and rev else None,
        "net_margin": _round(net / rev, 4) if net is not None and rev else None,
        "revenue_yoy": rev_yoy,
        # 补充字段：季度行的经营现金流/资本开支/自由现金流是单季还是累计，
        # 10-Q 现金流量表只有 YTD 列，见模块头注。调用方不要把 YTD 值
        # 当成单季值用。
        "cash_flow_basis": cash_flow_basis,
    }
    return [row]


def _fetch_one(ticker):
    """取一只股票的年报 5 年 + 最近季度。失败时返回 error，不抛错。"""
    from edgar import Company

    fetched_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    try:
        _ensure_edgar_ready()
        company = Company(ticker)
        annual = _fetch_annual(company)
        quarterly = _fetch_quarterly(company)
    except Exception as exc:
        return {"ticker": ticker, "error": f"{type(exc).__name__}: {exc}"}
    return {
        "ticker": ticker,
        "fetched_at": fetched_at,
        "source": SOURCE,
        "annual": annual,
        "quarterly": quarterly,
    }


def fetch_financials(tickers=("NVDA", "MU", "INTC", "HOOD", "SNDK", "SPCX", "XE")):
    """取多只股票的财报底表。

    返回 {"NVDA": {...}, ...}；单只失败不阻塞其他只，失败的那只返回
    {"ticker": ..., "error": "...原文..."}。
    """
    out = {}
    for ticker in tickers:
        out[ticker] = _fetch_one(str(ticker).upper())
    return out


if __name__ == "__main__":
    import json
    import sys

    tickers = tuple(sys.argv[1:]) if len(sys.argv) > 1 else ("NVDA", "MU", "INTC", "HOOD", "SNDK", "SPCX", "XE")
    print(json.dumps(fetch_financials(tickers), ensure_ascii=False, indent=2))

# 管线调用点名：fetch_all.py 调 mod.fetch(...)，与本模块主函数同义。
fetch = fetch_financials
