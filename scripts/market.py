# -*- coding: utf-8 -*-
"""市场数据：Yahoo chart v8 现价与 beta、yfinance 共识与同业倍数。

价格与 beta 优先标准库 urllib 走 chart v8（probe 已验证本机 200，无需 crumb/cookie）；
chart 在 Actions 共享出口会被限流 429（2026-11-28 首次运行实测）：
_chart_json 做 host 轮换 + 429 退避重试 + 同趟缓存去重，仍失败时
fetch_price/fetch_beta/fetch_year_end_prices 走 yfinance history 兜底
（同一趟共识源走 yfinance 正常，已证明该路在 Actions 里通）。
共识与同业倍数用 yfinance（workflow pip 安装；本机须先装 yfinance 才能跑 consensus 源）。

beta 算法与试点脚本一致：5 年周收益率对数回归（复权收盘价，优先 adjclose），
对标 ^GSPC；周对数收益率按时间戳对齐后取交集，取较短一方的长度。
"""
import datetime
import json
import math
import random
import time
import urllib.error
import urllib.request

CHROME_UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"}
# 2026-11-28 Actions 首次运行：price 源在 GitHub 共享出口被 Yahoo 限流 429。
# 同一趟共识源走 yfinance 正常，说明 yfinance 路在 Actions 里通。
# 修复三件套（本模块）：chart host 轮换 + 429/5xx 退避重试 + 同趟缓存去重；
# chart 多次失败时 fetch_price/fetch_beta/fetch_year_end_prices 走 yfinance 兜底。
CHART_HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
_CHART_URL_TMPL = "https://{host}/v8/finance/chart/{sym}?range={rng}&interval={interval}"
_CHART_CACHE = {}
SPX = "^GSPC"


def _is_retryable(exc):
    """只有 429/5xx/超时/断连才重试；其他 4xx（如 404）直接抛，不浪费时间。"""
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or 500 <= exc.code < 600
    return isinstance(exc, (urllib.error.URLError, TimeoutError, ConnectionError))


def _chart_json(symbol, rng, interval, timeout=60, sleep_fn=None, attempts=3):
    """chart v8 取数：host 轮换 + 429/5xx 退避重试 + 进程内缓存。

    同一趟里同一 (symbol, rng, interval) 只取一次：^GSPC 的 5 年周线等
    不再每只票重复取，全趟 chart 请求从 23 次降到 17 次。
    sleep_fn 供测试注入（默认 time.sleep）；attempts 默认 3 次
    （query2 → query1 → query2），退避 5s/10s + 0–2s 抖动。
    """
    sleep = sleep_fn or time.sleep
    key = (symbol, rng, interval)
    if key in _CHART_CACHE:
        return _CHART_CACHE[key]
    last_exc = None
    for i in range(attempts):
        host = CHART_HOSTS[i % len(CHART_HOSTS)]
        url = _CHART_URL_TMPL.format(host=host, sym=symbol, rng=rng, interval=interval)
        try:
            req = urllib.request.Request(url, headers=CHROME_UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    raise ValueError("Yahoo chart HTTP %s: %s" % (resp.status, symbol))
                doc = json.load(resp)
            _CHART_CACHE[key] = doc
            return doc
        except Exception as exc:  # noqa: BLE001 - 429/5xx 才重试，其余直接抛
            last_exc = exc
            if not _is_retryable(exc) or i >= attempts - 1:
                raise
            sleep(5.0 * (2 ** i) + random.uniform(0, 2))
    raise last_exc


def _yf_closes(symbol, period, interval):
    """yfinance history 取 (timestamp, 收盘价) 序列：chart v8 多次失败时的兜底。

    Actions 首次运行（2026-11-28）共识源走 yfinance 正常，证明 yfinance 路
    在 Actions 出口通；chart v8 同一趟 429。优先 Adj Close，缺失用 Close。
    """
    tk = _yf_ticker(symbol)
    hist = tk.history(period=period, interval=interval)
    if hist is None or getattr(hist, "empty", True):
        raise ValueError("yfinance 无历史数据：%s" % symbol)
    idx = list(hist.index)
    col = "Adj Close" if "Adj Close" in hist else "Close"
    vals = list(hist[col])
    out = []
    for t, v in zip(idx, vals):
        if v is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if math.isnan(fv):
            continue
        ts = t.timestamp() if hasattr(t, "timestamp") else None
        if ts is None:
            continue
        out.append((ts, fv))
    out.sort(key=lambda x: x[0])
    if not out:
        raise ValueError("yfinance 历史数据无可用收盘价：%s" % symbol)
    return out


def _series(symbol, rng, freq, timeout=60):
    """取 (timestamp, 收盘价) 序列：先 chart v8，失败走 yfinance。返回 (bars, source)。"""
    try:
        doc = _chart_json(symbol, rng, freq, timeout=timeout)
        return _closes(doc["chart"]["result"][0]), "Yahoo chart v8"
    except Exception:
        return _yf_closes(symbol, rng, freq), "Yahoo/yfinance history（chart v8 兜底）"


def _closes(result):
    """从 chart result 取 (timestamp, adjclose-or-close) 序列（去 None，按时间排序）。"""
    ind = result.get("indicators", {})
    quote = (ind.get("quote") or [{}])[0]
    closes = quote.get("close") or []
    adj = (ind.get("adjclose") or [{}])[0].get("adjclose") or []
    ts = result.get("timestamp") or []
    out = []
    for i, t in enumerate(ts):
        v = None
        if i < len(adj) and adj[i] is not None:
            v = adj[i]
        elif i < len(closes) and closes[i] is not None:
            v = closes[i]
        if v is not None:
            out.append((t, float(v)))
    out.sort(key=lambda x: x[0])
    return out


def _log_returns(series):
    return [math.log(series[i + 1][1] / series[i][1]) for i in range(len(series) - 1)]


def ols_beta(stock_returns, market_returns):
    """OLS 回归 beta = Cov(stock, mkt) / Var(mkt)，同时返回相关系数与样本数。"""
    n = min(len(stock_returns), len(market_returns))
    if n < 10:
        raise ValueError("beta 回归样本不足：n=%d" % n)
    x = stock_returns[-n:]
    y = market_returns[-n:]
    mx = sum(x) / n
    my = sum(y) / n
    cov = sum((a - mx) * (b - my) for a, b in zip(x, y))
    var_m = sum((b - my) ** 2 for b in y)
    var_s = sum((a - mx) ** 2 for a in x)
    if var_m == 0:
        raise ValueError("市场收益率方差为 0，无法算 beta")
    beta = cov / var_m
    corr = cov / math.sqrt(var_m * var_s) if var_s else None
    return {"beta": beta, "correlation": corr, "n": n}


def fetch_price(symbol, as_of=None, timeout=60):
    """取收盘价。

    as_of 为 None 时取最新一根日线；给定 YYYY-MM-DD 时取该日及之前最后一根日线
    （用于复现试点估值日 2026-11-27 的收盘价）。
    返回 {"price", "date", "previous_close", "source"}；date 为该根日线的 UTC 日期。
    chart v8 在 Actions 共享出口会被限流 429（2026-11-28 首次运行实测），
    失败时走 yfinance 兜底（同一趟共识源已证明 yfinance 路在 Actions 里通）。
    """
    try:
        doc = _chart_json(symbol, "1mo", "1d", timeout=timeout)
        result = doc["chart"]["result"][0]
        bars = _closes(result)
        source = "Yahoo chart v8 (query2/query1.finance.yahoo.com/v8/finance/chart)"
    except Exception:
        period = "5y" if as_of else "1mo"
        bars = _yf_closes(symbol, period, "1d")
        source = "Yahoo/yfinance history（chart v8 兜底）"
    if not bars:
        raise ValueError("Yahoo chart 无日线数据：%s" % symbol)
    as_of_ts = None
    if as_of:
        d = datetime.date.fromisoformat(as_of)
        as_of_ts = datetime.datetime(d.year, d.month, d.day, 23, 59, 59,
                                     tzinfo=datetime.timezone.utc).timestamp()
    eligible = [b for b in bars if as_of_ts is None or b[0] <= as_of_ts]
    if not eligible:
        raise ValueError("Yahoo chart 在 %s 之前无日线数据：%s" % (as_of, symbol))
    ts, price = eligible[-1]
    prev = eligible[-2][1] if len(eligible) >= 2 else None
    date = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).date().isoformat()
    return {"price": price, "date": date, "previous_close": prev,
            "source": source}


def fetch_beta(symbol, as_of=None, timeout=90, freq="1wk", rng="5y"):
    """5 年收益率对数回归 beta（对标 ^GSPC）。

    freq="1wk" 为周频（基础口径，与试点一致）；freq="1mo" 为月频（MU 悲观情景
    WACC 与交叉核对用）。as_of 给定时，只用截至日及之前的 K 线（复现试点口径）。
    返回 {"beta", "correlation", "n", "as_of", "source"}。
    """
    bars_s, src_s = _series(symbol, rng, freq, timeout=timeout)
    bars_m, src_m = _series(SPX, rng, freq, timeout=timeout)
    as_of_ts = None
    if as_of:
        d = datetime.date.fromisoformat(as_of)
        as_of_ts = datetime.datetime(d.year, d.month, d.day, 23, 59, 59,
                                     tzinfo=datetime.timezone.utc).timestamp()
    if as_of_ts is not None:
        bars_s = [b for b in bars_s if b[0] <= as_of_ts]
        bars_m = [b for b in bars_m if b[0] <= as_of_ts]
    # 按周对齐：取双方时间戳交集（周线时间戳基本一致；取交集后按时间排序）
    map_m = dict(bars_m)
    common_ts = sorted(set(t for t, _v in bars_s) & set(map_m))
    s_aligned = [(t, dict(bars_s)[t]) for t in common_ts]
    m_aligned = [(t, map_m[t]) for t in common_ts]
    r = ols_beta(_log_returns(s_aligned), _log_returns(m_aligned))
    src = src_s if src_s == src_m else "Yahoo chart v8 + yfinance history（混合）"
    return {"beta": r["beta"], "correlation": r["correlation"], "n": r["n"],
            "freq": freq, "source": src,
            "as_of": as_of or datetime.datetime.fromtimestamp(
                common_ts[-1], datetime.timezone.utc).date().isoformat()}


def fetch_year_end_prices(symbol, year_end_dates, timeout=60):
    """取若干财年年末收盘价（财年年末最后一个交易日及之前的最后一根日线）。

    year_end_dates: ["2022-01-30", ...]。返回 {date: {"price", "trade_date"}}；
    取不到的日期记 None（不编数）。chart 失败时走 yfinance 兜底。
    """
    try:
        doc = _chart_json(symbol, "10y", "1d", timeout=timeout)
        bars = _closes(doc["chart"]["result"][0])
    except Exception:
        bars = _yf_closes(symbol, "10y", "1d")
    out = {}
    for end in year_end_dates:
        d = datetime.date.fromisoformat(end)
        ts = datetime.datetime(d.year, d.month, d.day, 23, 59, 59,
                               tzinfo=datetime.timezone.utc).timestamp()
        eligible = [b for b in bars if b[0] <= ts]
        if not eligible:
            out[end] = None
            continue
        t, price = eligible[-1]
        out[end] = {"price": price,
                    "trade_date": datetime.datetime.fromtimestamp(
                        t, datetime.timezone.utc).date().isoformat()}
    return out


# ---------------- yfinance：共识与同业（lazy import，缺库时抛错由调用方记 failed） ----------------

def _yf_ticker(symbol):
    import yfinance as yf
    return yf.Ticker(symbol)


def fetch_consensus(symbol, as_of=None):
    """yfinance 共识：目标价、分析师家数、评级、评级分布、近 30 天上下调。

    as_of 为估值日（默认取数日）；30 天窗口为 [as_of-30 天, as_of]。
    取不到的字段记 null，不编数。评级分布合计与 numberOfAnalystOpinions
    口径可能不一致（试点已发现），原样并列，不调和。
    """
    tk = _yf_ticker(symbol)
    info = tk.info or {}
    if as_of:
        as_of_d = datetime.date.fromisoformat(as_of)
    else:
        as_of_d = datetime.date.today()
    out = {
        "ticker": symbol,
        "source": "Yahoo/yfinance (info / recommendations / upgrades_downgrades)",
        "as_of": as_of_d.isoformat(),
        "price": info.get("currentPrice") or info.get("regularMarketPrice"),
        "previous_close": info.get("previousClose"),
        "target": {
            "mean": info.get("targetMeanPrice"),
            "median": info.get("targetMedianPrice"),
            "high": info.get("targetHighPrice"),
            "low": info.get("targetLowPrice"),
        },
        "analysts": {
            "count": info.get("numberOfAnalystOpinions"),
            "recommendation_key": info.get("recommendationKey"),
            "recommendation_mean": info.get("recommendationMean"),
            "average_rating": info.get("averageAnalystRating"),
        },
        "fifty_two_week": {"high": info.get("fiftyTwoWeekHigh"),
                           "low": info.get("fiftyTwoWeekLow")},
        "market_cap_usd": info.get("marketCap"),
        "forward_eps": info.get("forwardEps"),
        "trailing_eps": info.get("trailingEps"),
        "beta_yahoo": info.get("beta"),
        "roe_yahoo": info.get("returnOnEquity"),
        "distribution": None,
        "upgrades_downgrades_30d": None,
    }
    # 评级分布（当前周期 0m 与前 3 个月）
    try:
        rec = tk.recommendations
        if rec is not None and len(rec) > 0:
            dist = {}
            for _, row in rec.iterrows():
                period = str(row.get("period"))
                dist[period] = {
                    "strong_buy": _int_or_none(row.get("strongBuy")),
                    "buy": _int_or_none(row.get("buy")),
                    "hold": _int_or_none(row.get("hold")),
                    "sell": _int_or_none(row.get("sell")),
                    "strong_sell": _int_or_none(row.get("strongSell")),
                }
                vals = [v for v in dist[period].values() if v is not None]
                dist[period]["total"] = sum(vals) if vals else None
            out["distribution"] = dist
    except Exception:
        out["distribution"] = None
    # 近 30 天上下调
    try:
        ud = tk.upgrades_downgrades
        if ud is not None and len(ud) > 0:
            start = as_of_d - datetime.timedelta(days=30)
            n_up = n_down = n_main = n_reit = n_init = 0
            n_pt_up = n_pt_down = 0
            latest = None
            count_30d = 0
            for gd_idx, row in ud.iterrows():
                # yfinance 的 upgrades_downgrades 里 GradeDate 是索引（DatetimeIndex），
                # 不是列——旧代码用 row.get("GradeDate") 永远取不到，导致 count 恒为 0、
                # latest_record_date 恒为 null（2026-11-28 实测：三只票本地均有 783–980 行，
                # 但线上 consensus.json 里全是 count 0）。索引优先，列兜底。
                gd = row.get("GradeDate")
                if gd is None:
                    gd = gd_idx
                if gd is None:
                    continue
                try:
                    gd_date = gd.date() if hasattr(gd, "date") else datetime.date.fromisoformat(str(gd)[:10])
                except Exception:
                    continue
                if latest is None or gd_date > datetime.date.fromisoformat(latest):
                    latest = gd_date.isoformat()
                if not (start <= gd_date <= as_of_d):
                    continue
                count_30d += 1
                action = str(row.get("Action") or "").lower()
                if action == "up":
                    n_up += 1
                elif action == "down":
                    n_down += 1
                elif action == "main":
                    n_main += 1
                elif action == "reit":
                    n_reit += 1
                elif action == "init":
                    n_init += 1
                # 列名在 yfinance 1.8.0 里是小写 priceTargetAction（旧代码写的大写
                # PriceTargetAction 永远取不到，raises/lowers 恒为 0）；大小写都试。
                pt_action = str(row.get("priceTargetAction")
                                or row.get("PriceTargetAction") or "")
                if pt_action.lower() == "raises":
                    n_pt_up += 1
                elif pt_action.lower() == "lowers":
                    n_pt_down += 1
            out["upgrades_downgrades_30d"] = {
                "window_start": start.isoformat(), "window_end": as_of_d.isoformat(),
                "count": count_30d, "up": n_up, "down": n_down, "maintain": n_main,
                "reiterate": n_reit, "initiate": n_init,
                "price_target_raises": n_pt_up, "price_target_lowers": n_pt_down,
                "latest_record_date": latest,
            }
    except Exception:
        out["upgrades_downgrades_30d"] = None
    return out


def fetch_peer_info(symbols):
    """yfinance info 取同业倍数：forwardPE / enterpriseToEbitda / enterpriseToRevenue /
    priceToBook / beta / returnOnEquity。

    返回 {symbol: {"forward_pe", "ev_ebitda", "ev_sales", "pb", "price", "beta", "roe",
    "fetched": True}}；单只失败记 {"fetched": False, "error": ...}，不阻塞其他只。
    """
    out = {}
    for sym in symbols:
        try:
            info = _yf_ticker(sym).info or {}
            out[sym] = {
                "forward_pe": _float_or_none(info.get("forwardPE")),
                "trail_pe": _float_or_none(info.get("trailingPE")),
                "ev_ebitda": _float_or_none(info.get("enterpriseToEbitda")),
                "ev_sales": _float_or_none(info.get("enterpriseToRevenue")),
                "pb": _float_or_none(info.get("priceToBook")),
                "price": _float_or_none(info.get("currentPrice") or info.get("regularMarketPrice")),
                "beta": _float_or_none(info.get("beta")),
                "roe": _float_or_none(info.get("returnOnEquity")),
                "fetched": True,
            }
        except Exception as exc:  # noqa: BLE001 - 单只失败只记，不阻塞
            out[sym] = {"fetched": False, "error": repr(exc)[:200]}
    return out


def _int_or_none(v):
    try:
        if v is None or (isinstance(v, float) and math.isnan(v)):
            return None
        return int(v)
    except Exception:
        return None


def _float_or_none(v):
    try:
        if v is None or (isinstance(v, float) and math.isnan(v)):
            return None
        return float(v)
    except Exception:
        return None
