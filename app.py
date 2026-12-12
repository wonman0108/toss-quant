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

# 소수점 4자리 깔끔 출력용 포맷 함수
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
# 2. 빠른 병렬 주가 조회 (한국 6자리 코드 자동 인식 포함)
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
                cur_price = float(close.iloc[-1])
                sma20 = float(close.rolling(20).mean().iloc[-1])
                sma60 = float(close.rolling(60).mean().iloc[-1]) if len(close) >= 60 else sma20
                trend = "상승세" if sma20 > sma60 else "조정/하락세"
                return {"resolved_ticker": cand, "currency": currency, "cur_price": cur_price, "trend": trend}
        except Exception:
            continue

    fallback_cur = "KRW" if (t.isdigit() and len(t) == 6) or t.endswith((".KS", ".KQ")) else "USD"
    if currency_pref != "AUTO":
        fallback_cur = currency_pref
    return {"resolved_ticker": t, "currency": fallback_cur, "cur_price": None, "trend": "조회 실패"}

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

        table_rows.append(
            f"| **{name}**<br>`{t}` | {p_str}<br>→ {c_str} | {q_str}주 | **{prof_str}**<br>(**{sign}{pct:.2f}%**) | {market['trend']} |"
        )
        ai_lines.append(
            f"- {name}({t}): 평단가 {p_str}, 현재가 {c_str}, 수량 {q_str}주, 실제 수익률 {sign}{pct:.2f}%, 추세 {market['trend']}, 메모: {memo}"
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
        )

        full_text = ""
        sources = []

        for chunk in client.models.generate_content_stream(
            model="gemini-3.8-flash",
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

        if sources:
            full_text += "\n\n---\n### 🔗 검증에 사용된 실제 뉴스·자료 출처\n" + "\n".join(sources[:8])

        placeholder.markdown(full_text)

    except Exception as e:
        placeholder.error(f"⚠️ AI 분석 중 오류가 발생했습니다: {e}")

# ==========================================
# 4. 메인 화면 UI 구성
# ==========================================
st.title("💼 토스 실전 투자 & AI 분석기")

api_key = get_api_key()
if not api_key:
    with st.expander("🔑 API 키 직접 입력하기 (Secrets 미설정 시)", expanded=True):
        api_key = st.text_input("Gemini API Key", type="password", placeholder="AQ.Ab8...")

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
            "| 종목 | 평단 → 현재가 | 수량 | 평가손익 (수익률) | 추세 |\n"
            "| :--- | :---: | :---: | :---: | :---: |\n"
            + "\n".join(summary["table_rows"])
        )
        st.markdown(table_md, unsafe_allow_html=True)
    else:
        st.info("📭 등록된 종목이 없습니다. 아래에서 보유 종목을 추가해 주세요.")

    st.divider()

    with st.expander("➕ 종목 추가 / 평단가 수정", expanded=False):
        with st.form("stock_form"):
            f_col1, f_col2 = st.columns(2)
            in_ticker = f_col1.text_input("종목코드 (한국 6자리 또는 미국 티커)", placeholder="예: 005930, NVDA")
            in_name = f_col2.text_input("종목명", placeholder="예: 삼성전자, 엔비디아")

            cur_choice = st.radio(
                "화폐 단위 선택",
                ["자동 감지 (한국 6자리=원 / 미국=달러)", "🇰🇷 원 (KRW)", "🇺🇸 달러 (USD)"],
                horizontal=True
            )

            f_col3, f_col4 = st.columns(2)
            in_avg = f_col3.number_input("내 평단가 (소수점 4자리 가능)", min_value=0.0, step=0.0001, format="%.4f")
            in_qty = f_col4.number_input("보유 수량 (소수점 4자리 가능)", min_value=0.0, step=0.0001, format="%.4f")
            in_memo = st.text_input("매수 메모 (선택)", placeholder="예: 분할매수 1차")

            if st.form_submit_button("💾 저장하기", type="primary", use_container_width=True):
                t = in_ticker.strip().upper()
                if not t or not in_name.strip() or in_avg <= 0 or in_qty <= 0:
                    st.warning("종목코드, 종목명, 평단가, 수량을 모두 정확히 입력해 주세요.")
                else:
                    if "KRW" in cur_choice:
                        cur_val = "KRW"
                    elif "USD" in cur_choice:
                        cur_val = "USD"
                    else:
                        cur_val = "AUTO"

                    records = st.session_state.portfolio
                    updated = False
                    for r in records:
                        if r["ticker"].upper().replace(".KS", "").replace(".KQ", "") == t.replace(".KS", "").replace(".KQ", ""):
                            r.update({
                                "ticker": t,
                                "name": in_name.strip(),
                                "avg_price": float(in_avg),
                                "qty": float(in_qty),
                                "currency": cur_val,
                                "memo": in_memo.strip(),
                            })
                            updated = True
                            break
                    if not updated:
                        records.append({
                            "ticker": t,
                            "name": in_name.strip(),
                            "avg_price": float(in_avg),
                            "qty": float(in_qty),
                            "currency": cur_val,
                            "memo": in_memo.strip(),
                        })
                    st.session_state.portfolio = records
                    save_portfolio(records)
                    st.rerun()

    with st.expander("🗑️ 종목 삭제 및 백업/복원", expanded=False):
        if st.session_state.portfolio:
            del_options = [f"{r['name']} ({r['ticker']})" for r in st.session_state.portfolio]
            selected_del = st.selectbox("삭제할 종목 선택", del_options)
            if st.button("선택 종목 삭제", use_container_width=True):
                del_t = selected_del.split("(")[-1].replace(")", "").strip()
                st.session_state.portfolio = [r for r in st.session_state.portfolio if r["ticker"].upper() != del_t]
                save_portfolio(st.session_state.portfolio)
                st.rerun()

        st.markdown("**📋 기록 백업 코드 (메모장에 복사해 두세요)**")
        current_json = json.dumps(st.session_state.portfolio, ensure_ascii=False)
        st.code(current_json, language="json")

        restore_input = st.text_area("백업 코드 붙여넣어 복원하기", placeholder='[{"ticker": "NVDA", ...}]')
        if st.button("📥 백업 데이터로 복원", use_container_width=True):
            try:
                parsed = json.loads(restore_input)
                if isinstance(parsed, list):
                    st.session_state.portfolio = parsed
                    save_portfolio(parsed)
                    st.success("✅ 복원 완료!")
                    st.rerun()
            except Exception as e:
                st.error(f"형식 오류: {e}")

# ------------------------------------------
# TAB 2: 팩트 기반 맞춤 투자 추천
# ------------------------------------------
with tab2:
    st.caption("내 실제 평단가·수익률과 여윳돈을 바탕으로 검증된 최신 실적·공시 팩트만 근거로 전략을 제시합니다.")
    extra_cash = st.text_input("추가 투자 가능 여윳돈", value="100만원 (또는 $700)")
    risk_style = st.selectbox(
        "선호 투자 성향",
        ["균형형 (실적 성장주 + 배당/지수 ETF)", "안정형 (대형 우량주·지수 ETF 위주)", "공격형 (고성장 섹터 주도주)"]
    )
    interest_sector = st.text_input("관심 분야 (비워두면 전체 유망 섹터 분석)", placeholder="예: AI, 반도체, 미국 배당주")

    if st.button("🎯 내 계좌 맞춤 팩트 추천 실행", type="primary", use_container_width=True):
        _, ai_context = analyze_portfolio(st.session_state.portfolio)
        if not ai_context:
            ai_context = "현재 보유 종목 없음 (신규 투자 시작 단계)"

        prompt = f"""
너는 철저히 검증된 데이터와 공시·실적 사실만을 기반으로 조언하는 애널리스트야.
아래 사용자의 **실제 토스증권 보유 내역**과 **추가 투자 가능 여윳돈**을 분석해 맞춤형 투자 전략과 종목 추천을 작성해줘.

[사용자 실제 보유 포트폴리오]
{ai_context}
- 추가 투자 가능 여윳돈: {extra_cash}
- 선호 투자 성향: {risk_style}
- 관심 분야: {interest_sector if interest_sector.strip() else "전체 시장 유망 섹터"}

[엄격한 팩트 검증 규칙]
1. 반드시 구글 검색으로 확인된 최신 실적(매출·영업이익 발표치), 공식 공시, 기관 리포트, 확정된 뉴스 팩트와 날짜만 근거로 사용할 것.
2. 확인되지 않은 루머나 근거 없는 급등 예측은 절대 쓰지 말고, 각 추천마다 핵심 리스크(하락 요인)를 함께 명시할 것.

[출력 형식]
### 1. 내 보유 종목 냉정 진단 (평단가 기준 대응 전략)
- 보유 중인 종목별로 최근 실적·뉴스 팩트를 요약하고, 사용자의 **실제 평단가와 수익률**을 기준으로 `추가 분할매수 / 홀딩 / 반등 시 비중축소` 중 어떤 전략이 합리적인지 구체적 근거와 함께 제시해줘.

### 2. 여윳돈({extra_cash}) 기반 팩트 추천 종목 3선
- 현재 시장에서 펀더멘털(실적 성장성·밸류에이션)이 숫자로 입증된 추천 종목 또는 ETF 3가지를 선정해 표(Table)와 불렛으로 정리해줘.
- 각 종목마다 **[선정 팩트 근거 (수치·날짜 포함)]**, **[진입 시 체크할 핵심 지표]**, **[주의해야 할 리스크]**를 명확히 적어줘.
"""
        render_ai_stream(api_key, prompt)

# ------------------------------------------
# TAB 3: 개별 종목 빠른 팩트 조회
# ------------------------------------------
with tab3:
    q_col1, q_col2 = st.columns(2)
    s_ticker = q_col1.text_input("종목코드 (한국 6자리 또는 미국 티커)", value="NVDA", placeholder="예: 005930, TSLA")
    s_name = q_col2.text_input("기업명", value="엔비디아", placeholder="예: 삼성전자, 테슬라")

    if st.button("🔍 최신 팩트 & 리스크 빠른 조회", type="primary", use_container_width=True):
        t = s_ticker.strip().upper()
        if not t:
            st.warning("종목코드를 입력해 주세요.")
        else:
            info = fetch_single_ticker(t)
            if info["cur_price"] is None:
                st.error("❌ 종목 코드를 찾을 수 없습니다. 미국은 티커(NVDA), 한국은 숫자 6자리(005930)를 입력해 주세요.")
            else:
                resolved_t = info["resolved_ticker"]
                price_str = fmt_krw(info["cur_price"]) if info["currency"] == "KRW" else fmt_usd(info["cur_price"])
                st.info(f"📊 **{s_name or resolved_t} (`{resolved_t}`)** | 현재가: **`{price_str}`** | 추세: **{info['trend']}**")

                prompt = f"""
너는 팩트 기반 투자 리스크 분석가야. **{s_name or resolved_t} ({resolved_t})** (현재가: {price_str}, 추세: {info['trend']})에 대해 구글 검색으로 확인된 최신 사실만을 바탕으로 보고서를 작성해줘.
확인되지 않은 추측은 배제하고 수치와 날짜를 명시해줘.

1. **최신 실적 및 재무 팩트:** 가장 최근 분기 실적 발표 결과, 매출·수익성 추이, 재무 건전성(부채·현금흐름 등).
2. **위험도 3단계 진단 표:** 현재 확인된 규제·공급망·실적·상장유지 등 리스크를 `주의 / 경고 / 심각` 단계별 표(Table)로 정리.
3. **투자 결론 및 핵심 체크 지표(KPI):** 객관적 투자 의견(매수/보유/관망) 근거와 투자자가 반드시 확인해야 할 지표 3가지.
"""
                render_ai_stream(api_key, prompt)
