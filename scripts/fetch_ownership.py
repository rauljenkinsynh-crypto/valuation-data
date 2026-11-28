"""内部人交易（Form 4）与机构持仓（13F-HR），全部用 edgartools 从 SEC 直接取。

只依赖 edgartools。本模块不写任何 key：SEC 身份是公开业务联系（非密钥），
代理地址（如需）只从环境变量 HTTPS_PROXY / HTTP_PROXY 读取，不硬编码。

内部人交易（insider_trades）：
- 来源：公司最近 90 天内提交的 Form 4（edgartools 全文/申报接口），
  每份 Form 4 的交易汇总表（get_ownership_summary().to_dataframe()）。
- 一条记录 = 一笔交易行：date（交易日）、insider_name、title（Form 4
  的职务）、transaction_type（edgartools 的交易类型，如 Sale / Purchase /
  Exercise）、shares（股）、price（美元/股，加权平均价）、value（美元，
  股数 × 价格）、shares_owned_after（交易后持股，edgartools 汇总表值）、
  form（"4"）、source_url（该 Form 4 的 SEC 原文链接）。
- 注意：同一份 Form 4 内多笔交易行，edgartools 汇总表的
  shares_owned_after 显示同一期末数（以 Form 4 原文的逐笔
  sharesOwnedFollowingTransaction 为准）；衍生证券行（期权行权等）
  与非衍生行都在表里，transaction_type / code 可区分。

机构持仓（institutional_holdings）：
- EDGAR 没有“某只股票有哪些机构持有”的反向查询接口（edgartools 自身
  也是这么说的），因此本模块不做全市场持仓人普查：n_holders 与 pct_held
  记 null，不编数。
- 做法：取以下几家大型 13F 管理人的最新一份 13F-HR，逐家在其持仓表里
  找该股票（按 Ticker 匹配、只取普通股行，排除看涨/看跌期权行），按
  持股数排序得到 top_holders。每家给 holder_name、shares（股）、value
  （美元，13F 申报值）、report_date（13F 报告期）、pct（持股数 ÷ 该公司
  最新封面发行股数 Company.shares_outstanding，四舍五入 4 位小数）。
- 管理人清单（CIK 均在 2026-11-28 实测核对过名称与最新 13F 报告期）：
  BlackRock, Inc.（2012383）、State Street Corp（93751）、FMR LLC
  （315066，富达）、Geode Capital Management, LLC（1214717），四家最新
  13F 报告期均为 2026-09-30。Vanguard Group Inc（102909）也在候选里，
  但它的 13F-HR 在 EDGAR 上停在 2026-01-29 提交、报告期 2025-12-31，
  比最新季度落后三季，模块按“报告期落后最新季度一季以上则跳过”的规则
  将其排除，不拿 9 个月前的旧持仓冒充最新持仓——因此 top_holders 目前
  只有 4 家，缺通常最大的先锋领航，这是已知覆盖缺口，不是数据错误；
  若先锋恢复申报，模块会自动把它加回来。
- 13F 报告期滞后：13F 在季度结束后 45 天内提交，因此“最新”13F 报告期
  永远比今天晚一个季度左右（2026-11-28 取数时最新为 2026-09-30）。
- value 单位：edgartools 持仓表的 Value 已是美元（用 2026-09-30 收盘价
  交叉核对过：State Street 的 NVDA 持仓隐含价约 228.63 美元/股，当日
  收盘 228.38 美元/股，差异约 0.1%）。

网络说明：与 fetch_financials.py 相同——edgartools 不读代理环境变量，
有代理变量时模块显式传入 configure_http(proxy=...)；无代理变量时直连。
"""

from __future__ import annotations

import os
from datetime import date, datetime, timedelta, timezone

EDGARTOOLS_VERSION = "6.4.0"
IDENTITY = "Stellaria USA Research info@stellariausa.com"
SOURCE = "edgartools 6.4.0 / SEC EDGAR"

INSIDER_DAYS = 90
MAX_FORM4_FILINGS = 100
MAX_TRADE_RECORDS = 500

# 候选 13F 管理人：(显示名, CIK)。CIK 于 2026-11-28 实测核对。
MANAGER_CANDIDATES = [
    ("BlackRock, Inc.", "2012383"),
    ("State Street Corp", "93751"),
    ("FMR LLC", "315066"),
    ("Geode Capital Management, LLC", "1214717"),
    ("Vanguard Group Inc", "102909"),
]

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
        configure_http(proxy=proxy, timeout=300.0)
    else:
        configure_http(timeout=300.0)
    _configured = True


def _num(value):
    """转成 int/float；转不了或为空记 None。"""
    if value is None:
        return None
    try:
        import math

        if isinstance(value, float) and math.isnan(value):
            return None
    except Exception:
        pass
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if f == int(f):
        return int(f)
    return round(f, 4)


def _fetch_insider_trades(company, ticker):
    """最近 90 天 Form 4 交易行（最新在前）。"""
    since = (date.today() - timedelta(days=INSIDER_DAYS)).isoformat()
    filings = company.get_filings(form="4", filing_date=f"{since}:")
    filings = list(filings)[:MAX_FORM4_FILINGS]
    records = []
    for filing in filings:
        if len(records) >= MAX_TRADE_RECORDS:
            break
        try:
            obj = filing.obj()
            df = obj.get_ownership_summary().to_dataframe()
        except Exception:
            continue
        try:
            rows = df.to_dict("records")
        except Exception:
            continue
        for row in rows:
            if len(records) >= MAX_TRADE_RECORDS:
                break
            shares = _num(row.get("Shares"))
            price = _num(row.get("Price"))
            value = _num(row.get("Value"))
            if value is None and shares is not None and price is not None:
                value = round(float(shares) * float(price), 2)
            # Date 列可能是 datetime，统一成 YYYY-MM-DD
            raw_date = row.get("Date")
            if raw_date is None:
                date_str = None
            elif hasattr(raw_date, "strftime"):
                date_str = raw_date.strftime("%Y-%m-%d")
            else:
                date_str = str(raw_date).split(" ")[0]
            form_raw = str(row.get("Form") or "4")
            records.append(
                {
                    "date": date_str,
                    "insider_name": str(row.get("Insider")) if row.get("Insider") is not None else None,
                    "title": str(row.get("Position")) if row.get("Position") is not None else None,
                    "transaction_type": str(row.get("Transaction Type"))
                    if row.get("Transaction Type") is not None
                    else None,
                    "shares": shares,
                    "price": price,
                    "value": value,
                    "shares_owned_after": _num(row.get("Remaining Shares")),
                    "form": "4" if "4" in form_raw else form_raw,
                    "source_url": str(getattr(filing, "filing_url", "") or ""),
                }
            )
    # 交易日降序（同一日保持申报顺序）
    records.sort(key=lambda r: (str(r["date"] or ""),), reverse=True)
    return records


def _manager_latest_13f(cik):
    """某管理人的最新一份 13F-HR filing；取不到返回 None。"""
    from edgar import Company

    try:
        company = Company(str(cik))
    except Exception:
        return None, None
    try:
        filings = [f for f in company.get_filings(form="13F-HR") if str(f.form).strip() == "13F-HR"]
    except Exception:
        return None, None
    if not filings:
        return None, None
    filings = sorted(filings, key=lambda f: str(getattr(f, "filing_date", "")), reverse=True)
    return company, filings[0]


def _holdings_for_tickers(filing):
    """解析一份 13F-HR 的持仓表，返回 {TICKER: (shares, value)}（普通股行）。"""
    from edgar.thirteenf import ThirteenF

    tf = ThirteenF(filing)
    holdings = tf.holdings
    try:
        df = holdings.data if hasattr(holdings, "data") else holdings
        rows = df.to_dict("records")
    except Exception:
        return {}
    out = {}
    for row in rows:
        ticker = str(row.get("Ticker") or "").strip().upper()
        if not ticker:
            continue
        put_call = row.get("PutCall")
        if put_call is not None and str(put_call).strip():
            continue  # 期权行不算持股
        if str(row.get("Type") or "").strip().lower() not in ("", "shares"):
            continue
        shares = _num(row.get("SharesPrnAmount"))
        value = _num(row.get("Value"))
        if shares is None:
            continue
        prev_shares, prev_value = out.get(ticker, (0, 0))
        out[ticker] = (
            prev_shares + shares,
            (prev_value or 0) + (value or 0) if value is not None else prev_value,
        )
    return out


def _fetch_institutional_holdings(companies, tickers):
    """四家（或更少）管理人的最新 13F 持仓；返回每只股票的持仓结构。"""
    # 先取各候选管理人的最新 13F-HR 与报告期
    managers = []
    for display_name, cik in MANAGER_CANDIDATES:
        mcompany, filing = _manager_latest_13f(cik)
        if filing is None:
            continue
        period = str(getattr(filing, "period_of_report", "") or "")
        if not period:
            continue
        managers.append(
            {
                "display_name": display_name,
                "company_name": str(getattr(mcompany, "name", "") or display_name),
                "filing": filing,
                "period": period,
            }
        )
    if not managers:
        raise RuntimeError("没有取到任何管理人的 13F-HR")
    # 最新报告期；落后最新报告期一季以上（>120 天）的管理人跳过
    newest = max(m["period"] for m in managers)
    try:
        newest_d = date.fromisoformat(newest)
    except ValueError:
        newest_d = None
    kept = []
    excluded = []
    for m in managers:
        try:
            d = date.fromisoformat(m["period"])
        except ValueError:
            continue
        if newest_d is not None and (newest_d - d).days > 120:
            # 报告期太旧，不拿旧持仓冒充最新；但排除原因要记下来，
            # 让空间展示时原样标出覆盖缺口（例如先锋领航）。
            excluded.append({
                "holder_name": m["company_name"],
                "latest_report_date": m["period"],
                "reason": "13F 报告期落后最新报告期一季以上（>120 天），不拿旧持仓冒充最新持仓",
            })
            continue
        kept.append(m)
    if not kept:
        raise RuntimeError("候选管理人的 13F 报告期全部过期")
    as_of = max(m["period"] for m in kept)

    # 每家 13F 只解析一次，顺带取所有要查的股票
    wanted = [t.upper() for t in tickers]
    per_ticker_holders = {t: [] for t in wanted}
    for m in kept:
        try:
            positions = _holdings_for_tickers(m["filing"])
        except Exception:
            continue
        for t in wanted:
            if t in positions:
                shares, value = positions[t]
                per_ticker_holders[t].append(
                    {
                        "holder_name": m["company_name"],
                        "shares": shares,
                        "value": value,
                        "report_date": m["period"],
                    }
                )
    # 每只股票的发行股数（最新封面值），用来算单家占比
    shares_out = {}
    for t in wanted:
        try:
            shares_out[t] = float(companies[t].shares_outstanding)
        except Exception:
            shares_out[t] = None
    out = {}
    for t in wanted:
        holders = sorted(per_ticker_holders[t], key=lambda h: h["shares"], reverse=True)
        top = []
        for h in holders:
            pct = None
            so = shares_out.get(t)
            if so:
                pct = round(h["shares"] / so, 4)
            top.append(
                {
                    "holder_name": h["holder_name"],
                    "shares": h["shares"],
                    "pct": pct,
                    "value": h["value"],
                    "report_date": h["report_date"],
                }
            )
        out[t] = {
            "as_of": as_of,
            "n_holders": None,  # EDGAR 无反向查询接口，无法数全市场持仓人数
            "pct_held": None,  # 同上，机构合计持股未知
            "top_holders": top,
            # 被排除的管理人（报告期过旧）：空间展示时须原样标出覆盖缺口。
            "excluded_holders": list(excluded),
        }
    return out


def fetch_ownership(tickers=("NVDA", "MU", "INTC", "HOOD", "SNDK", "SPCX", "XE")):
    """取多只股票的内部人交易与机构持仓。

    返回 {"NVDA": {...}, ...}；单只失败不阻塞其他只，失败的那只返回
    {"ticker": ..., "error": "...原文..."}。
    """
    _ensure_edgar_ready()
    from edgar import Company

    tickers = [str(t).upper() for t in tickers]
    companies = {}
    out = {}
    for ticker in tickers:
        try:
            companies[ticker] = Company(ticker)
        except Exception as exc:
            out[ticker] = {"ticker": ticker, "error": f"{type(exc).__name__}: {exc}"}
    inst = {}
    if companies:
        try:
            inst = _fetch_institutional_holdings(
                companies, list(companies.keys())
            )
        except Exception as exc:
            for ticker in companies:
                if ticker not in out:
                    out[ticker] = {"ticker": ticker, "error": f"{type(exc).__name__}: {exc}"}
    for ticker in tickers:
        if ticker in out:
            continue
        fetched_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        try:
            insider = _fetch_insider_trades(companies[ticker], ticker)
        except Exception as exc:
            out[ticker] = {"ticker": ticker, "error": f"{type(exc).__name__}: {exc}"}
            continue
        out[ticker] = {
            "ticker": ticker,
            "fetched_at": fetched_at,
            "source": SOURCE,
            "insider_trades": insider,
            "institutional_holdings": inst.get(
                ticker,
                {"as_of": None, "n_holders": None, "pct_held": None, "top_holders": []},
            ),
        }
    return out


if __name__ == "__main__":
    import json
    import sys

    tickers = tuple(sys.argv[1:]) if len(sys.argv) > 1 else ("NVDA", "MU", "INTC", "HOOD", "SNDK", "SPCX", "XE")
    print(json.dumps(fetch_ownership(tickers), ensure_ascii=False, indent=2))

# 管线调用点名：fetch_all.py 调 mod.fetch(...)，与本模块主函数同义。
fetch = fetch_ownership
