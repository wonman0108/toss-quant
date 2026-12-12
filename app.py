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
DEFAULT_PORTFOLIO = []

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
# 3. 구글 검색 + 무료 한도 자동 우회 AI 출력
# ==========================================
def render_ai_stream(api_key, prompt):
    placeholder = st.empty()
    if not api_key:
        placeholder.error("⚠️ API 키가 설정되지 않았습니다. Streamlit 설정(Secrets)에 GEMINI_API_KEY를 입력해 주세요.")
        return

    client = genai.Client(api_key=api_key)
    attempts = [
        ("gemini-2.5-flash", True),
        ("gemini-2.5-flash", False),
        ("gemini-2.5-flash-lite", False),
    ]

    for model_name, use_search in attempts:
        try:
            config_kwargs = {"temperature": 0.2}
            if use_search:
                config_kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]
            config = types.GenerateContentConfig(**config_kwargs)

            full_text = ""
            sources = []

            for chunk in client.models.generate_content_stream(
                model=model_name,
                contents=prompt,
                config=config,
            ):
                if chunk.text:
                    full_text += chunk.text
                    placeholder.markdown(full_text + " ▌")

                if chunk.candidates:
                    gm = getattr(chunk.candidates[0], "grounding_metadata", None)
                    if gm and getattr(gm, "grounding_chunks", None):
                        for gc in gm.grounding_chunks:
                            web = getattr(gc, "web", None)
                            if web and getattr(web, "uri", None):
                                title = getattr(web, "title", None) or web.uri
                                link = f"- [{title}]({web.uri})"
                                if link not in sources:
                                    sources.append(link)

            if not use_search:
                full_text = "> ℹ️ *구글 실시간 검색 무료 한도가 소진되어 기본 AI 분석 모드로 자동 전환되었습니다.*\n\n" + full_text

            if sources:
                full_text += "\n\n---\n### 🔗 검증에 사용된 실제 뉴스·자료 출처\n" + "\n".join(sources[:8])

            placeholder.markdown(full_text)
            return

        except Exception as e:
            err_str = str(e)
            if any(code in err_str for code in ["429", "RESOURCE_EXHAUSTED", "404", "NOT_FOUND"]):
                continue
            placeholder.error(f"⚠️ AI 분석 중 오류가 발생했습니다: {e}")
            return

    placeholder.error(
        "⚠️ 현재 API 키의 무료 사용 한도(429)가 모두 소진되었습니다.\n\n"
        "1️⃣ **1분 뒤** 다시 버튼을 눌러보세요.\n"
        "2️⃣ 계속 같은 오류가 나면 **Google AI Studio(aistudio.google.com)**에서 **새 프로젝트**로 새 API 키를 발급받아 교체해 주세요."
    )

# ==========================================
# 4. 메인 화면 UI 구성
# ==========================================
st.title("💼 토스 실전 투자 & AI 분석기")

api_key = get_api_key()
if not api_key:
    with st.expander("🔑 API 키 직접 입력하기 (Secrets 미설정 시)", expanded=True):
        api_key = st.text_input("Gemini API Key", value="", type="password", placeholder="AIza... 또는 AQ...")

tab1, tab2, tab3 = st.tabs(["1️⃣ 내 토스 계좌", "2️⃣ AI 팩트 추천", "3️⃣ 종목 빠른 조회"])

# ------------------------------------------
# TAB 1: 내 토스 투자 기록장
# ------------------------------------------
with tab1:
    col_top1, col_top2 = st.columns([3, 1])
    with col_top1:
        st.caption("토스 실제 평단가와 수량(소수점 4자리 가능) 기준 실시간 손익")
    with col_top2:
        if st.button("🔄 새로고침", use_container_width=True):
            st.cache_data.clear()
            st.rerun()

    summary, _ = analyze_portfolio(st.session_state.portfolio)

    if summary:
        c1, c2 = st.columns(2)
        if summary["krw_inv"] > 0:
            k_prof = summary["krw_eval"] - summary["krw_inv"]
            k_pct = ((summary["krw_eval"] / summary["krw_inv"]) - 1) * 100
            c1.metric("🇰🇷 국내 평가금액", fmt_krw(summary["krw_eval"]), f"{fmt_krw(k_prof, True)} ({k_pct:+.2f}%)")
        if summary["usd_inv"] > 0:
            u_prof = summary["usd_eval"] - summary["usd_inv"]
            u_pct = ((summary["usd_eval"] / summary["usd_inv"]) - 1) * 100
            c2.metric("🇺🇸 해외 평가금액", fmt_usd(summary["usd_eval"]), f"{fmt_usd(u_prof, True)} ({u_pct:+.2f}%)")

        table_md = (
            "| 종목 | 평단 → 현재가 | 수량 | 평가손익 (수익률) | 상태 |\n"
            "| :--- | :---: | :---: | :---: | :---: |\n"
            + "\n".join(summary["table_rows"])
        )
        st.markdown(table_md, unsafe_allow_html=True)
    else:
        st.info("📭 등록된 종목이 없습니다. 아래에서 보유 종목을 추가해 주세요.")

    st.divider()

    with st.expander("➕ 종목 추가 / 평단가·수량 수정", expanded=False):
        edit_options = ["➕ 새 종목 추가"] + [
            f"✏️ {r['name']} ({r['ticker']})" for r in st.session_state.portfolio
        ]
        selected_mode = st.selectbox("추가 또는 수정할 종목 선택", edit_options)
        is_edit = selected_mode != "➕ 새 종목 추가"
        edit_idx = edit_options.index(selected_mode) - 1 if is_edit else None
        target_item = st.session_state.portfolio[edit_idx] if is_edit else None

        cur_options = ["자동 감지 (한국 6자리=원 / 미국=달러)", "🇰🇷 원 (KRW)", "🇺🇸 달러 (USD)"]
        default_cur_idx = 0
        if is_edit:
            saved_cur = target_item.get("currency", "AUTO")
            if saved_cur == "KRW":
                default_cur_idx = 1
            elif saved_cur == "USD":
                default_cur_idx = 2

        with st.form(key=f"stock_form_{selected_mode}"):
            f_col1, f_col2 = st.columns(2)
            in_ticker = f_col1.text_input(
                "종목코드 (티커 또는 한국 6자리)",
                value=target_item["ticker"] if is_edit else "",
                placeholder="예: OMH, JEM, ELPW, 005930",
            )
            in_name = f_col2.text_input(
                "종목명",
                value=target_item["name"] if is_edit else "",
                placeholder="예: 오마이홈, 707케이멘",
            )

            cur_choice = st.radio(
                "화폐 단위 선택",
                cur_options,
                index=default_cur_idx,
                horizontal=True,
            )

            f_col3, f_col4 = st.columns(2)
            in_avg = f_col3.number_input(
                "내 평단가 (소수점 4자리 가능)",
                min_value=0.0,
                value=float(target_item["avg_price"]) if is_edit else None,
                step=0.0001,
                format="%.4f",
                placeholder="예: 0.4520",
            )
            in_qty = f_col4.number_input(
                "보유 수량 (소수점 4자리 가능)",
                min_value=0.0,
                value=float(target_item["qty"]) if is_edit else None,
                step=0.0001,
                format="%.4f",
                placeholder="예: 150",
            )
            in_memo = st.text_input(
                "매수 메모 (선택)",
                value=target_item.get("memo", "") if is_edit else "",
                placeholder="예: 거래량 급등 단타",
            )

            btn_label = "💾 수정 내용 저장" if is_edit else "💾 새 종목 저장"
            if st.form_submit_button(btn_label, type="primary", use_container_width=True):
                t = in_ticker.strip().upper()
                if not t or not in_name.strip() or in_avg is None or in_qty is None or in_avg <= 0 or in_qty <= 0:
                    st.warning("종목코드, 종목명, 평단가, 수량을 모두 정확히 입력해 주세요.")
                else:
                    if "KRW" in cur_choice:
                        cur_val = "KRW"
                    elif "USD" in cur_choice:
                        cur_val = "USD"
                    else:
                        cur_val = "AUTO"

                    new_record = {
                        "ticker": t,
                        "name": in_name.strip(),
                        "avg_price": float(in_avg),
                        "qty": float(in_qty),
                        "currency": cur_val,
                        "memo": in_memo.strip(),
                    }

                    records = st.session_state.portfolio
                    if is_edit and edit_idx is not None:
                        records[edit_idx] = new_record
                    else:
                        updated = False
                        norm_t = t.replace(".KS", "").replace(".KQ", "")
                        for idx, r in enumerate(records):
                            if r["ticker"].upper().replace(".KS", "").replace(".KQ", "") == norm_t:
                                records[idx] = new_record
                                updated = True
                                break
                        if not updated:
                            records.append(new_record)

                    st.session_state.portfolio = records
                    save_portfolio(records)
                    st.rerun()

    with st.expander("🗑️ 종목 삭제 및 백업/복원", expanded=False):
        if st.session_state.portfolio:
            del_options = [f"{r['name']} ({r['ticker']})" for r in st.session_state.portfolio]
            selected_del = st.selectbox("삭제할 종목 선택", del_options)
            if st.button("선택 종목 삭제", use_container_width=True):
                del_idx = del_options.index(selected_del)
                st.session_state.portfolio.pop(del_idx)
                save_portfolio(st.session_state.portfolio)
                st.rerun()

        st.markdown("**📋 기록 백업 코드 (메모장에 복사해 두세요)**")
        current_json = json.dumps(st.session_state.portfolio, ensure_ascii=False)
        st.code(current_json, language="json")

        restore_input = st.text_area("백업 코드 붙여넣어 복원하기", value="", placeholder='[{"ticker": "OMH", ...}]')
        if st.button("📥 백업 데이터로 복원", use_container_width=True):
            try:
                parsed = json.loads(restore_input)
                if isinstance(parsed, list):
                    st.session_state.portfolio = parsed
                    save_
