import os
import json
from concurrent.futures import ThreadPoolExecutor
import yfinance as yf
import streamlit as st
from google import genai
from google.genai import types

st.set_page_config(page_title="토스 퀀트 & AI 분석기", page_icon="💼", layout="centered")
SAVE_FILE = "my_toss_portfolio.json"

def get_api_key():
    key = ""
    try:
        if "GEMINI_API_KEY" in st.secrets:
            key = str(st.secrets["GEMINI_API_KEY"])
    except Exception:
        pass
    if not key:
        key = os.environ.get("GEMINI_API_KEY", "")
    return key.strip().strip('"').strip("'")

def load_portfolio():
    if os.path.exists(SAVE_FILE):
        try:
            with open(SAVE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return []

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

@st.cache_data(ttl=60, show_spinner=False)
def fetch_single_ticker(ticker, currency_pref="AUTO"):
    t = ticker.strip().upper()
    candidates = [f"{t}.KS", f"{t}.KQ"] if (t.isdigit() and len(t) == 6) else [t]
    for cand in candidates:
        is_krw = cand.endswith((".KS", ".KQ"))
        currency = ("KRW" if is_krw else "USD") if currency_pref == "AUTO" else currency_pref
        try:
            hist = yf.Ticker(cand).history(period="3mo", timeout=8)
            if not hist.empty:
                close, vol = hist["Close"], hist["Volume"]
                cur_price = float(close.iloc[-1])
                prev_close = float(close.iloc[-2]) if len(close) >= 2 else cur_price
                day_chg_pct = ((cur_price / prev_close) - 1) * 100 if prev_close > 0 else 0.0
                cur_vol = float(vol.iloc[-1]) if len(vol) >= 1 else 0.0
                avg_vol20 = float(vol.iloc[:-1].tail(20).mean()) if len(vol) > 1 else cur_vol
                vol_ratio = (cur_vol / avg_vol20) if avg_vol20 > 0 else 1.0
                sma20 = float(close.rolling(20).mean().iloc[-1])
                sma60 = float(close.rolling(60).mean().iloc[-1]) if len(close) >= 60 else sma20
                trend = "상승세" if sma20 > sma60 else "조정/하락세"
                return {"resolved_ticker": cand, "currency": currency, "cur_price": cur_price, "day_chg_pct": day_chg_pct, "vol_ratio": vol_ratio, "trend": trend}
        except Exception:
            continue
    fallback_cur = "KRW" if (t.isdigit() and len(t) == 6) or t.endswith((".KS", ".KQ")) else "USD"
    if currency_pref != "AUTO":
        fallback_cur = currency_pref
    return {"resolved_ticker": t, "currency": fallback_cur, "cur_price": None, "day_chg_pct": 0.0, "vol_ratio": 0.0, "trend": "조회 실패"}

def analyze_portfolio(records):
    if not records:
        return None, ""
    tasks = [(r["ticker"], r.get("currency", "AUTO")) for r in records]
    with ThreadPoolExecutor(max_workers=8) as executor:
        fetched = list(executor.map(lambda p: fetch_single_ticker(p[0], p[1]), tasks))
    usd_inv = usd_eval = krw_inv = krw_eval = 0.0
    table_rows, ai_lines = [], []
    for item, market in zip(records, fetched):
        t, name = market["resolved_ticker"], item["name"]
        avg_p, qty = float(item["avg_price"]), float(item["qty"])
        cur_p, cur = market["cur_price"], market["currency"]
        memo, q_str = item.get("memo", ""), fmt_qty(qty)
        if cur_p is None:
            table_rows.append(f"| {name} (`{t}`) | - | {q_str}주 | 조회실패 | - |")
            continue
        inv, ev = avg_p * qty, cur_p * qty
        prof = ev - inv
        pct = ((cur_p / avg_p) - 1) * 100 if avg_p > 0 else 0.0
        sign = "+" if pct >= 0 else ""
        if cur == "KRW":
            krw_inv += inv; krw_eval += ev
            p_str, c_str, prof_str = fmt_krw(avg_p), fmt_krw(cur_p), fmt_krw(prof, True)
        else:
            usd_inv += inv; usd_eval += ev
            p_str, c_str, prof_str = fmt_usd(avg_p), fmt_usd(cur_p), fmt_usd(prof, True)
        vol_tag = f"🔥거래량 {market['vol_ratio']:.1f}배" if market["vol_ratio"] >= 2.0 else market["trend"]
        table_rows.append(f"| **{name}**<br>`{t}` | {p_str}<br>→ {c_str} | {q_str}주 | **{prof_str}**<br>(**{sign}{pct:.2f}%**) | {vol_tag} |")
        ai_lines.append(f"- {name}({t}): 평단가 {p_str}, 현재가 {c_str} (전일비 {market['day_chg_pct']:+.2f}%), 수량 {q_str}주, 실제 수익률 {sign}{pct:.2f}%, 거래량비율 {market['vol_ratio']:.1f}배, 추세 {market['trend']}, 메모: {memo}")
    return {"krw_inv": krw_inv, "krw_eval": krw_eval, "usd_inv": usd_inv, "usd_eval": usd_eval, "table_rows": table_rows}, "\n".join(ai_lines)

def render_ai_stream(api_key, prompt, status_box=None):
    placeholder = status_box or st.empty()
    if not api_key:
        placeholder.error("⚠️ API 키가 설정되지 않았습니다. Streamlit 설정(Secrets)에 GEMINI_API_KEY를 입력해 주세요.")
        return
    client = genai.Client(api_key=api_key, http_options={"timeout": 25000})
    attempts = [
        ("gemini-flash-latest", True),
        ("gemini-flash-latest", False),
        ("gemini-2.5-flash", False),
        ("gemini-2.5-flash-lite", False),
    ]
    last_err = ""
    for model_name, use_search in attempts:
        try:
            if use_search:
                placeholder.info(f"🌐 `{model_name}` 실시간 뉴스·공시 검색 중... (10~20초 정도 걸립니다)")
            else:
                placeholder.info(f"⚡ `{model_name}` AI 분석 생성 중...")

            config_kwargs = {"temperature": 0.2}
            if use_search:
                config_kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]
            config = types.GenerateContentConfig(**config_kwargs)

            full_text, sources = "", []
            for chunk in client.models.generate_content_stream(model=model_name, contents=prompt, config=config):
                if chunk.text:
                    full_text += chunk.text
                    placeholder.markdown(full_text + " ▌")
                if chunk.candidates:
                    gm = getattr(chunk.candidates[0], "grounding_metadata", None)
                    for gc in (getattr(gm, "grounding_chunks", None) or []):
                        web = getattr(gc, "web", None)
                        if web and getattr(web, "uri", None):
                            title = getattr(web, "title", None) or web.uri
                            link = f"- [{title}]({web.uri})"
                            if link not in sources:
                                sources.append(link)

            if not full_text.strip():
                last_err = f"{model_name} 빈 응답 반환"
                continue

            if not use_search:
                full_text = "> ℹ️ *구글 실시간 검색 한도 또는 지연으로 기본 AI 분석 모드로 출력되었습니다.*\n\n" + full_text
            if sources:
                full_text += "\n\n---\n### 🔗 검증에 사용된 실제 뉴스·자료 출처\n" + "\n".join(sources[:8])
            placeholder.markdown(full_text)
            return
        except Exception as e:
            last_err = str(e)
            continue
    placeholder.error(f"⚠️ AI 응답 실패 (사유: {last_err})\n\n1분 뒤 다시 누르거나 Secrets의 API 키를 확인해 주세요.")

st.title("💼 토스 실전 투자 & AI 분석기")
api_key = get_api_key()
if not api_key:
    with st.expander("🔑 API 키 직접 입력하기 (Secrets 미설정 시)", expanded=True):
        api_key = st.text_input("Gemini API Key", value="", type="password", placeholder="AQ... 또는 AIza...").strip()

tab1, tab2, tab3 = st.tabs(["1️⃣ 내 토스 계좌", "2️⃣ AI 팩트 추천", "3️⃣ 종목 빠른 조회"])

with tab1:
    col_top1, col_top2 = st.columns([3, 1])
    col_top1.caption("토스 실제 평단가와 수량(소수점 4자리 가능) 기준 실시간 손익")
    if col_top2.button("🔄 새로고침", use_container_width=True):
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
        st.markdown("| 종목 | 평단 → 현재가 | 수량 | 평가손익 (수익률) | 상태 |\n| :--- | :---: | :---: | :---: | :---: |\n" + "\n".join(summary["table_rows"]), unsafe_allow_html=True)
    else:
        st.info("📭 등록된 종목이 없습니다. 아래에서 보유 종목을 추가해 주세요.")

    st.divider()
    with st.expander("➕ 종목 추가 / 평단가·수량 수정", expanded=False):
        edit_options = ["➕ 새 종목 추가"] + [f"✏️ {r['name']} ({r['ticker']})" for r in st.session_state.portfolio]
        selected_mode = st.selectbox("추가 또는 수정할 종목 선택", edit_options)
        is_edit = selected_mode != "➕ 새 종목 추가"
        edit_idx = edit_options.index(selected_mode) - 1 if is_edit else None
        target_item = st.session_state.portfolio[edit_idx] if is_edit else None
        cur_options = ["자동 감지 (한국 6자리=원 / 미국=달러)", "🇰🇷 원 (KRW)", "🇺🇸 달러 (USD)"]
        default_cur_idx = (1 if target_item.get("currency") == "KRW" else (2 if target_item.get("currency") == "USD" else 0)) if is_edit else 0

        with st.form(key=f"stock_form_{selected_mode}"):
            f_col1, f_col2 = st.columns(2)
            in_ticker = f_col1.text_input("종목코드 (티커 또는 한국 6자리)", value=target_item["ticker"] if is_edit else "", placeholder="예: OMH, JEM, ELPW, 005930")
            in_name = f_col2.text_input("종목명", value=target_item["name"] if is_edit else "", placeholder="예: 오마이홈, 707케이멘")
            cur_choice = st.radio("화폐 단위 선택", cur_options, index=default_cur_idx, horizontal=True)
            f_col3, f_col4 = st.columns(2)
            in_avg = f_col3.number_input("내 평단가 (소수점 4자리 가능)", min_value=0.0, value=float(target_item["avg_price"]) if is_edit else None, step=0.0001, format="%.4f", placeholder="예: 0.4520")
            in_qty = f_col4.number_input("보유 수량 (소수점 4자리 가능)", min_value=0.0, value=float(target_item["qty"]) if is_edit else None, step=0.0001, format="%.4f", placeholder="예: 150")
            in_memo = st.text_input("매수 메모 (선택)", value=target_item.get("memo", "") if is_edit else "", placeholder="예: 거래량 급등 단타")

            if st.form_submit_button("💾 수정 내용 저장" if is_edit else "💾 새 종목 저장", type="primary", use_container_width=True):
                t = in_ticker.strip().upper()
                if not t or not in_name.strip() or in_avg is None or in_qty is None or in_avg <= 0 or in_qty <= 0:
                    st.warning("종목코드, 종목명, 평단가, 수량을 모두 정확히 입력해 주세요.")
                else:
                    cur_val = "KRW" if "KRW" in cur_choice else ("USD" if "USD" in cur_choice else "AUTO")
                    new_record = {"ticker": t, "name": in_name.strip(), "avg_price": float(in_avg), "qty": float(in_qty), "currency": cur_val, "memo": in_memo.strip()}
                    records = st.session_state.portfolio
                    if is_edit and edit_idx is not None:
                        records[edit_idx] = new_record
                    else:
                        norm_t = t.replace(".KS", "").replace(".KQ", "")
                        hit = next((i for i, r in enumerate(records) if r["ticker"].upper().replace(".KS", "").replace(".KQ", "") == norm_t), None)
                        if hit is not None:
                            records[hit] = new_record
                        else:
                            records.append(new_record)
                    st.session_state.portfolio = records
                    save_portfolio(records)
                    st.rerun()

    with st.expander("🗑️ 종목 삭제 및 백업/복원", expanded=False):
        if st.session_state.portfolio:
            del_options = [f"{r['name']} ({r['ticker']})" for r in st.session_state.portfolio]
            selected_del = st.selectbox("삭제할 종목 선택", del_options)
            if st.button("선택 종목 삭제", use_container_width=True):
                st.session_state.portfolio.pop(del_options.index(selected_del))
                save_portfolio(st.session_state.portfolio)
                st.rerun()
        st.markdown("**📋 기록 백업 코드 (메모장에 복사해 두세요)**")
        st.code(json.dumps(st.session_state.portfolio, ensure_ascii=False), language="json")
        restore_input = st.text_area("백업 코드 붙여넣어 복원하기", value="", placeholder='[{"ticker": "OMH", ...}]')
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

with tab2:
    st.caption("내 실제 평단가·수익률과 여윳돈을 바탕으로 검증된 최신 공시·수급 팩트만 근거로 전략을 제시합니다.")
    extra_cash = st.text_input("추가 투자 가능 여윳돈 (선택)", value="", placeholder="예: 20만원 (비워두면 금액 무관 분석)")
    risk_style = st.selectbox("선호 투자 성향", [
        "🔥 초공격형 (동전주·엽전주·거래량 폭발 모멘텀)",
        "⚡ 공격형 (고성장 섹터 주도주)",
        "⚖️ 균형형 (실적 성장주 + 배당/지수 ETF)",
        "🛡️ 안정형 (대형 우량주·지수 ETF 위주)",
    ])
    interest_sector = st.text_input("관심 분야 (선택)", value="", placeholder="예: 나스닥 동전주, AI 소형주, 바이오")

    if st.button("🎯 내 계좌 맞춤 팩트 추천 실행", type="primary", use_container_width=True):
        status_box = st.empty()
        status_box.info("📊 내 계좌 시세 및 수급 데이터 불러오는 중...")
        _, ai_context = analyze_portfolio(st.session_state.portfolio)
        ai_context = ai_context or "현재 보유 종목 없음 (신규 투자 시작 단계)"
        cash_text = extra_cash.strip() or "소액 단타 시드"
        if "초공격형" in risk_style:
            prompt = f"""너는 나스닥 소형주·동전주(Penny Stock, $0.05~$5 미만)의 수급, SEC 공시(유상증자·워런트·액면병합), 상장유지 리스크를 냉철하게 분석하는 퀀트 트레이더야.
사용자는 오마이홈(OMH), 707케이멘(JEM), 이룽파워(ELPW)처럼 단가가 낮고(수십~수백 원대~수 달러) 거래량이 폭발하는 동전주·엽전주 모멘텀 매매를 선호해.

[사용자 실제 보유 포트폴리오]
{ai_context}
- 추가 투자 가능 여윳돈: {cash_text}
- 선호 성향: {risk_style}
- 관심 분야: {interest_sector.strip() or "미국 나스닥 거래량 폭발 동전주·소형 모멘텀주"}

[엄격한 팩트 & 리스크 검증 규칙]
1. 반드시 확인된 최신 SEC 공시, 계약 발표, 거래량 급증 뉴스 등 **날짜와 수치가 확인된 팩트**만 사용할 것.
2. 근거 없는 '무조건 급등' 예측은 절대 금지하며, 동전주 특유의 **유상증자(Offering), 워런트 희석, 나스닥 $1 미달 상폐 경고, 액면병합(Reverse Split)** 이력을 반드시 체크할 것.
3. 추천 종목마다 감정에 휘둘리지 않도록 **명확한 기계적 손절 기준(-7%~-10% 또는 핵심 지지선)**을 반드시 함께 제시할 것.

[출력 형식]
### 1. 내 보유 종목 냉정 진단 (평단가·수급 기준 대응 전략)
- 보유 중인 종목별로 최근 공시·뉴스·거래량 흐름을 요약하고, 사용자의 **실제 평단가와 수익률**을 기준으로 `단기 반등 시 분할익절 / 본절·손절가 이탈 시 즉시 정리 / 눌림목 단기 대응` 중 가장 현실적인 대응 전략과 가격 기준을 제시해줘.

### 2. 여윳돈({cash_text}) 기반 거래량·재료 포착 동전주 3선
- 최근 시장에서 **실제 뉴스·공시 재료와 함께 거래량이 크게 실린 $5 미만(특히 $1 안팎 동전주 포함) 모멘텀 종목 3개**를 선정해 표(Table)와 불렛으로 정리해줘.
- 각 종목마다 아래 4가지를 빠짐없이 적어줘:
  1. **[확인된 상승 재료 팩트 (날짜·공시 내용)]**
  2. **[3대 함정 체크 (유상증자·상폐경고·액면병합 여부)]**
  3. **[단기 목표가 & 필수 손절가 기준]**
  4. **[진입 시 주의할 리스크]**"""
        else:
            prompt = f"""너는 철저히 검증된 데이터와 공시·실적 사실만을 기반으로 조언하는 애널리스트야.
아래 사용자의 **실제 토스증권 보유 내역**과 **추가 투자 가능 여윳돈**을 분석해 맞춤형 투자 전략과 종목 추천을 작성해줘.

[사용자 실제 보유 포트폴리오]
{ai_context}
- 추가 투자 가능 여윳돈: {cash_text}
- 선호 투자 성향: {risk_style}
- 관심 분야: {interest_sector.strip() or "전체 시장 유망 섹터"}

[엄격한 팩트 검증 규칙]
1. 반드시 확인된 최신 실적(매출·영업이익 발표치), 공식 공시, 기관 리포트, 확정된 뉴스 팩트와 날짜만 근거로 사용할 것.
2. 확인되지 않은 루머나 근거 없는 급등 예측은 절대 쓰지 말고, 각 추천마다 핵심 리스크(하락 요인)를 함께 명시할 것.

[출력 형식]
### 1. 내 보유 종목 냉정 진단 (평단가 기준 대응 전략)
- 보유 중인 종목별로 최근 실적·뉴스 팩트를 요약하고, 사용자의 **실제 평단가와 수익률**을 기준으로 `추가 분할매수 / 홀딩 / 반등 시 비중축소` 중 어떤 전략이 합리적인지 구체적 근거와 함께 제시해줘.

### 2. 여윳돈({cash_text}) 기반 팩트 추천 종목 3선
- 현재 시장에서 펀더멘털(실적 성장성·밸류에이션)이 숫자로 입증된 추천 종목 또는 ETF 3가지를 선정해 표(Table)와 불렛으로 정리해줘.
- 각 종목마다 **[선정 팩트 근거 (수치·날짜 포함)]**, **[진입 시 체크할 핵심 지표]**, **[주의해야 할 리스크]**를 명확히 적어줘."""
        render_ai_stream(api_key, prompt, status_box)

with tab3:
    q_col1, q_col2 = st.columns(2)
    s_ticker = q_col1.text_input("종목코드 (미국 티커 또는 한국 6자리)", value="", placeholder="예: OMH, JEM, ELPW")
    s_name = q_col2.text_input("기업명 (선택)", value="", placeholder="예: 오마이홈")

    if st.button("🔍 최신 팩트 & 동전주 함정 빠른 조회", type="primary", use_container_width=True):
        t = s_ticker.strip().upper()
        if not t:
            st.warning("종목코드를 입력해 주세요.")
        else:
            status_box3 = st.empty()
            status_box3.info(f"📊 `{t}` 실시간 시세 조회 중...")
            info = fetch_single_ticker(t)
            if info["cur_price"] is None:
                status_box3.error("❌ 종목 코드를 찾을 수 없습니다. 미국은 티커(OMH, JEM), 한국은 숫자 6자리(005930)를 입력해 주세요.")
            else:
                resolved_t = info["resolved_ticker"]
                price_str = fmt_krw(info["cur_price"]) if info["currency"] == "KRW" else fmt_usd(info["cur_price"])
                status_box3.info(f"📊 **{s_name or resolved_t} (`{resolved_t}`)** | 현재가: **`{price_str}`** ({info['day_chg_pct']:+.2f}%) | 거래량: **평소 대비 {info['vol_ratio']:.1f}배** | 추세: **{info['trend']}**")
                prompt = f"""너는 팩트 기반 투자 리스크 분석가야. **{s_name or resolved_t} ({resolved_t})** (현재가: {price_str}, 전일비 {info['day_chg_pct']:+.2f}%, 거래량 평소 대비 {info['vol_ratio']:.1f}배, 추세: {info['trend']})에 대해 확인된 최신 사실만을 바탕으로 보고서를 작성해줘.
확인되지 않은 추측은 배제하고 수치와 날짜를 명시해줘.

1. **최근 주가 변동 & 재료 팩트:** 최근 거래량이나 주가가 움직인 실제 이유(공시, 계약, 실적, 수급 등)와 날짜.
2. **동전주·소형주 3대 함정 & 위험도 진단 표:** 특히 **유상증자·워런트(지분 희석), 나스닥 $1 미달 상폐 유예 경고, 액면병합(Reverse Split) 이력** 및 재무 리스크를 `주의 / 경고 / 심각` 단계별 표(Table)로 정리.
3. **단기 트레이딩 대응 기준:** 객관적 관점(단타 접근 가능 / 관망 / 회피) 근거와 매매 시 반드시 지켜야 할 **핵심 지지선·손절 기준 및 체크 지표 3가지**."""
                render_ai_stream(api_key, prompt)

# === 코드 끝 (이 줄까지 보여야 정상) ===
