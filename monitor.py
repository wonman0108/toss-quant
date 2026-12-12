import hashlib
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Optional, Tuple
from zoneinfo import ZoneInfo
import pandas as pd
import requests
import yfinance as yf

WATCH_FILE = "watchlist.json"
PORTFOLIO_FILE = "portfolio.json"
STATE_FILE = "alert_state.json"
KIS_TOKEN_FILE = "/tmp/kis_token_cache.json"

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
KIS_APP_KEY = os.environ.get("KIS_APP_KEY", "").strip()
KIS_APP_SECRET = os.environ.get("KIS_APP_SECRET", "").strip()
COOLDOWN_SEC = 5400

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "Mozilla/5.0"})

BAD_NEWS_KWS = (
    "offering", "registered direct", "private placement", "dilution",
    "warrant", "reverse split", "reverse stock split", "delist",
    "delisting", "deficiency", "non-compliance", "bankruptcy",
    "chapter 11", "sec investigation", "subpoena", "trading halt",
    "유상증자", "액면병합", "상장폐지", "거래정지", "관리종목",
)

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


def get_market_session() -> Tuple[str, bool, bool, bool, bool]:
    """(세션명, 휴장여부, 정규장외_시간외여부, 마감30분전여부, 주간데이장여부) 반환"""
    ny_now = datetime.now(ZoneInfo("America/New_York"))
    is_dst = bool(ny_now.dst())
    wd = ny_now.weekday()
    mins = ny_now.hour * 60 + ny_now.minute

    if (wd == 4 and mins >= 1200) or wd == 5 or (wd == 6 and mins < 1200):
        return "⏸️ 주말 휴장", True, False, False, False

    dst_tag = "써머타임" if is_dst else "표준시"
    is_pre_close = (930 <= mins < 960)

    if 240 <= mins < 570:
        return f"🌅 프리마켓({dst_tag})", False, True, False, False
    if 570 <= mins < 960:
        return f"🔔 정규장({dst_tag})", False, False, is_pre_close, False
    if 960 <= mins < 1200:
        return f"🌙 애프터마켓({dst_tag})", False, True, False, False
    return f"☀️ 데이장({dst_tag})", False, True, False, True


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
        SESSION.post(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": "Toss Quant Real-Time Alert"},
            timeout=6,
        )
    except Exception as e:
        print("ntfy error:", e)


def get_kis_token() -> Optional[str]:
    """한국투자증권(KIS) 공식 Open API 토큰 발급/캐싱"""
    if not (KIS_APP_KEY and KIS_APP_SECRET):
        return None
    cached = load_json(KIS_TOKEN_FILE, {})
    now = int(time.time())
    if cached.get("token") and now < int(cached.get("expires_at", 0)) - 600:
        return cached["token"]
    try:
        r = SESSION.post(
            "https://openapi.koreainvestment.com:9443/oauth2/tokenP",
            json={
                "grant_type": "client_credentials",
                "appkey": KIS_APP_KEY,
                "appsecret": KIS_APP_SECRET,
            },
            timeout=6,
        )
        if r.status_code == 200:
            data = r.json()
            tok = data.get("access_token")
            exp = int(data.get("expires_in", 86400))
            if tok:
                save_json(KIS_TOKEN_FILE, {"token": tok, "expires_at": now + exp})
                return tok
    except Exception:
        pass
    return None


def get_kis_us_price(ticker: str, is_day_market: bool) -> Optional[float]:
    """한국투자증권 실시간 해외주식 현재가 (주간 데이마켓 BAQ/BAY/BAA 및 정규·프리·애프터장 지원)"""
    if ticker.endswith((".KS", ".KQ")):
        return None
    tok = get_kis_token()
    if not tok:
        return None
    excds = ("BAQ", "BAY", "BAA") if is_day_market else ("NAS", "NYS", "AMS")
    headers = {
        "content-type": "application/json; charset=utf-8",
        "authorization": f"Bearer {tok}",
        "appkey": KIS_APP_KEY,
        "appsecret": KIS_APP_SECRET,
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
                out = r.json().get("output", {})
                last_p = float(out.get("last") or 0)
                if last_p > 0:
                    return last_p
        except Exception:
            pass
    return None


def fetch_official_exchange_halts() -> dict:
    """NASDAQ·NYSE·AMEX·ARCA 공식 실시간 거래정지(LULD·공시정지) 피드 조회"""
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
    """공식 거래정지 데이터를 상킷 / 하킷 / 가격변동 없는 구라킷(공시정지)으로 실시간 분류"""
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

    return {
        "kind": kind,
        "label": label,
        "code": code,
        "halt_time": h_time,
    }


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
                new_nm = fetch_official_name(cand) or stored_name or cand
                return cand, new_nm
        except Exception:
            pass
    return None, ""


def check_bad_news(ticker: str) -> list:
    hits = []
    try:
        url = f"https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}&region=US&lang=en-US"
        r = SESSION.get(url, timeout=5)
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


def count_days_below_dollar(d_hist: pd.DataFrame, ticker: str) -> int:
    """나스닥 $1.00 미만 연속 마감 영업일수 계산 (30영업일 도달 1주일 전=25~30일차 경보용)"""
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


def analyze_multitimeframe(
    ticker: str,
    avg_price: float = 0.0,
    is_ext: bool = False,
    is_day_market: bool = False,
    has_bad_news: bool = False,
    official_halts: Optional[dict] = None,
) -> dict:
    try:
        is_kr = ticker.endswith((".KS", ".KQ"))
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

        data_src = "Yahoo실시간"
        kis_px = get_kis_us_price(ticker, is_day_market)
        if kis_px and kis_px > 0:
            curr = kis_px
            data_src = "한투(KIS)실시간"

        if curr <= 0:
            return {}

        prev_close = float(d_hist["Close"].iloc[-2]) if len(d_hist) >= 2 else (
            float(d_hist["Open"].iloc[-1]) if not d_hist.empty else curr
        )

        ref_bars = m5_hist if not m5_hist.empty else m1_hist
        if not ref_bars.empty:
            today_str = ref_bars.index[-1].strftime("%Y-%m-%d")
            today_bars = ref_bars[ref_bars.index.strftime("%Y-%m-%d") == today_str]
            if today_bars.empty:
                today_bars = ref_bars
            day_high = float(today_bars["High"].max())
            day_low = float(today_bars["Low"].min())
            day_vol = float(today_bars["Volume"].sum())

            tp = (today_bars["High"] + today_bars["Low"] + today_bars["Close"]) / 3.0
            vol_sum = float(today_bars["Volume"].sum())
            vwap = float((tp * today_bars["Volume"]).sum() / vol_sum) if vol_sum > 0 else curr
        else:
            day_high = float(d_hist["High"].iloc[-1])
            day_low = float(d_hist["Low"].iloc[-1])
            day_vol = float(d_hist["Volume"].iloc[-1])
            vwap = curr

        day_high = max(day_high, curr)
        day_low = min(day_low, curr)
        mid_px = (day_high + day_low) / 2.0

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

        surge_from_prev = ((day_high - prev_close) / prev_close * 100) if prev_close > 0 else 0.0
        cur_chg_pct = ((curr - prev_close) / prev_close * 100) if prev_close > 0 else 0.0
        drop_from_high = ((curr - day_high) / day_high * 100) if day_high > 0 else 0.0

        # 공식 거래소 서킷브레이커 / 거래정지 판별
        halt_status = classify_official_halt((official_halts or {}).get(ticker), cur_chg_pct, last_bar_diff)

        # 나스닥 $1.00 미만 일수 (25~30영업일차 = 상폐 경고 1주일 전)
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
            crash_reasons.append(f"{halt_status['label']} (정지시각 {halt_status['halt_time']} · 재개 직후 추가투매 주의)")

        if flash_crash_1m:
            crash_reasons.append("1분봉 수직 투매 감지 (2분 내 -6%↑ 급락 + 매도거래량 폭증)")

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

        if surge_from_prev >= 20.0 and drop_from_high <= -10.0 and curr < mid_px and curr < vwap and vol_spike_dump:
            crash_reasons.append(f"VWAP({fmt_px(vwap, is_kr)})·중심가({fmt_px(mid_px, is_kr)}) 동시 붕괴 + 투매 거래량")

        if has_bad_news and cur_chg_pct <= -3.0:
            crash_reasons.append(f"긴급 악재 공시 직후 하락 전환 (전일비 {cur_chg_pct:.1f}%)")

        if is_ext and cur_chg_pct <= -10.0 and curr <= day_low * 1.015:
            crash_reasons.append(f"시간외 투매 급락 (전일비 {cur_chg_pct:.1f}%)")

        chart_strong = (curr >= vwap) and (curr >= ema20_15m) and (not vol_spike_dump) and (not flash_crash_1m)
        chart_weak = (curr < ema20_5m) or (curr < vwap) or (curr < ema20_15m)

        is_pullback_buy = (
            not is_liquidity_trap
            and not crash_reasons
            and not halt_status
            and surge_from_prev >= 25.0
            and -18.0 <= drop_from_high <= -8.0
            and curr >= min(vwap, ema20_15m) * 0.98
            and (bullish_bounce or ignition_1m)
        )

        is_imminent_coil = (
            not is_liquidity_trap
            and not crash_reasons
            and not halt_status
            and 8.0 <= cur_chg_pct <= 24.5
            and drop_from_high >= -3.5
            and curr >= vwap
            and curr >= ema20_15m
            and (coil_vol_surge or ignition_1m)
        )

        dump_reasons = []
        if surge_from_prev >= 25.0 and drop_from_high <= -8.0 and curr < mid_px and curr < vwap:
            dump_reasons.append(f"슈팅(+{surge_from_prev:.1f}%) 후 고점({fmt_px(day_high, is_kr)}) 대비 {drop_from_high:.1f}% 윗꼬리·VWAP 붕괴")
        if vol_spike_dump:
            dump_reasons.append(f"5분봉 매도 거래량 2.5배 폭증 + VWAP({fmt_px(vwap, is_kr)}) 이탈")
        if avg_price > 0 and day_high > avg_price:
            peak_roi = (day_high - avg_price) / avg_price * 100
            cur_roi = (curr - avg_price) / avg_price * 100
            if 25.0 <= peak_roi < 100.0 and cur_roi <= peak_roi * 0.55:
                dump_reasons.append(f"수익권 반납 (장중 +{peak_roi:.1f}% → 현재 {cur_roi:+.1f}%)")

        return {
            "curr": curr,
            "is_kr": is_kr,
            "data_src": data_src,
            "prev_close": prev_close,
            "day_high": day_high,
            "day_low": day_low,
            "mid_px": mid_px,
            "vwap": vwap,
            "ema20_5m": ema20_5m,
            "ema20_15m": ema20_15m,
            "atr_5m": atr_5m,
            "days_below_1": days_below_1,
            "halt_status": halt_status,
            "is_liquidity_trap": is_liquidity_trap,
            "surge_from_prev": surge_from_prev,
            "cur_chg_pct": cur_chg_pct,
            "drop_from_high": drop_from_high,
            "chart_strong": chart_strong,
            "chart_weak": chart_weak,
            "is_pullback_buy": is_pullback_buy,
            "is_imminent_coil": is_imminent_coil,
            "bullish_bounce": bullish_bounce,
            "vol_spike_dump": vol_spike_dump,
            "flash_crash_1m": flash_crash_1m,
            "crash_reasons": crash_reasons,
            "dump_reasons": dump_reasons,
        }
    except Exception:
        return {}


def get_chart_adaptive_trailing(best_high: float, peak_roi: float, info: dict) -> Tuple[float, str]:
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
        mode_desc = f"🟢 차트강세(VWAP·15m선 안착 · 고점비 -{final_allow*100:.1f}% 여유추종)"
    elif info.get("chart_weak"):
        final_allow = 0.06
        mode_desc = "🟡 차트둔화(이평/VWAP 이탈 · 고점비 -6.0% 바짝조임)"
    else:
        final_allow = base_allow
        mode_desc = f"🔵 추세유지(고점비 -{final_allow*100:.1f}% 방어)"

    trail_stop_px = round_tick(best_high * (1.0 - final_allow), is_kr)
    return trail_stop_px, mode_desc


def scan_imminent_shooters(exclude_tks: set, session_tag: str, is_day_market: bool, official_halts: dict, state: dict):
    cands = []
    for scr in ("day_gainers", "most_actives", "small_cap_gainers", "aggressive_small_caps"):
        try:
            u = f"https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds={scr}&count=35"
            r = SESSION.get(u, timeout=5)
            if r.status_code == 200:
                for q in r.json().get("finance", {}).get("result", [{}])[0].get("quotes", []):
                    sym = str(q.get("symbol", "")).strip().upper()
                    pr = float(q.get("regularMarketPrice") or 0)
                    chg = float(q.get("regularMarketChangePercent") or 0)
                    if sym and sym not in exclude_tks and "." not in sym and "^" not in sym and 0.08 <= pr <= 5.0 and chg >= 8.0:
                        if sym not in cands:
                            cands.append(sym)
        except Exception:
            pass

    def _eval_cand(sym: str):
        if check_bad_news(sym):
            return None
        info = analyze_multitimeframe(sym, is_day_market=is_day_market, official_halts=official_halts)
        if not info or info["is_liquidity_trap"] or info["crash_reasons"] or info["halt_status"]:
            return None
        return sym, info

    with ThreadPoolExecutor(max_workers=6) as ex:
        for res in ex.map(_eval_cand, cands[:12]):
            if not res:
                continue
            sym, info = res
            cp = info["curr"]
            vwap_px = info["vwap"]
            high_tp = round_tick(max(info["day_high"] * 1.35, cp * 1.50), False)
            stop_px = round_tick(min(vwap_px * 0.94, cp * 0.90), False)

            if info["is_imminent_coil"]:
                send_ntfy(
                    f"imm_coil_{sym}",
                    f"⚡🚀 [무등록 슈팅임박 · 돌파직전 응축] {sym} ({session_tag})\n"
                    f"현재가: {fmt_px(cp)} (전일비 +{info['cur_chg_pct']:.1f}% | 고점 {fmt_px(info['day_high'])} 돌파 직전)\n"
                    f"수급근거: VWAP({fmt_px(vwap_px)})·15분선 위 매집 + 거래량 폭증 (당일 단타용)\n"
                    f"👉 1차(40%) 돌파매수 / 1차목표 {fmt_px(high_tp)} / 손절 {fmt_px(stop_px)}",
                    state,
                    cooldown=14400,
                )
            elif info["is_pullback_buy"]:
                send_ntfy(
                    f"imm_pb_{sym}",
                    f"🔥🛒 [무등록 슈팅임박 · VWAP 눌림 재점화] {sym} ({session_tag})\n"
                    f"현재가: {fmt_px(cp)} (전일비 {info['cur_chg_pct']:+.1f}% | 고점비 {info['drop_from_high']:.1f}%)\n"
                    f"수급근거: VWAP({fmt_px(vwap_px)}) 지지 확인 + 1·5분봉 양봉 전환 (당일 단타용)\n"
                    f"👉 1차(40%) 진입 / 1차목표 {fmt_px(high_tp)} / 손절 {fmt_px(stop_px)}",
                    state,
                    cooldown=14400,
                )


def run_once(state: dict):
    session_tag, is_closed, is_ext, is_pre_close, is_day_market = get_market_session()
    if is_closed:
        return

    official_halts = fetch_official_exchange_halts()
    watch_items = load_json(WATCH_FILE, [])
    port_items = load_json(PORTFOLIO_FILE, [])
    port_updated = False
    watch_updated = False

    all_tks = {str(p["ticker"]).strip().upper() for p in port_items if p.get("ticker")} | {
        str(w["ticker"]).strip().upper() for w in watch_items if w.get("ticker")
    }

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
                    f"새 티커로 자동 전환되었습니다. 병합·합병 시 토스 평단·수량을 확인하세요.",
                    state,
                    cooldown=86400 * 30,
                )
        else:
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
        is_kr_p = tk.endswith((".KS", ".KQ"))
        c_nm = str(p.get("company_name") or tk)
        if tk not in merged:
            merged[tk] = {
                "ticker": tk,
                "name": f"{c_nm} (보유)" if c_nm != tk else f"{tk} (보유)",
                "company_name": c_nm,
                "buy": 0.0,
                "target": round_tick(avg_p * 1.35, is_kr_p) if avg_p > 0 else 0.0,
                "stop": round_tick(avg_p * 0.88, is_kr_p) if avg_p > 0 else 0.0,
                "is_holding": True,
            }
        else:
            merged[tk]["is_holding"] = True

    def _inspect_item(item_pair):
        tk, it = item_pair
        avg_p = float(port_map[tk].get("avg_price") or 0) if tk in port_map else 0.0
        bad_news = check_bad_news(tk)
        info = analyze_multitimeframe(
            tk,
            avg_p,
            is_ext=is_ext,
            is_day_market=is_day_market,
            has_bad_news=bool(bad_news),
            official_halts=official_halts,
        )
        return tk, it, bad_news, info

    with ThreadPoolExecutor(max_workers=8) as ex:
        inspected_list = list(ex.map(_inspect_item, merged.items()))

    for tk, it, bad_news, info in inspected_list:
        if not info:
            continue
        is_kr = info["is_kr"]
        name = str(it.get("name") or tk).strip()
        buy = float(it.get("buy") or 0)
        target = float(it.get("target") or 0)
        stop = float(it.get("stop") or 0)
        is_holding = bool(it.get("is_holding") or tk in port_map)
        avg_p = float(port_map[tk].get("avg_price") or 0) if tk in port_map else 0.0
        qty_p = float(port_map[tk].get("qty") or 0) if tk in port_map else 0.0
        cp = info["curr"]

        # 공식 거래소 서킷브레이커 / 거래정지 실시간 알림
        if info["halt_status"]:
            hs = info["halt_status"]
            send_ntfy(
                f"halt_{tk}_{hs['code']}_{hs['halt_time']}",
                f"⛔📡 [거래소 공식 정지감지] {name}({tk}) ({session_tag})\n"
                f"판정: {hs['label']}\n"
                f"정지시각(ET): {hs['halt_time']} | 직전가: {fmt_px(cp, is_kr)} ({info['cur_chg_pct']:+.2f}%)",
                state,
                cooldown=1800,
            )

        # 나스닥 $1.00 미만 30영업일 상폐경고 '1주일 전(25~30영업일차)'부터만 알림
        d_below = info.get("days_below_1", 0)
        if 25 <= d_below <= 30:
            rem_days = max(0, 30 - d_below)
            send_ntfy(
                f"delist_1wk_{tk}_{d_below}",
                f"⚠️📅 [나스닥 $1 미만 상폐경고 임박 · D-{rem_days}영업일] {name}({tk})\n"
                f"현재 연속 {d_below}영업일째 $1.00 미만 종가 기록 중 (30영업일 도달 시 상폐경고 공시 · 액면병합 주의)",
                state,
                cooldown=86400,
            )

        for news_hash, news_title, kw in bad_news:
            send_ntfy(
                f"news_{tk}_{news_hash}",
                f"☠️🚨 [긴급 악재 · 전량 100% 정리검토] {name}({tk}) ({session_tag})\n"
                f"감지 키워드: {kw} | 제목: {news_title}",
                state,
                cooldown=86400 * 7,
            )

        if is_holding:
            roi = ((cp - avg_p) / avg_p * 100) if avg_p > 0 else 0.0
            q40 = round(qty_p * 0.40, 4)
            q30 = round(qty_p * 0.30, 4)
            q30_rem = round(qty_p - q40 - q30, 4)

            if info["crash_reasons"]:
                send_ntfy(
                    f"pre_stop_{tk}",
                    f"🚨📉 [선제 손절 경보 · 1m·5m 차트 붕괴] {name}({tk}) ({session_tag})\n"
                    f"현재가: {fmt_px(cp, is_kr)} (평단비 {roi:+.2f}% | 설정손절 {fmt_px(stop, is_kr)} 도달 전 선제탈출)\n"
                    + "\n".join(f"• {r}" for r in info["crash_reasons"])
                    + f"\n👉 전량 {qty_p:.4f}주 즉시 정리 권고!",
                    state,
                )

            prev_peak = float(state.get(f"peak_{tk}", 0.0))
            best_high = max(info["day_high"], prev_peak, cp)
            if best_high > prev_peak:
                state[f"peak_{tk}"] = best_high
            peak_roi = ((best_high - avg_p) / avg_p * 100) if avg_p > 0 else 0.0

            true_be_px = round_tick(avg_p * 1.006, is_kr) if avg_p > 0 else 0.0
            if avg_p > 0 and 35.0 <= peak_roi < 100.0 and cp <= true_be_px:
                send_ntfy(
                    f"true_be_{tk}",
                    f"🛡️💰 [진짜 본전스탑 발동 (수수료포함)] {name}({tk}) ({session_tag})\n"
                    f"현재가: {fmt_px(cp, is_kr)} (본전선 {fmt_px(true_be_px, is_kr)} 도달) → 잔여물량 원금 손실 전 전량 정리!",
                    state,
                )

            if avg_p > 0 and peak_roi >= 100.0:
                trail_stop_px, mode_desc = get_chart_adaptive_trailing(best_high, peak_roi, info)
                locked_roi = ((trail_stop_px - avg_p) / avg_p * 100)

                if cp <= trail_stop_px or info["vol_spike_dump"] or info["flash_crash_1m"]:
                    send_ntfy(
                        f"trail_exit_{tk}",
                        f"💰🏃 [차트연동 트레일링 청산 · 잔여 전량 익절] {name}({tk}) ({session_tag})\n"
                        f"현재가: {fmt_px(cp, is_kr)} (현재수익 {roi:+.1f}% | 최고수익 +{peak_roi:.1f}%)\n"
                        f"사유: 차트방어선({fmt_px(trail_stop_px, is_kr)}) 이탈 또는 1m·5m 투매 포착 → 잔여 {q30_rem:.4f}주 전량 수익실현!",
                        state,
                    )
                else:
                    milestone = int(peak_roi // 100) * 100
                    send_ntfy(
                        f"trail_up_{tk}_{milestone}",
                        f"🚀📈 [초급등 무제한 추종 +{milestone}%↑] {name}({tk}) ({session_tag})\n"
                        f"현재가: {fmt_px(cp, is_kr)} (현재 {roi:+.1f}% / 최고 +{peak_roi:.1f}%)\n"
                        f"차트판단: {mode_desc}\n"
                        f"👉 자동 조정된 익절 방어선: {fmt_px(trail_stop_px, is_kr)} (최소 +{locked_roi:.1f}% 수익 잠금)",
                        state,
                        cooldown=86400,
                    )
            else:
                if info["dump_reasons"]:
                    send_ntfy(
                        f"dump_{tk}",
                        f"🏃💨 [튀어야 할 때 · 잔여 100% 청산] {name}({tk}) ({session_tag})\n"
                        f"현재가: {fmt_px(cp, is_kr)} (평단비 {roi:+.2f}% | 전량 {qty_p:.4f}주 정리)\n"
                        + "\n".join(f"• {r}" for r in info["dump_reasons"]),
                        state,
                    )
                if stop > 0 and cp <= stop:
                    send_ntfy(
                        f"stop_{tk}",
                        f"🏃🚨 [손절가 이탈 · 잔여 100% 탈출] {name}({tk}) ({session_tag})\n"
                        f"현재가: {fmt_px(cp, is_kr)} (손절 기준: {fmt_px(stop, is_kr)} | 전량 {qty_p:.4f}주 매도)",
                        state,
                    )

            if target > 0 and cp >= target:
                new_tp = round_tick(max(best_high, cp) * 1.35, is_kr)
                send_ntfy(
                    f"tp_goal_{tk}_{int(target*100)}",
                    f"💰🎯 [목표가 돌파 · 목표선 자동상향] {name}({tk}) ({session_tag})\n"
                    f"현재가: {fmt_px(cp, is_kr)} (기존 목표 {fmt_px(target, is_kr)} 돌파) → 40% 분할익절 후 새 목표가 {fmt_px(new_tp, is_kr)}로 상향!",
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
                    f"현재가: {fmt_px(cp, is_kr)} (+{roi:.2f}%) → {q30:.4f}주(30%) 매도, 잔여 {q30_rem:.4f}주는 +100%↑ 무제한 차트 트레일링 전환",
                    state,
                )
            elif avg_p > 0 and 35.0 <= roi < 70.0:
                send_ntfy(
                    f"tp35_{tk}",
                    f"💰✨ [1차 분할익절 +35%↑ · 40% 매도] {name}({tk}) ({session_tag})\n"
                    f"현재가: {fmt_px(cp, is_kr)} (+{roi:.2f}%) → {q40:.4f}주(40%) 매도 (잔여 본전스탑 {fmt_px(true_be_px, is_kr)} 자동설정)",
                    state,
                )

            if avg_p > 0 and -25.0 <= roi <= -15.0 and not bad_news and not info["crash_reasons"] and info["bullish_bounce"]:
                send_ntfy(
                    f"avgdown_{tk}",
                    f"💧📈 [물타기 타이밍 · 기존원금 50% 이내 1회] {name}({tk}) ({session_tag})\n"
                    f"현재가: {fmt_px(cp, is_kr)} (평단비 {roi:.2f}%) · 악재·급락 없음 + 양봉 반등 확인",
                    state,
                    cooldown=10800,
                )

            if is_pre_close:
                today_key = datetime.now(ZoneInfo("America/New_York")).strftime("%Y%m%d")
                if info["chart_strong"] and roi >= 25.0:
                    overnight_msg = f"🟢 차트 강세(VWAP·15m선 위, 수익 {roi:+.1f}%): 70% 이상 수익실현 후 소량만 트레일링 보유 가능"
                else:
                    overnight_msg = f"🔴 당일 청산 권고(수익 {roi:+.1f}%, VWAP {fmt_px(info['vwap'], is_kr)}): 장 마감 후 유증·갭하락 회피를 위해 전량 정리 권장"
                send_ntfy(
                    f"overnight_{tk}_{today_key}",
                    f"⏰🌙 [정규장 마감 30분 전 · 오버나이트 점검] {name}({tk})\n"
                    f"현재가: {fmt_px(cp, is_kr)} | {overnight_msg}",
                    state,
                    cooldown=86400,
                )
        else:
            if info["crash_reasons"] or (stop > 0 and cp <= stop):
                send_ntfy(
                    f"w_stop_{tk}",
                    f"🚨 [감시종목 급락/손절선 이탈 · 진입금지] {name}({tk}) ({session_tag})\n현재가: {fmt_px(cp, is_kr)} (손절 기준: {fmt_px(stop, is_kr)})",
                    state,
                )
            elif buy > 0 and cp <= buy:
                send_ntfy(
                    f"w_buy_{tk}",
                    f"🛒🎯 [1차 분할매수 40% 진입] {name}({tk}) ({session_tag})\n"
                    f"현재가: {fmt_px(cp, is_kr)} (매수가 {fmt_px(buy, is_kr)} 도달) → 예산의 40% 진입",
                    state,
                )
            elif info["is_pullback_buy"]:
                send_ntfy(
                    f"w_pb_{tk}",
                    f"🛒📉 [VWAP 눌림목 1차 분할매수 40%] {name}({tk}) ({session_tag})\n"
                    f"현재가: {fmt_px(cp, is_kr)} (고점비 {info['drop_from_high']:.1f}% · VWAP {fmt_px(info['vwap'], is_kr)} 지지) → 예산 40% 진입",
                    state,
                )

            if target > 0 and cp >= target:
                new_tp = round_tick(cp * 1.35, is_kr)
                send_ntfy(
                    f"w_tp_{tk}_{int(target*100)}",
                    f"🎯🚀 [감시종목 목표가 돌파 · 목표선 자동상향] {name}({tk}) ({session_tag})\n"
                    f"현재가: {fmt_px(cp, is_kr)} (기존 {fmt_px(target, is_kr)} 돌파 → 새 목표가 {fmt_px(new_tp, is_kr)}로 자동 상향)",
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

    scan_imminent_shooters(set(merged.keys()), session_tag, is_day_market, official_halts, state)


def main():
    _, is_closed, _, _, _ = get_market_session()
    if is_closed:
        print("주말 휴장 시간입니다. 감시를 대기합니다.")
        return

    state = load_json(STATE_FILE, {})
    now = int(time.time())
    state = {k: v for k, v in state.items() if k.startswith("peak_") or (now - int(v) < 604800)}

    for step in range(9):
        run_once(state)
        save_json(STATE_FILE, state)
        if step < 8:
            time.sleep(28)


if __name__ == "__main__":
    main()
