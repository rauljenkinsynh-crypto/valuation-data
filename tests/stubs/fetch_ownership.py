# -*- coding: utf-8 -*-
"""测试桩（stub），不是真正的 edgartools 模块：只用于验证 fetch_all.py 里
ownership 源的调用点（签名与返回结构）。

真实模块由另一路并行交付，集成时放到 scripts/fetch_ownership.py。
本文件绝不放进 staging 的 scripts/ 目录，只留在 tests/stubs/。

桩覆盖三种返回形态：NVDA 正常（含内部人交易与机构持仓）、
MU 取不到（两字段均为 null）、INTC 单只失败（error 字典，不抛错）。
"""


def fetch(tickers=("NVDA", "MU", "INTC")):
    out = {}
    for t in tickers:
        if t == "NVDA":
            out[t] = {
                "ticker": "NVDA",
                "fetched_at": "2026-11-28T00:00:00Z",
                "source": "edgartools 6.4.0 / SEC EDGAR (stub)",
                "insider_trades": [
                    {"date": "2026-11-20", "insider_name": "Jane Doe",
                     "title": "Chief Financial Officer", "transaction_type": "S",
                     "shares": 10000, "price": 148.50, "value": 1485000,
                     "shares_owned_after": 120000, "form": "4",
                     "source_url": "https://www.sec.gov/Archives/edgar/data/1045810/stub.htm"},
                    {"date": "2026-11-10", "insider_name": "John Roe",
                     "title": "Director", "transaction_type": "P",
                     "shares": 5000, "price": 139.20, "value": 696000,
                     "shares_owned_after": 45000, "form": "4",
                     "source_url": "https://www.sec.gov/Archives/edgar/data/1045810/stub2.htm"},
                ],
                "institutional_holdings": {
                    "as_of": "2026-09-30",
                    "n_holders": 5123,
                    "pct_held": 0.68,
                    "top_holders": [
                        {"holder_name": "Vanguard Group Inc", "shares": 2100000000,
                         "pct": 0.086, "value": 311850000000, "report_date": "2026-09-30"},
                        {"holder_name": "BlackRock Inc", "shares": 1750000000,
                         "pct": 0.072, "value": 259875000000, "report_date": "2026-09-30"},
                    ],
                    "excluded_holders": [
                        {"holder_name": "State Street Corp", "latest_report_date": "2025-12-31",
                         "reason": "13F 报告期落后最新报告期一季以上（>120 天），不拿旧持仓冒充最新持仓"},
                    ],
                },
            }
        elif t == "MU":
            out[t] = {
                "ticker": "MU",
                "fetched_at": "2026-11-28T00:00:00Z",
                "source": "edgartools 6.4.0 / SEC EDGAR (stub)",
                "insider_trades": None,
                "institutional_holdings": None,
            }
        elif t == "INTC":
            out[t] = {"ticker": "INTC",
                      "error": "edgartools insider endpoint returned no rows for INTC"}
    return out
