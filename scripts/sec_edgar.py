# -*- coding: utf-8 -*-
"""SEC EDGAR 取数：companyfacts 历史财年表 + 最近季度 + submissions 原文链接。

只用 Python 标准库 urllib。回退映射表见 assumptions.TAG_FALLBACK
（probe-report-20261127.md 第 1 节，铁律），按财年逐个标签回退。

取数规则（与试点报告逐项核对过）：
- 年报行：form == '10-K' 且 fp == 'FY'；同一财年截至日有多个 10-K 记录时，
  取最早提交（filed）的一条，即原始 10-K 的数（不是事后重述值）。
  例：NVDA FY2022–FY2024 股数为拆股前口径（2,535/2,507/2,494 百万股），
  与试点报告一致；FY2024 试点报告写的 25,070 百万股是 FY2023 的拆股后
  重述值，本管线以 EDGAR 原始 10-K 的 2,494 百万股为准，差异见 valuations
  的 pe_hist 注释（只影响历史市盈率交叉腿，不影响 DCF 与目标价）。
- 季度行：form == '10-Q'；同一截至日有累计值与单季值两条记录时，
  取 start 最早的一条（累计值）。只取最新 10-Q 与一年前同期 10-Q。
- 债务 = DebtCurrent + LongTermDebtNoncurrent；LongTermDebtNoncurrent
  缺失时用 LongTermDebt 标签（NVDA/INTC 该标签本身即债务合计）。
- 现金取不到的财年用 assumptions.CASH_OVERRIDES 补丁（注明来源），否则 null。
- 金额统一百万美元（原始美元 ÷ 1e6，四舍五入到整数百万）；利润率为小数；缺失记 null。
"""
import json
import urllib.request

from assumptions import ANNUAL_YEARS, CASH_OVERRIDES, CIK, TAG_FALLBACK

SEC_UA = {"User-Agent": "Wally Research contact rauljenkinsynh@gmail.com"}
COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data/{cik_int}/{accn_nodash}/{doc}"


def http_get_json(url, headers, timeout=60):
    """GET 一个 JSON，返回解析后的 dict；HTTP/解析失败抛错（由调用方重试）。"""
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise ValueError("HTTP %s: %s" % (resp.status, url))
        return json.load(resp)


def _entries(facts_doc, tag, namespace="us-gaap"):
    """取某标签的全部记录（list）；标签不存在返回 []。"""
    try:
        tag_doc = facts_doc["facts"][namespace][tag]
    except KeyError:
        return []
    rows = []
    for _unit, entries in tag_doc.get("units", {}).items():
        rows.extend(entries)
    return rows


def _pick_value(rows, end, forms=("10-K",), fps=("FY",)):
    """在 rows 里找截至日 == end、form/fp 匹配的记录；多条时取最早提交的一条。

    返回 (value, filed_date, accession)；找不到返回 (None, None, None)。
    """
    cands = [r for r in rows
             if r.get("end") == end and r.get("form") in forms
             and (fps is None or r.get("fp") in fps)]
    if not cands:
        return None, None, None
    cands.sort(key=lambda r: (r.get("filed") or "", r.get("accn") or ""))
    r = cands[0]
    return r.get("val"), r.get("filed"), r.get("accn")


def _annual_ends(facts_doc):
    """从收入标签的 10-K/FY 记录里取财年截至日，按时间排序，取最近 ANNUAL_YEARS 个。"""
    ends = set()
    for tag in TAG_FALLBACK["revenue"]:
        for r in _entries(facts_doc, tag):
            if r.get("form") == "10-K" and r.get("fp") == "FY" and r.get("end"):
                ends.add(r["end"])
    return sorted(ends)[-ANNUAL_YEARS:]


def _value_for_year(facts_doc, field, end):
    """按回退映射表取某财年某字段：第一个有该财年 10-K 记录的标签为准。"""
    for tag in TAG_FALLBACK[field]:
        val, filed, _accn = _pick_value(_entries(facts_doc, tag), end)
        if val is not None:
            return val, tag, filed
    return None, None, None


def _value_for_quarter(facts_doc, field, end):
    """季度值：form == '10-Q'；同一截至日多条时取 start 最早（累计值）的记录。"""
    for tag in TAG_FALLBACK[field]:
        rows = [r for r in _entries(facts_doc, tag)
                if r.get("end") == end and r.get("form") == "10-Q"]
        if not rows:
            continue
        rows.sort(key=lambda r: (r.get("start") or "", r.get("filed") or ""))
        r = rows[0]
        if r.get("val") is not None:
            return r["val"], tag, r.get("filed"), r.get("fp")
    return None, None, None, None


def _debt_for_year(facts_doc, end):
    """债务合计 = 短期 + 长期非流动；长期非流动缺失时用 LongTermDebt 标签 + 短期。

    后备路径经试点数据验证：只在 MU 近年触发（MU 的 LongTermDebtNoncurrent
    标签停在 2012 年），此时 LongTermDebt 标签即长期部分（FY2026：2,792），
    加短期 491 得 3,283，与试点表一致。NVDA/INTC 各年均有 Noncurrent 值，
    不走后备路径。
    """
    cur, _t1, _f1 = _value_for_year(facts_doc, "debt_current", end)
    long_nc, _t2, _f2 = _value_for_year(facts_doc, "debt_long_noncurrent", end)
    if long_nc is None:
        long_nc, _t3, _f3 = _value_for_year(facts_doc, "debt_long_any", end)
    if cur is None and long_nc is None:
        return None
    return (cur or 0) + (long_nc or 0)


def _debt_for_quarter(facts_doc, end):
    cur, _t1, _f1, _fp1 = _value_for_quarter(facts_doc, "debt_current", end)
    long_nc, _t2, _f2, _fp2 = _value_for_quarter(facts_doc, "debt_long_noncurrent", end)
    if long_nc is None:
        long_nc, _t3, _f3, _fp3 = _value_for_quarter(facts_doc, "debt_long_any", end)
    if cur is None and long_nc is None:
        return None
    return (cur or 0) + (long_nc or 0)


def _m(val):
    """原始美元 → 百万美元（整数），None 保持 None。"""
    if val is None:
        return None
    return int(round(val / 1e6))


def _row_common(rev, gp, op, net, ocf, capex, cash, debt, shares, equity, da):
    fcf = (ocf - capex) if (ocf is not None and capex is not None) else None
    return {
        "revenue": _m(rev),
        "gross_profit": _m(gp),
        "operating_income": _m(op),
        "net_income": _m(net),
        "ocf": _m(ocf),
        "capex": _m(capex),
        "fcf": _m(fcf),
        "cash": _m(cash),
        "debt": _m(debt),
        "shares_diluted": _m(shares),
        "equity": _m(equity),
        "depreciation_amortization": _m(da),
        "gross_margin": (gp / rev) if (gp is not None and rev) else None,
        "operating_margin": (op / rev) if (op is not None and rev) else None,
        "net_margin": (net / rev) if (net is not None and rev) else None,
    }


def build_financials(ticker, facts_doc):
    """从一份 companyfacts 文档重建一家的历史财年表 + 最近季度。

    返回 {"ticker", "annual": [...], "quarterly": [...]}。
    annual 每行含 fiscal_year_end + 全部财务字段 + revenue_yoy；
    quarterly 每行含 period_end + fiscal_period + 同样字段（累计值）。
    """
    annual = []
    for end in _annual_ends(facts_doc):
        rev, _t, _f = _value_for_year(facts_doc, "revenue", end)
        gp, _t, _f = _value_for_year(facts_doc, "gross_profit", end)
        op, _t, _f = _value_for_year(facts_doc, "operating_income", end)
        net, _t, _f = _value_for_year(facts_doc, "net_income", end)
        ocf, _t, _f = _value_for_year(facts_doc, "ocf", end)
        capex, _t, _f = _value_for_year(facts_doc, "capex", end)
        cash, _t, _f = _value_for_year(facts_doc, "cash", end)
        if cash is None and ticker in CASH_OVERRIDES and end in CASH_OVERRIDES[ticker]:
            cash = CASH_OVERRIDES[ticker][end]["value"] * 1e6
        debt = _debt_for_year(facts_doc, end)
        shares, _t, _f = _value_for_year(facts_doc, "shares_diluted", end)
        equity, _t, _f = _value_for_year(facts_doc, "equity", end)
        da, _t, _f = _value_for_year(facts_doc, "depreciation_amortization", end)
        row = {"fiscal_year_end": end}
        row.update(_row_common(rev, gp, op, net, ocf, capex, cash, debt, shares, equity, da))
        annual.append(row)
    for i, row in enumerate(annual):
        prev = annual[i - 1]["revenue"] if i > 0 else None
        row["revenue_yoy"] = ((row["revenue"] / prev - 1) if (row["revenue"] is not None and prev)
                              else None)
        # 列顺序固定：fiscal_year_end 在前，其余按 _row_common 的顺序
        annual[i] = {"fiscal_year_end": row["fiscal_year_end"],
                     "revenue": row["revenue"], "gross_profit": row["gross_profit"],
                     "operating_income": row["operating_income"], "net_income": row["net_income"],
                     "ocf": row["ocf"], "capex": row["capex"], "fcf": row["fcf"],
                     "cash": row["cash"], "debt": row["debt"],
                     "shares_diluted": row["shares_diluted"], "equity": row["equity"],
                     "depreciation_amortization": row["depreciation_amortization"],
                     "gross_margin": row["gross_margin"],
                     "operating_margin": row["operating_margin"],
                     "net_margin": row["net_margin"], "revenue_yoy": row["revenue_yoy"]}
    quarterly = _build_quarterly(ticker, facts_doc)
    return {"ticker": ticker, "annual": annual, "quarterly": quarterly}


def _quarterly_ends(facts_doc):
    """最新 10-Q 截至日 + 一年前同期 10-Q 截至日。"""
    ends = set()
    for tag in TAG_FALLBACK["revenue"]:
        for r in _entries(facts_doc, tag):
            if r.get("form") == "10-Q" and r.get("end"):
                ends.add(r["end"])
    ends = sorted(ends)
    if not ends:
        return []
    latest = ends[-1]
    # 一年前同期：截至日最接近 latest 减 365 天的那一个
    import datetime
    latest_d = datetime.date.fromisoformat(latest)
    target = latest_d - datetime.timedelta(days=365)
    prior = min(ends[:-1] or [latest],
                key=lambda e: abs((datetime.date.fromisoformat(e) - target).days)) if len(ends) > 1 else None
    return [e for e in [prior, latest] if e]


def _build_quarterly(ticker, facts_doc):
    out = []
    for end in _quarterly_ends(facts_doc):
        rev, _t, _f, fp = _value_for_quarter(facts_doc, "revenue", end)
        gp, _t, _f, _fp = _value_for_quarter(facts_doc, "gross_profit", end)
        op, _t, _f, _fp = _value_for_quarter(facts_doc, "operating_income", end)
        net, _t, _f, _fp = _value_for_quarter(facts_doc, "net_income", end)
        ocf, _t, _f, _fp = _value_for_quarter(facts_doc, "ocf", end)
        capex, _t, _f, _fp = _value_for_quarter(facts_doc, "capex", end)
        cash, _t, _f, _fp = _value_for_quarter(facts_doc, "cash", end)
        debt = _debt_for_quarter(facts_doc, end)
        shares, _t, _f, _fp = _value_for_quarter(facts_doc, "shares_diluted", end)
        equity, _t, _f, _fp = _value_for_quarter(facts_doc, "equity", end)
        da, _t, _f, _fp = _value_for_quarter(facts_doc, "depreciation_amortization", end)
        row = {"period_end": end, "fiscal_period": fp}
        row.update(_row_common(rev, gp, op, net, ocf, capex, cash, debt, shares, equity, da))
        out.append(row)
    return out


def fetch_companyfacts(ticker):
    """取一家的 companyfacts 全文档（dict）。"""
    return http_get_json(COMPANYFACTS_URL.format(cik=CIK[ticker]), SEC_UA, timeout=90)


def fetch_submissions(ticker):
    """取一家的 submissions 文档（dict）。"""
    return http_get_json(SUBMISSIONS_URL.format(cik=CIK[ticker]), SEC_UA, timeout=60)


def latest_filings(ticker, subs_doc):
    """从 submissions 里取最新 10-K / 10-Q / 8-K（各取 filings.recent 里第一条）。

    返回 {form_key: {form, filing_date, accession_number, report_date,
                     primary_document, url} 或 None}。
    """
    recent = (subs_doc or {}).get("filings", {}).get("recent", {})
    forms = recent.get("form", [])
    out = {}
    cik_int = str(int(CIK[ticker]))
    for want, key in (("10-K", "latest_10k"), ("10-Q", "latest_10q"), ("8-K", "latest_8k")):
        found = None
        for i, form in enumerate(forms):
            if form == want:
                accn = recent["accessionNumber"][i]
                doc = recent["primaryDocument"][i]
                found = {
                    "form": want,
                    "filing_date": recent["filingDate"][i],
                    "accession_number": accn,
                    "report_date": recent["reportDate"][i],
                    "primary_document": doc,
                    "url": ARCHIVES_URL.format(cik_int=cik_int,
                                               accn_nodash=accn.replace("-", ""), doc=doc),
                }
                break
        out[key] = found
    return out
