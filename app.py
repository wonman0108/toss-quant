import json, re, time, random, base64, requests
import xml.etree.ElementTree as ET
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

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0"})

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

HALT_CODE_DESC = {
    "LUDP": "변동성 완화장치(LULD)",
    "LUDS": "변동성 완화장치(LULD 스트래들)",
    "M": "급등락 변동성 정지",
    "T1": "뉴스 발표 대기(가격변동 아님)",
    "T2": "뉴스 발표 완료(가격변동 아님)",
    "T3": "뉴스 및 거래재개 예고",
    "T12": "나스닥 추가 자료 요청",
    "H4": "상장 요건 미달",
    "H9": "정기 공시 미제출",
    "H10": "SEC 거래정지 명령",
    "H11": "규제기관 정지",
    "D": "상장폐지 절차 진행",
}

STOP_WORDS_TK = {
    "NASDAQ", "NYSE", "AMEX", "SEC", "USD", "KRW", "CEO", "CFO", "ETF",
    "INC", "LTD", "CORP", "PLC", "THE", "AND", "FOR", "NEW", "OLD", "ALL",
    "OUT", "NOW", "TWO", "ONE", "HAS", "ITS", "ARE", "NOT", "WILL", "FROM",
}


def round_tick(price: float, is_kr: bool = False) -> float:
    if price <= 0:
        return 0.0
    if is_kr:
        return float(round(price))
    return round(price, 2) if price >= 1.0 else round(price, 4)


def fmt_px(price: float, is_kr: bool = False) -> str:
    if price <= 0:
        return "0"
    if is_kr:
        return f"{int(round(price)):,}"
    return f"{price:.2f}" if price >= 1.0 else f"{price:.4f}"


def get_market_session() -> Tuple[str, bool, bool, bool]:
    """(세션명, 휴장여부, 정규장외_시간외여부, 주간데이장여부) 반환"""
    ny_now = datetime.now(ZoneInfo("America/New_York"))
    is_dst = bool(ny_now.dst())
    wd = ny_now.weekday()
    mins = ny_now.hour * 60 + ny_now.minute

    if (wd == 4 and mins >= 1200) or wd == 5 or (wd == 6 and mins < 1200):
        open_kst = "월요일 09:00" if is_dst else "월요일 10:00"
        dst_tag = "써머타임" if is_dst else "표준시"
        return f"⏸️ 주말 휴장 ({open_kst} 데이장 개장 · {dst_tag})", True, False, False

    if is_dst:
        if 240 <= mins < 570:
            return "🌅 프리마켓 (17:00~22:30 · 써머타임)", False, True, False
        if 570 <= mins < 960:
            return "🔔 정규장 (22:30~05:00 · 써머타임)", False, False, False
        if 960 <= mins < 1200:
            return "🌙 애프터마켓 (05:00~09:00 · 써머타임)", False, True, False
        return "☀️ 데이장·장외 (09:00~17:00 · 써머타임)", False, True, True
    else:
        if 240 <= mins < 570:
            return "🌅 프리마켓 (18:00~23:30 · 표준시)", False, True, False
        if 570 <= mins < 960:
            return "🔔 정규장 (23:30~06:00 · 표준시)", False, False, False
        if 960 <= mins < 1200:
            return "🌙 애프터마켓 (06:00~10:00 · 표준시)", False, True, False
        return "☀️ 데이장·장외 (10:00~18:00 · 표준시)", False, True, True


@st.cache_data(ttl=60)
def get_usdkrw_rate() -> float:
    for sym in ("KRW=X", "USDKRW=X"):
        try:
            h = yf.Ticker(sym).history(period="2d", interval="1d")
            if not h.empty:
                val = float(h["Close"].iloc[-1])
                if val > 900:
                    return round(val, 2)
        except Exception:
            pass
    return 0.0


@st.cache_data(ttl=15)
def fetch_official_exchange_halts() -> dict:
    """NASDAQ·NYSE·AMEX·ARCA 공식 실시간 거래정지 피드 조회"""
    halts = {}
    ny_today = datetime.now(ZoneInfo("America/New_York")).strftime("%m/%d/%Y")
    try:
        r = SESSION.get("https://www.nasdaqtrader.com/rss.aspx?feed=tradehalts", timeout=5)
        if r.status_code == 200:
            root = ET.fromstring(r.text)
            for item in root.findall(".//item"):
                fields = {}
                for child in item:
                    tag = child.tag.split("}")[-1]
                    fields[tag] = (child.text or "").strip()
                sym = (fields.get("IssueSymbol") or fields.get("title") or "").upper()
                h_date = fields.get("HaltDate", "")
                res_trade = fields.get("ResumptionTradeTime", "")
                if sym and h_date == ny_today and sym not in halts:
                    halts[sym] = {
                        "reason_code": fields.get("ReasonCode", "").upper(),
                        "halt_time": fields.get("HaltTime", ""),
                        "resumption_time": res_trade,
                        "market": fields.get("Market", ""),
                        "is_active": not bool(res_trade),
                    }
    except Exception:
        pass
    return halts


def classify_official_halt(halt_info: Optional[dict], cur_chg_pct: float, last_bar_diff: float) -> Optional[dict]:
    if not halt_info or not halt_info.get("is_active"):
        return None
    code = halt_info.get("reason_code", "")
    h_time = halt_info.get("halt_time", "")
    mkt = halt_info.get("market", "US")

    if code in ("LUDP", "LUDS", "M"):
        if cur_chg_pct > 0.2 or (abs(cur_chg_pct) <= 0.2 and last_bar_diff > 0):
            label = f"🔴 상킷 (상승 LULD 발동 · {mkt} 코드 {code})"
            kind = "UP_HALT"
        elif cur_chg_pct < -0.2 or (abs(cur_chg_pct) <= 0.2 and last_bar_diff < 0):
            label = f"🔵 하킷 (하락 LULD 발동 · {mkt} 코드 {code})"
            kind = "DOWN_HALT"
        else:
            label = f"⚪ 변동성 정지 (가격변동 미미 · {mkt} 코드 {code})"
            kind = "FLAT_HALT"
    else:
        desc = HALT_CODE_DESC.get(code, "공시·규제 거래정지")
        label = f"⚪ 구라킷/공시정지 (LULD 아님 · 코드 {code}: {desc})"
        kind = "FAKE_OR_NEWS_HALT"

    return {"kind": kind, "label": label, "code": code, "halt_time": h_time}


def get_kis_token() -> Optional[str]:
    app_key = str(st.secrets.get("KIS_APP_KEY", "")).strip()
    app_sec = str(st.secrets.get("KIS_APP_SECRET", "")).strip()
    if not (app_key and app_sec):
        return None
    now = int(time.time())
    if st.session_state.get("_kis_tok") and now < st.session_state.get("_kis_exp", 0) - 600:
        return st.session_state["_kis_tok"]
    try:
        r = SESSION.post(
            "https://openapi.koreainvestment.com:9443/oauth2/tokenP",
            json={"grant_type": "client_credentials", "appkey": app_key, "appsecret": app_sec},
            timeout=5,
        )
        if r.status_code == 200:
            data = r.json()
            tok = data.get("access_token")
            exp = int(data.get("expires_in", 86400))
            if tok:
                st.session_state["_kis_tok"] = tok
                st.session_state["_kis_exp"] = now + exp
                return tok
    except Exception:
        pass
    return None


def get_kis_us_price(ticker: str, is_day_market: bool) -> Optional[float]:
    if ticker.endswith((".KS", ".KQ")):
        return None
    app_key = str(st.secrets.get("KIS_APP_KEY", "")).strip()
    app_sec = str(st.secrets.get("KIS_APP_SECRET", "")).strip()
    tok = get_kis_token()
    if not tok:
        return None
    excds = ("BAQ", "BAY", "BAA") if is_day_market else ("NAS", "NYS", "AMS")
    headers = {
        "content-type": "application/json; charset=utf-8",
        "authorization": f"Bearer {tok}",
        "appkey": app_key,
        "appsecret": app_sec,
        "tr_id": "HHDFS00000300",
    }
    for ex in excds:
        try:
            r = SESSION.get(
                "https://openapi.koreainvestment.com:9443/uapi/overseas-price/v1/quotations/price",
                headers=headers,
                params={"AUTH": "", "EXCD": ex, "SYMB": ticker},
                timeout=4,
            )
            if r.status_code == 200:
                last_p = float(r.json().get("output", {}).get("last") or 0)
                if last_p > 0:
                    return last_p
        except Exception:
            pass
    return None


def fetch_official_name(ticker: str) -> str:
    try:
        info = yf.Ticker(ticker).info or {}
        return str(info.get("shortName") or info.get("longName") or "").strip()
    except Exception:
        return ""


def auto_find_changed_ticker(old_tk: str, stored_name: str) -> Tuple[Optional[str], str]:
    candidates = []
    try:
        url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={old_tk}&region=US&lang=en-US"
        r = SESSION.get(url, timeout=5)
        if r.status_code == 200:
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
            r = SESSION.get(u, timeout=5)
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


def count_days_below_dollar(d_hist: pd.DataFrame, ticker: str) -> int:
    if ticker.endswith((".KS", ".KQ")) or d_hist.empty:
        return 0
    closes = [float(c) for c in d_hist["Close"].dropna().tolist() if float(c) > 0]
    cnt = 0
    for c in reversed(closes):
        if c < 1.0:
            cnt += 1
        else:
            break
    return cnt


def get_mtf_quote(ticker: str, official_halts: Optional[dict] = None) -> dict:
    """4중 멀티 타임프레임(1m, 5m, 15m, 1d) + 공식 LULD 거래정지 + 한투(KIS)·야후 실시간 통합 분석"""
    try:
        is_kr = ticker.endswith((".KS", ".KQ"))
        _, _, is_ext, is_day_market = get_market_session()
        tk = yf.Ticker(ticker)
        d_hist = tk.history(period="2mo", interval="1d", prepost=True)
        m15_hist = tk.history(period="5d", interval="15m", prepost=True)
        m5_hist = tk.history(period="2d", interval="5m", prepost=True)
        m1_hist = tk.history(period="1d", interval="1m", prepost=True)

        if d_hist.empty and m5_hist.empty and m1_hist.empty:
            return {}

        if not m1_hist.empty:
            curr = float(m1_hist["Close"].iloc[-1])
        elif not m5_hist.empty:
            curr = float(m5_hist["Close"].iloc[-1])
        else:
            curr = float(d_hist["Close"].iloc[-1])

        data_src = "Yahoo"
        kis_px = get_kis_us_price(ticker, is_day_market)
        if kis_px and kis_px > 0:
            curr = kis_px
            data_src = "KIS한투"

        if curr <= 0:
            return {}

        prev = float(d_hist["Close"].iloc[-2]) if len(d_hist) >= 2 else (
            float(d_hist["Open"].iloc[-1]) if not d_hist.empty else curr
        )

        ref_bars = m5_hist if not m5_hist.empty else m1_hist
        if not ref_bars.empty:
            t_str = ref_bars.index[-1].strftime("%Y-%m-%d")
            t_bars = ref_bars[ref_bars.index.strftime("%Y-%m-%d") == t_str]
            if t_bars.empty:
                t_bars = ref_bars
            d_high = float(t_bars["High"].max())
            d_low = float(t_bars["Low"].min())
            day_vol = float(t_bars["Volume"].sum())
            tp = (t_bars["High"] + t_bars["Low"] + t_bars["Close"]) / 3.0
            vol_sum = float(t_bars["Volume"].sum())
            vwap = float((tp * t_bars["Volume"]).sum() / vol_sum) if vol_sum > 0 else curr
        else:
            d_high = float(d_hist["High"].iloc[-1])
            d_low = float(d_hist["Low"].iloc[-1])
            day_vol = float(d_hist["Volume"].iloc[-1])
            vwap = curr

        d_high = max(d_high, curr)
        d_low = min(d_low, curr)
        mid_px = (d_high + d_low) / 2.0
        dollar_vol = curr * day_vol
        is_liquidity_trap = (not is_kr) and (not is_day_market) and (dollar_vol < 150_000 or day_vol < 80_000)

        ema20_5m = curr
        atr_5m = 0.0
        last_bar_diff = 0.0
        if len(m5_hist) >= 5:
            ema20_5m = float(m5_hist["Close"].ewm(span=20, adjust=False).mean().iloc[-1])
            hl = m5_hist["High"] - m5_hist["Low"]
            hc = (m5_hist["High"] - m5_hist["Close"].shift()).abs()
            lc = (m5_hist["Low"] - m5_hist["Close"].shift()).abs()
            tr = pd.concat([hl, hc, lc], axis=1).max(axis=1)
            atr_val = tr.rolling(min(14, len(tr))).mean().iloc[-1]
            atr_5m = float(atr_val) if not pd.isna(atr_val) else 0.0
            last_bar_diff = float(m5_hist["Close"].iloc[-1]) - float(m5_hist["Open"].iloc[-1])

        ema20_15m = curr
        if len(m15_hist) >= 5:
            ema20_15m = float(m15_hist["Close"].ewm(span=20, adjust=False).mean().iloc[-1])

        surge = ((d_high - prev) / prev * 100) if prev > 0 else 0.0
        cur_chg = ((curr - prev) / prev * 100) if prev > 0 else 0.0
        drop_hi = ((curr - d_high) / d_high * 100) if d_high > 0 else 0.0

        halt_map = official_halts if official_halts is not None else fetch_official_exchange_halts()
        halt_status = classify_official_halt(halt_map.get(ticker), cur_chg, last_bar_diff)
        days_below_1 = count_days_below_dollar(d_hist, ticker)

        flash_crash_1m = False
        ignition_1m = False
        if len(m1_hist) >= 6:
            avg_v1 = float(m1_hist["Volume"].iloc[-6:-1].mean() or 0)
            last_1 = m1_hist.iloc[-1]
            last_v1 = float(last_1["Volume"] or 0)
            open_2m = float(m1_hist["Open"].iloc[-2])
            chg_2m = ((curr - open_2m) / open_2m * 100) if open_2m > 0 else 0.0
            if chg_2m <= -6.0 and (avg_v1 == 0 or last_v1 >= avg_v1 * 2.5):
                flash_crash_1m = True
            if float(last_1["Close"]) > float(last_1["Open"]) and (avg_v1 > 0 and last_v1 >= avg_v1 * 2.8):
                ignition_1m = True

        vol_spike_dump = False
        bullish_bounce = False
        coil_vol_surge = False
        crash_reasons = []

        if halt_status and halt_status["kind"] == "DOWN_HALT":
            crash_reasons.append(f"{halt_status['label']} (정지시각 {halt_status['halt_time']})")
        if flash_crash_1m:
            crash_reasons.append("1분봉 수직 투매 (2분 내 -6%↑ 급락 + 거래량 폭증)")

        if len(m5_hist) >= 7:
            last_b = m5_hist.iloc[-1]
            avg_v5 = float(m5_hist["Volume"].iloc[-7:-1].mean() or 0)
            last_v5 = float(last_b["Volume"] or 0)
            is_red5 = float(last_b["Close"]) < float(last_b["Open"])
            is_green5 = float(last_b["Close"]) > float(last_b["Open"])
            if avg_v5 > 0 and last_v5 >= avg_v5 * 2.5 and is_red5 and (curr < mid_px or curr < vwap):
                vol_spike_dump = True
            if is_green5 and (avg_v5 == 0 or last_v5 >= avg_v5 * 1.2):
                bullish_bounce = True
            if avg_v5 > 0 and last_v5 >= avg_v5 * 2.5 and is_green5:
                coil_vol_surge = True

            last3 = m5_hist.iloc[-3:]
            all_red_3 = all(float(row["Close"]) < float(row["Open"]) for _, row in last3.iterrows())
            open_3 = float(last3["Open"].iloc[0])
            drop_15m = ((curr - open_3) / open_3 * 100) if open_3 > 0 else 0.0
            vol_3 = float(last3["Volume"].mean() or 0)
            if all_red_3 and drop_15m <= -7.0 and (avg_v5 == 0 or vol_3 >= avg_v5 * 2.2):
                crash_reasons.append(f"5분봉 3연속 투매 음봉 (15분간 {drop_15m:.1f}% 급락)")

        if surge >= 20.0 and drop_hi <= -10.0 and curr < mid_px and curr < vwap and vol_spike_dump:
            crash_reasons.append(f"VWAP({fmt_px(vwap, is_kr)})·중심가({fmt_px(mid_px, is_kr)}) 동시 붕괴")
        if is_ext and cur_chg <= -10.0 and curr <= d_low * 1.015:
            crash_reasons.append(f"시간외 투매 급락 (전일비 {cur_chg:.1f}%)")

        chart_strong = (curr >= vwap) and (curr >= ema20_15m) and (not vol_spike_dump) and (not flash_crash_1m)
        chart_weak = (curr < ema20_5m) or (curr < vwap) or (curr < ema20_15m)

        is_pullback_buy = (
            not is_liquidity_trap
            and not crash_reasons
            and not halt_status
            and surge >= 25.0
            and -18.0 <= drop_hi <= -8.0
            and curr >= min(vwap, ema20_15m) * 0.98
            and (bullish_bounce or ignition_1m)
        )
        is_imminent_coil = (
            not is_liquidity_trap
            and not crash_reasons
            and not halt_status
            and 8.0 <= cur_chg <= 24.5
            and drop_hi >= -3.5
            and curr >= vwap
            and curr >= ema20_15m
            and (coil_vol_surge or ignition_1m)
        )

        return {
            "curr": curr,
            "is_kr": is_kr,
            "data_src": data_src,
            "prev": prev,
            "d_high": d_high,
            "d_low": d_low,
            "mid_px": mid_px,
            "vwap": vwap,
            "ema20_5m": ema20_5m,
            "ema20_15m": ema20_15m,
            "atr_5m": atr_5m,
            "days_below_1": days_below_1,
            "halt_status": halt_status,
            "is_liquidity_trap": is_liquidity_trap,
            "surge": surge,
            "cur_chg": cur_chg,
            "drop_hi": drop_hi,
            "chart_strong": chart_strong,
            "chart_weak": chart_weak,
            "is_pullback_buy": is_pullback_buy,
            "is_imminent_coil": is_imminent_coil,
            "vol_spike_dump": vol_spike_dump,
            "flash_crash_1m": flash_crash_1m,
            "crash_reasons": crash_reasons,
        }
    except Exception:
        return {}


def compute_chart_trailing(best_high: float, peak_roi: float, info: dict) -> Tuple[float, str]:
    is_kr = info.get("is_kr", False)
    if peak_roi >= 700.0:
        base_allow = 0.18
    elif peak_roi >= 400.0:
        base_allow = 0.16
    elif peak_roi >= 200.0:
        base_allow = 0.14
    else:
        base_allow = 0.11

    atr_pct = (info.get("atr_5m", 0.0) / best_high) if best_high > 0 else 0.0
    if info.get("chart_strong"):
        final_allow = min(0.22, max(base_allow + 0.03, atr_pct * 1.8))
        mode_lbl = f"차트강세(-{final_allow*100:.1f}%)"
    elif info.get("chart_weak"):
        final_allow = 0.06
        mode_lbl = "차트둔화(-6.0%)"
    else:
        final_allow = base_allow
        mode_lbl = f"추세유지(-{final_allow*100:.1f}%)"

    return round_tick(best_high * (1.0 - final_allow), is_kr), mode_lbl


def evaluate_holding_action(ticker: str, avg_price: float, official_halts: dict) -> dict:
    info = get_mtf_quote(ticker, official_halts)
    if not info:
        return {"cp": 0.0, "roi": 0.0, "action": "조회실패", "alerts": [], "trail": 0.0, "vwap": 0.0, "src": "-"}

    cp = info["curr"]
    is_kr = info["is_kr"]
    vwap = info["vwap"]
    d_high = info["d_high"]
    mid_px = info["mid_px"]
    roi = ((cp - avg_price) / avg_price * 100) if avg_price > 0 else 0.0
    peak_roi = ((d_high - avg_price) / avg_price * 100) if (avg_price > 0 and d_high > avg_price) else roi

    alerts = []
    # 1) 공식 거래소 서킷브레이커 / 거래정지 배너
    if info["halt_status"]:
        hs = info["halt_status"]
        alerts.append(f"⛔ **[{ticker}] 거래소 공식 정지감지**: **{hs['label']}** (정지시각 {hs['halt_time']} ET)")

    # 2) 나스닥 $1.00 미만 상폐경고 '1주일 전(25~30영업일차)'부터만 경고
    d_below = info.get("days_below_1", 0)
    if 25 <= d_below <= 30:
        rem = max(0, 30 - d_below)
        alerts.append(f"⚠️ **[{ticker}] 나스닥 $1.00 미만 상폐경고 임박 (D-{rem}영업일)**: 현재 연속 {d_below}영업일째 $1 미만 마감")

    if info["crash_reasons"]:
        alerts.append(f"🚨 **[{ticker}] 선제 손절 경보 (1m·5m 차트 붕괴)**: " + " / ".join(info["crash_reasons"]))
        return {"cp": cp, "roi": roi, "action": "🚨 선제손절(급락)", "alerts": alerts, "trail": 0.0, "vwap": vwap, "src": info["data_src"]}

    true_be_px = round_tick(avg_price * 1.006, is_kr) if avg_price > 0 else 0.0
    if avg_price > 0 and 35.0 <= peak_roi < 100.0 and cp <= true_be_px:
        alerts.append(f"🛡️ **[{ticker}] 진짜 본전스탑 발동 ({fmt_px(true_be_px, is_kr)})**: 수수료 포함 본전 방어 청산")
        return {"cp": cp, "roi": roi, "action": "🛡️ 본전스탑청산", "alerts": alerts, "trail": 0.0, "vwap": vwap, "src": info["data_src"]}

    if avg_price > 0 and peak_roi >= 100.0:
        trail_stop_px, mode_lbl = compute_chart_trailing(d_high, peak_roi, info)
        if cp <= trail_stop_px or info["vol_spike_dump"] or info["flash_crash_1m"]:
            alerts.append(f"💰🏃 **[{ticker}] 차트연동 트레일링 청산**: 최고 +{peak_roi:.1f}% 후 방어선({fmt_px(trail_stop_px, is_kr)}) 이탈")
            return {"cp": cp, "roi": roi, "action": "💰 트레일링청산", "alerts": alerts, "trail": trail_stop_px, "vwap": vwap, "src": info["data_src"]}
        act = f"🚀 {mode_lbl}({fmt_px(trail_stop_px, is_kr)})"
        return {"cp": cp, "roi": roi, "action": act, "alerts": alerts, "trail": trail_stop_px, "vwap": vwap, "src": info["data_src"]}

    if info["surge"] >= 25.0 and info["drop_hi"] <= -8.0 and cp < mid_px and cp < vwap:
        alerts.append(f"🏃 **[{ticker}] 튀어야 할 때 (VWAP·윗꼬리 붕괴)**: 고점 대비 {info['drop_hi']:.1f}% 하락")
    if avg_price > 0 and 25.0 <= peak_roi < 100.0 and roi <= peak_roi * 0.55:
        alerts.append(f"🏃 **[{ticker}] 튀어야 할 때 (수익 반납)**: 장중 +{peak_roi:.1f}% → 현재 {roi:+.1f}%")

    if any("튀어야" in a for a in alerts):
        act = "🏃 100%청산"
    elif info["halt_status"]:
        act = info["halt_status"]["label"].split(" (")[0]
    elif avg_price > 0 and roi >= 70.0:
        act = "💰 2차익절(30%)"
    elif avg_price > 0 and roi >= 35.0:
        act = "💰 1차익절(40%)"
    elif avg_price > 0 and -25.0 <= roi <= -15.0:
        act = "💧 물타기(50%내)"
    elif avg_price > 0 and roi <= -12.0:
        act = "🚨 손절(100%)"
    else:
        act = "✅ 홀딩유지"

    return {"cp": cp, "roi": roi, "action": act, "alerts": alerts, "trail": 0.0, "vwap": vwap, "src": info["data_src"]}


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


def inspect_ticker(sym: str, is_penny: bool, is_stable: bool, kws: list, official_halts: dict) -> Optional[dict]:
    try:
        info = get_mtf_quote(sym, official_halts)
        if not info or info["crash_reasons"] or info["is_liquidity_trap"] or info["halt_status"]:
            return None
        cp = info["curr"]
        is_kr = info["is_kr"]
        if is_penny and not (0.05 <= cp <= 5.0):
            return None
        if not is_stable and info["surge"] < 8.0 and abs(info["cur_chg"]) < 8.0:
            return None

        tk = yf.Ticker(sym)
        fi = tk.fast_info
        mcap = float(fi.get("marketCap") or fi.get("market_cap") or 0)
        if is_stable and mcap < 5_000_000_000:
            return None
        if is_penny and info["cur_chg"] >= 85.0 and info["drop_hi"] > -3.0:
            return None

        t_info = tk.info or {}
        sec = str(t_info.get("sector") or "")
        ind = str(t_info.get("industry") or "")
        nm = str(t_info.get("shortName") or sym)
        summ = str(t_info.get("longBusinessSummary") or "")[:200]
        blob = f"{sym} {nm} {sec} {ind} {summ}".lower()
        matched = any(w in blob for w in kws) if kws else True

        d_high = info["d_high"]
        vwap = info["vwap"]
        if info["is_imminent_coil"]:
            entry_tag = "⚡ 돌파직전 응축(즉시진입)"
            rec_buy = round_tick(cp, is_kr)
        elif info["is_pullback_buy"]:
            entry_tag = "🔥 VWAP 눌림 재점화(즉시진입)"
            rec_buy = round_tick(cp, is_kr)
        else:
            entry_tag = "당일 VWAP 눌림목 대기"
            rec_buy = round_tick(max(d_high * 0.89, vwap), is_kr)

        rec_target = round_tick(max(d_high * 1.35, cp * 1.50), is_kr)
        rec_stop = round_tick(min(rec_buy * 0.89, vwap * 0.94), is_kr)

        return {
            "ticker": sym,
            "name": nm,
            "price": round_tick(cp, is_kr),
            "vwap": round_tick(vwap, is_kr),
            "chg_pct": round(info["cur_chg"], 2),
            "surge_pct": round(info["surge"], 2),
            "drop_from_high": round(info["drop_hi"], 2),
            "entry_type": entry_tag,
            "is_imminent": info["is_imminent_coil"] or info["is_pullback_buy"],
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
    official_halts = fetch_official_exchange_halts()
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
                r = SESSION.get(u, timeout=5)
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
                r = SESSION.get(u, timeout=5)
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
    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = [ex.submit(inspect_ticker, s, is_penny and not is_kr, is_stable, kws, official_halts) for s in candidates[:28]]
        for f in futures:
            res = f.result()
            if res:
                results.append(res)

    results.sort(key=lambda x: (x["is_imminent"], x["kw_match"], x["surge_pct"]), reverse=True)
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
        r = SESSION.get(url, headers=hd, timeout=8)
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
            r = SESSION.put(url, headers=hd, json=body, timeout=8)
            if r.status_code in (200, 201):
                return True, "저장 완료"
            if r.status_code in (409, 422) and attempt == 0:
                continue
            return False, f"저장 오류 ({r.status_code})"
        except Exception as e:
            return False, f"통신 오류: {e}"
    return False, "저장 충돌이 반복되었습니다. 다시 눌러주세요."


def auto_check_ticker_migrations():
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
            is_kr_p = tk.endswith((".KS", ".KQ"))
            c_nm = p.get("company_name") or tk
            cleaned.append({
                "ticker": tk,
                "name": f"{c_nm} (보유)" if c_nm != tk else f"{tk} (보유)",
                "company_name": c_nm,
                "buy": 0.0,
                "target": round_tick(avg_p * 1.35, is_kr_p) if avg_p > 0 else 0.0,
                "stop": round_tick(avg_p * 0.88, is_kr_p) if avg_p > 0 else 0.0,
                "is_holding": True,
            })

    save_gh(WATCH_FILE, cleaned, w_sha, f"Sync watchlist ({removed_ticker or 'update'})")


def ask_ai(prompt: str) -> str:
    key = str(st.secrets.get("GEMINI_API_KEY", "")).strip()
    if not key:
        return "⚠️ Secrets에 GEMINI_API_KEY가 없습니다."
    cli = genai.Client(api_key=key)
    cfg = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
    session_label, _, _, _ = get_market_session()
    err = ""
    for m in ("gemini-flash-latest", "gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-3-flash-preview"):
        try:
            res = cli.models.generate_content(model=m, contents=prompt, config=cfg)
            txt = (res.text or "").strip()
            if txt:
                return f"*(적용 모델: `{m}` | {session_label} · 당일 단타 기준)*\n\n{txt}"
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


for k, v in [("ai_out", ""), ("rec_watches", []), ("risk_out", ""), ("seen_tickers", []), ("mig_notices", []), ("imminent_list", [])]:
    if k not in st.session_state:
        st.session_state[k] = v

if "port_init" not in st.session_state:
    gp, gsha, _ = load_gh(PORT_FILE)
    st.session_state.portfolio = gp if isinstance(gp, list) else []
    st.session_state.port_sha = gsha
    st.session_state.port_init = True
    st.session_state.mig_notices = auto_check_ticker_migrations()

session_now, is_closed, _, is_day_now = get_market_session()
has_kis = bool(str(st.secrets.get("KIS_APP_KEY", "")).strip() and str(st.secrets.get("KIS_APP_SECRET", "")).strip())
src_badge = "🇰🇷 한투(KIS) 실시간(데이·프리·본·앱장)" if has_kis else "🌐 거래소 공식LULD + Yahoo 병렬실시간"

st.title("📈 토스 퀀트 & AI 분석기")
st.caption(f"현재 세션: **{session_now}**  \n데이터 엔진: **{src_badge}**")

if is_day_now and not has_kis:
    st.info("☀️ 현재 **주간 데이마켓** 시간입니다. 데이장 실시간 체결가까지 100% 반영하려면 Secrets에 한국투자증권 무료 `KIS_APP_KEY`·`KIS_APP_SECRET`을 등록하세요.")

if st.session_state.mig_notices:
    st.info("\n\n".join(st.session_state.mig_notices))

lc1, lc2, lc3 = st.columns([2, 1.2, 1])
live_mode = lc1.toggle("⚡ 초고속 실시간 감시", value=True)
refresh_sec = lc2.selectbox("갱신주기", [5, 10, 15], index=0, label_visibility="collapsed", format_func=lambda s: f"⏱️ {s}초마다 갱신")
if lc3.button("🔄 즉시스캔", use_container_width=True):
    st.session_state.mig_notices = auto_check_ticker_migrations()
    st.rerun()

t1, t2, t3 = st.tabs(["📊 보유 포트폴리오", "⚡ 슈팅임박 · AI단타", "🔔 알림 감시 설정"])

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
        usdkrw = get_usdkrw_rate()
        fx_txt = f" | 실시간 환율: **`₩{usdkrw:,.2f}/$`**" if usdkrw > 0 else ""
        st.caption(f"📡 4중봉 · 공식LULD 실시간 기준: **`{kst_now}`**{fx_txt}")

        official_halts = fetch_official_exchange_halts()

        def _eval_port(item):
            res = evaluate_holding_action(item["ticker"], item["avg_price"], official_halts)
            return item, res

        with ThreadPoolExecutor(max_workers=8) as ex:
            evaluated = list(ex.map(_eval_port, st.session_state.portfolio))

        rows = []
        escape_alerts = []
        live_prices = {}
        trail_stops = {}
        tot_eval_krw = 0.0
        tot_pnl_krw = 0.0

        for x, res in evaluated:
            cp = res["cp"]
            roi = res["roi"]
            vwap_v = res["vwap"]
            is_usd = "USD" in x["currency"]
            is_kr_x = not is_usd
            u = "$" if is_usd else "₩"
            live_prices[x["ticker"]] = cp
            trail_stops[x["ticker"]] = res["trail"]
            escape_alerts.extend(res["alerts"])

            fx = usdkrw if (is_usd and usdkrw > 0) else (1.0 if is_kr_x else 0.0)
            if cp > 0 and fx > 0:
                eval_k = cp * float(x["qty"]) * fx
                pnl_k = (cp - float(x["avg_price"])) * float(x["qty"]) * fx
                tot_eval_krw += eval_k
                tot_pnl_krw += pnl_k
                pnl_str = f"{pnl_k:+,.0f}원 ({roi:+.2f}%)"
            else:
                pnl_str = f"{roi:+.2f}%"

            nm_tag = f" ({x['company_name']})" if x.get("company_name") and x["company_name"] != x["ticker"] else ""
            rows.append({
                "티커": f"{x['ticker']}{nm_tag}",
                "평단가": f"{u}{fmt_px(float(x['avg_price']), is_kr_x)}",
                "현재가(VWAP)": f"{u}{fmt_px(cp, is_kr_x)} ({u}{fmt_px(vwap_v, is_kr_x)})" if cp > 0 else "조회실패",
                "수량": f"{x['qty']:.4f}",
                "평가손익(수익률)": pnl_str,
                "행동신호": "⏸️ 휴장대기" if is_closed else res["action"],
            })

        if tot_eval_krw > 0:
            mc1, mc2 = st.columns(2)
            mc1.metric("총 평가금액 (원화환산)", f"₩{tot_eval_krw:,.0f}")
            mc2.metric("총 평가손익 (원화환산)", f"₩{tot_pnl_krw:+,.0f}")

        if escape_alerts and not is_closed:
            st.error("\n\n".join(escape_alerts))
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        st.session_state["_live_prices"] = live_prices
        st.session_state["_trail_stops"] = trail_stops

    if hasattr(st, "fragment"):
        @st.fragment(run_every=refresh_sec if (live_mode and not is_closed) else None)
        def _live_frag():
            render_live_portfolio_board()
        _live_frag()
    else:
        render_live_portfolio_board()

    if st.session_state.portfolio:
        live_prices = st.session_state.get("_live_prices", {})
        trail_stops = st.session_state.get("_trail_stops", {})
        with st.expander("💰 급등주 분할 익절 · 🚀 차트연동 무제한 트레일링 · 💧 물타기 계산기", expanded=True):
            calc_tk = st.selectbox("계산할 보유 종목", [x["ticker"] for x in st.session_state.portfolio])
            c_item = next(x for x in st.session_state.portfolio if x["ticker"] == calc_tk)
            is_kr_c = "KRW" in c_item["currency"]
            u = "₩" if is_kr_c else "$"
            q_tot = float(c_item["qty"])
            a_px = float(c_item["avg_price"])
            q1 = round(q_tot * 0.40, 4)
            q2 = round(q_tot * 0.30, 4)
            q3 = round(q_tot - q1 - q2, 4)
            active_trail = trail_stops.get(calc_tk, 0.0)
            tp1_px = round_tick(a_px * 1.35, is_kr_c)
            tp2_px = round_tick(a_px * 1.70, is_kr_c)
            true_be = round_tick(a_px * 1.006, is_kr_c)

            trail_line = (
                f"- **3차 잔여 (`{q3:.4f}주` · 30%):** 현재 **`+100%↑` 차트 트레일링 중** → 방어선 **`{u}{fmt_px(active_trail, is_kr_c)}`** 이탈 시 전량 청산"
                if active_trail > 0
                else f"- **3차 잔여 (`{q3:.4f}주` · 30%):** `+100%`~`+500%`↑ 무제한 추종 *(VWAP·15m선 위 여유추종 / 이탈 시 -6% 조임)*"
            )

            st.markdown(
                f"**[당일 급등주 분할 익절 + 무제한 차트 트레일링 — 40% : 30% : 30% · 호가단위 자동보정]**\n"
                f"- **1차 익절 (`+35%` · {u}{fmt_px(tp1_px, is_kr_c)}):** **`{q1:.4f}주`** (40%) 매도 → 잔여분 본전스탑 **`{u}{fmt_px(true_be, is_kr_c)}`** 설정\n"
                f"- **2차 익절 (`+70%` · {u}{fmt_px(tp2_px, is_kr_c)}):** **`{q2:.4f}주`** (30%) 매도 → 핵심 수익 잠금\n"
                f"{trail_line}"
            )

            sim_cp = live_prices.get(calc_tk) or a_px
            rec_add_amt = (a_px * q_tot) * 0.5
            st.caption(f"💧 물타기 권장 한도: 기존 투입금의 50% 이내 (약 {u}{rec_add_amt:,.2f}) / 당일 반등 확인 시 1회 한정")
            add_qty = st.number_input("물타기 추가 매수 수량 입력", min_value=0.0, value=None, format="%.4f", step=1.0, placeholder="예: 50.0000")
            if add_qty and add_qty > 0 and sim_cp > 0:
                new_avg = round_tick(((a_px * q_tot) + (sim_cp * add_qty)) / (q_tot + add_qty), is_kr_c)
                need_pct = ((new_avg - sim_cp) / sim_cp * 100)
                st.info(f"기준가(`{u}{fmt_px(sim_cp, is_kr_c)}`) 추가 시 예상 평단: **`{u}{fmt_px(new_avg, is_kr_c)}`** (본전까지 **`{need_pct:+.2f}%`**)")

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
                f"- **1차 진입 (40%):** **`{m1:,.2f}`**{q_txt1} — 돌파 직전 응축 또는 VWAP 1차 눌림\n"
                f"- **2차 핵심 (40%):** **`{m2:,.2f}`**{q_txt2} — 15분선 지지 양봉 확인 시\n"
                f"- **3차 예비 (20%):** **`{m3:,.2f}`**{q_txt3} — 전고점 돌파 불타기용"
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
    st.subheader("⚡ 지금 당장 슈팅 임박 스캐너 (당일 단타 전용)")
    st.caption("공식 거래정지(LULD·공시정지) 및 유동성 함정을 걸러내고, 지금 VWAP 위에서 거래량이 폭증하는 돌파직전·재점화 종목만 추출합니다.")
    if st.button("⚡ 실시간 슈팅 임박 동전주 즉시 스캔", type="primary", use_container_width=True):
        with st.spinner("1분·5분·15분봉 거래량과 공식 LULD 상태를 전수 스캔 중..."):
            st.session_state.imminent_list = fetch_matching_stocks("🔥 초공격형", "미장 동전주 급등주", set())

    if st.session_state.imminent_list:
        for idx, im in enumerate(st.session_state.imminent_list[:5]):
            st.markdown(
                f"**{idx+1}. {im['name']} (`{im['ticker']}`)** — `{im['entry_type']}`  \n"
                f"현재가 **`${fmt_px(im['price'])}`** (전일비 `{im['chg_pct']:+.1f}%` | VWAP `${fmt_px(im['vwap'])}`) · 1차목표 `${fmt_px(im['rec_target'])}` · 손절 `${fmt_px(im['rec_stop'])}`"
            )

    st.divider()
    st.subheader("🎯 AI 당일 단타 브리핑 · 조건 일치 종목 3선")
    with st.form("f_reco"):
        cash = st.text_input("추가 투자 가능 여윳돈 (분할배분 자동계산)", value="20만원")
        style = st.selectbox("선호 투자 성향", ["🔥 초공격형 (동전주 $5이하 · 당일 슈팅/눌림 스캘핑)", "⚡ 공격형 (당일 급등 테마 · VWAP 돌파)", "🛡️ 안정형 (우량주 · 당일 눌림목)"])
        sector = st.text_input("관심 분야 (예: 바이오, AI, 반도체, 원전, 미장 동전주)", value="미장 동전주 급등주")
        run_reco = st.form_submit_button("🚀 당일 단타 검증 + 분할배분 브리핑", use_container_width=True)

    if st.session_state.seen_tickers:
        if st.button(f"🔄 이미 본 추천종목 초기화 ({len(st.session_state.seen_tickers)}개 제외 중)", use_container_width=True):
            st.session_state.seen_tickers = []
            st.rerun()

    if run_reco:
        with st.spinner("하루 이상 대기가 필요한 종목과 공식 거래정지 종목을 걸러내고 있습니다..."):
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
                f"기준일: {today} / 현재 세션: {session_now}. 당신은 당일 청산(Intraday Scalping) 전문 퀀트 데스크입니다.\n"
                f"사용자 조건 -> 성향: {style} / 관심: {sector} / 여윳돈: {cash} / 보유계좌: {ptxt}\n"
                f"[실시간 4중봉 검증 후보]: {pool_txt}\n"
                f"필수 규칙:\n"
                f"1) 절대 지어내지 말고 [실시간 4중봉 검증 후보]에 있는 실제 수치만 사용하세요.\n"
                f"2) 하루 이상 기다려야 하는 스윙 종목은 배제하고 오늘 당일 승부가 나는 종목만 선정하세요.\n"
                f"3) 모든 문장은 일관된 브리핑체('~입니다')로 통일하고 여윳돈({cash}) 기준 분할매수(40:40:20) 및 분할익절(+35% 40% / +70% 30% / 잔여 30%는 +100%~+500%↑ 차트연동 무제한 트레일링) 금액을 명시하세요.\n"
                f"출력 형식 (아래 5개 헤더 엄수):\n"
                f"### 1. 당일 단타 세션 및 여윳돈 분할 배분\n(2~3줄 요약)\n"
                f"### 2. 4대 타이밍 및 차트 트레일링 요약표\n"
                f"| 티커 | 현재가(VWAP) | 1·2차 분할매수(40%·40%) | 1·2차 익절(+35%·+70%) + 무제한트레일링 | 당일손절선 |\n"
                f"### 3. 종목별 당일 슈팅 근거 (오버나이트 배제)\n(종목당 2줄 핵심 팩트)\n"
                f"### 4. 3대 독소 리스크 점검표\n"
                f"| 티커 | 유상증자·희석 | 상폐임박(25일↑) | 유동성함정 | 종합등급 |\n"
                f"### 5. 당일 청산 행동 지침\n(1~2줄 실행 원칙)\n"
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
                        cp = meta["price"] if meta else get_mtf_quote(rtk).get("curr", 0)
                        if rtk and cp > 0:
                            is_kr_r = rtk.endswith((".KS", ".KQ"))
                            item["ticker"] = rtk
                            item["live_price"] = round_tick(cp, is_kr_r)
                            item["real_sector"] = meta["sector"] if meta else ""
                            if meta:
                                item["buy"] = round_tick(float(item.get("buy") or meta["rec_buy"]), is_kr_r)
                                item["target"] = round_tick(float(item.get("target") or meta["rec_target"]), is_kr_r)
                                item["stop"] = round_tick(float(item.get("stop") or meta["rec_stop"]), is_kr_r)
                            verified_rw.append(item)
                            if rtk not in st.session_state.seen_tickers:
                                st.session_state.seen_tickers.append(rtk)
                except Exception:
                    pass
            st.session_state.rec_watches = verified_rw

    if st.session_state.ai_out:
        st.markdown(st.session_state.ai_out)
        if st.session_state.rec_watches:
            st.info("👇 아래 버튼을 누르면 목표가 돌파 시 자동 상향되는 감시 목록에 즉시 추가됩니다.")
            for idx, rw in enumerate(st.session_state.rec_watches):
                rtk = rw["ticker"]
                is_kr_r = rtk.endswith((".KS", ".KQ"))
                rnm = str(rw.get("name", rtk)).strip()
                cp = rw["live_price"]
                sec_tag = f" | {rw['real_sector']}" if rw.get("real_sector") else ""
                rbuy = round_tick(float(rw.get("buy") or cp * 0.90), is_kr_r)
                rtg = round_tick(float(rw.get("target") or cp * 1.50), is_kr_r)
                rsp = round_tick(float(rw.get("stop") or cp * 0.88), is_kr_r)
                if st.button(f"➕ {rnm}({rtk}) [{fmt_px(cp, is_kr_r)}{sec_tag}] 추가 (매수 {fmt_px(rbuy, is_kr_r)} / 1차목표 {fmt_px(rtg, is_kr_r)} / 손절 {fmt_px(rsp, is_kr_r)})", key=f"add_rw_{idx}_{rtk}", use_container_width=True):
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
    st.subheader("🔍 개별 종목 4중봉 · 공식LULD · 당일 단타 정밀 진단")
    with st.form("f_risk"):
        st_tk = st.text_input("진단할 티커 또는 한국 6자리 코드", placeholder="예: OMH, JEM, ELPW")
        run_risk = st.form_submit_button("📊 4중봉 · 공식정지 데이터 기반 진단", use_container_width=True)

    if run_risk:
        if not st_tk.strip():
            st.warning("종목 티커를 먼저 입력해 주세요.")
        else:
            tk_u, is_kr_u, off_nm = resolve_ticker(st_tk)
            q_info = get_mtf_quote(tk_u)
            if not q_info:
                st.error(f"⚠️ `{tk_u}`는 시세가 조회되지 않는 티커(상장폐지 또는 오타)입니다.")
            else:
                if q_info["halt_status"]:
                    st.warning(f"⛔ 현재 공식 거래정지 상태입니다: **{q_info['halt_status']['label']}**")
                with st.spinner(f"{off_nm}({tk_u}) 1분·5분·15분·일봉 및 거래소 공시 데이터 진단 중..."):
                    hold_match = next((p for p in st.session_state.portfolio if p["ticker"] == tk_u), None)
                    hold_txt = f"보유중 (평단 {hold_match['avg_price']}, 수량 {hold_match['qty']})" if hold_match else "미보유"
                    halt_txt = q_info["halt_status"]["label"] if q_info["halt_status"] else "정상거래중(정지없음)"
                    d1_txt = f"연속 {q_info['days_below_1']}영업일째 $1 미만" if q_info["days_below_1"] > 0 else "$1 이상 정상"
                    st.session_state.risk_out = ask_ai(
                        f"대상 종목: {off_nm} ({tk_u}) / 현재가: {fmt_px(q_info['curr'], is_kr_u)} / VWAP: {fmt_px(q_info['vwap'], is_kr_u)} / 5m20EMA: {fmt_px(q_info['ema20_5m'], is_kr_u)} / 15m20EMA: {fmt_px(q_info['ema20_15m'], is_kr_u)} / 당일고점: {fmt_px(q_info['d_high'], is_kr_u)} / 거래정지상태: {halt_txt} / $1미만일수: {d1_txt} / 계좌상태: {hold_txt}\n"
                        f"규칙: 모든 문장은 브리핑체('~입니다')로 통일하고 사실에 근거해 당일 단타 진입/청산 여부를 판정하세요.\n"
                        f"### 1. 4중봉(1m·5m·15m·1d) 및 공식 정지·VWAP 위치 진단\n(2줄 요약)\n"
                        f"### 2. 당일 단타 4대 타이밍 요약표\n"
                        f"| 구분 | 분할매수(40%·40%·20%) | 물타기(50%내) | 분할익절(+35%·+70%·무제한트레일링) | 선제손절·청산선 |\n"
                        f"### 3. 3대 독소 리스크 및 상폐($1) 점검표\n"
                        f"| 유상증자·희석 | $1미만일수(30일기준) | 유동성함정 | 오버나이트위험 |\n"
                        f"### 4. 최종 행동 지침\n(1~2줄 실행 원칙)"
                    )

    if st.session_state.risk_out:
        st.markdown(st.session_state.risk_out)

with t3:
    st.caption("관심종목에 추가하지 않아도 슈팅 임박 종목은 봇이 자동으로 푸시 알림을 보냅니다.")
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
                rtk, is_kr_w, off_nm = resolve_ticker(wtk)
                is_hold = any(p["ticker"] == rtk for p in st.session_state.portfolio)
                nlist = [x for x in w_items if x.get("ticker") != rtk]
                nlist.append({
                    "ticker": rtk,
                    "name": wnm.strip() or off_nm,
                    "company_name": off_nm,
                    "buy": round_tick(float(wbuy or 0), is_kr_w),
                    "target": round_tick(float(wtg or 0), is_kr_w),
                    "stop": round_tick(float(wsp or 0), is_kr_w),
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
                is_kr_i = it["ticker"].endswith((".KS", ".KQ"))
                b_val = float(it.get("buy") or 0)
                g_val = float(it.get("target") or 0)
                s_val = float(it.get("stop") or 0)
                b_t = f"매수 {fmt_px(b_val, is_kr_i)}" if b_val > 0 else "매수 미설정"
                g_t = f"목표 {fmt_px(g_val, is_kr_i)}" if g_val > 0 else "목표 미설정"
                s_t = f"손절 {fmt_px(s_val, is_kr_i)}" if s_val > 0 else "손절 미설정"
                badge = " 🛡️[보유·4중봉·LULD감시]" if (it.get("is_holding") or it["ticker"] in hold_set) else ""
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
    time.sleep(refresh_sec)
    st.rerun()
