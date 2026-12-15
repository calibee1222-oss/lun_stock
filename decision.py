"""
長期投資「13:00 加碼決策」引擎 v2（Claude × Gemini 討論版）
執行後輸出 docs/decision.json，供 docs/decision.html 顯示。

決策對象：台股 0050（美股四大指數做參考卡片）

四大組（組內先平均，避免同類指標重複計分）：
  A 價格位置 35%：年線乖離百分位、距 52 週高點、週 RSI 百分位、週 KD（只在低檔金叉/高檔死叉/背離計分）
                   ＋ 2 年線（MA480）觸碰 → A 組直接滿分、結論至少綠燈
  B 情緒籌碼 25%：VIX 百分位、融資餘額 20 日變化、外資（期貨淨空單＋現貨賣超）、選擇權 P/C Ratio
  C 總經資金 30%：匯率因子（DXY＋美元/台幣 合併）、美債 10Y 三個月變化、景氣對策信號
  D 估值     10%：上市股價淨值比中位數（主）、本益比中位數（輔），10 年百分位
  煞車（不計分）：美國高收益債利差 20 日急升 → 綠燈改為分批
  觀察（不計分）：美債 10Y-2Y、美股風險溢酬 ERP、CNN 恐懼貪婪

每個指標分數 -2 ~ +2（+ 越該加碼），燈號：>0 綠、0 黃、<0 紅。
總分 = Σ(組權重 × 組平均/2) → -100 ~ +100
"""
import json
import math
import os
import time
import datetime as dt
from io import StringIO
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

ROOT = Path(__file__).parent
DOCS = ROOT / "docs"
CACHE = DOCS / "cache"
OUT = DOCS / "decision.json"
HIST = DOCS / "decision_history.json"
TW_TZ = dt.timezone(dt.timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
PAGE_URL = "https://calibee1222-oss.github.io/lun_stock/decision.html"
LOG = []  # 抓資料過程的紀錄，寫進 json 方便除錯

# ─────────────────────────── 設定區 ───────────────────────────
WEIGHTS = {"A": 35, "B": 25, "C": 30, "D": 10}
GROUP_NAMES = {"A": "價格位置", "B": "情緒籌碼", "C": "總經資金", "D": "估值"}
VERDICT_GREEN = 35     # 總分 ≥ 35 → 加碼
VERDICT_RED = -30      # 總分 ≤ -30 → 暫停加碼
GROUP_RED = -0.5       # 組平均 ≤ -0.5 視為該組紅燈（A、B、D 同時紅 = 超級紅燈）
GROUP_GREEN = 0.5

# 景氣燈號：自動抓失敗時用（國發會每月 27 日左右公布上個月，手動更新即可）
try:
    from build_dashboard import MANUAL_NDC
except Exception:
    MANUAL_NDC = {"month": "", "score": None}

INDEX_CARDS = [
    # key, 名稱, 代號, 市場
    ("0050", "元大台灣50", "0050.TW", "TW"),
    ("taiex", "台股加權", "^TWII", "TW"),
    ("spy", "標普 SPY", "SPY", "US"),
    ("nasdaq", "那斯達克", "^IXIC", "US"),
    ("sox", "費城半導體", "^SOX", "US"),
    ("dji", "道瓊工業", "^DJI", "US"),
]


# ─────────────────────────── 工具 ───────────────────────────
def log(msg):
    print(msg)
    LOG.append(msg)


def isnum(x):
    return x is not None and not (isinstance(x, float) and math.isnan(x))


def rnd(x, n=2):
    return round(float(x), n) if isnum(x) else None


def light_of(score):
    if not isnum(score):
        return "na"
    return "green" if score > 0 else "red" if score < 0 else "yellow"


def pct_rank(series, value, min_n=50):
    """value 在 series 歷史中的百分位（0=歷史最低，100=歷史最高）"""
    s = pd.Series(series).dropna()
    if len(s) < min_n or not isnum(value):
        return None
    return float(((s < value).mean() + (s == value).mean() / 2) * 100)


def ind(id_, group, label, value=None, unit="", score=None, pct=None, rule="",
        note="", date="", source="", scored=True, weight=1.0):
    return {"id": id_, "group": group, "label": label, "value": value, "unit": unit,
            "pct": rnd(pct, 0), "score": score, "light": light_of(score) if scored else
            ("na" if score is None else light_of(score)), "rule": rule, "note": note,
            "date": str(date)[:10], "source": source, "scored": scored, "weight": weight}


def failed(id_, group, label, err, scored=True):
    log(f"[失敗] {label}: {err}")
    return ind(id_, group, label, note=f"資料抓取失敗（{str(err)[:60]}）", scored=scored)


def http_get(url, **kw):
    kw.setdefault("headers", UA)
    kw.setdefault("timeout", 30)
    r = requests.get(url, **kw)
    r.raise_for_status()
    return r


def load_cache(name):
    p = CACHE / name
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_cache(name, data):
    CACHE.mkdir(parents=True, exist_ok=True)
    (CACHE / name).write_text(json.dumps(dict(sorted(data.items())), ensure_ascii=False, indent=0),
                              encoding="utf-8")


def to_num(x):
    if x is None:
        return None
    s = str(x).replace(",", "").replace("%", "").strip()
    if s in ("", "-", "--", "N/A", "."):
        return None
    try:
        return float(s)
    except ValueError:
        return None


_YH = {}


def yhist(ticker, period="10y"):
    if ticker in _YH:
        return _YH[ticker]
    df = yf.download(ticker, period=period, interval="1d", progress=False, auto_adjust=True)
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    df = df.dropna(subset=["Close"])
    if df.empty:
        raise ValueError(f"{ticker} 無資料")
    df.index = pd.to_datetime(df.index).tz_localize(None)
    if ticker.endswith(".TW") or ticker == "^TWII":
        df = patch_intraday(ticker, df)
    _YH[ticker] = df
    return df


def patch_intraday(ticker, df):
    """盤中 Yahoo 日線常常還沒有今天那根（或收盤是空值），用 5 分鐘線補上今天的即時 K 棒。"""
    today = dt.datetime.now(TW_TZ).date()
    if df.index[-1].date() >= today:
        return df
    try:
        m = yf.download(ticker, period="1d", interval="5m", progress=False, auto_adjust=True)
        if isinstance(m.columns, pd.MultiIndex):
            m.columns = m.columns.get_level_values(0)
        m = m.dropna(subset=["Close"])
        if m.empty:
            return df
        idx = pd.to_datetime(m.index)
        idx = idx.tz_convert("Asia/Taipei") if idx.tz is not None else idx
        m = m[[t.date() == today for t in idx]]
        if m.empty:
            return df
        row = pd.DataFrame({"Open": [float(m["Open"].iloc[0])], "High": [float(m["High"].max())],
                            "Low": [float(m["Low"].min())], "Close": [float(m["Close"].iloc[-1])]},
                           index=[pd.Timestamp(today)])
        log(f"{ticker} 用盤中 5 分線補今天 K 棒（{idx[-1].strftime('%H:%M') if len(idx) else ''} 價 {row['Close'].iloc[0]:.2f}）")
        return pd.concat([df[["Open", "High", "Low", "Close"]], row])
    except Exception as e:
        log(f"{ticker} 盤中補價失敗: {e}")
        return df


def rsi(close, n=14):
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn)


def kd(df, n=9):
    low, high = df["Low"].rolling(n).min(), df["High"].rolling(n).max()
    rsv = ((df["Close"] - low) / (high - low) * 100).fillna(50)
    k = rsv.ewm(alpha=1 / 3, adjust=False).mean()
    d = k.ewm(alpha=1 / 3, adjust=False).mean()
    return k, d


def weekly(df):
    return df.resample("W-FRI").agg({"Open": "first", "High": "max", "Low": "min",
                                     "Close": "last"}).dropna()


# ─────────────────────────── A 價格位置 ───────────────────────────
def position(df):
    """回傳 (指標清單, 額外資訊)。台美指數共用同一套邏輯。"""
    c = df["Close"]
    date = c.index[-1].date()
    price = float(c.iloc[-1])
    items = []

    # 1. 年線乖離（10 年百分位）
    ma240 = c.rolling(240).mean()
    bias = (c / ma240 - 1) * 100
    b = float(bias.iloc[-1])
    p = pct_rank(bias.iloc[-2520:], b)
    if p is None:
        s = None
    else:
        s = 2 if p <= 10 else 1 if p <= 25 else -2 if p >= 95 else -1 if p >= 85 else 0
    items.append(ind("bias240", "A", "年線乖離", rnd(b, 1), "%", s, p,
                     "10 年百分位 ≤25 加碼、≥85 偏熱、≥95 過熱", f"年線 {ma240.iloc[-1]:,.2f}", date))

    # 2. 距 52 週高點
    hi = float(c.iloc[-252:].max())
    dd = (price / hi - 1) * 100
    s = 2 if dd <= -20 else 1 if dd <= -10 else 0
    items.append(ind("drawdown", "A", "距 52 週高點", rnd(dd, 1), "%", s, None,
                     "回檔 ≥10% 加碼、≥20% 大加碼（接近高點不扣分）", f"高點 {hi:,.2f}", date))

    # 3. 週 RSI（10 年百分位）
    w = weekly(df)
    wr = rsi(w["Close"])
    rv = float(wr.iloc[-1])
    p = pct_rank(wr.iloc[-520:], rv, min_n=40)
    if p is None:
        s = None
    else:
        s = 2 if p <= 10 else 1 if p <= 25 else -1 if p >= 95 else 0
    items.append(ind("wrsi", "A", "週 RSI(14)", rnd(rv, 1), "", s, p,
                     "10 年百分位 ≤25 加碼；≥95 才扣分（強勢不輕易扣）", "", date))

    # 4. 週 KD：高檔鈍化不扣分，只看金叉/死叉/背離（Gemini 修正）
    k, d = kd(w)
    kv, dv, kp = float(k.iloc[-1]), float(d.iloc[-1]), float(k.iloc[-2])
    wc = w["Close"]
    at_high = len(wc) > 60 and float(wc.iloc[-1]) >= float(wc.iloc[-53:-1].max()) * 0.99
    prior_k_peak = float(k.iloc[-27:-4].max()) if len(k) > 30 else kv
    if kv < 20 and kv > dv:
        s, note = 2, "低檔金叉"
    elif kv < 20:
        s, note = 1, "低檔"
    elif kp >= 80 and kv < 80 and kv < dv:
        s, note = -1, "高檔死叉、跌破 80"
    elif at_high and prior_k_peak >= 80 and kv < prior_k_peak - 10:
        s, note = -1, f"高檔背離（價創高、K 低於前波 {prior_k_peak:.0f}）"
    elif kv >= 80:
        s, note = 0, "高檔鈍化（強勢，不扣分）"
    else:
        s, note = 0, ""
    items.append(ind("wkd", "A", "週 KD", rnd(kv, 1), "", s, None,
                     "K<20 金叉加碼；高檔死叉或背離才扣分", f"K {kv:.1f} / D {dv:.1f}　{note}", date))

    # 5. 2 年線（MA480）
    ma480 = c.rolling(480).mean().iloc[-1]
    dist = (price / ma480 - 1) * 100 if isnum(ma480) else None
    touched = isnum(dist) and dist <= 1.0
    items.append(ind("ma480", "A", "距 2 年線", rnd(dist, 1), "%", 2 if touched else (0 if isnum(dist) else None),
                     None, "觸碰或跌破 2 年線 → A 組滿分，結論至少加碼",
                     f"2 年線 {ma480:,.2f}" if isnum(ma480) else "資料不足", date))

    extra = {"price": rnd(price), "date": str(date), "touched480": bool(touched),
             "change": rnd((price / float(c.iloc[-2]) - 1) * 100, 2),
             "spark": [rnd(v) for v in c.iloc[-250:].tolist()],
             "ma240_spark": [rnd(v) for v in ma240.iloc[-250:].tolist()]}
    return items, extra


def group_mean(items):
    vals = [(i["score"], i.get("weight", 1.0)) for i in items if i["scored"] and isnum(i["score"])]
    if not vals:
        return None
    return sum(s * w for s, w in vals) / sum(w for _, w in vals)


def position_group_score(items, touched):
    if touched:
        return 2.0
    return group_mean([i for i in items if i["id"] != "ma480"])


# ─────────────────────────── B 情緒籌碼 ───────────────────────────
def b_vix():
    try:
        c = yhist("^VIX")["Close"]
        v = float(c.iloc[-1])
        p = pct_rank(c, v)
        s = 2 if p >= 90 else 1 if p >= 75 else -1 if p <= 10 else 0
        return ind("vix", "B", "VIX 恐慌指數", rnd(v, 1), "", s, p,
                   "10 年百分位 ≥75 恐慌加碼、≤10 過度安心", "", c.index[-1].date(), "Yahoo ^VIX")
    except Exception as e:
        return failed("vix", "B", "VIX 恐慌指數", e)


def twse_json(url):
    j = http_get(url).json()
    if str(j.get("stat", "OK")).upper() not in ("OK",) and not j.get("tables") and not j.get("data"):
        raise ValueError(j.get("stat"))
    return j


def recent_days(n, start=None):
    d = start or dt.datetime.now(TW_TZ).date()
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= dt.timedelta(days=1)
    return out


def fetch_margin(day):
    """證交所 信用交易統計 → 融資金額今日餘額（仟元）"""
    url = (f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={day:%Y%m%d}"
           f"&selectType=MS&response=json")
    j = http_get(url).json()
    tables = j.get("tables") or [{"fields": j.get("creditFields") or j.get("fields"),
                                   "data": j.get("creditList") or j.get("data")}]
    for t in tables:
        fields = t.get("fields") or []
        for row in t.get("data") or []:
            if row and "融資金額" in str(row[0]):
                idx = next((i for i, f in enumerate(fields) if "今日餘額" in str(f)), len(row) - 1)
                return to_num(row[idx])
    return None


def b_margin():
    cache = load_cache("margin.json")
    today = dt.datetime.now(TW_TZ).date()
    tried = 0
    for d in recent_days(32):
        key = d.isoformat()
        if key in cache or d == today and dt.datetime.now(TW_TZ).hour < 22:
            continue  # 當天資料晚上才公布
        if tried >= 26:
            break
        tried += 1
        try:
            v = fetch_margin(d)
            cache[key] = v  # None 代表休市
        except Exception as e:
            log(f"融資 {key}: {e}")
        time.sleep(1.2)
    save_cache("margin.json", cache)
    s_ = pd.Series({k: v for k, v in cache.items() if isnum(v)}).sort_index()
    if len(s_) < 21:
        return ind("margin", "B", "融資餘額 20 日變化", note=f"歷史累積中（{len(s_)}/21 天）")
    chg = (s_.iloc[-1] / s_.iloc[-21] - 1) * 100
    s = 2 if chg <= -12 else 1 if chg <= -6 else -2 if chg >= 12 else -1 if chg >= 6 else 0
    return ind("margin", "B", "融資餘額 20 日變化", rnd(chg, 1), "%", s, None,
               "大減 = 去槓桿（加碼）；大增 = 散戶過熱",
               f"餘額 {s_.iloc[-1] / 1e5:,.0f} 億", s_.index[-1], "證交所 MI_MARGN")


def taifex_csv(url, data):
    r = requests.post(url, data=data, headers=UA, timeout=30)
    r.raise_for_status()
    for enc in ("cp950", "big5", "utf-8-sig", "utf-8"):
        try:
            txt = r.content.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    df = pd.read_csv(StringIO(txt), index_col=False)
    df.columns = [str(c).strip() for c in df.columns]
    return df


def col(df_or_keys, *words):
    keys = list(df_or_keys)
    return next((k for k in keys if all(w in str(k) for w in words)), None)


def fetch_foreign_futures():
    """外資台指期（大台）多空未平倉口數淨額，回傳 (日期, 淨額)"""
    # 1) 期交所 OpenAPI
    try:
        rows = http_get("https://openapi.taifex.com.tw/v1/"
                        "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate").json()
        for row in rows:
            vals = " ".join(str(v) for v in row.values())
            if "臺股期貨" in vals and "外資" in vals:
                k = next((x for x in row if ("未平倉" in x and "淨" in x and "口" in x and "金額" not in x)
                          or x == "OpenInterest(Net)"), None)
                dk = col(row, "日期") or col(row, "Date")
                v = to_num(row[k]) if k else None
                if isnum(v) and abs(v) < 300000:
                    return row.get(dk, ""), v, "期交所 OpenAPI"
                break
        log("期交所 OpenAPI 外資期貨欄位對不上，改用 CSV")
    except Exception as e:
        log(f"期交所 OpenAPI 外資期貨: {e}")
    # 2) 期交所 CSV 下載
    end = dt.datetime.now(TW_TZ).date()
    df = taifex_csv("https://www.taifex.com.tw/cht/3/futContractsDateDown",
                    {"queryStartDate": f"{end - dt.timedelta(days=10):%Y/%m/%d}",
                     "queryEndDate": f"{end:%Y/%m/%d}", "commodityId": "TXF"})
    who = col(df.columns, "身份") or col(df.columns, "身分")
    df = df[df[who].astype(str).str.contains("外資")]
    k = next(x for x in df.columns if "未平倉" in x and "淨" in x and "口" in x and "金額" not in x)
    last = df.iloc[-1] if str(df.iloc[0, 0]) < str(df.iloc[-1, 0]) else df.iloc[0]
    v = to_num(last[k])
    if not isnum(v) or abs(v) >= 300000:
        raise ValueError(f"外資期貨口數不合理：{v}")
    return str(last.iloc[0]), v, "期交所 futContractsDateDown"


def fetch_foreign_spot():
    """證交所 三大法人買賣金額統計 → 外資買賣差額（億元）"""
    for d in recent_days(8):
        try:
            j = http_get(f"https://www.twse.com.tw/rwd/zh/fund/BFI82U?type=day"
                         f"&dayDate={d:%Y%m%d}&response=json").json()
        except Exception as e:
            log(f"BFI82U {d}: {e}")
            continue
        rows = j.get("data") or []
        tot = 0.0
        hit = False
        for row in rows:
            if str(row[0]).startswith("外資"):
                v = to_num(row[-1])
                if isnum(v):
                    tot += v
                    hit = True
        if hit:
            return d, tot / 1e8
        time.sleep(0.8)
    raise ValueError("近 8 日都抓不到")


def b_foreign():
    try:
        fdate, net_oi, fsrc = fetch_foreign_futures()
    except Exception as e:
        log(f"外資期貨失敗: {e}")
        fdate, net_oi, fsrc = "", None, ""
    try:
        sdate, spot = fetch_foreign_spot()
    except Exception as e:
        log(f"外資現貨失敗: {e}")
        sdate, spot = "", None
    if not isnum(net_oi) and not isnum(spot):
        return failed("foreign", "B", "外資動向", "期貨與現貨都抓不到")
    s = 0
    note = []
    if isnum(net_oi) and isnum(spot):
        if net_oi <= -45000 and spot <= -200:
            s = -1
            note.append("淨空單大＋現貨大賣 = 真撤退")
        elif net_oi >= -10000 and spot >= 100:
            s = 1
            note.append("空單回補＋現貨買超")
        elif net_oi <= -45000:
            note.append("空單大但現貨沒大賣，視為避險")
    oi_txt = f"期貨淨 {net_oi:+,.0f} 口" if isnum(net_oi) else "期貨 —"
    sp_txt = f"現貨 {spot:+,.0f} 億" if isnum(spot) else "現貨 —"
    return ind("foreign", "B", "外資動向（昨日）", rnd(net_oi, 0), "口",
               s if isnum(net_oi) and isnum(spot) else None, None,
               "淨空單 >4.5 萬口『且』現貨賣超 >200 億才扣分",
               f"{oi_txt}；{sp_txt}　{'；'.join(note)}", sdate or fdate,
               f"{fsrc}／證交所 BFI82U")


def fetch_pcr():
    try:
        rows = http_get("https://openapi.taifex.com.tw/v1/PutCallRatio").json()
        dk = col(rows[0], "Date") or col(rows[0], "日期")
        rows = sorted(rows, key=lambda r_: str(r_.get(dk, "")))
        row = rows[-1]
        k = (col(row, "未平倉", "比率") or col(row, "OpenInterest", "Ratio") or col(row, "OI", "Ratio"))
        if k:
            return row.get(dk, ""), to_num(row[k]), "期交所 OpenAPI"
        log("PutCallRatio 欄位：" + str(row)[:300])
    except Exception as e:
        log(f"期交所 OpenAPI PCR: {e}")
    end = dt.datetime.now(TW_TZ).date()
    df = taifex_csv("https://www.taifex.com.tw/cht/3/pcRatioDown",
                    {"queryStartDate": f"{end - dt.timedelta(days=10):%Y/%m/%d}",
                     "queryEndDate": f"{end:%Y/%m/%d}"})
    k = col(df.columns, "未平倉", "比率")
    df = df.sort_values(df.columns[0])
    return str(df.iloc[-1, 0]), to_num(df.iloc[-1][k]), "期交所 pcRatioDown"


def b_pcr():
    try:
        d, v, src = fetch_pcr()
        if not isnum(v):
            raise ValueError("無數值")
        s = 2 if v >= 150 else 1 if v >= 130 else -1 if v <= 80 else 0
        return ind("pcr", "B", "選擇權 P/C Ratio（未平倉）", rnd(v, 1), "%", s, None,
                   "≥130% 偏多支撐、≤80% 偏空", "", d, src)
    except Exception as e:
        return failed("pcr", "B", "選擇權 P/C Ratio", e)


# ─────────────────────────── C 總經資金 ───────────────────────────
def c_fx():
    try:
        dxy = yhist("DX-Y.NYB")["Close"]
        twd = yhist("TWD=X")["Close"]
        df = pd.concat([dxy, twd], axis=1, keys=["dxy", "twd"], sort=True).ffill().dropna()
        chg = df.pct_change(20) * 100
        comb = 0.4 * chg["dxy"] + 0.6 * chg["twd"]
        v = float(comb.iloc[-1])
        p = pct_rank(comb, v)
        s = -2 if p >= 95 else -1 if p >= 85 else 2 if p <= 5 else 1 if p <= 15 else 0
        return ind("fx", "C", "匯率因子（美元強弱）", rnd(v, 2), "%", s, p,
                   "DXY 與美元/台幣 20 日變化合併；台幣急貶（外資撤）扣分、急升加分",
                   f"DXY {chg['dxy'].iloc[-1]:+.1f}%、美元/台幣 {chg['twd'].iloc[-1]:+.1f}%"
                   f"（{df['twd'].iloc[-1]:.2f}）", df.index[-1].date(), "Yahoo DX-Y.NYB / TWD=X")
    except Exception as e:
        return failed("fx", "C", "匯率因子", e)


def c_us10y():
    try:
        c = yhist("^TNX")["Close"]
        v = float(c.iloc[-1])
        bp = (v - float(c.iloc[-64])) * 100
        s = 2 if bp <= -75 else 1 if bp <= -40 else -2 if bp >= 80 else -1 if bp >= 50 else 0
        return ind("us10y", "C", "美債 10Y 三個月變化", rnd(bp, 0), "bp", s, None,
                   "3 個月急升 ≥50bp 扣分；急降 ≥40bp 加分", f"目前 {v:.2f}%",
                   c.index[-1].date(), "Yahoo ^TNX")
    except Exception as e:
        return failed("us10y", "C", "美債 10Y", e)


NDC_LIGHTS = [(16, "藍燈", 2), (22, "黃藍燈", 1), (31, "綠燈", 0), (37, "黃紅燈", -1), (45, "紅燈", -2)]


def c_ndc():
    score, month, src = None, "", ""
    try:
        j = http_get("https://index.ndc.gov.tw/n/json/data/eco/indicators").json()
        line = next(x for x in j["line"].values() if "對策信號" in x.get("name", ""))
        last = [p for p in line["data"] if p.get("y") is not None][-1]
        score, month, src = int(last["y"]), str(last.get("x", "")), "國發會"
    except Exception as e:
        log(f"國發會自動抓取失敗，改用手動值: {e}")
        if MANUAL_NDC.get("score") is not None:
            score, month, src = MANUAL_NDC["score"], MANUAL_NDC["month"], "手動輸入（build_dashboard.py 的 MANUAL_NDC）"
    if score is None:
        return failed("ndc", "C", "景氣對策信號", "請手動填 MANUAL_NDC")
    name, s = "—", None
    for top, n, sc in NDC_LIGHTS:
        if score <= top:
            name, s = n, sc
            break
    return ind("ndc", "C", "景氣對策信號", score, "分", s, None,
               "反向指標：藍燈加碼、紅燈不追（每月公布，落後約 1 個月）",
               f"{month} {name}", month, src)


# ─────────────────────────── D 估值 ───────────────────────────
def parse_bwibbu(j):
    fields = j.get("fields") or (j.get("tables") or [{}])[0].get("fields") or []
    data = j.get("data") or (j.get("tables") or [{}])[0].get("data") or []
    ipe = next((i for i, f in enumerate(fields) if "本益比" in f), None)
    ipb = next((i for i, f in enumerate(fields) if "淨值比" in f), None)
    pes, pbs = [], []
    for row in data:
        if ipe is not None:
            v = to_num(row[ipe])
            if isnum(v) and 0 < v < 200:
                pes.append(v)
        if ipb is not None:
            v = to_num(row[ipb])
            if isnum(v) and 0 < v < 50:
                pbs.append(v)
    if len(pbs) < 200:
        return None
    return {"pe": rnd(pd.Series(pes).median(), 2) if pes else None,
            "pb": rnd(pd.Series(pbs).median(), 3), "n": len(pbs)}


def backfill_valuation(cache, budget=45):
    """每月抽一天，回補 10 年『上市股價淨值比/本益比中位數』。每次執行最多 budget 次請求，跑幾天就補齊。"""
    today = dt.datetime.now(TW_TZ).date()
    months = pd.period_range(end=pd.Period(today, "M") - 1, periods=120, freq="M")
    have = {k[:7] for k in cache}
    used = 0
    for m in reversed(months):
        if str(m) in have or used >= budget:
            continue
        for day in (6, 9, 12):
            d = dt.date(m.year, m.month, day)
            if d.weekday() >= 5:
                d += dt.timedelta(days=7 - d.weekday())
            used += 1
            try:
                j = http_get(f"https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?"
                             f"date={d:%Y%m%d}&selectType=ALL&response=json").json()
                v = parse_bwibbu(j)
            except Exception as e:
                log(f"BWIBBU_d {d}: {e}")
                v = None
            time.sleep(2.2)
            if v:
                cache[d.isoformat()] = v
                break
    return used


def d_valuation():
    cache = load_cache("valuation.json")
    # 最新一個交易日（和歷史回補同一個端點，口徑一致；盤中 12:30 會拿到前一交易日）
    for d in recent_days(6):
        if d.isoformat() in cache:
            break
        try:
            v = parse_bwibbu(http_get(f"https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?"
                                      f"date={d:%Y%m%d}&selectType=ALL&response=json").json())
        except Exception as e:
            log(f"BWIBBU_d {d}: {e}")
            v = None
        time.sleep(1.5)
        if v:
            cache[d.isoformat()] = v
            break
    used = backfill_valuation(cache)
    save_cache("valuation.json", cache)
    log(f"估值歷史 {len(cache)} 筆（本次回補請求 {used} 次）")
    if not cache:
        return [failed("pb", "D", "股價淨值比", "抓不到"), failed("pe", "D", "本益比", "抓不到")]
    ser = pd.DataFrame(cache).T.sort_index()
    last = ser.iloc[-1]
    out = []
    for key, label, w in (("pb", "上市股價淨值比（中位數）", 0.7), ("pe", "上市本益比（中位數）", 0.3)):
        v = last.get(key)
        p = pct_rank(ser[key].iloc[:-1], v, min_n=60)
        if p is None:
            if key == "pe" and isnum(v):  # 歷史不夠時暫用固定門檻
                s = 1 if v <= 13 else -1 if v >= 18 else 0
                out.append(ind(key, "D", label, rnd(v, 2), "倍", s, None,
                               "歷史累積中，暫用固定門檻 ≤13 便宜、≥18 偏貴",
                               f"{int(last['n'])} 檔", ser.index[-1], "證交所 BWIBBU", weight=w))
            else:
                out.append(ind(key, "D", label, rnd(v, 2), "倍", None, None,
                               f"10 年歷史回補中（{len(ser)}/60 筆以上才計分）",
                               "", ser.index[-1], "證交所 BWIBBU", weight=w))
            continue
        s = 2 if p <= 10 else 1 if p <= 25 else -2 if p >= 95 else -1 if p >= 85 else 0
        out.append(ind(key, "D", label, rnd(v, 2), "倍", s, p,
                       "10 年百分位 ≤25 便宜、≥85 偏貴", f"{int(last['n'])} 檔・歷史 {len(ser)} 筆",
                       ser.index[-1], "證交所 BWIBBU", weight=w))
    return out


# ─────────────────────────── 煞車與觀察 ───────────────────────────
def fred(series_id):
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    try:
        txt = http_get(url, timeout=60).text
    except Exception as e:
        log(f"FRED {series_id} 第一次失敗，重試: {e}")
        time.sleep(5)
        txt = http_get(url, timeout=90).text
    df = pd.read_csv(StringIO(txt))
    df.columns = ["date", "v"]
    df["v"] = pd.to_numeric(df["v"], errors="coerce")
    return df.dropna().set_index("date")["v"]


def brake_hy():
    try:
        if os.environ.get("USE_FRED") != "1":  # GitHub 伺服器連 FRED 常逾時，預設用 HYG/IEF
            raise RuntimeError("略過 FRED")
        s = fred("BAMLH0A0HYM2")
        v = float(s.iloc[-1])
        jump = v - float(s.iloc[-21:].min())
        on = jump >= 1.5
        p = pct_rank(s.iloc[-2600:], v)
        return {"id": "hy", "label": "美國高收益債信用利差", "value": rnd(v, 2), "unit": "%",
                "pct": rnd(p, 0), "on": on, "jump": rnd(jump, 2), "date": str(s.index[-1]),
                "light": "red" if on else "green",
                "rule": "20 日內急升 ≥1.5 個百分點 → 金融壓力仍在惡化，綠燈改為分批，避免接刀",
                "note": f"20 日內上升 {jump:+.2f}", "source": "FRED BAMLH0A0HYM2"}
    except Exception as e:
        if os.environ.get("USE_FRED") == "1":
            log(f"信用利差 FRED 失敗，改用 HYG/IEF: {e}")
    try:
        hyg, ief = yhist("HYG")["Close"], yhist("IEF")["Close"]
        ratio = pd.concat([hyg, ief], axis=1, keys=["h", "i"], sort=True).ffill().dropna()
        ratio = ratio["h"] / ratio["i"]
        drop = (float(ratio.iloc[-1]) / float(ratio.iloc[-21:].max()) - 1) * 100
        on = drop <= -4
        return {"id": "hy", "label": "高收益債 vs 公債（HYG/IEF）", "value": rnd(drop, 2), "unit": "%",
                "pct": None, "on": on, "jump": None, "date": str(ratio.index[-1].date()),
                "light": "red" if on else "green",
                "rule": "高收益債 ETF 相對公債 20 日內跌 ≥4%（≈ 信用利差急升）→ 金融壓力仍在惡化，綠燈改為分批，避免接刀",
                "note": f"距 20 日高點 {drop:+.2f}%", "source": "Yahoo HYG / IEF"}
    except Exception as e:
        log(f"[失敗] 信用利差備援: {e}")
        return {"id": "hy", "label": "美國高收益債信用利差", "value": None, "on": False,
                "light": "na", "note": "抓取失敗", "rule": "", "date": ""}


def obs_curve():
    try:
        t10, t2 = yhist("^TNX")["Close"], yhist("2YY=F")["Close"]
        df = pd.concat([t10, t2], axis=1, keys=["a", "b"], sort=True).ffill().dropna()
        s = df["a"] - df["b"]
        v = float(s.iloc[-1])
        was_neg = (s.iloc[-130:] < 0).any()
        note = "近半年由負轉正，留意（Gemini：不直接扣分）" if v > 0 and was_neg else (
            "倒掛中" if v < 0 else "正常")
        return ind("curve", "W", "美債 10Y-2Y 利差", rnd(v, 2), "%", None, None,
                   "只觀察：解除倒掛常在降息初期，不一定立刻崩", note, s.index[-1].date(), "Yahoo ^TNX − 2YY=F",
                   scored=False)
    except Exception as e:
        return failed("curve", "W", "美債 10Y-2Y 利差", e, scored=False)


def obs_erp():
    try:
        from build_dashboard import macro_us_pe
        pe = macro_us_pe()["value"]
        y10 = float(yhist("^TNX")["Close"].iloc[-1])
        erp = 100 / pe - y10
        return ind("erp", "W", "美股風險溢酬 ERP", rnd(erp, 2), "%", None, None,
                   "只觀察：S&P 盈餘殖利率 − 10Y。近年長期在 0 附近，固定門檻會連續紅燈多年",
                   f"本益比 {pe:.1f}、10Y {y10:.2f}%", dt.datetime.now(TW_TZ).date(), "multpl / Yahoo",
                   scored=False)
    except Exception as e:
        return failed("erp", "W", "美股風險溢酬 ERP", e, scored=False)


def obs_cnn():
    try:
        j = http_get("https://production.dataviz.cnn.io/index/fearandgreed/graphdata",
                     headers={**UA, "Referer": "https://edition.cnn.com/", "Origin": "https://edition.cnn.com"}).json()
        fg = j["fear_and_greed"]
        return ind("cnn", "W", "CNN 恐懼貪婪指數", rnd(fg["score"], 0), "", None, None,
                   "只觀察：VIX 是它的成分之一，計分會重複", str(fg.get("rating", "")),
                   str(fg.get("timestamp", ""))[:10], "CNN（非官方端點）", scored=False)
    except Exception as e:
        return failed("cnn", "W", "CNN 恐懼貪婪指數", e, scored=False)


# ─────────────────────────── 結論 ───────────────────────────
ACTIONS = {
    "green": ("加碼", "定期定額照扣 ＋ 子彈池分 3～4 批投入"),
    "green_brake": ("分批加碼", "定期定額照扣 ＋ 子彈池分 4 批、每週 1 批（信用利差急升，避免接刀）"),
    "yellow": ("定期定額", "定期定額照扣，不額外加碼"),
    "red": ("暫停加碼", "定期定額照扣；原本的加碼預算轉入子彈池（貨幣基金／高利活存）"),
    "super_red": ("超級紅燈", "定期定額減半，另一半轉入子彈池（A、B、D 三組同時過熱）"),
}


def decide(groups, touched480, brake_on):
    tot_w = sum(WEIGHTS[g] for g, v in groups.items() if isnum(v))
    total = sum(WEIGHTS[g] * v / 2 for g, v in groups.items() if isnum(v)) / tot_w * 100 if tot_w else 0
    reasons = []
    super_red = all(isnum(groups.get(g)) and groups[g] <= GROUP_RED for g in ("A", "B", "D"))
    if super_red:
        key = "super_red"
        reasons.append("A 價格、B 情緒、D 估值三組同時紅燈")
    elif touched480 or total >= VERDICT_GREEN:
        key = "green"
        if touched480:
            reasons.append("0050 觸碰 2 年線（歷史長線大底區）")
    elif total <= VERDICT_RED:
        key = "red"
    else:
        key = "yellow"
    if key == "green" and brake_on:
        key = "green_brake"
        reasons.append("信用利差急升，改成分批")
    light = {"green": "green", "green_brake": "green", "yellow": "yellow",
             "red": "red", "super_red": "red"}[key]
    title, action = ACTIONS[key]
    return {"key": key, "light": light, "title": title, "action": action,
            "total": round(total, 1), "reasons": reasons}


def push_ntfy(data, slot="noon"):
    topic = os.environ.get("NTFY_TOPIC")
    if not topic:
        return
    v = data["verdict"]
    emoji = {"green": "🟢", "yellow": "🟡", "red": "🔴"}[v["light"]]
    g = data["groups"]
    lines = [f"{emoji} {v['title']}（總分 {v['total']:+.0f}）", v["action"]]
    lines += [f"{GROUP_NAMES[k]} {g[k]['light_emoji']} {g[k]['score']:+.2f}" if isnum(g[k]['score'])
              else f"{GROUP_NAMES[k]} ⚪" for k in "ABCD"]
    if data["brake"]["on"]:
        lines.append("🛑 煞車：信用利差急升，分批進場")
    try:
        requests.post("https://ntfy.sh/", timeout=20, json={
            "topic": topic, "title": (f"台股盤中決策：{v['title']}" if slot == "noon"
                                       else f"晚間更新：{v['title']}（美股開盤前）"),
            "message": "\n".join(lines), "click": PAGE_URL,
            "tags": [{"green": "green_circle", "yellow": "yellow_circle", "red": "red_circle"}[v["light"]]]})
        log("ntfy 已推播")
    except Exception as e:
        log(f"ntfy 失敗: {e}")


def build():
    now = dt.datetime.now(TW_TZ)
    # A：決策用 0050（失敗改用加權指數），同時做六張指數卡
    cards, a_items, a_extra, a_src = [], None, None, ""
    for key, name, ticker, market in INDEX_CARDS:
        try:
            items, extra = position(yhist(ticker))
            gs = position_group_score(items, extra["touched480"])
            cards.append({"key": key, "name": name, "ticker": ticker, "market": market,
                          "items": items, "score": rnd(gs, 2), "light": light_of(gs if gs is None else (
                              1 if gs >= GROUP_GREEN else -1 if gs <= GROUP_RED else 0)), **extra})
            if a_items is None and market == "TW":
                a_items, a_extra, a_src = items, extra, name
        except Exception as e:
            log(f"[失敗] {name}: {e}")
            cards.append({"key": key, "name": name, "ticker": ticker, "market": market,
                          "error": str(e)[:120]})

    indicators = []
    if a_items:
        for i in a_items:
            i["source"] = f"Yahoo {a_src}"
        indicators += a_items
    indicators += [b_vix(), b_margin(), b_foreign(), b_pcr()]
    indicators += [c_fx(), c_us10y(), c_ndc()]
    indicators += d_valuation()
    watch = [obs_curve(), obs_erp(), obs_cnn()]
    brake = brake_hy()

    touched = bool(a_extra and a_extra["touched480"])
    groups = {}
    for g in "ABCD":
        items = [i for i in indicators if i["group"] == g]
        sc = position_group_score(items, touched) if g == "A" else group_mean(items)
        lt = "na" if sc is None else "green" if sc >= GROUP_GREEN else "red" if sc <= GROUP_RED else "yellow"
        groups[g] = {"name": GROUP_NAMES[g], "weight": WEIGHTS[g], "score": rnd(sc, 2), "light": lt,
                     "light_emoji": {"green": "🟢", "yellow": "🟡", "red": "🔴", "na": "⚪"}[lt],
                     "n": sum(1 for i in items if i["scored"] and isnum(i["score"])), "total": len(items)}
    verdict = decide({g: groups[g]["score"] for g in groups}, touched, brake["on"])

    data = {"updated": now.strftime("%Y-%m-%d %H:%M"), "target": a_src or "—",
            "verdict": verdict, "groups": groups, "indicators": indicators, "brake": brake,
            "watch": watch, "cards": cards,
            "config": {"weights": WEIGHTS, "green": VERDICT_GREEN, "red": VERDICT_RED},
            "log": LOG[-60:]}

    # 每日紀錄（同一天以最後一次為準）
    hist = []
    if HIST.exists():
        try:
            hist = json.loads(HIST.read_text(encoding="utf-8"))
        except Exception:
            hist = []
    today = now.date().isoformat()
    hist = [h for h in hist if h.get("date") != today]
    hist.append({"date": today, "time": now.strftime("%H:%M"), "total": verdict["total"],
                 "light": verdict["light"], "title": verdict["title"],
                 **{g: groups[g]["score"] for g in "ABCD"}})
    data["history"] = hist[-400:]

    DOCS.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    HIST.write_text(json.dumps(hist[-400:], ensure_ascii=False, indent=0), encoding="utf-8")
    return data


if __name__ == "__main__":
    d = build()
    v = d["verdict"]
    print(f"\n=== {d['updated']} 結論：{v['title']}（總分 {v['total']:+.1f}）→ {v['action']}")
    for g, x in d["groups"].items():
        print(f"  {g} {x['name']} {x['light_emoji']} {x['score']}（{x['n']}/{x['total']} 項有資料）")
    hour = dt.datetime.now(TW_TZ).hour
    if os.environ.get("FORCE_PUSH") == "1":
        push_ntfy(d, "noon" if hour < 16 else "night")
