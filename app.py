import os
import json
from concurrent.futures import ThreadPoolExecutor
import yfinance as yf
import pandas as pd
import streamlit as st
from google import genai
from google.genai import types

# ==========================================
# 1. 페이지 설정 (아이폰 모바일 최적화)
# ==========================================
st.set_page_config(
    page_title="토스 퀀트 & AI 분석기",
    page_icon="💼",
    layout="centered",
)

SAVE_FILE = "my_toss_portfolio.json"
DEFAULT_PORTFOLIO = [
    {"ticker": "NVDA", "name": "엔비디아", "avg_price": 135.0, "qty": 5.0, "currency": "USD", "memo": "AI 반도체 장기 보유"},
    {"ticker": "005930.KS", "name": "삼성전자", "avg_price": 62000.0, "qty": 10.0, "currency": "KRW", "memo": "저점 분할 매수"},
]

def get_api_key():
    try:
        if "GEMINI_API_KEY" in st.secrets:
            return st.secrets["GEMINI_API_KEY"]
    except Exception:
        pass
    return os.environ.get("GEMINI_API_KEY", "")

def load_portfolio():
    if os.path.exists(SAVE_FILE):
        try:
            with open(SAVE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return [item.copy() for item in DEFAULT_PORTFOLIO]

def save_portfolio(records):
    try:
        with open(SAVE_FILE, "w", encoding="utf-8") as f:
            json.dump(records, f, ensure_ascii=False, indent=2)
    except Exception:
        pass

if "portfolio" not in st.session_state:
    st.session_state.portfolio = load_portfolio()

# 소수점 4자리 깔끔 출력용 포맷 함수 (동전주 $0.0452 등 정밀 표시)
def fmt_usd(val, show_sign=False):
    sign = "+" if (show_sign and val >= 0) else ("-" if val < 0 else "")
    s = f"{abs(val):,.4f}".rstrip("0").rstrip(".")
    if "." not in s:
        s = f"{s}.00"
    elif len(s.split(".")[1]) == 1:
        s = f"{s}0"
    return f"{sign}${s}"

def fmt_krw(val, show_sign=False):
    sign = "+" if (show_sign and val >= 0) else ("-" if val < 0 else "")
    s = f"{abs(val):,.4f}".rstrip("0").rstrip(".")
    return f"{sign}{s}원"

def fmt_qty(val):
    return f"{val:,.4f}".rstrip("0").rstrip(".")

# ==========================================
# 2. 빠른 병렬 주가 & 거래량 폭증 조회
# ==========================================
@st.cache_data(ttl=60, show_spinner=False)
def fetch_single_ticker(ticker, currency_pref="AUTO"):
    t = ticker.strip().upper()
    candidates = [t]
    if t.isdigit() and len(t) == 6:
        candidates = [f"{t}.KS", f"{t}.KQ"]

    for cand in candidates:
        is_krw = cand.endswith(".KS") or cand.endswith(".KQ")
        auto_cur = "KRW" if is_krw else "USD"
        currency = auto_cur if currency_pref == "AUTO" else currency_pref
        try:
            hist = yf.Ticker(cand).history(period="3mo")
            if not hist.empty:
                close = hist["Close"]
                vol = hist["Volume"]
                cur_price = float(close.iloc[-1])
                prev_close = float(close.iloc[-2]) if len(close) >= 2 else cur_price
                day_chg_pct = ((cur_price / prev_close) - 1) * 100 if prev_close > 0 else 0.0

                cur_vol = float(vol.iloc[-1]) if len(vol) >= 1 else 0.0
                avg_vol20 = float(vol.iloc[:-1].tail(20).mean()) if len(vol) > 1 else cur_vol
                vol_ratio = (cur_vol / avg_vol20) if avg_vol20 > 0 else 1.0

                sma20 = float(close.rolling(20).mean().iloc[-1])
                sma60 = float(close.rolling(60).mean().iloc[-1]) if len(close) >= 60 else sma20
                trend = "상승세" if sma20 > sma60 else "조정/하락세"
                return {
                    "resolved_ticker": cand,
                    "currency": currency,
                    "cur_price": cur_price,
                    "day_chg_pct": day_chg_pct,
                    "vol_ratio": vol_ratio,
                    "trend": trend,
                }
        except Exception:
            continue

    fallback_cur = "KRW" if (t.isdigit() and len(t) == 6) or t.endswith((".KS", ".KQ")) else "USD"
    if currency_pref != "AUTO":
        fallback_cur = currency_pref
    return {
        "resolved_ticker": t,
        "currency": fallback_cur,
        "cur_price": None,
        "day_chg_pct": 0.0,
        "vol_ratio": 0.0,
        "trend": "조회 실패",
    }

def analyze_portfolio(records):
    if not records:
        return None, ""

    tasks = [(r["ticker"], r.get("currency", "AUTO")) for r in records]
    with ThreadPoolExecutor(max_workers=8) as executor:
        fetched = list(executor.map(lambda p: fetch_single_ticker(p[0], p[1]), tasks))

    usd_inv = usd_eval = krw_inv = krw_eval = 0.0
    table_rows = []
    ai_lines = []

    for item, market in zip(records, fetched):
        t = market["resolved_ticker"]
        name = item["name"]
        avg_p = float(item["avg_price"])
        qty = float(item["qty"])
        cur_p = market["cur_price"]
        cur = market["currency"]
        memo = item.get("memo", "")
        q_str = fmt_qty(qty)

        if cur_p is None:
            table_rows.append(f"| {name} (`{t}`) | - | {q_str}주 | 조회실패 | - |")
            continue

        inv = avg_p * qty
        ev = cur_p * qty
        prof = ev - inv
        pct = ((cur_p / avg_p) - 1) * 100 if avg_p > 0 else 0.0
        sign = "+" if pct >= 0 else ""

        if cur == "KRW":
            krw_inv += inv
            krw_eval += ev
            p_str = fmt_krw(avg_p)
            c_str = fmt_krw(cur_p)
            prof_str = fmt_krw(prof, show_sign=True)
        else:
            usd_inv += inv
            usd_eval += ev
            p_str = fmt_usd(avg_p)
            c_str = fmt_usd(cur_p)
            prof_str = fmt_usd(prof, show_sign=True)

        vol_tag = f"🔥거래량 {market['vol_ratio']:.1f}배" if market["vol_ratio"] >= 2.0 else market["trend"]
        table_rows.append(
            f"| **{name}**<br>`{t}` | {p_str}<br>→ {c_str} | {q_str}주 | **{prof_str}**<br>(**{sign}{pct:.2f}%**) | {vol_tag} |"
        )
        ai_lines.append(
            f"- {name}({t}): 평단가 {p_str}, 현재가 {c_str} (전일비 {market['day_chg_pct']:+.2f}%), 수량 {q_str}주, 실제 수익률 {sign}{pct:.2f}%, 거래량비율 {market['vol_ratio']:.1f}배, 추세 {market['trend']}, 메모: {memo}"
        )

    summary = {
        "krw_inv": krw_inv, "krw_eval": krw_eval,
        "usd_inv": usd_inv, "usd_eval": usd_eval,
        "table_rows": table_rows,
    }
    return summary, "\n".join(ai_lines)

# ==========================================
# 3. 구글 실시간 검색 기반 AI 스트리밍 출력
# ==========================================
def render_ai_stream(api_key, prompt):
    placeholder = st.empty()
    if not api_key:
        placeholder.error("⚠️ API 키가 설정되지 않았습니다. Streamlit 설정(Secrets)에 GEMINI_API_KEY를 입력해 주세요.")
        return

    try:
        client = genai.Client(api_key=api_key)
        config = types.GenerateContentConfig(
            tools=[types.Tool(google_search=types.GoogleSearch())],
            thinking_config=types.ThinkingConfig(thinking_level="LOW"),
            temperature=0.2,
