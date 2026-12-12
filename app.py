import json, re, time, random, base64, requests
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple
from zoneinfo import ZoneInfo
import pandas as pd
import streamlit as st
import yfinance as yf
from google import genai
from google.genai import types

st.set_page_config(page_title="토스 퀀트 & AI 분석기", page_icon="📈", layout="centered")
REPO = st.secrets.get("GITHUB_REPO", "wonman0108/toss-quant")
WATCH_FILE, PORT_FILE = "watchlist.json", "portfolio.json"

SECTOR_MAP = {
    "바이오": ["biotech", "pharma", "therapeutics", "oncology", "medical", "health"],
    "제약": ["pharma", "biotech", "drug", "therapeutics"],
    "ai": ["artificial intelligence", "ai", "software", "cloud", "data"],
    "인공지능": ["artificial intelligence", "ai", "software", "cloud"],
    "반도체": ["semiconductor", "chip", "wafer", "memory"],
    "양자": ["quantum"],
    "로봇": ["robot", "robotics", "automation", "lidar"],
    "우주": ["space", "aerospace", "satellite"],
    "방산": ["defense", "aerospace", "military"],
    "원전": ["nuclear", "uranium", "atomic"],
    "에너지": ["energy", "solar", "battery", "uranium", "oil", "power"],
    "배터리": ["battery", "lithium", "ev", "electric vehicle"],
    "전기차": ["ev", "electric vehicle", "battery", "charging"],
    "코인": ["crypto", "bitcoin", "blockchain", "mining", "digital asset"],
    "핀테크": ["fintech", "payment", "banking", "financial"],
    "광물": ["mining", "gold", "silver", "copper", "rare earth", "lithium"],
}

STOP_WORDS_TK = {
    "NASDAQ", "NYSE", "AMEX", "SEC", "USD", "KRW", "CEO", "CFO", "ETF",
    "INC", "LTD", "CORP", "PLC", "THE", "AND", "FOR", "NEW", "OLD", "ALL",
    "OUT", "NOW", "TWO", "ONE", "HAS", "ITS", "ARE", "NOT", "WILL", "FROM",
}


def get_market_session() -> Tuple[str, bool, bool]:
    ny_now = datetime.now(ZoneInfo("America/New_York"))
    is_dst = bool(ny_now.dst())
    wd = ny_now.weekday()
    mins = ny_now.hour * 60 + ny_now.minute

    if (wd == 4 and mins >= 1200) or wd == 5 or (wd == 6 and mins < 1200):
        open_kst = "월요일 09:00" if is_dst else "월요일 10:00"
        dst_tag = "써머타임" if is_dst else "표준시"
        return f"⏸️ 주말 휴장 ({open_kst} 데이장 개장 · {dst_tag})", True, False

    if is_dst:
        if 240 <= mins < 570:
            return "🌅 프리마켓 (17:00~22:30 · 써머타임)", False, True
        if 570 <= mins < 960:
            return "🔔 정규장 (22:30~05:00 · 써머타임)", False, False
        if 960 <= mins < 1200:
            return "🌙 애프터마켓 (05:00~09:00 · 써머타임)", False, True
        return "☀️ 데이장·장외 (09:00~17:00 · 써머타임)", False, True
    else:
        if 240 <= mins < 570:
            return "🌅 프리마켓 (18:00~23:30 · 표준시)", False, True
        if 570 <= mins < 960:
            return "🔔 정규장 (23:30~06:00 · 표준시)", False, False
        if 960 <= mins < 1200:
            return "🌙 애프터마켓 (06:00~10:00 · 표준시)", False, True
        return "☀️ 데이장·장외 (10:00~18:00 · 표준시)", False, True


def fetch_official_name(ticker: str) -> str:
    try:
        info = yf.Ticker(ticker).info or {}
        return str(info.get("shortName") or info.get("longName") or "").strip()
    except Exception:
        return ""


def auto_find_changed_ticker(old_tk: str, stored_name: str) -> Tuple[Optional[str], str]:
    hd = {"User-Agent": "Mozilla/5.0"}
    candidates = []
    try:
        url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={old_tk}&region=US&lang=en-US"
        r = requests.get(url, headers=hd, timeout=5)
        if r.status_code == 200:
            import xml.etree.ElementTree as ET
            root = ET.fromstring(r.text)
            for item in root.findall(".//item")[:6]:
                title = (item.findtext("title") or "").strip()
                for m in re.findall(r"(?:new ticker|new symbol|symbol change|trade under|ticker symbol)[^A-Z]{0,25}\b([A-Z]{2,5})\b", title):
                    if m != old_tk and m not in STOP_WORDS_TK and m not in candidates:
                        candidates.append(m)
    except Exception:
        pass

    clean_nm = re.sub(r"\b(inc|ltd|corp|corporation|limited|holdings|group|co|\(보유\))\b", "", stored_name, flags=re.I).strip()
    queries = [q for q in (clean_nm, old_tk) if len(q) >= 2]
    name_tokens = [w.lower() for w in re.findall(r"[a-zA-Z가-힣0-9]{2,}", clean_nm)]

    for q in queries[:2]:
        try:
            u = f"https://query2.finance.yahoo.com/v1/finance/search?q={requests.utils.quote(q)}&quotesCount=10&newsCount=0"
            r = requests.get(u, headers=hd, timeout=5)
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
                return cand, fetch_official_name(cand) or stored_name or cand
        except Exception:
            pass
    return None, ""


def resolve_ticker(raw: str) -> Tuple[str, bool, str]:
    c = raw.strip().upper()
    if c.isdigit() and len(c) == 6:
        for sfx in (".KS", ".KQ"):
            try:
                if not yf.Ticker(c + sfx).history(period="5d").empty:
                    return c + sfx, True, fetch_official_name(c + sfx) or (c + sfx)
            except Exception:
                pass
        return c + ".KS", True, c + ".KS"
    return c, False, fetch_official_name(c) or c


def get_live_quote(ticker: str) -> Tuple[float, float, float, float, list]:
    """(현재가, 전일종가, 당일고점, 중심가, 선제손절사유) 반환"""
    try:
        tk = yf.Ticker(ticker)
        d_hist = tk.history(period="5d", interval="1d", prepost=True)
        m_hist = tk.history(period="2d", interval="5m", prepost=True)
        if d_hist.empty and m_hist.empty:
            return 0.0, 0.0, 0.0, 0.0, []

        curr = float(m_hist["Close"].iloc[-1]) if not m_hist.empty else float(d_hist["Close"].iloc[-1])
        prev = float(d_hist["Close"].iloc[-2]) if len(d_hist) >= 2 else (
            float(d_hist["Open"].iloc[-1]) if not d_hist.empty else curr
        )
        if not m_hist.empty:
            t_str = m_hist.index[-1].strftime("%Y-%m-%d")
            t_bars = m_hist[m_hist.index.strftime("%Y-%m-%d") == t_str]
            d_high = float(t_bars["High"].max()) if not t_bars.empty else float(d_hist["High"].iloc[-1])
            d_low = float(t_bars["Low"].min()) if not t_bars.empty else float(d_hist["Low"].iloc[-1])
            d_open = float(t_bars["Open"].iloc[0]) if not t_bars.empty else float(d_hist["Open"].iloc[-1])
        else:
            d_high = float(d_hist["High"].iloc[-1])
            d_low = float(d_hist["Low"].iloc[-1])
            d_open = float(d_hist["Open"].iloc[-1])

        d_high = max(d_high, curr)
        d_low = min(d_low, curr)
        mid_px = (d_high + d_low) / 2.0

        _, _, is_ext = get_market_session()
        surge = ((d_high - prev) / prev * 100) if prev > 0 else 0.0
        cur_chg = ((curr - prev) / prev * 100) if prev > 0 else 0.0
        drop_hi = ((curr - d_high) / d_high * 100) if d_high > 0 else 0.0

        crash_reasons = []
        if len(m_hist) >= 7:
            last_b = m_hist.iloc[-1]
            avg_v = float(m_hist["Volume"].iloc[-7:-1].mean() or 0)
            last_v = float(last_b["Volume"] or 0)
            is_red = float(last_b["Close"]) < float(last_b["Open"])
            vol_spike = avg_v > 0 and last_v >= avg_v * 2.5 and is_red and curr < mid_px

            last3 = m_hist.iloc[-3:]
            all_red_3 = all(float(row["Close"]) < float(row["Open"]) for _, row in last3.iterrows())
            open_3 = float(last3["Open"].iloc[0])
            drop_15m = ((curr - open_3) / open_3 * 100) if open_3 > 0 else 0.0
            vol_3 = float(last3["Volume"].mean() or 0)
            if all_red_3 and drop_15m <= -7.0 and (avg_v == 0 or vol_3 >= avg_v * 2.2):
                crash_reasons.append(f"5분봉 3연속 투매 음봉 (15분간 {drop_15m:.1f}% 급락 + 거래량 폭증)")
            if surge >= 20.0 and drop_hi <= -10.0 and curr < mid_px and curr < d_open and vol_spike:
                crash_reasons.append(f"시가({d_open:.4f})·중심가({mid_px:.4f}) 동시 붕괴 + 투매 거래량")

        if is_ext and cur_chg <= -10.0 and curr <= d_low * 1.015:
            crash_reasons.append(f"시간외 투매 급락 (전일비 {cur_chg:.1f}%)")

        return curr, prev, d_high, mid_px, crash_reasons
    except Exception:
        return 0.0, 0.0, 0.0, 0.0, []


def evaluate_holding_action(ticker: str, avg_price: float) -> Tuple[float, float, str, list, float]:
    cp, prev, d_high, mid_px, crash_reasons = get_live_quote(ticker)
    if cp <= 0:
        return 0.0, 0.0, "조회실패", [], 0.0

    roi = ((cp - avg_price) / avg_price * 100) if avg_price > 0 else 0.0
    surge = ((d_high - prev) / prev * 100) if prev > 0 else 0.0
    drop_hi = ((cp - d_high) / d_high * 100) if d_high > 0 else 0.0
    peak_roi = ((d_high - avg_price) / avg_price * 100) if (avg_price > 0 and d_high > avg_price) else roi

    alerts = []
    if crash_reasons:
        alerts.append(f"🚨 **[{ticker}] 선제 손절 경보 (손절가 도달 전 급락 붕괴)**: " + " / ".join(crash_reasons))
        return cp, roi, "🚨 선제손절(급락)", alerts, 0.0

    if avg_price > 0 and peak_roi >= 100.0:
        allow = 0.18 if peak_roi >= 300.0 else (0.15 if peak_roi >= 200.0 else 0.12)
        trail_stop_px = round(d_high * (1.0 - allow), 4)
        if cp <= trail_stop_px:
            alerts.append(f"💰🏃 **[{ticker}] 트레일링 익절 발동 (잔여 100% 청산)**: 최고 +{peak_roi:.1f}% 후 방어선({trail_stop_px:.4f}) 이탈")
            return cp, roi, "💰 트레일링청산", alerts, trail_stop_px
        return cp, roi, f"🚀 트레일링({trail_stop_px:.4f})", alerts, trail_stop_px

    if surge >= 25.0 and drop_hi <= -8.0 and cp < mid_px:
        alerts.append(f"🏃 **[{ticker}] 튀어야 할 때 (설거지 전조)**: 슈팅(+{surge:.1f}%) 후 고점 대비 {drop_hi:.1f}% 붕괴")
    if avg_price > 0 and 25.0 <= peak_roi < 100.0 and roi <= peak_roi * 0.55:
        alerts.append(f"🏃 **[{ticker}] 튀어야 할 때 (수익 반납)**: 장중 +{peak_roi:.1f}% → 현재 {roi:+.1f}%")

    if alerts:
        return cp, roi, "🏃 100%청산", alerts, 0.0
    if avg_price > 0 and roi >= 70.0:
        return cp, roi, "💰 2차익절(30%)", [], 0.0
    if avg_price > 0 and roi >= 35.0:
        return cp, roi, "💰 1차익절(40%)", [], 0.0
    if avg_price > 0 and -25.0 <= roi <= -15.0:
        return cp, roi, "💧 물타기(50%내)", [], 0.0
    if avg_price > 0 and roi <= -12.0:
        return cp, roi, "🚨 손절(100%)", [], 0.0
    return cp, roi, "✅ 홀딩유지", [], 0.0


def extract_keywords(sector_text: str) -> list:
    low = sector_text.lower()
    kws = []
    for k, vals in SECTOR_MAP.items():
        if k in low:
            kws.extend(vals)
    for eng in re.findall(r"[a-zA-Z]{2,}", sector_text):
        if eng.lower() not in ("us", "usa", "stock", "stocks", "etf"):
            kws.append(eng.lower())
    return list(dict.fromkeys(kws))


def inspect_ticker(sym: str, is_penny: bool, is_stable: bool, kws: list) -> Optional[dict]:
    try:
        cp, prev, d_high, mid_px, crash_reasons = get_live_quote(sym)
        if cp <= 0 or crash_reasons:
            return None
        if is_penny and not (0.05 <= cp <= 5.0):
            return None

        tk = yf.Ticker(sym)
        fi = tk.fast_info
        vol = int(fi.get("lastVolume") or fi.get("last_volume") or 0)
        mcap = float(fi.get("marketCap") or fi.get("market_cap") or 0)
        if is_stable and mcap < 5_000_000_000:
            return None
        if not is_stable and vol < 50_000:
            return None

        chg = ((cp - prev) / prev * 100) if prev > 0 else 0.0
        surge = ((d_high - prev) / prev * 100) if prev > 0 else 0.0
        drop_hi = ((cp - d_high) / d_high * 100) if d_high > 0 else 0.0

        if is_penny and chg >= 85.0 and drop_hi > -3.0:
            return None

        info = tk.info or {}
        sec = str(info.get("sector") or "")
        ind = str(info.get("industry") or "")
        nm = str(info.get("shortName") or sym)
        summ = str(info.get("longBusinessSummary") or "")[:200]
        blob = f"{sym} {nm} {sec} {ind} {summ}".lower()
        matched = any(w in blob for w in kws) if kws else True

        is_pb = surge >= 25.0 and -18.0 <= drop_hi <= -8.0 and cp >= mid_px * 0.97
        rec_buy = round(cp if is_pb else max(d_high * 0.88, mid_px), 4)
        rec_target = round(max(d_high * 1.35, cp * 1.50), 4)
        rec_stop = round(rec_buy * 0.88, 4)

        return {
            "ticker": sym,
            "name": nm,
            "price": round(cp, 4),
            "chg_pct": round(chg, 2),
            "surge_pct": round(surge, 2),
            "drop_from_high": round(drop_hi, 2),
            "entry_type": "정석 눌림목 구간" if is_pb else "모멘텀 돌파(눌림 대기)",
            "rec_buy": rec_buy,
            "rec_target": rec_target,
            "rec_stop": rec_stop,
            "sector": f"{sec} / {ind}".strip(" /") or "기타",
            "summary": summ,
            "kw_match": matched,
        }
    except Exception:
        return None


def fetch_matching_stocks(style: str, sector_text: str, exclude: set) -> list:
    is_penny = "초공격형" in style or "동전" in sector_text or "엽전" in sector_text
    is_stable = "안정형" in style
    is_kr = any(x in sector_text for x in ("한국", "국장", "코스피", "코스닥"))
    kws = extract_keywords(sector_text)
    hd = {"User-Agent": "Mozilla/5.0"}
    candidates = []

    if is_kr:
        kr_pool = [
            "005930.KS", "000660.KS", "035420.KS", "035720.KS", "005380.KS",
            "068270.KS", "247540.KQ", "086520.KQ", "196170.KQ", "042700.KS",
            "012450.KS", "034020.KS", "329180.KS", "009540.KS", "277810.KQ",
        ]
        candidates.extend([s for s in kr_pool if s not in exclude])
    else:
        for q_word in kws[:4]:
            try:
                u = f"https://query2.finance.yahoo.com/v1/finance/search?q={requests.utils.quote(q_word)}&quotesCount=20&newsCount=0"
                r = requests.get(u, headers=hd, timeout=6)
                if r.status_code == 200:
                    for q in r.json().get("quotes", []):
                        sym = str(q.get("symbol", "")).strip().upper()
                        if sym and sym not in exclude and "." not in sym and "^" not in sym and q.get("quoteType") == "EQUITY":
                            if sym not in candidates:
                                candidates.append(sym)
            except Exception:
                pass

        scrs = ("undervalued_large_caps", "most_actives") if is_stable else ("day_gainers", "most_actives", "aggressive_small_caps", "small_cap_gainers")
        for scr in scrs:
            try:
                u = f"https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds={scr}&count=45"
                r = requests.get(u, headers=hd, timeout=6)
                if r.status_code == 200:
                    for q in r.json().get("finance", {}).get("result", [{}])[0].get("quotes", []):
                        sym = str(q.get("symbol", "")).strip().upper()
                        pr = float(q.get("regularMarketPrice") or 0)
                        if not sym or sym in exclude or "." in sym or "^" in sym or pr <= 0:
                            continue
                        if is_penny and not (0.05 <= pr <= 5.0):
                            continue
                        if sym not in candidates:
                            candidates.append(sym)
            except Exception:
                pass

    random.shuffle(candidates)
    results = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        futures = [ex.submit(inspect_ticker, s, is_penny and not is_kr, is_stable, kws) for s in candidates[:24]]
        for f in futures:
            res = f.result()
            if res:
                results.append(res)

    if kws:
        strict = [x for x in results if x["kw_match"]]
        if len(strict) >= 3:
            return strict[:8]
        return (strict + [x for x in results if not x["kw_match"]])[:8]
    return results[:8]


def load_gh(fname: str):
    tok = str(st.secrets.get("GITHUB_TOKEN", "")).strip()
    if not tok:
        return None, None, "Secrets에 GITHUB_TOKEN을 등록해 주세요."
    url = f"https://api.github.com/repos/{REPO}/contents/{fname}?t={int(time.time() * 1000)}"
    hd = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
    try:
        r = requests.get(url, headers=hd, timeout=10)
        if r.status_code == 200:
            p = r.json()
            txt = base64.b64decode(p["content"]).decode("utf-8").strip()
            return (json.loads(txt) if txt else []), p.get("sha"), None
        if r.status_code == 404:
            return [], None, None
        return None, None, f"깃허브 인증 오류 ({r.status_code}) - Secrets의 GITHUB_TOKEN을 확인해 주세요."
    except Exception as e:
        return None, None, f"통신 오류: {e}"


def save_gh(fname: str, items: list, sha: Optional[str], msg: str):
    tok = str(st.secrets.get("GITHUB_TOKEN", "")).strip()
    if not tok:
        return False, "GITHUB_TOKEN 없음"
    url = f"https://api.github.com/repos/{REPO}/contents/{fname}"
    hd = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
    enc = base64.b64encode(json.dumps(items, ensure_ascii=False, indent=2).encode()).decode()

    for attempt in range(2):
        cur_sha = sha
        if attempt == 1 or not cur_sha:
            _, latest_sha, _ = load_gh(fname)
            if latest_sha:
                cur_sha = latest_sha
        body = {"message": msg, "content": enc}
        if cur_sha:
            body["sha"] = cur_sha
        try:
            r = requests.put(url, headers=hd, json=body, timeout=10)
            if r.status_code in (200, 201):
                return True, "저장 완료"
            if r.status_code in (409, 422) and attempt == 0:
                continue
            return False, f"저장 오류 ({r.status_code})"
        except Exception as e:
            return False, f"통신 오류: {e}"
    return False, "저장 충돌이 반복되었습니다. 다시 눌러주세요."


def auto_check_ticker_migrations():
    """앱 접속 시 보유종목 티커/사명/종목번호 변경 자동 감지 및 갱신"""
    if not st.session_state.portfolio:
        return []
    notices = []
    changed = False
    for p in st.session_state.portfolio:
        tk = str(p.get("ticker", "")).strip().upper()
        stored_nm = str(p.get("company_name") or "").strip()
        hist = yf.Ticker(tk).history(period="2d", interval="1d", prepost=True)
        if hist.empty or float(hist["Close"].iloc[-1]) <= 0:
            new_tk, new_nm = auto_find_changed_ticker(tk, stored_nm)
            if new_tk and new_tk != tk:
                p["prev_ticker"] = tk
                p["ticker"] = new_tk
                p["company_name"] = new_nm
                changed = True
                notices.append(f"🔄 **티커·종목코드 자동변경 완료:** `{tk}` → **`{new_tk}` ({new_nm})**")
        else:
            latest_nm = fetch_official_name(tk)
            if latest_nm and stored_nm and latest_nm.lower() != stored_nm.lower():
                p["company_name"] = latest_nm
                changed = True
                notices.append(f"🏷️ **종목명 자동변경 반영 (`{tk}`):** {stored_nm} → **{latest_nm}**")
            elif latest_nm and not stored_nm:
                p["company_name"] = latest_nm
                changed = True

    if changed:
        ok, _ = save_gh(PORT_FILE, st.session_state.portfolio, st.session_state.port_sha, "Auto-migrate ticker/name")
        if ok:
            _, st.session_state.port_sha, _ = load_gh(PORT_FILE)
        sync_portfolio_watchlist(st.session_state.portfolio)
    return notices


def sync_portfolio_watchlist(portfolio: list, removed_ticker: Optional[str] = None):
    w_items, w_sha, w_err = load_gh(WATCH_FILE)
    if w_err or w_items is None:
        return

    hold_map = {str(p.get("ticker", "")).strip().upper(): p for p in portfolio if p.get("ticker")}
    prev_tks = {str(p.get("prev_ticker", "")).strip().upper() for p in portfolio if p.get("prev_ticker")}
    cleaned = []
    for x in w_items:
        tk = str(x.get("ticker", "")).strip().upper()
        if not tk or tk in prev_tks:
            continue
        if removed_ticker and tk == removed_ticker:
            continue
        if x.get("is_holding") and tk not in hold_map:
            continue
        if tk in hold_map:
            x["is_holding"] = True
            c_nm = hold_map[tk].get("company_name") or tk
            x["company_name"] = c_nm
            x["name"] = f"{c_nm} (보유)" if c_nm != tk else f"{tk} (보유)"
        cleaned.append(x)

    existing_tks = {str(x.get("ticker", "")).strip().upper() for x in cleaned}
    for tk, p in hold_map.items():
        if tk not in existing_tks:
            avg_p = float(p.get("avg_price") or 0)
            c_nm = p.get("company_name") or tk
            cleaned.append({
                "ticker": tk,
                "name": f"{c_nm} (보유)" if c_nm != tk else f"{tk} (보유)",
                "company_name": c_nm,
                "buy": 0.0,
                "target": round(avg_p * 1.35, 4) if avg_p > 0 else 0.0,
                "stop": round(avg_p * 0.88, 4) if avg_p > 0 else 0.0,
                "is_holding": True,
            })

    save_gh(WATCH_FILE, cleaned, w_sha, f"Sync watchlist ({removed_ticker or 'update'})")


def ask_ai(prompt: str) -> str:
    key = str(st.secrets.get("GEMINI_API_KEY", "")).strip()
    if not key:
        return "⚠️ Secrets에 GEMINI_API_KEY가 없습니다."
    cli = genai.Client(api_key=key)
    cfg = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
    session_label, _, _ = get_market_session()
    err = ""
    for m in ("gemini-flash-latest", "gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-3-flash-preview"):
        try:
            res = cli.models.generate_content(model=m, contents=prompt, config=cfg)
            txt = (res.text or "").strip()
            if txt:
                return f"*(적용 모델: `{m}` | {session_label} 기준)*\n\n{txt}"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            try:
                res = cli.models.generate_content(model=m, contents=prompt)
                txt = (res.text or "").strip()
                if txt:
                    return f"*(적용 모델: `{m}`)*\n\n{txt}"
            except Exception as e2:
                err = f"{type(e2).__name__}: {e2}"
    return f"⚠️ AI 호출 실패: {err}"


for k, v in [("ai_out", ""), ("rec_watches", []), ("risk_out", ""), ("seen_tickers", []), ("mig_notices", [])]:
    if k not in st.session_state:
        st.session_state[k] = v

if "port_init" not in st.session_state:
    gp, gsha, _ = load_gh(PORT_FILE)
    st.session_state.portfolio = gp if isinstance(gp, list) else []
    st.session_state.port_sha = gsha
    st.session_state.port_init = True
    st.session_state.mig_notices = auto_check_ticker_migrations()

session_now, is_closed, _ = get_market_session()
st.title("📈 토스 퀀트 & AI 분석기")
st.caption(f"현재 세션: **{session_now}** | 선제손절 · 트레일링 · 티커자동변경 가동")

if st.session_state.mig_notices:
    st.info("\n\n".join(st.session_state.mig_notices))

# 앱 접속 시 5분 제한 없는 15초 실시간 자동갱신 컨트롤
lc1, lc2 = st.columns([2, 1])
live_mode = lc1.toggle("⚡ 실시간 초단위 감시 (15초 자동갱신)", value=True)
if lc2.button("🔄 지금 즉시 스캔", use_container_width=True):
    st.session_state.mig_notices = auto_check_ticker_migrations()
    st.rerun()

t1, t2, t3 = st.tabs(["📊 보유 포트폴리오", "🤖 AI 맞춤 추천·진단", "🔔 알림 감시 설정"])

with t1:
    opts = ["➕ 신규 종목 추가"] + [f"✏️ 수정 / 삭제: {x['ticker']}" for x in st.session_state.portfolio]
    sel = st.selectbox("작업 선택", opts)
    is_edit = sel != "➕ 신규 종목 추가"
    cur_item = next((x for x in st.session_state.portfolio if x["ticker"] == sel.replace("✏️ 수정 / 삭제: ", "")), None) if is_edit else None

    c1, c2 = st.columns([2, 1])
    raw_tk = c1.text_input("티커 / 한국 6자리", value=cur_item["ticker"] if cur_item else "", placeholder="OMH 또는 005930", disabled=is_edit, key=f"tk_{sel}")
    curr = c2.selectbox("화폐", ["USD ($)", "KRW (₩)"], index=1 if (cur_item and "KRW" in cur_item.get("currency", "")) else 0, key=f"cr_{sel}")

    c3, c4 = st.columns(2)
    avg_p = c3.number_input("평단가", min_value=0.0, value=float(cur_item["avg_price"]) if cur_item else None, format="%.4f", step=0.0001, placeholder="1.5300", key=f"av_{sel}")
    qty_v = c4.number_input("보유 수량", min_value=0.0, value=float(cur_item["qty"]) if cur_item else None, format="%.4f", step=0.0001, placeholder="10.0000", key=f"qt_{sel}")

    if is_edit:
        b1, b2 = st.columns([3, 1])
        do_save = b1.button("💾 수정 저장", type="primary", use_container_width=True)
        do_del = b2.button("🗑️ 삭제 (알림제외)", use_container_width=True)
    else:
        do_save = st.button("➕ 종목 저장 (알림 자동등록)", type="primary", use_container_width=True)
        do_del = False

    if do_save:
        if not raw_tk.strip():
            st.warning("종목 코드를 입력해 주세요.")
        else:
            tk, is_kr, off_nm = resolve_ticker(raw_tk)
            f_curr = "KRW (₩)" if (is_kr and not is_edit) else curr
            f_avg = round(float(avg_p or 0), 4)
            f_qty = round(float(qty_v or 0), 4)
            new_p = [x for x in st.session_state.portfolio if x["ticker"] != tk]
            new_p.append({"ticker": tk, "company_name": off_nm, "currency": f_curr, "avg_price": f_avg, "qty": f_qty})
            st.session_state.portfolio = new_p
            ok, _ = save_gh(PORT_FILE, new_p, st.session_state.port_sha, f"Update {tk}")
            if ok:
                _, st.session_state.port_sha, _ = load_gh(PORT_FILE)
            sync_portfolio_watchlist(new_p)
            st.rerun()

    if do_del and cur_item:
        del_tk = cur_item["ticker"]
        new_p = [x for x in st.session_state.portfolio if x["ticker"] != del_tk]
        st.session_state.portfolio = new_p
        ok, _ = save_gh(PORT_FILE, new_p, st.session_state.port_sha, f"Delete {del_tk}")
        if ok:
            _, st.session_state.port_sha, _ = load_gh(PORT_FILE)
        sync_portfolio_watchlist(new_p, removed_ticker=del_tk)
        st.rerun()

    def render_live_portfolio_board():
        if not st.session_state.portfolio:
            return
        st.divider()
        kst_now = datetime.now(timezone(timedelta(hours=9))).strftime("%H:%M:%S")
        st.caption(f"📡 실시간 감시 기준 시각 (KST): **`{kst_now}`** (15초마다 자동 갱신)")
        rows = []
        escape_alerts = []
        live_prices = {}
        trail_stops = {}
        for x in st.session_state.portfolio:
            cp, roi, action_tag, alerts, t_stop = evaluate_holding_action(x["ticker"], x["avg_price"])
            live_prices[x["ticker"]] = cp
            trail_stops[x["ticker"]] = t_stop
            escape_alerts.extend(alerts)
            u = "$" if "USD" in x["currency"] else "₩"
            nm_tag = f" ({x['company_name']})" if x.get("company_name") and x["company_name"] != x["ticker"] else ""
            rows.append({
                "티커": f"{x['ticker']}{nm_tag}",
                "평단가": f"{u}{x['avg_price']:.4f}",
                "현재가": f"{u}{cp:.4f}" if cp > 0 else "조회실패",
                "수량": f"{x['qty']:.4f}",
                "수익률": f"{roi:+.2f}%",
                "행동신호": "⏸️ 휴장대기" if is_closed else action_tag,
            })
        if escape_alerts and not is_closed:
            st.error("\n\n".join(escape_alerts))
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        st.session_state["_live_prices"] = live_prices
        st.session_state["_trail_stops"] = trail_stops

    if hasattr(st, "fragment"):
        @st.fragment(run_every=15 if (live_mode and not is_closed) else None)
        def _live_frag():
            render_live_portfolio_board()
        _live_frag()
    else:
        render_live_portfolio_board()

    if st.session_state.portfolio:
        live_prices = st.session_state.get("_live_prices", {})
        trail_stops = st.session_state.get("_trail_stops", {})
        with st.expander("💰 급등주 분할 익절 · 🚀 자동 상향 트레일링 · 💧 물타기 계산기", expanded=True):
            calc_tk = st.selectbox("계산할 보유 종목", [x["ticker"] for x in st.session_state.portfolio])
            c_item = next(x for x in st.session_state.portfolio if x["ticker"] == calc_tk)
            u = "$" if "USD" in c_item["currency"] else "₩"
            q_tot = float(c_item["qty"])
            a_px = float(c_item["avg_price"])
            q1 = round(q_tot * 0.40, 4)
            q2 = round(q_tot * 0.30, 4)
            q3 = round(q_tot - q1 - q2, 4)
            active_trail = trail_stops.get(calc_tk, 0.0)

            trail_line = (
                f"- **3차 잔여 (`{q3:.4f}주` · 30%):** 현재 **`+100%↑` 트레일링 추종 중** → 자동 익절방어선 **`{u}{active_trail:.4f}`** 이탈 시 전량 청산"
                if active_trail > 0
                else f"- **3차 잔여 (`{q3:.4f}주` · 30%):** `+100%↑` 돌파 시 자동 상향 트레일링 가동 *(+100%대 고점비 -12% / +200%대 -15% / +300%↑ -18% 방어)*"
            )

            st.markdown(
                f"**[급등주 분할 익절 + 자동 트레일링 — 40% : 30% : 30%]**\n"
                f"- **1차 익절 (`+35%` · {u}{a_px*1.35:.4f}):** **`{q1:.4f}주`** (40%) 매도 → 안전마진 확보\n"
                f"- **2차 익절 (`+70%` · {u}{a_px*1.70:.4f}):** **`{q2:.4f}주`** (30%) 매도 → 본전 방어 완료\n"
                f"{trail_line}"
            )

            sim_cp = live_prices.get(calc_tk) or a_px
            rec_add_amt = (a_px * q_tot) * 0.5
            st.caption(f"💧 물타기 권장 한도: 기존 투입금의 50% 이내 (약 {u}{rec_add_amt:.2f}) / 1회 한정")
            add_qty = st.number_input("물타기 추가 매수 수량 입력", min_value=0.0, value=None, format="%.4f", step=1.0, placeholder="예: 50.0000")
            if add_qty and add_qty > 0 and sim_cp > 0:
                new_avg = ((a_px * q_tot) + (sim_cp * add_qty)) / (q_tot + add_qty)
                need_pct = ((new_avg - sim_cp) / sim_cp * 100)
                st.info(f"기준가(`{u}{sim_cp:.4f}`) 추가 시 예상 평단: **`{u}{new_avg:.4f}`** (본전까지 **`{need_pct:+.2f}%`**)")

    with st.expander("🛒 신규 종목 분할 매수 배분 계산기 (40% : 40% : 20%)"):
        b_col1, b_col2 = st.columns(2)
        tot_budget = b_col1.number_input("총 투입 예산 (원 또는 $)", min_value=0.0, value=200000.0, step=10000.0, format="%.2f")
        entry_px = b_col2.number_input("예상 진입 단가 (선택)", min_value=0.0, value=None, step=0.01, format="%.4f", placeholder="예: 1.5000")
        if tot_budget > 0:
            m1, m2, m3 = tot_budget * 0.40, tot_budget * 0.40, tot_budget * 0.20
            q_txt1 = f" (약 {m1/entry_px:.4f}주)" if entry_px and entry_px > 0 else ""
            q_txt2 = f" (약 {m2/entry_px:.4f}주)" if entry_px and entry_px > 0 else ""
            q_txt3 = f" (약 {m3/entry_px:.4f}주)" if entry_px and entry_px > 0 else ""
            st.markdown(
                f"- **1차 진입 (40%):** **`{m1:,.2f}`**{q_txt1} — 돌파 또는 1차 눌림(`-8~12%`)\n"
                f"- **2차 핵심 (40%):** **`{m2:,.2f}`**{q_txt2} — 2차 눌림(`-15~18%`) 양봉 지지 시\n"
                f"- **3차 예비 (20%):** **`{m3:,.2f}`**{q_txt3} — 전고점 재돌파 불타기용"
            )

    st.divider()
    with st.expander("💾 JSON 백업 / 복원"):
        st.download_button("JSON 다운로드", json.dumps(st.session_state.portfolio, ensure_ascii=False, indent=2), "portfolio_backup.json", "application/json", use_container_width=True)
        up = st.file_uploader("JSON 불러오기", type=["json"])
        if up:
            try:
                ld = json.load(up)
                if isinstance(ld, list):
                    st.session_state.portfolio = ld
                    ok, _ = save_gh(PORT_FILE, ld, st.session_state.port_sha, "Restore backup")
                    if ok:
                        _, st.session_state.port_sha, _ = load_gh(PORT_FILE)
                    sync_portfolio_watchlist(ld)
                    st.rerun()
            except Exception as e:
                st.error(f"파일 오류: {e}")

with t2:
    st.subheader("🎯 통일 브리핑 · 조건 일치 종목 3선")
    with st.form("f_reco"):
        cash = st.text_input("추가 투자 가능 여윳돈 (분할배분 자동계산)", value="20만원")
        style = st.selectbox("선호 투자 성향", ["🔥 초공격형 (동전주 $5이하 · +25%↑돌파 / -8~18%눌림)", "⚡ 공격형 (급등 테마 · 눌림목 스윙)", "🛡️ 안정형 (우량주 · 분할매수)"])
        sector = st.text_input("관심 분야 (예: 바이오, AI, 반도체, 원전, 미장 동전주)", value="미장 동전주 급등주")
        run_reco = st.form_submit_button("🚀 시세 검증 + 분할배분 브리핑 출력", type="primary", use_container_width=True)

    if st.session_state.seen_tickers:
        if st.button(f"🔄 이미 본 추천종목 초기화 ({len(st.session_state.seen_tickers)}개 제외 중)", use_container_width=True):
            st.session_state.seen_tickers = []
            st.rerun()

    if run_reco:
        with st.spinner("시세와 급등주 목표가·트레일링 기준을 계산 중입니다..."):
            w_cur, _, _ = load_gh(WATCH_FILE)
            base_excl = {x["ticker"] for x in st.session_state.portfolio} | {x.get("ticker", "") for x in (w_cur or [])}
            full_excl = base_excl | set(st.session_state.seen_tickers)

            pool = fetch_matching_stocks(style, sector, full_excl)
            if len(pool) < 3 and st.session_state.seen_tickers:
                st.session_state.seen_tickers = []
                pool = fetch_matching_stocks(style, sector, base_excl)

            today = datetime.now().strftime("%Y-%m-%d")
            ptxt = json.dumps(st.session_state.portfolio, ensure_ascii=False) if st.session_state.portfolio else "없음"
            pool_txt = json.dumps(pool, ensure_ascii=False)
            pool_map = {x["ticker"]: x for x in pool}

            q = (
                f"기준일: {today} / 현재 세션: {session_now}. 당신은 실전 퀀트 트레이딩 데스크입니다.\n"
                f"사용자 조건 -> 성향: {style} / 관심: {sector} / 여윳돈: {cash} / 보유계좌: {ptxt}\n"
                f"[실시간 검증 후보 데이터]: {pool_txt}\n"
                f"규칙:\n"
                f"1) 모든 문장은 간결하고 일관된 브리핑체('~입니다')로 통일하세요.\n"
                f"2) 여윳돈({cash}) 기준으로 1종목당 투입금의 분할매수(1차 40% / 2차 40% / 3차 예비 20%)와 분할매도(1차 +35%에 40% / 2차 +70%에 30% / 잔여 30%는 +100%·+200%·+300%↑ 자동상향 트레일링 추종) 수치를 명시하세요.\n"
                f"3) 반드시 [실시간 검증 후보 데이터]에 있는 티커 중 3개만 고르고 실제 수치(price, rec_buy, rec_target, rec_stop, sector)를 그대로 반영하세요.\n"
                f"출력 형식 (반드시 아래 5개 헤더 순서와 표 형식을 엄수할 것):\n"
                f"### 1. 세션 및 여윳돈 분할 배분 전략\n(여윳돈 40:40:20 분할 투입 금액 포함 2~3줄 요약)\n"
                f"### 2. 4대 타이밍 및 트레일링 분할 비중 요약표\n"
                f"| 티커 | 현재가 | 1·2차 분할매수(40%·40%) | 1·2차 익절(+35%·+70%) + 잔여트레일링 | 전량탈출(손절) |\n"
                f"### 3. 종목별 핵심 모멘텀 및 눌림목 근거\n(종목당 2줄 핵심 팩트)\n"
                f"### 4. 3대 독소 리스크 점검표\n"
                f"| 티커 | 유상증자·희석 | 상폐경고($1) | 액면병합 | 종합등급 |\n"
                f"### 5. 최종 행동 지침\n(1~2줄 실행 원칙)\n"
                f'마지막 줄에 선택한 3종목만 <WATCH_JSON>[{{"ticker":"티커","name":"종목명","buy":0.0,"target":0.0,"stop":0.0}}]</WATCH_JSON> 형식으로 출력하세요.'
            )
            raw_res = ask_ai(q)
            m = re.search(r"<WATCH_JSON>(.*?)</WATCH_JSON>", raw_res, re.S)
            st.session_state.ai_out = re.sub(r"<WATCH_JSON>.*?</WATCH_JSON>", "", raw_res, flags=re.S).strip()
            verified_rw = []
            if m:
                try:
                    for item in json.loads(m.group(1).strip()):
                        rtk = str(item.get("ticker", "")).strip().upper()
                        meta = pool_map.get(rtk)
                        cp = meta["price"] if meta else get_live_quote(rtk)[0]
                        if rtk and cp > 0:
                            item["ticker"] = rtk
                            item["live_price"] = round(cp, 4)
                            item["real_sector"] = meta["sector"] if meta else ""
                            if meta:
                                item["buy"] = item.get("buy") or meta["rec_buy"]
                                item["target"] = item.get("target") or meta["rec_target"]
                                item["stop"] = item.get("stop") or meta["rec_stop"]
                            verified_rw.append(item)
                            if rtk not in st.session_state.seen_tickers:
                                st.session_state.seen_tickers.append(rtk)
                except Exception:
                    pass
            st.session_state.rec_watches = verified_rw

    if st.session_state.ai_out:
        st.markdown(st.session_state.ai_out)
        if st.session_state.rec_watches:
            st.info("👇 아래 버튼을 누르면 목표가 돌파 시 자동 상향되는 트레일링 감시 목록에 즉시 추가됩니다.")
            for idx, rw in enumerate(st.session_state.rec_watches):
                rtk = rw["ticker"]
                rnm = str(rw.get("name", rtk)).strip()
                cp = rw["live_price"]
                sec_tag = f" | {rw['real_sector']}" if rw.get("real_sector") else ""
                rbuy = round(float(rw.get("buy") or cp * 0.90), 4)
                rtg = round(float(rw.get("target") or cp * 1.50), 4)
                rsp = round(float(rw.get("stop") or cp * 0.88), 4)
                if st.button(f"➕ {rnm}({rtk}) [{cp:.4f}{sec_tag}] 추가 (매수 {rbuy} / 1차목표 {rtg} / 손절 {rsp})", key=f"add_rw_{idx}_{rtk}", use_container_width=True):
                    w_cur, w_s, w_e = load_gh(WATCH_FILE)
                    if w_e:
                        st.error(w_e)
                    else:
                        nl = [x for x in w_cur if x.get("ticker") != rtk]
                        nl.append({"ticker": rtk, "name": rnm, "company_name": rnm, "buy": rbuy, "target": rtg, "stop": rsp})
                        ok, msg = save_gh(WATCH_FILE, nl, w_s, f"Add AI watch {rtk}")
                        if ok:
                            st.success(f"✅ {rnm}({rtk}) 알림 목록 등록 완료!")
                        else:
                            st.error(msg)

    st.divider()
    st.subheader("🔍 개별 종목 4대 타이밍 & 트레일링 비중 정밀 진단")
    with st.form("f_risk"):
        st_tk = st.text_input("진단할 티커 또는 한국 6자리 코드", placeholder="예: OMH, JEM, ELPW")
        run_risk = st.form_submit_button("📊 통일 브리핑 형식 진단 출력", use_container_width=True)

    if run_risk:
        if not st_tk.strip():
            st.warning("종목 티커를 먼저 입력해 주세요.")
        else:
            tk_u, _, off_nm = resolve_ticker(st_tk)
            cp_chk, prev_chk, hi_chk, mid_chk, _ = get_live_quote(tk_u)
            if cp_chk <= 0:
                st.error(f"⚠️ `{tk_u}`는 시세가 조회되지 않는 티커(상장폐지 또는 오타)입니다.")
            else:
                with st.spinner(f"{off_nm}({tk_u}) (기준가 {cp_chk:.4f}) 정밀 진단 중..."):
                    hold_match = next((p for p in st.session_state.portfolio if p["ticker"] == tk_u), None)
                    hold_txt = f"보유중 (평단 {hold_match['avg_price']}, 수량 {hold_match['qty']})" if hold_match else "미보유"
                    st.session_state.risk_out = ask_ai(
                        f"대상 종목: {off_nm} ({tk_u}) / 현재(직전)가: {cp_chk:.4f} / 전일종가: {prev_chk:.4f} / 당일고점: {hi_chk:.4f} / 중심가: {mid_chk:.4f} / 계좌상태: {hold_txt}\n"
                        f"규칙: 모든 문장은 일관된 브리핑체('~입니다')로 통일하고 분할매수(40:40:20)와 급등주 분할매도(+35% 40% / +70% 30% / 잔여 30%는 +100%·+200%·+300%↑ 자동상향 트레일링 추종) 수치를 명시하세요.\n"
                        f"### 1. 현재 수급 및 위치 진단\n(2줄 요약)\n"
                        f"### 2. 4대 타이밍 및 분할 비중 요약표\n"
                        f"| 구분 | 분할매수(40%·40%·20%) | 물타기(50%내 1회) | 분할익절(+35%·+70%·트레일링) | 전량탈출(선제손절·설거지) |\n"
                        f"### 3. 3대 독소 리스크 및 악재 점검표\n"
                        f"| 유상증자·희석 | 상폐경고($1) | 액면병합 | 최근 악재 여부 |\n"
                        f"### 4. 최종 행동 지침\n(1~2줄 실행 원칙)"
                    )

    if st.session_state.risk_out:
        st.markdown(st.session_state.risk_out)

with t3:
    st.caption("목표가 돌파 시 자동 상향되며, 티커·종목명 변경 시 봇이 자동으로 새 티커로 전환합니다.")
    w_items, w_sha, w_err = load_gh(WATCH_FILE)
    if w_err:
        st.warning(w_err)
    else:
        with st.form("w_form", clear_on_submit=True):
            wc1, wc2 = st.columns(2)
            wtk = wc1.text_input("티커 / 6자리 코드", placeholder="OMH")
            wnm = wc2.text_input("표시 이름", placeholder="오마이홈")
            wc3, wc4 = st.columns(2)
            wbuy = wc3.number_input("1차 매수가 (40% 진입)", min_value=0.0, value=None, format="%.4f", step=0.0001, placeholder="1.4500")
            wtg = wc4.number_input("1차 목표가 (돌파 시 자동상향)", min_value=0.0, value=None, format="%.4f", step=0.0001, placeholder="2.5000")
            wc5, _ = st.columns(2)
            wsp = wc5.number_input("손절가 (100% 탈출)", min_value=0.0, value=None, format="%.4f", step=0.0001, placeholder="1.2000")
            if st.form_submit_button("감시 종목 추가 / 수정", use_container_width=True) and wtk.strip():
                rtk, _, off_nm = resolve_ticker(wtk)
                is_hold = any(p["ticker"] == rtk for p in st.session_state.portfolio)
                nlist = [x for x in w_items if x.get("ticker") != rtk]
                nlist.append({
                    "ticker": rtk,
                    "name": wnm.strip() or off_nm,
                    "company_name": off_nm,
                    "buy": round(float(wbuy or 0), 4),
                    "target": round(float(wtg or 0), 4),
                    "stop": round(float(wsp or 0), 4),
                    "is_holding": is_hold,
                })
                ok, msg = save_gh(WATCH_FILE, nlist, w_sha, f"Update watch {rtk}")
                if ok:
                    st.rerun()
                else:
                    st.error(msg)
        if w_items:
            st.divider()
            hold_set = {p["ticker"] for p in st.session_state.portfolio}
            for i, it in enumerate(w_items):
                ic1, ic2 = st.columns([4, 1])
                b_val = float(it.get("buy") or 0)
                g_val = float(it.get("target") or 0)
                s_val = float(it.get("stop") or 0)
                b_t = f"매수 {b_val:.4f}" if b_val > 0 else "매수 미설정"
                g_t = f"목표 {g_val:.4f}" if g_val > 0 else "목표 미설정"
                s_t = f"손절 {s_val:.4f}" if s_val > 0 else "손절 미설정"
                badge = " 🛡️[보유·선제손절·트레일링]" if (it.get("is_holding") or it["ticker"] in hold_set) else ""
                ic1.markdown(f"**{it.get('name', it['ticker'])} (`{it['ticker']}`){badge}**  \n{b_t} | {g_t} | {s_t}")
                if ic2.button("삭제", key=f"dw_{i}_{it['ticker']}", use_container_width=True):
                    ok, msg = save_gh(WATCH_FILE, [x for j, x in enumerate(w_items) if j != i], w_sha, "Delete watch")
                    if ok:
                        st.rerun()
                    else:
                        st.error(msg)
        else:
            st.info("감시 종목이 없습니다.")

if not hasattr(st, "fragment") and live_mode and not is_closed:
    time.sleep(15)
    st.rerun()
