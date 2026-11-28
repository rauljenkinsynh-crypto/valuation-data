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
回退链见 fetch_beta：主口径失败时依次走 yfinance 周线、akshare 周线（同花顺
开源，新浪静态数据接口，只补历史、不取现价）、日频回归、info beta、行业 beta；
价格与 beta 彻底拆开（fetch_all.run_price），beta 再难取也不拖死价格。
每档 beta 记录的 source 写清实际口径，basis 标实测/回退/估算。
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
AKSHARE_SPX_SYMBOL = ".INX"  # akshare（新浪接口）里的标普 500 代码，诊断实测可用
_AKSHARE_WEEKLY_CACHE = {}  # 同趟内 akshare 周线只取一次（个股 + 指数各一）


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


def _today_utc():
    """今天（UTC 日期）：供 fetch_price 判断最新日线是否断档；测试可桩该函数。"""
    return datetime.date.today()


def _yf_info_price(symbol):
    """yfinance info 现价：currentPrice/regularMarketPrice + regularMarketTime。

    只在 chart/yfinance 日线缺失估值日收盘时作补齐用。返回
    {"price", "market_date", "previous_close"}；market_date 为
    regularMarketTime 的 UTC 日期（即该现价对应的交易日）。现价取不到时抛错。
    """
    info = _yf_ticker(symbol).info or {}
    price = _float_or_none(info.get("currentPrice") or info.get("regularMarketPrice"))
    if price is None:
        raise ValueError("Yahoo info 无现价：%s" % symbol)
    market_date = None
    if info.get("regularMarketTime") is not None:
        try:
            market_date = datetime.datetime.fromtimestamp(
                float(info["regularMarketTime"]),
                datetime.timezone.utc).date().isoformat()
        except (TypeError, ValueError, OverflowError):
            market_date = None
    return {"price": price, "market_date": market_date,
            "previous_close": _float_or_none(info.get("previousClose"))}


def fetch_price(symbol, as_of=None, timeout=60):
    """取收盘价。

    as_of 为 None 时取最新一根日线；给定 YYYY-MM-DD 时取该日及之前最后一根日线
    （用于复现试点估值日 2026-11-27 的收盘价）。
    返回 {"price", "date", "previous_close", "source",
    "price_filled_from_info", "chart_last_close_date"}；date 为该根日线的 UTC 日期。
    chart v8 在 Actions 共享出口会被限流 429（2026-11-28 首次运行实测），
    失败时走 yfinance 兜底（同一趟共识源已证明 yfinance 路在 Actions 里通）。

    拆股后收盘断档（2026-11-28 实测：SNDK 8:1 拆股后 chart v8 日线
    11-20/23/24/25/27 五根收盘全为 null，_closes 丢 null 行后静默取了 11-19 的
    94.39 美元，估值日被悄悄写成 2026-11-19）：估值日收盘取不到时不得静默取
    旧价——优先用 Yahoo info 现价补齐（须核对 info 的 regularMarketTime 日期
    与估值日一致），补不到就抛错（由 run_price 记该只 price_error，
    _price_beta 走上次 valuations.json 并标 stale）。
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
    filled = False
    chart_last_close_date = date
    if as_of is not None:
        if date != as_of:
            # 估值日收盘缺失（拆股后断档等）：info 现价补齐，须核对交易日；
            # 交易日对不上或 info 取不到都抛错，不静默取旧价。
            try:
                info = _yf_info_price(symbol)
            except Exception as exc:
                raise ValueError(
                    "%s 估值日 %s 收盘缺失（日线最后可用收盘 %s），Yahoo info 现价"
                    "无法补齐（%s），不静默取旧价" % (symbol, as_of, date, repr(exc)[:200]))
            if info["market_date"] != as_of:
                raise ValueError(
                    "%s 估值日 %s 收盘缺失（日线最后可用收盘 %s），Yahoo info 现价对应"
                    "交易日为 %s，无法补齐估值日收盘，不静默取旧价"
                    % (symbol, as_of, date, info["market_date"]))
            price = info["price"]
            if info["previous_close"] is not None:
                prev = info["previous_close"]
            date = as_of
            filled = True
            source = ("Yahoo/yfinance info currentPrice（chart v8 日线自 %s 起收盘缺失，"
                      "info 现价补齐，交易日 %s）" % (chart_last_close_date, as_of))
    else:
        today = _today_utc()
        if date < today.isoformat():
            # 最新日线比今天旧：4 天以内可能是周末/节假日（正常），也可能是
            # 拆股后断档；5 天以上则超出任何正常休市间隔（周五→节后周二为 4 天），
            # 日线序列必定缺失收盘。用 info 的 regularMarketTime 区分：info 交易
            # 日更新才补齐。info 取不到时：间隔 ≤4 天沿用日线（无法证实断档，
            # 不为一次 info 抖动杀死周末趟）；间隔 >4 天抛错（由 run_price 记
            # error、_price_beta 标 stale），不静默取旧价。
            gap_days = (today - datetime.date.fromisoformat(date)).days
            try:
                info = _yf_info_price(symbol)
            except Exception as exc:
                if gap_days > 4:
                    raise ValueError(
                        "%s 最新日线收盘为 %s（早于今天 %s %d 天，超过正常休市间隔），"
                        "Yahoo info 现价无法补齐（%s），不静默取旧价"
                        % (symbol, date, today.isoformat(), gap_days, repr(exc)[:200]))
                info = None
            if info is not None and info["market_date"] is not None and info["market_date"] > date:
                price = info["price"]
                if info["previous_close"] is not None:
                    prev = info["previous_close"]
                date = info["market_date"]
                filled = True
                source = ("Yahoo/yfinance info currentPrice（chart v8 日线最后可用收盘 %s，"
                          "info 现价补齐，交易日 %s）" % (chart_last_close_date, date))
            elif gap_days > 4 and info is not None and info["market_date"] is None:
                raise ValueError(
                    "%s 最新日线收盘为 %s（早于今天 %s %d 天，超过正常休市间隔），"
                    "Yahoo info 现价无 regularMarketTime、无法核对交易日，不静默取旧价"
                    % (symbol, date, today.isoformat(), gap_days))
    return {"price": price, "date": date, "previous_close": prev,
            "source": source, "price_filled_from_info": filled,
            "chart_last_close_date": chart_last_close_date}


def _align_and_regress(bars_s, bars_m, as_of, freq, source, estimated, basis):
    """两序列按时间戳对齐后做对数收益率回归，返回 beta 记录。

    样本不足（n<10）时 ols_beta 抛 ValueError，由 fetch_beta 接回退链，不在这里
    编数。source 写清实际走的口径；basis 三档：measured（主口径实测回归）、
    fallback_regression（回退口径实测回归）、estimated（info/行业 beta 估算）。
    """
    as_of_ts = None
    if as_of:
        d = datetime.date.fromisoformat(as_of)
        as_of_ts = datetime.datetime(d.year, d.month, d.day, 23, 59, 59,
                                     tzinfo=datetime.timezone.utc).timestamp()
    if as_of_ts is not None:
        bars_s = [b for b in bars_s if b[0] <= as_of_ts]
        bars_m = [b for b in bars_m if b[0] <= as_of_ts]
    # 按时间戳对齐：取双方时间戳交集（周线时间戳基本一致；取交集后按时间排序）
    map_m = dict(bars_m)
    common_ts = sorted(set(t for t, _v in bars_s) & set(map_m))
    s_aligned = [(t, dict(bars_s)[t]) for t in common_ts]
    m_aligned = [(t, map_m[t]) for t in common_ts]
    r = ols_beta(_log_returns(s_aligned), _log_returns(m_aligned))
    return {"beta": r["beta"], "correlation": r["correlation"], "n": r["n"],
            "freq": freq, "source": source, "estimated": estimated,
            "basis": basis,
            "as_of": as_of or datetime.datetime.fromtimestamp(
                common_ts[-1], datetime.timezone.utc).date().isoformat()}


def _regression_beta(symbol, rng, freq, as_of=None, timeout=90,
                     basis="measured", source_note=""):
    """单次回归尝试：_series 取数（chart v8，失败走 yfinance）→ 对齐 → 回归。

    样本不足时抛 ValueError，由调用方接下一档回退。basis/source_note 由调用方
    按所在档位填写（主口径 measured；日频回退 fallback_regression）。
    """
    bars_s, src_s = _series(symbol, rng, freq, timeout=timeout)
    bars_m, src_m = _series(SPX, rng, freq, timeout=timeout)
    src = src_s if src_s == src_m else "Yahoo chart v8 + yfinance history（混合）"
    if source_note:
        src = src + source_note
    return _align_and_regress(bars_s, bars_m, as_of, freq, src,
                              estimated=False, basis=basis)


def _akshare_daily_bars(symbol):
    """akshare 日线 (timestamp, 收盘价)：同花顺开源库 akshare 的 stock_us_hist_sina，
    底层为新浪财经静态数据接口 finance.sina.com.cn/staticdata/us/{代码}
    （诊断 hidden_files/rerun6-diagnosis-20261128.md §4 实测：七只全能取到，
    SPCX 117 根与 Yahoo 日线一致；adjust="qfq" 前复权，与 Yahoo adjclose 的
    调整口径对齐）。只补 beta 用的历史，不取现价（MU/NVDA 新浪现价与 Yahoo
    对不上，分清之前不直取，见诊断 §4.3）。懒导入：akshare 未安装时抛错，
    由 fetch_beta 接下一档，不阻塞管线（Actions 工作流目前只装 yfinance /
    edgartools，要让本档在 Actions 里生效，须经浏览器在工作流 pip install 里
    加 akshare，另案，不属本次改动）。"""
    import akshare as ak
    df = ak.stock_us_hist_sina(symbol=symbol, adjust="qfq")
    if df is None or len(df) == 0:
        raise ValueError("akshare 无历史数据：%s" % symbol)
    dates = list(df["date"])
    closes = list(df["close"])
    out = []
    for d, v in zip(dates, closes):
        if v is None:
            continue
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if math.isnan(fv):
            continue
        try:
            ts = d.timestamp()
        except Exception:
            try:
                ts = datetime.datetime.fromisoformat(str(d)[:10]).replace(
                    tzinfo=datetime.timezone.utc).timestamp()
            except Exception:
                continue
        out.append((ts, fv))
    out.sort(key=lambda x: x[0])
    if not out:
        raise ValueError("akshare 历史数据无可用收盘价：%s" % symbol)
    return out


def _truncate_daily_gaps(bars, max_gap_days=10):
    """截断日线断档：相邻两根日线间隔 > max_gap_days 天时，只保留最后一段连续序列。

    新浪 XE 序列 2019–2025 年 0 根、最大断档 3031 天（约 8.3 年），直接全量
    合成周线会跨断档算出一根荒谬的周收益（86 根假周线）；截断后只剩 2026-04-24
    起的 151 根，与 Yahoo 日线一致。正常周末/节假日间隔 ≤ 4 天，不触发截断。
    """
    if not bars:
        return bars
    cut = 0
    for i in range(1, len(bars)):
        if (bars[i][0] - bars[i - 1][0]) > max_gap_days * 86400:
            cut = i
    return bars[cut:]


def _weekly_bars_from_daily(daily_bars):
    """日线合成周线：按 ISO 周分组，取每周最后一根日线的收盘价；时间戳记该周
    的周一 00:00 UTC（与 Yahoo 周线时间戳口径一致：周一起）。"""
    weeks = {}
    for ts, price in daily_bars:
        d = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).date()
        monday = d - datetime.timedelta(days=d.weekday())
        monday_ts = datetime.datetime(monday.year, monday.month, monday.day,
                                      tzinfo=datetime.timezone.utc).timestamp()
        weeks[monday_ts] = (monday_ts, price)  # 日线已按时间排序，后到的覆盖
    return sorted(weeks.values())


def _window_start_ts(as_of, rng):
    """回退档窗口起点（UTC 时间戳）：as_of（默认今天）往前推 rng 年。"""
    end = datetime.date.fromisoformat(as_of) if as_of else datetime.date.today()
    try:
        years = int(rng[:-1]) if rng.endswith("y") else 5
    except (TypeError, ValueError):
        years = 5
    try:
        start = end.replace(year=end.year - years)
    except ValueError:  # 2 月 29 日
        start = end.replace(year=end.year - years, day=28)
    return datetime.datetime(start.year, start.month, start.day,
                             tzinfo=datetime.timezone.utc).timestamp()


def _akshare_weekly_bars(symbol, rng="5y", as_of=None):
    """akshare 周线 (bars, source)：日线 → 截断断档 → 合成周线 → 切 rng 窗口。

    akshare 一次取全量日线，窗口在此处切（与 _series 的 rng 语义一致）。
    同趟缓存：同一 symbol 只取一次。只在 fetch_beta 的周频调用里用。
    """
    if symbol in _AKSHARE_WEEKLY_CACHE:
        bars = _AKSHARE_WEEKLY_CACHE[symbol]
    else:
        daily = _akshare_daily_bars(symbol)
        bars = _weekly_bars_from_daily(_truncate_daily_gaps(daily))
        _AKSHARE_WEEKLY_CACHE[symbol] = bars
    start_ts = _window_start_ts(as_of, rng)
    return [b for b in bars if b[0] >= start_ts], (
        "akshare/同花顺开源 stock_us_hist_sina（新浪 "
        "finance.sina.com.cn/staticdata/us，周线由日线合成，前复权 qfq；"
        "经新浪财经静态接口中转，上游行情商未核实）")


def _industry_beta(peer_symbols):
    """行业 beta：同业 info beta 的中位数（估算口径）。

    复用 fetch_peer_info（单只失败只记不阻塞）；至少一只同业有 info beta 才
    能算，否则抛错。返回 (中位数, 有效同业只数)。
    """
    peers = fetch_peer_info(list(peer_symbols))
    betas = sorted(v["beta"] for v in peers.values()
                   if isinstance(v, dict) and v.get("fetched")
                   and v.get("beta") is not None)
    if not betas:
        raise ValueError("同业均无 info beta")
    n = len(betas)
    med = betas[n // 2] if n % 2 == 1 else (betas[n // 2 - 1] + betas[n // 2]) / 2
    return med, n


def fetch_beta(symbol, as_of=None, timeout=90, freq="1wk", rng="5y",
               peer_symbols=None):
    """beta 回退链（主口径不变：5 年周收益率对数回归优先，对标 ^GSPC）。

    价格与 beta 已彻底拆开（见 fetch_all.run_price）：beta 再难取也不拖死价格。
    各档按顺序试，前一档失败才走下一档；每档的 source 字段写清实际走的口径，
    basis 标明实测还是回退/估算（measured / fallback_regression / estimated），
    estimated=True 的档（info beta、行业 beta）算出的 WACC 在 valuations.py 里
    另标估算（wacc_estimated）：
      1. 主口径：rng + freq 回归（chart v8，失败走 yfinance history），实测；
      2. yfinance 周线重取：chart 返回截断数据（n<10，如 SPCX 在沙箱里只剩 n=4）
         时，改走 yfinance history 同窗口周线取更长的序列，实测回归；
      3. akshare 周线回归（仅 freq=1wk）：同花顺开源 akshare 的 stock_us_hist_sina，
         底层为新浪静态数据接口，日线合成周线、前复权 qfq；XE 断档先截断（只取
         2026-04-24 之后）；只补历史、不取现价。实测回归；
         来源标注（用户立规）：新浪端点是国内静态接口、上游行情商未核实，source
         里须带“经新浪财经静态接口中转，上游行情商未核实”，核实上游为国外原始
         行情商之后再改标注；
      4. 日频回归：同窗口日线回归，仍不足改 1 年窗口日线，freq 标 1d，实测回归；
      5. Yahoo info 自身 beta（fetch_consensus 已读 beta_yahoo 的路子），估算；
      6. 行业 beta：peer_symbols 的同业 info beta 中位数，估算；
      都取不到才抛单只 ValueError（由 run_price 记该只 error，不杀整源）。
    freq="1wk" 为周频（基础口径，与试点一致）；freq="1mo" 为月频（MU 悲观情景
    WACC 与交叉核对用）。as_of 给定时，只用截至日及之前的 K 线（复现试点口径）。
    返回 {"beta", "correlation", "n", "freq", "source", "estimated", "basis",
    "as_of"}；估算档另有 "peers_n"（行业 beta 有效同业只数）。
    """
    errors = []
    # 1. 主口径回归
    try:
        return _regression_beta(symbol, rng, freq, as_of, timeout)
    except Exception as exc:  # noqa: BLE001 - 接回退链
        errors.append("主口径 %s %s 回归：%s" % (rng, freq, repr(exc)[:200]))
    # 2. yfinance 周线重取（chart 截断时换路取更长序列）
    try:
        bars_s = _yf_closes(symbol, rng, freq)
        bars_m = _yf_closes(SPX, rng, freq)
        return _align_and_regress(
            bars_s, bars_m, as_of, freq,
            "Yahoo/yfinance history %s %s（chart 数据截断回退）" % (rng, freq),
            estimated=False, basis="fallback_regression")
    except Exception as exc:  # noqa: BLE001 - 接回退链
        errors.append("yfinance %s %s 重取：%s" % (rng, freq, repr(exc)[:200]))
    # 3. akshare 周线回归（仅周频；Yahoo 两路之后第三级，只补历史、不取现价）
    if freq == "1wk":
        try:
            bars_s, _src_s = _akshare_weekly_bars(symbol, rng, as_of)
            bars_m, _src_m = _akshare_weekly_bars(AKSHARE_SPX_SYMBOL, rng, as_of)
            return _align_and_regress(
                bars_s, bars_m, as_of, freq,
                "akshare/同花顺开源 stock_us_hist_sina %s 周线（新浪 "
                "finance.sina.com.cn/staticdata/us，日线合成，前复权 qfq；"
                "经新浪财经静态接口中转，上游行情商未核实）" % rng,
                estimated=False, basis="fallback_regression")
        except Exception as exc:  # noqa: BLE001 - 接回退链
            errors.append("akshare %s 周线：%s" % (rng, repr(exc)[:200]))
    # 4. 日频回归：同窗口日线，仍不足改 1 年窗口日线
    for daily_rng in dict.fromkeys((rng, "1y")):
        try:
            return _regression_beta(symbol, daily_rng, "1d", as_of, timeout,
                                    basis="fallback_regression",
                                    source_note="（%s %s 样本不足，日频回归回退）" % (rng, freq))
        except Exception as exc:  # noqa: BLE001 - 接回退链
            errors.append("日频回归 %s：%s" % (daily_rng, repr(exc)[:200]))
    # 5. Yahoo info 自身 beta（估算）
    try:
        info = _yf_ticker(symbol).info or {}
        b = _float_or_none(info.get("beta"))
        if b is None:
            raise ValueError("Yahoo info 无 beta：%s" % symbol)
        return {"beta": b, "correlation": None, "n": None, "freq": freq,
                "source": "Yahoo/yfinance info 自身 beta（回归样本不足，估算）",
                "estimated": True, "basis": "estimated",
                "as_of": as_of or datetime.date.today().isoformat()}
    except Exception as exc:  # noqa: BLE001 - 接回退链
        errors.append("info beta：%s" % repr(exc)[:200])
    # 6. 行业 beta：同业 info beta 中位数（估算）
    if peer_symbols:
        try:
            med, n = _industry_beta(peer_symbols)
            return {"beta": med, "correlation": None, "n": None, "freq": freq,
                    "source": "行业 beta（%d 只同业 info beta 中位数，估算）" % n,
                    "estimated": True, "basis": "estimated", "peers_n": n,
                    "as_of": as_of or datetime.date.today().isoformat()}
        except Exception as exc:  # noqa: BLE001 - 接回退链
            errors.append("行业 beta：%s" % repr(exc)[:200])
    raise ValueError("beta 全部回退失败（%s）：%s" % (symbol, "; ".join(errors)))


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
