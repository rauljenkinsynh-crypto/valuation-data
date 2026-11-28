# -*- coding: utf-8 -*-
"""测试桩（stub），不是真正的 edgartools 模块：只用于验证 fetch_all.py 里
financials_edgartools 源的调用点（签名与返回结构）。

真实模块由另一路并行交付，集成时放到 scripts/fetch_financials.py。
本文件绝不放进 staging 的 scripts/ 目录，只留在 tests/stubs/。
"""


def fetch(tickers=("NVDA", "MU", "INTC")):
    out = {}
    for t in tickers:
        out[t] = {
            "ticker": t,
            "fetched_at": "2026-11-28T00:00:00Z",
            "source": "edgartools 6.4.0 / SEC EDGAR (stub)",
            "annual": [
                {"fiscal_year_end": "2026-01-25", "revenue": 215938,
                 "gross_profit": 153463, "operating_income": 130387,
                 "net_income": 120067, "ocf": 102718, "capex": 6042,
                 "fcf": 96676, "cash": 10605, "debt": 8468,
                 "shares_diluted": 24514, "gross_margin": 0.711,
                 "operating_margin": 0.604, "net_margin": 0.556,
                 "revenue_yoy": 0.654}
            ],
            "quarterly": [
                {"period_end": "2026-07-26", "revenue": 177837,
                 "gross_profit": None, "operating_income": 117270,
                 "net_income": 118010, "ocf": 74421, "capex": 4434,
                 "fcf": 69987, "cash": 22443, "debt": 33366,
                 "shares_diluted": 24338, "gross_margin": None,
                 "operating_margin": 0.66, "net_margin": 0.664,
                 "revenue_yoy": None}
            ],
        }
    return out
