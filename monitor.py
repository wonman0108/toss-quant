import hashlib
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Optional, Tuple
from zoneinfo import ZoneInfo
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

STOP_WORDS_TK = {
    "NASDAQ", "NYSE", "AMEX", "SEC", "USD", "KRW", "CEO", "CFO", "ETF",
    "INC", "LTD", "CORP", "PLC", "THE", "AND", "FOR", "NEW", "OLD", "ALL",
    "OUT", "NOW", "TWO", "ONE", "HAS", "ITS", "ARE", "NOT", "WILL", "FROM",
}


def get_market_session() -> Tuple[str, bool, bool]:
    """(세션명, 휴장여부, 정규장외_시간외여부) 반환"""
    ny_now = datetime.now(ZoneInfo("America/New_York"))
    is_dst = bool(ny_now.dst())
    wd = ny_now.weekday()
    mins = ny_now.hour * 60 + ny_now.minute

    if (wd == 4 and mins >= 1200) or wd == 5 or (wd == 6 and mins < 1200):
        return "⏸️ 주말 휴장", True, False

    dst_tag = "써머타임" if is_dst else "표준시"
    if 240 <= mins < 570:
        return f"🌅 프리마켓({dst_tag})", False, True
    if 570 <= mins < 960:
        return f"🔔 정규장({dst_tag})", False, False
    if 960 <= mins < 1200:
        return f"🌙 애프터마켓({dst_tag})", False, True
    return f"☀️ 데이장({dst_tag})", False, True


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


def fetch_official_name(ticker: str) -> str:
    try:
        info = yf.Ticker(ticker).info or {}
        return str(info.get("shortName") or info.get("longName") or "").strip()
    except Exception:
        return ""


def auto_find_changed_ticker(old_tk: str, stored_name: str) -> Tuple[Optional[str], str]:
    """기존 티커 시세 단절 시 공시 뉴스·검색 API로 새 티커·종목코드 자동 추적"""
    hd = {"User-Agent": "Mozilla/5.0"}
    candidates = []

    # 1) 야후 뉴스 RSS에서 'ticker symbol change to XXX' 패턴 추출
    try:
        url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={old_tk}&region=US&lang=en-US"
        r = requests.get(url, headers=hd, timeout=6)
        if r.status_code == 200:
            root = ET.fromstring(r.text)
            for item in root.findall(".//item")[:8]:
                title = (item.findtext("title") or "").strip()
                for pat in (
                    r"(?:new ticker|new symbol|symbol change|trade under|ticker symbol)[^A-Z]{0,25}\b([A-Z]{2,5})\b",
                    r"\bfrom\s+" + re.escape(old_tk) + r"\s+to\s+([A-Z]{2,5})\b",
                ):
                    for m in re.findall(pat, title):
                        if m != old_tk and m not in STOP_WORDS_TK and m not in candidates:
                            candidates.append(m)
    except Exception:
        pass

    # 2) 저장된 회사명 또는 티커로 야후 검색 API 조회
    clean_nm = re.sub(r"\b(inc|ltd|corp|corporation|limited|holdings|group|co|\(보유\))\b", "", stored_name, flags=re.I).strip()
    queries = [q for q in (clean_nm, old_tk) if len(q) >= 2]
    name_tokens = [w.lower() for w in re.findall(r"[a-zA-Z가-힣0-9]{2,}", clean_nm)]

    for q in queries[:2]:
        try:
            u = f"https://query2.finance.yahoo.com/v1/finance/search?q={requests.utils.quote(q)}&quotesCount=10&newsCount=0"
            r = requests.get(u, headers=hd, timeout=6)
            if r.status_code == 200:
                for item in r.json().get("quotes", []):
                    sym = str(item.get("symbol", "")).strip().upper()
                    q_nm = str(item.get("shortname") or item.get("longname") or "").lower()
                    if not sym or sym == old_tk or "^" in sym or item.get("quoteType") != "EQUITY":
                        continue
                    if name_tokens and any(tok in q_nm for tok in name_tokens[:2]):
                        if sym not in candidates:
                            candidates.append(sym)
        except Exception:
            pass

    for cand in candidates[:4]:
        try:
            hist = yf.Ticker(cand).history(period="2d", interval="1d", prepost=True)
            if not hist.empty and float(hist["Close"].iloc[-1]) > 0:
                new_nm = fetch_official_name(cand) or stored_name or cand
                return cand, new_nm
        except Exception:
            pass
    return None, ""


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


def analyze_intraday(ticker: str, avg_price: float = 0.0, is_ext: bool = False, has_bad_news: bool = False) -> dict:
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
            day_open = float(today_bars["Open"].iloc[0]) if not today_bars.empty else float(d_hist["Open"].iloc[-1])
        else:
            day_high = float(d_hist["High"].iloc[-1])
            day_low = float(d_hist["Low"].iloc[-1])
            day_open = float(d_hist["Open"].iloc[-1])

        day_high = max(day_high, curr)
        day_low = min(day_low, curr)
        mid_px = (day_high + day_low) / 2.0

        surge_from_prev = ((day_high - prev_close) / prev_close * 100) if prev_close > 0 else 0.0
        cur_chg_pct = ((curr - prev_close) / prev_close * 100) if prev_close > 0 else 0.0
        drop_from_high = ((curr - day_high) / day_high * 100) if day_high > 0 else 0.0

        vol_spike_dump = False
        bullish_bounce = False
        crash_reasons = []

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

            # 선제 손절 조건 1: 5분봉 3연속 음봉 + 15분 누적 -7% 이상 급락 + 매도거래량 2.2배 폭증
            last3 = m_hist.iloc[-3:]
            all_red_3 = all(float(row["Close"]) < float(row["Open"]) for _, row in last3.iterrows())
            open_3 = float(last3["Open"].iloc[0])
            drop_15m = ((curr - open_3) / open_3 * 100) if open_3 > 0 else 0.0
            vol_3 = float(last3["Volume"].mean() or 0)
            if all_red_3 and drop_15m <= -7.0 and (avg_v == 0 or vol_3 >= avg_v * 2.2):
                crash_reasons.append(f"5분봉 3연속 투매 음봉 (15분간 {drop_15m:.1f}% 급락 + 거래량 폭증)")

        # 선제 손절 조건 2: 슈팅 후 시가·중심가 동시 붕괴 + 매도 거래량 폭증
        if surge_from_prev >= 20.0 and drop_from_high <= -10.0 and curr < mid_px and curr < day_open and vol_spike_dump:
            crash_reasons.append(f"시가({day_open:.4f})·중심가({mid_px:.4f}) 동시 이탈 + 투매 거래량 폭증")

        # 선제 손절 조건 3: 악재 뉴스 감지 + 음봉 하락 전환
        if has_bad_news and cur_chg_pct <= -3.0:
            crash_reasons.append(f"긴급 악재 공시 직후 하락 전환 (전일비 {cur_chg_pct:.1f}%)")

        # 선제 손절 조건 4: 시간외(프리·애프터) -10% 이상 갭하락 투매
        if is_ext and cur_chg_pct <= -10.0 and curr <= day_low * 1.015:
            crash_reasons.append(f"시간외 투매 급락 (전일비 {cur_chg_pct:.1f}% · 저점 부근)")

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
            if 25.0 <= peak_roi < 100.0 and cur_roi <= peak_roi * 0.55:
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
            "vol_spike_dump": vol_spike_dump,
            "crash_reasons": crash_reasons,
            "dump_reasons": dump_reasons,
        }
    except Exception:
        return {}


def get_trailing_params(peak_roi: float) -> Tuple[float, str]:
    if peak_roi >= 300.0:
        return 0.18, "+300%↑ 슈퍼노바 모드 (고점비 -18% 방어)"
    if peak_roi >= 200.0:
        return 0.15, "+200%↑ 초급등 추세 모드 (고점비 -15% 방어)"
    return 0.12, "+100%↑ 트레일링 추세 모드 (고점비 -12% 방어)"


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
        if not info or info["crash_reasons"]:
            continue
        cp = info["curr"]
        high_tp = round(max(info["day_high"] * 1.35, cp * 1.50), 4)
        if info["is_pullback_buy"]:
            send_ntfy(
                f"new_pb_{sym}",
                f"✨🛒 [신규 포착 · 1차 40% 눌림매수] {sym} ({session_tag})\n"
                f"현재가: {cp:.4f} (전일비 {info['cur_chg_pct']:+.1f}% | 고점비 {info['drop_from_high']:.1f}%)\n"
                f"1차 목표: {high_tp:.4f} (+35~50%↑) | 손절: {info['mid_px']*0.93:.4f}",
                state,
                cooldown=14400,
            )
        elif 25.0 <= info["cur_chg_pct"] < 85.0 and info["drop_from_high"] > -5.0:
            send_ntfy(
                f"new_bo_{sym}",
                f"✨🚀 [신규 포착 · 동전주 돌파] {sym} ({session_tag})\n"
                f"현재가: {cp:.4f} (전일비 +{info['cur_chg_pct']:.1f}% | 1차 목표 {high_tp:.4f})\n"
                f"눌림목 1차(40%) 대기선: {info['day_high'] * 0.88:.4f} ~ {info['day_high'] * 0.92:.4f}",
                state,
                cooldown=14400,
            )


def run_once(state: dict):
    session_tag, is_closed, is_ext = get_market_session()
    if is_closed:
        return

    watch_items = load_json(WATCH_FILE, [])
    port_items = load_json(PORTFOLIO_FILE, [])
    port_updated = False
    watch_updated = False

    # 1) 티커·사명·종목번호 변경 자동 감지 및 마이그레이션
    all_tks = set()
    for p in port_items:
        if p.get("ticker"):
            all_tks.add(str(p["ticker"]).strip().upper())
    for w in watch_items:
        if w.get("ticker"):
            all_tks.add(str(w["ticker"]).strip().upper())

    for tk in list(all_tks):
        p_match = next((x for x in port_items if str(x.get("ticker", "")).strip().upper() == tk), None)
        w_match = next((x for x in watch_items if str(x.get("ticker", "")).strip().upper() == tk), None)
        stored_nm = str((p_match or {}).get("company_name") or (w_match or {}).get("company_name") or (w_match or {}).get("name") or "").strip()

        quick_hist = yf.Ticker(tk).history(period="2d", interval="1d", prepost=True)
        if quick_hist.empty or float(quick_hist["Close"].iloc[-1]) <= 0:
            new_tk, new_nm = auto_find_changed_ticker(tk, stored_nm)
            if new_tk and new_tk != tk:
                if p_match:
                    p_match["prev_ticker"] = tk
                    p_match["ticker"] = new_tk
                    p_match["company_name"] = new_nm
                    port_updated = True
                if w_match:
                    w_match["prev_ticker"] = tk
                    w_match["ticker"] = new_tk
                    w_match["name"] = f"{new_nm} ({new_tk})" if w_match.get("is_holding") else new_nm
                    w_match["company_name"] = new_nm
                    watch_updated = True
                if f"peak_{tk}" in state:
                    state[f"peak_{new_tk}"] = state.pop(f"peak_{tk}")
                send_ntfy(
                    f"migrate_{tk}_{new_tk}",
                    f"🔄 [티커·종목코드 자동변경 완료] {tk} → {new_tk} ({new_nm})\n"
                    f"포트폴리오 및 알림 감시 목록이 새 티커로 자동 업데이트되었습니다.\n"
                    f"※ 액면병합·합병 동반 시 토스 앱의 변경된 평단가·수량과 일치하는지 확인하세요.",
                    state,
                    cooldown=86400 * 30,
                )
        else:
            # 사명 변경 자동 반영
            latest_nm = fetch_official_name(tk)
            if latest_nm and stored_nm and latest_nm.lower() != stored_nm.lower() and "(보유)" not in stored_nm:
                if p_match and p_match.get("company_name") != latest_nm:
                    p_match["company_name"] = latest_nm
                    port_updated = True
                if w_match and w_match.get("company_name") != latest_nm:
                    w_match["company_name"] = latest_nm
                    w_match["name"] = f"{latest_nm} (보유)" if w_match.get("is_holding") else latest_nm
                    watch_updated = True
                send_ntfy(
                    f"rename_{tk}_{hashlib.md5(latest_nm.encode()).hexdigest()[:6]}",
                    f"🏷️ [종목명 자동변경 반영] {tk}: {stored_nm} → {latest_nm}",
                    state,
                    cooldown=86400 * 30,
                )
            elif latest_nm and not stored_nm:
                if p_match:
                    p_match["company_name"] = latest_nm
                    port_updated = True
                if w_match:
                    w_match["company_name"] = latest_nm
                    watch_updated = True

    port_map = {str(p.get("ticker", "")).strip().upper(): p for p in port_items if p.get("ticker")}

    for k in list(state.keys()):
        if k.startswith("peak_") and k[5:] not in port_map:
            del state[k]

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
        c_nm = str(p.get("company_name") or tk)
        if tk not in merged:
            merged[tk] = {
                "ticker": tk,
                "name": f"{c_nm} (보유)" if c_nm != tk else f"{tk} (보유)",
                "company_name": c_nm,
                "buy": 0.0,
                "target": round(avg_p * 1.35, 4) if avg_p > 0 else 0.0,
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

        info = analyze_intraday(tk, avg_p, is_ext=is_ext, has_bad_news=bool(bad_news))
        if not info:
            continue
        cp = info["curr"]

        if is_holding:
            roi = ((cp - avg_p) / avg_p * 100) if avg_p > 0 else 0.0
            q40 = round(qty_p * 0.40, 4)
            q30 = round(qty_p * 0.30, 4)
            q30_rem = round(qty_p - q40 - q30, 4)

            # 0) 손절가 도달 전 '선제 손절 경보' (확실한 급락 붕괴 조짐)
            if info["crash_reasons"]:
                send_ntfy(
                    f"pre_stop_{tk}",
                    f"🚨📉 [선제 손절 경보 · 급락 붕괴 조짐] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (평단비 {roi:+.2f}% | 설정손절가 {stop:.4f} 도달 전 선제탈출 권고)\n"
                    + "\n".join(f"• {r}" for r in info["crash_reasons"])
                    + f"\n👉 전량 {qty_p:.4f}주 즉시 정리 검토!",
                    state,
                )

            prev_peak = float(state.get(f"peak_{tk}", 0.0))
            best_high = max(info["day_high"], prev_peak, cp)
            if best_high > prev_peak:
                state[f"peak_{tk}"] = best_high
            peak_roi = ((best_high - avg_p) / avg_p * 100) if avg_p > 0 else 0.0

            if avg_p > 0 and peak_roi >= 100.0:
                drop_allow, mode_desc = get_trailing_params(peak_roi)
                trail_stop_px = round(best_high * (1.0 - drop_allow), 4)
                locked_roi = ((trail_stop_px - avg_p) / avg_p * 100)

                if cp <= trail_stop_px or info["vol_spike_dump"]:
                    send_ntfy(
                        f"trail_exit_{tk}",
                        f"💰🏃 [트레일링 익절 발동 · 잔여 전량 청산] {name}({tk}) ({session_tag})\n"
                        f"현재가: {cp:.4f} (현재수익 {roi:+.1f}% | 최고수익 +{peak_roi:.1f}%)\n"
                        f"사유: 자동 익절방어선({trail_stop_px:.4f}) 이탈 또는 매도거래량 폭증 → 잔여 {q30_rem:.4f}주(100%) 수익실현",
                        state,
                    )
                else:
                    milestone = int(peak_roi // 100) * 100
                    send_ntfy(
                        f"trail_up_{tk}_{milestone}",
                        f"🚀📈 [초급등 추세 지속 · 익절선 자동상향 +{milestone}%↑] {name}({tk}) ({session_tag})\n"
                        f"현재가: {cp:.4f} (현재 {roi:+.1f}% / 최고 +{peak_roi:.1f}%)\n"
                        f"적용 모드: {mode_desc}\n"
                        f"👉 자동 상향된 익절 방어선: {trail_stop_px:.4f} (최소 +{locked_roi:.1f}% 수익 잠금 · 깨지기 전까지 홀딩!)",
                        state,
                        cooldown=86400,
                    )
            else:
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
                new_tp = round(max(best_high, cp) * 1.35, 4)
                send_ntfy(
                    f"tp_goal_{tk}_{int(target*100)}",
                    f"💰🎯 [목표가 돌파 · 목표선 자동상향] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (기존 목표 {target:.4f} 돌파) → 40% 분할익절 후 새 목표가 {new_tp:.4f}로 상향!",
                    state,
                )
                for w_it in watch_items:
                    if str(w_it.get("ticker", "")).strip().upper() == tk:
                        w_it["target"] = new_tp
                        watch_updated = True
            elif avg_p > 0 and 70.0 <= roi < 100.0:
                send_ntfy(
                    f"tp70_{tk}",
                    f"💰🔥 [2차 분할익절 +70%↑ · 30% 매도] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (+{roi:.2f}%) → {q30:.4f}주(30%) 매도, 잔여 {q30_rem:.4f}주는 +100%↑ 트레일링 추세 추종",
                    state,
                )
            elif avg_p > 0 and 35.0 <= roi < 70.0:
                send_ntfy(
                    f"tp35_{tk}",
                    f"💰✨ [1차 분할익절 +35%↑ · 40% 매도] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (+{roi:.2f}%) → {q40:.4f}주(40%) 매도해 안전마진 확보",
                    state,
                )

            if avg_p > 0 and -25.0 <= roi <= -15.0 and not bad_news and not info["crash_reasons"] and info["bullish_bounce"]:
                send_ntfy(
                    f"avgdown_{tk}",
                    f"💧📈 [물타기 타이밍 · 기존원금 50% 이내 1회] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (평단비 {roi:.2f}%) · 악재·급락 없음 + 양봉 반등 확인",
                    state,
                    cooldown=10800,
                )
        else:
            if info["crash_reasons"] or (stop > 0 and cp <= stop):
                send_ntfy(
                    f"w_stop_{tk}",
                    f"🚨 [감시종목 급락/손절선 이탈 · 진입금지] {name}({tk}) ({session_tag})\n현재가: {cp:.4f} (손절 기준: {stop:.4f})",
                    state,
                )
            elif buy > 0 and cp <= buy:
                send_ntfy(
                    f"w_buy_{tk}",
                    f"🛒🎯 [1차 분할매수 40% 진입] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (매수가 {buy:.4f} 도달) → 예산의 40% 진입",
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
                new_tp = round(cp * 1.35, 4)
                send_ntfy(
                    f"w_tp_{tk}_{int(target*100)}",
                    f"🎯🚀 [감시종목 목표가 돌파 · 목표선 자동상향] {name}({tk}) ({session_tag})\n"
                    f"현재가: {cp:.4f} (기존 {target:.4f} 돌파 → 새 목표가 {new_tp:.4f}로 자동 상향)",
                    state,
                )
                for w_it in watch_items:
                    if str(w_it.get("ticker", "")).strip().upper() == tk:
                        w_it["target"] = new_tp
                        watch_updated = True

    if port_updated:
        save_json(PORTFOLIO_FILE, port_items)
    if watch_updated:
        save_json(WATCH_FILE, watch_items)

    scan_new_penny_signals(set(merged.keys()), session_tag, state)


def main():
    _, is_closed, _ = get_market_session()
    if is_closed:
        print("주말 휴장 시간입니다. 감시를 대기합니다.")
        return

    state = load_json(STATE_FILE, {})
    now = int(time.time())
    state = {k: v for k, v in state.items() if k.startswith("peak_") or (now - int(v) < 604800)}

    for step in range(4):
        run_once(state)
        save_json(STATE_FILE, state)
        if step < 3:
            time.sleep(65)


if __name__ == "__main__":
    main()
