import hashlib
import json
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
import requests
import yfinance as yf

WATCH_FILE = "watchlist.json"
PORTFOLIO_FILE = "portfolio.json"
STATE_FILE = "alert_state.json"
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
COOLDOWN_SEC = 5400

BAD_NEWS_KWS = (
    "offering", "registered direct", "private placement", "dilution",
    "warrant", "reverse split", "reverse stock split", "delist",
    "delisting", "deficiency", "non-compliance", "bankruptcy",
    "chapter 11", "sec investigation", "subpoena", "trading halt",
    "유상증자", "액면병합", "상장폐지", "거래정지", "관리종목",
)


def get_kst_session() -> str:
    kst = datetime.now(timezone(timedelta(hours=9)))
    mins = kst.hour * 60 + kst.minute
    if 1080 <= mins < 1410:
        return "🌅 프리마켓"
    if mins >= 1410 or mins < 360:
        return "🔔 정규장"
    if 360 <= mins < 600:
        return "🌙 애프터마켓"
    return "☀️ 데이장(장외)"


def load_json(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path: str, data):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def send_ntfy(key: str, message: str, state: dict, cooldown: int = COOLDOWN_SEC):
    now = int(time.time())
    if now - int(state.get(key, 0)) < cooldown:
        return
    state[key] = now
    if not NTFY_TOPIC:
        print(f"[ALERT:{key}] {message}")
        return
    try:
        requests.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": "Toss Quant Real-Time Alert"},
            timeout=8,
        )
    except Exception as e:
        print("ntfy error:", e)


def check_bad_news(ticker: str) -> list:
    hits = []
    try:
        url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}&region=US&lang=en-US"
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=6)
        if r.status_code == 200:
            root = ET.fromstring(r.text)
            for item in root.findall(".//item")[:5]:
                title = (item.findtext("title") or "").strip()
                low = title.lower()
                matched = [kw for kw in BAD_NEWS_KWS if kw in low]
                if matched:
                    h = hashlib.md5(title.encode("utf-8")).hexdigest()[:10]
                    hits.append((h, title, matched[0]))
    except Exception:
        pass
    return hits


def analyze_intraday(ticker: str, avg_price: float = 0.0) -> dict:
    try:
        tk = yf.Ticker(ticker)
        d_hist = tk.history(period="5d", interval="1d", prepost=True)
        m_hist = tk.history(period="2d", interval="5m", prepost=True)
        if d_hist.empty and m_hist.empty:
            return {}

        curr = float(m_hist["Close"].iloc[-1]) if not m_hist.empty else float(d_hist["Close"].iloc[-1])
        if curr <= 0:
            return {}

        prev_close = float(d_hist["Close"].iloc[-2]) if len(d_hist) >= 2 else (
            float(d_hist["Open"].iloc[-1]) if not d_hist.empty else curr
        )
        if not m_hist.empty:
            today_str = m_hist.index[-1].strftime("%Y-%m-%d")
            today_bars = m_hist[m_hist.index.strftime("%Y-%m-%d") == today_str]
            day_high = float(today_bars["High"].max()) if not today_bars.empty else float(d_hist["High"].iloc[-1])
            day_low = float(today_bars["Low"].min()) if not today_bars.empty else float(d_hist["Low"].iloc[-1])
        else:
            day_high = float(d_hist["High"].iloc[-1])
            day_low = float(d_hist["Low"].iloc[-1])

        day_high = max(day_high, curr)
        day_low = min(day_low, curr)

        surge_from_prev = ((day_high - prev_close) / prev_close * 100) if prev_close > 0 else 0.0
        cur_chg_pct = ((curr - prev_close) / prev_close * 100) if prev_close > 0 else 0.0
        drop_from_high = ((curr - day_high) / day_high * 100) if day_high > 0 else 0.0
        mid_px = (day_high + day_low) / 2.0

        vol_spike_dump = False
        bullish_bounce = False
        if len(m_hist) >= 7:
            last_b = m_hist.iloc[-1]
            avg_v = float(m_hist["Volume"].iloc[-7:-1].mean() or 0)
            last_v = float(last_b["Volume"] or 0)
            is_red = float(last_b["Close"]) < float(last_b["Open"])
            is_green = float(last_b["Close"]) > float(last_b["Open"])
            if avg_v > 0 and last_v >= avg_v * 2.5 and is_red and curr < mid_px:
                vol_spike_dump = True
            if is_green and (avg_v == 0 or last_v >= avg_v * 1.2):
                bullish_bounce = True

        is_pullback_buy = (
            surge_from_prev >= 25.0
            and -18.0 <= drop_from_high <= -8.0
            and curr >= mid_px * 0.97
        )

        dump_reasons = []
        if surge_from_prev >= 25.0 and drop_from_high <= -8.0 and curr < mid_px:
            dump_reasons.append(f"슈팅(+{surge_from_prev:.1f}%) 후 고점({day_high:.4f}) 대비 {drop_from_high:.1f}% 윗꼬리 붕괴")
        if vol_spike_dump:
            dump_reasons.append(f"5분봉 매도 거래량 2.5배 폭증 + 중심가({mid_px:.4f}) 이탈")
        if avg_price > 0 and day_high > avg_price:
            peak_roi = (day_high - avg_price) / avg_price * 100
            cur_roi = (curr - avg_price) / avg_price * 100
            if peak_roi >= 20.0 and cur_roi <= peak_roi * 0.5:
                dump_reasons.append(f"수익권 반납 (장중 +{peak_roi:.1f}% → 현재 {cur_roi:+.1f}%)")

        return {
            "curr": curr,
            "day_high": day_high,
            "mid_px": mid_px,
            "surge_from_prev": surge_from_prev,
            "cur_chg_pct": cur_chg_pct,
            "drop_from_high": drop_from_high,
            "is_pullback_buy": is_pullback_buy,
            "bullish_bounce": bullish_bounce,
            "dump_reasons": dump_reasons,
        }
    except Exception:
        return {}


def scan_new_penny_signals(exclude_tks: set, session_tag: str, state: dict):
    hd = {"User-Agent": "Mozilla/5.0"}
    cands = []
    for scr in ("day_gainers", "most_actives"):
        try:
            u = f"https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds={scr}&count=25"
            r = requests.get(u, headers=hd, timeout=6)
            if r.status_code == 200:
                for q in r.json().get("finance", {}).get("result", [{}])[0].get("quotes", []):
                    sym = str(q.get("symbol", "")).strip().upper()
                    pr = float(q.get("regularMarketPrice") or 0)
                    chg = float(q.get("regularMarketChangePercent") or 0)
                    if sym and sym not in exclude_tks and "." not in sym and "^" not in sym and 0.08 <= pr <= 5.0 and chg >= 22.0:
                        if sym not in cands:
                            cands.append(sym)
        except Exception:
            pass

    for sym in cands[:6]:
        info = analyze_intraday(sym)
        if not info:
            continue
        cp = info["curr"]
        if info["is_pullback_buy"]:
            send_ntfy(
                f"new_pb_{sym}",
                f"✨🛒 [신규 포착 · 황금 눌림목] {sym} ({session_tag})\n"
                f"현재가: {cp:.4f} (전일비 {info['cur_chg_pct']:+.1f}% | 고점비 {info['drop_from_high']:.1f}%)\n"
                f"분할매수: 1차 40%(정찰병) 진입 → 추가 눌림 시 2차 30% /
