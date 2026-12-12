import hashlib
import json
import os
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from typing import Tuple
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


def get_kst_session() -> Tuple[str, bool]:
    kst = datetime.now(timezone(timedelta(hours=9)))
    wd = kst.weekday()
    mins = kst.hour * 60 + kst.minute

    if (wd == 5 and mins >= 600) or wd == 6 or (wd == 0 and mins < 600):
        return "⏸️ 주말 휴장", True
    if 1080 <= mins < 1410:
        return "🌅 프리마켓", False
    if mins >= 1410 or mins < 360:
        return "🔔 정규장", False
    if 360 <= mins < 600:
        return "🌙 애프터마켓", False
    return "☀️ 데이장(장외)", False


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
            headers={"Title": "Toss Quant Split Alert"},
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
                f"✨🛒 [신규 포착 · 1차 40% 눌림매수] {sym} ({session_tag})\n"
                f"현재가: {cp:.4f} (전일비 {info['cur_chg_pct']:+.1f}% | 고점비 {info['drop_from_high']:.1f}%)\n"
                f"권장 배분: 1차 40% 진입 / 2차({info['day_high']*0.84:.4f}) 40% / 손절 {info['mid_px']*0.93:.4f}",
                state,
                cooldown=14400,
            )
        elif 25.0 <= info["cur_chg_pct"] < 85.0 and info["drop_from_high"] > -5.0:
            send_ntfy(
                f"new_bo_{sym}",
                f"✨🚀 [신규 포착 · 동전주 돌파] {sym} ({session_tag})\n"
                f"현재가: {cp:.4f} (전일비 +{info['cur_chg_pct']:.1f}%)\n"
                f"눌림목 1차(40%) 대기선: {info['day_high'] * 0.88:.4f} ~ {info['day_high'] * 0.92:.4f}",
                state,
                cooldown=14400,
            )


def run_once(state: dict):
    session_tag, is_closed = get_kst_session()
    if is_closed:
        return

    watch_items = load_json(WATCH_FILE, [])
    port_items = load_json(PORTFOLIO_FILE, [])
    port_map = {str(p.get("ticker", "")).strip().upper(): p for p in port_items if p.get("ticker")}

    merged = {}
    for it in watch_items:
        tk = str(it.get("ticker", "")).strip().upper()
        if not tk:
            continue
        if it.get("is_holding") and tk not in port_map:
            continue
        merged[tk] = dict(it)

    for tk, p in port_map.items():
        avg_p = float(p.get("avg_price") or 0)
        if tk not in merged:
            merged[tk] = {
                "ticker": tk,
                "name": f"{tk} (보유)",
                "buy": 0.0,
                "target": round(avg_p * 1.20, 4) if avg_p > 0 else 0.0,
                "stop": round(avg_p * 0.88, 4) if avg_p > 0 else 0.0,
                "is_holding": True,
            }
        else:
            merged[tk]["is_holding"] = True

    for tk, it in merged.items():
        name = str(it.get("name") or tk).strip()
        buy = float(it.get("buy") or 0)
        target = float(it.get("target") or 0)
        stop = float(it.get("stop") or 0)
        is_holding = bool(it.get("is_holding") or tk in port_map)
        avg_p = float(port_map[tk].get("avg_price") or 0) if tk in port_map else 0.0
        qty_p = float(port_map[tk].get("qty") or 0) if tk in port_map else 0.0

        bad_news = check_bad_news(tk)
        for news_hash, news_title, kw in bad_news:
            send_ntfy(
                f"news_{tk}_{news_hash}",
                f"☠️🚨 [긴급 악재 · 전량 100% 정리검토] {name}({tk}) ({session_tag})\n"
                f"감지 키워드: {kw} | 제목: {news_title}",
                state,
                cooldown=86400 * 7,
            )

        info = analyze_intraday(tk, avg_p)
        if not info:
            continue
        cp = info["curr"]

        if is_holding:
            roi = ((cp - avg_p) / avg_p * 100) if avg_p > 0 else 0.0
            q50 = round(qty_p * 0.50, 4)
            q30 = round(qty_p * 0.30, 4)

            if info["dump_reasons"]:
                send_ntfy(
                    f"dump_{tk}",
                    f"🏃💨 [튀어야 할 때 · 잔여 100% 청산] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (평단비 {roi:+.2f}% | 전량 {qty_p:.4f}주 정리)\n"
                    + "\n".join(f"• {r}" for r in info["dump_reasons"]),
                    state,
                )
            if stop > 0 and cp <= stop:
                send_ntfy(
                    f"stop_{tk}",
                    f"🏃🚨 [손절가 이탈 · 잔여 100% 탈출] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (손절 기준: {stop:.4f} | 전량 {qty_p:.4f}주 매도)",
                    state,
                )

            if target > 0 and cp >= target:
                send_ntfy(
                    f"tp_goal_{tk}",
                    f"💰🎯 [목표가 도달 · 50% 분할익절] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (목표 {target:.4f} 돌파) → {q50:.4f}주(50%) 우선 익절",
                    state,
                )
            elif avg_p > 0 and roi >= 40.0:
                send_ntfy(
                    f"tp40_{tk}",
                    f"💰🔥 [2차 분할익절 +40%↑ · 30% 매도] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (+{roi:.2f}%) → {q30:.4f}주(30%) 매도, 잔여 20% 본전 스탑",
                    state,
                )
            elif avg_p > 0 and roi >= 20.0:
                send_ntfy(
                    f"tp20_{tk}",
                    f"💰✨ [1차 분할익절 +20%↑ · 50% 매도] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (+{roi:.2f}%) → {q50:.4f}주(50%) 매도해 수익 확정",
                    state,
                )

            if avg_p > 0 and -25.0 <= roi <= -15.0 and not bad_news and info["bullish_bounce"]:
                send_ntfy(
                    f"avgdown_{tk}",
                    f"💧📈 [물타기 타이밍 · 기존원금 50% 이내 1회] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (평단비 {roi:.2f}%) · 악재 없음 + 양봉 반등 확인",
                    state,
                    cooldown=10800,
                )
        else:
            if stop > 0 and cp <= stop:
                send_ntfy(
                    f"w_stop_{tk}",
                    f"🚨 [감시종목 손절선 이탈 · 진입금지] {name}({tk}) ({session_tag})\n현재가: {cp:.4f} (손절 기준: {stop:.4f})",
                    state,
                )
            elif buy > 0 and cp <= buy:
                send_ntfy(
                    f"w_buy_{tk}",
                    f"🛒🎯 [1차 분할매수 40% 진입] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (매수가 {buy:.4f} 도달) → 예산의 40% 진입 (2차 40% 대기)",
                    state,
                )
            elif info["is_pullback_buy"]:
                send_ntfy(
                    f"w_pb_{tk}",
                    f"🛒📉 [눌림목 1차 분할매수 40%] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (고점비 {info['drop_from_high']:.1f}% 눌림) → 예산 40% 진입",
                    state,
                )

            if target > 0 and cp >= target:
                send_ntfy(
                    f"w_tp_{tk}",
                    f"🎯 [감시종목 목표가 돌파] {name}({tk}) ({session_tag})\n현재가: {cp:.4f} (목표가: {target:.4f})",
                    state,
                )

    scan_new_penny_signals(set(merged.keys()), session_tag, state)


def main():
    _, is_closed = get_kst_session()
    if is_closed:
        print("주말 휴장 시간입니다. 감시를 대기합니다.")
        return

    state = load_json(STATE_FILE, {})
    now = int(time.time())
    state = {k: v for k, v in state.items() if now - int(v) < 604800}

    for step in range(4):
        run_once(state)
        save_json(STATE_FILE, state)
        if step < 3:
            time.sleep(65)


if __name__ == "__main__":
    main()
