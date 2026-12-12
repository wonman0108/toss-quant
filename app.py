import json
import base64
import requests
import pandas as pd
import streamlit as st
import yfinance as yf
from google import genai

st.set_page_config(page_title="토스 퀀트 & AI 분석기", page_icon="📈", layout="centered")

GITHUB_REPO = st.secrets.get("GITHUB_REPO", "wonman0108/toss-quant")
WATCHLIST_FILE = "watchlist.json"
PORTFOLIO_FILE = "portfolio.json"


# -----------------------------
# 공통 유틸리티 & 깃허브 동기화
# -----------------------------
def resolve_ticker(raw_code: str) -> tuple[str, bool]:
    code = raw_code.strip().upper()
    if code.isdigit() and len(code) == 6:
        for suffix in [".KS", ".KQ"]:
            try:
                hist = yf.Ticker(code + suffix).history(period="5d")
                if not hist.empty:
                    return code + suffix, True
            except Exception:
                pass
        return code + ".KS", True
    return code, False


def get_current_price(ticker: str) -> float:
    try:
        tk = yf.Ticker(ticker)
        hist = tk.history(period="5d")
        if not hist.empty:
            return float(hist["Close"].iloc[-1])
    except Exception:
        pass
    return 0.0


def load_github_json(filename: str):
    token = st.secrets.get("GITHUB_TOKEN", "").strip()
    if not token:
        return None, None, "Streamlit Secrets에 GITHUB_TOKEN이 설정되지 않았습니다."

    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{filename}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    try:
        res = requests.get(url, headers=headers, timeout=10)
        if res.status_code == 200:
            payload = res.json()
            content = base64.b64decode(payload["content"]).decode("utf-8")
            return json.loads(content), payload["sha"], None
        if res.status_code == 404:
            return [], None, None
        return None, None, f"깃허브 조회 실패 ({res.status_code}): {res.text}"
    except Exception as e:
        return None, None, f"통신 오류: {e}"


def save_github_json(filename: str, items: list, sha: str | None, commit_msg: str):
    token = st.secrets.get("GITHUB_TOKEN", "").strip()
    if not token:
        return False, "GITHUB_TOKEN이 설정되지 않았습니다."

    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{filename}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
    }
    encoded = base64.b64encode(
        json.dumps(items, ensure_ascii=False, indent=2).encode("utf-8")
    ).decode("utf-8")

    body = {
        "message": commit_msg,
        "content": encoded,
    }
    if sha:
        body["sha"] = sha

    try:
        res = requests.put(url, headers=headers, json=body, timeout=10)
        if res.status_code in (200, 201):
            return True, "저장 완료"
        return False, f"깃허브 저장 실패 ({res.status_code}): {res.text}"
    except Exception as e:
        return False, f"통신 오류: {e}"


def ask_gemini_with_fallback(prompt: str) -> str:
    api_key = st.secrets.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return "⚠️ Streamlit Secrets에 `GEMINI_API_KEY`가 설정되어 있지 않습니다."

    client = genai.Client(api_key=api_key)
    models = [
        "gemini-flash-latest",
        "gemini-3.5-flash-lite",
        "gemini-2.5-flash",
        "gemini-3-flash-preview",
    ]
    last_err = ""
    for model_name in models:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
            )
            return f"*(적용 모델: `{model_name}`)*\n\n{response.text}"
        except Exception as e:
            last_err = str(e)
            continue
    return f"⚠️ AI 응답 실패 (사유: {last_err})\n\n1분 뒤 다시 누르거나 Secrets의 API 키를 확인해 주세요."


def build_portfolio_summary() -> list:
    summary = []
    for item in st.session_state.portfolio:
        curr = get_current_price(item["ticker"])
        invested = item["avg_price"] * item["qty"]
        eval_amt = curr * item["qty"] if curr > 0 else invested
        pnl = eval_amt - invested
        roi = (pnl / invested * 100) if invested > 0 else 0.0
        summary.append(
            {
                "ticker": item["ticker"],
                "currency": item["currency"],
                "avg_price": round(item["avg_price"], 4),
                "current_price": round(curr, 4),
                "qty": round(item["qty"], 4),
                "roi_pct": round(roi, 2),
            }
        )
    return summary


# -----------------------------
# 앱 시작 시 깃허브에서 보유 포트폴리오 자동 복원
# -----------------------------
if "portfolio_loaded" not in st.session_state:
    gh_port, gh_port_sha, gh_port_err = load_github_json(PORTFOLIO_FILE)
    if gh_port is not None:
        st.session_state.portfolio = gh_port
        st.session_state.portfolio_sha = gh_port_sha
        st.session_state.portfolio_sync_ok = True
    else:
        st.session_state.portfolio = []
        st.session_state.portfolio_sha = None
        st.session_state.portfolio_sync_ok = False
    st.session_state.portfolio_loaded = True

st.title("📈 토스 퀀트 & AI 분석기")

tab_port, tab_ai, tab_watch = st.tabs(
    ["📊 보유 포트폴리오", "🤖 AI 맞춤 추천·진단", "🔔 알림 감시 설정"]
)

# =========================================================
# TAB 1: 보유 포트폴리오 (기존 종목 선택 수정/삭제 + 소수점 4자리 + 깃허브 영구 저장)
# =========================================================
with tab_port:
    if st.session_state.get("portfolio_sync_ok"):
        st.caption("☁️ 깃허브 `portfolio.json` 자동 저장 연결됨 (새로고침해도 평단가·수량 유지)")

    mode_options = ["➕ 신규 종목 추가"] + [
        f"✏️ 수정 / 삭제: {x['ticker']}" for x in st.session_state.portfolio
    ]
    selected_mode = st.selectbox("작업 선택 (보유 종목 선택 시 기존 평단·수량 자동 불러오기)", mode_options)

    edit_mode = selected_mode != "➕ 신규 종목 추가"
    selected_item = None
    if edit_mode:
        target_tk = selected_mode.replace("✏️ 수정 / 삭제: ", "").strip()
        selected_item = next(
            (x for x in st.session_state.portfolio if x["ticker"] == target_tk), None
        )

    init_ticker = selected_item["ticker"] if selected_item else ""
    init_curr_idx = 1 if (selected_item and "KRW" in selected_item.get("currency", "")) else 0
    init_avg = float(selected_item["avg_price"]) if selected_item else None
    init_qty = float(selected_item["qty"]) if selected_item else None

    col1, col2 = st.columns([2, 1])
    with col1:
        raw_ticker = st.text_input(
            "티커 또는 한국 6자리 코드",
            value=init_ticker,
            placeholder="예: OMH 또는 005930",
            disabled=edit_mode,
            key=f"in_ticker_{selected_mode}",
        )
    with col2:
        currency = st.selectbox(
            "화폐 단위",
            ["USD ($)", "KRW (₩)"],
            index=init_curr_idx,
            key=f"in_curr_{selected_mode}",
        )

    col3, col4 = st.columns(2)
    with col3:
        avg_price = st.number_input(
            "평단가 (소수점 4자리)",
            min_value=0.0,
            value=init_avg,
            format="%.4f",
            step=0.0001,
            placeholder="예: 1.5300",
            key=f"in_avg_{selected_mode}",
        )
    with col4:
        qty = st.number_input(
            "보유 수량 (소수점 4자리)",
            min_value=0.0,
            value=init_qty,
            format="%.4f",
            step=0.0001,
            placeholder="예: 12.3456",
            key=f"in_qty_{selected_mode}",
        )

    btn_col1, btn_col2 = st.columns([3, 1]) if edit_mode else (st.container(), None)
    with btn_col1:
        save_clicked = st.button(
            "💾 수정 내용 저장" if edit_mode else "➕ 보유 종목 저장",
            type="primary",
            use_container_width=True,
        )
    if edit_mode and btn_col2 is not None:
        with btn_col2:
            del_clicked = st.button("🗑️ 삭제", use_container_width=True)
    else:
        del_clicked = False

    if save_clicked:
        if not raw_ticker.strip():
            st.warning("티커 또는 한국 6자리 코드를 입력해 주세요.")
        else:
            ticker, is_krx = resolve_ticker(raw_ticker)
            final_currency = "KRW (₩)" if (is_krx and not edit_mode) else currency
            final_avg = round(float(avg_price), 4) if avg_price is not None else 0.0
            final_qty = round(float(qty), 4) if qty is not None else 0.0

            new_port = [x for x in st.session_state.portfolio if x["ticker"] != ticker]
            new_port.append(
                {
                    "ticker": ticker,
                    "currency": final_currency,
                    "avg_price": final_avg,
                    "qty": final_qty,
                }
            )
            st.session_state.portfolio = new_port
            ok, msg = save_github_json(
                PORTFOLIO_FILE,
                new_port,
                st.session_state.get("portfolio_sha"),
                f"Update {ticker} in portfolio",
            )
            if ok:
                _, new_sha, _ = load_github_json(PORTFOLIO_FILE)
                st.session_state.portfolio_sha = new_sha
            st.rerun()

    if del_clicked and selected_item:
        new_port = [
            x for x in st.session_state.portfolio if x["ticker"] != selected_item["ticker"]
        ]
        st.session_state.portfolio = new_port
        ok, _ = save_github_json(
            PORTFOLIO_FILE,
            new_port,
            st.session_state.get("portfolio_sha"),
            f"Delete {selected_item['ticker']} from portfolio",
        )
        if ok:
            _, new_sha, _ = load_github_json(PORTFOLIO_FILE)
            st.session_state.portfolio_sha = new_sha
        st.rerun()

    if st.session_state.portfolio:
        st.divider()
        rows = []
        for item in st.session_state.portfolio:
            curr = get_current_price(item["ticker"])
            unit = "$" if "USD" in item["currency"] else "₩"
            invested = item["avg_price"] * item["qty"]
            eval_amt = curr * item["qty"] if curr > 0 else invested
            pnl = eval_amt - invested
            roi = (pnl / invested * 100) if invested > 0 else 0.0

            rows.append(
                {
                    "티커": item["ticker"],
                    "평단가": f"{unit}{item['avg_price']:.4f}",
                    "현재가": f"{unit}{curr:.4f}" if curr > 0 else "조회실패",
                    "보유수량": f"{item['qty']:.4f}",
                    "평가손익": f"{unit}{pnl:+.4f}",
                    "수익률": f"{roi:+.2f}%",
                }
            )

        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

    st.divider()
    with st.expander("💾 포트폴리오 JSON 백업 / 복원"):
        st.download_button(
            "현재 포트폴리오 JSON 다운로드",
            data=json.dumps(st.session_state.portfolio, ensure_ascii=False, indent=2),
            file_name="toss_portfolio_backup.json",
            mime="application/json",
            use_container_width=True,
        )
        uploaded_json = st.file_uploader("백업 JSON 파일 불러오기", type=["json"])
        if uploaded_json is not None:
            try:
                loaded_data = json.load(uploaded_json)
                if isinstance(loaded_data, list):
                    st.session_state.portfolio = loaded_data
                    ok, _ = save_github_json(
                        PORTFOLIO_FILE,
                        loaded_data,
                        st.session_state.get("portfolio_sha"),
                        "Restore portfolio from JSON backup",
                    )
                    if ok:
                        _, new_sha, _ = load_github_json(PORTFOLIO_FILE)
                        st.session_state.portfolio_sha = new_sha
                    st.success("포트폴리오가 복원 및 깃허브에 저장되었습니다.")
                    st.rerun()
            except Exception as e:
                st.error(f"파일 읽기 오류: {e}")


# =========================================================
# TAB 2: AI 내 계좌 맞춤 팩트 추천 & 3대 독소 리스크 진단
# =========================================================
with tab_ai:
    st.caption("내 실제 평단가·수익률과 여윳돈을 바탕으로 검증된 공시·수급 팩트만 근거로 전략을 제시합니다.")

    extra_cash = st.text_input("추가 투자 가능 여윳돈 (선택)", value="20만원", placeholder="예: 20만원, $500")
    risk_style = st.selectbox(
        "선호 투자 성향",
        [
            "🔥 초공격형 (동전주·엽전주·거래량 폭발 모멘텀)",
            "⚡ 공격형 (급등 테마·돌파 단기 스윙)",
            "🛡️ 안정형 (우량주·분할매수·현금흐름)",
        ],
    )
    interest_sector = st.text_input(
        "관심 분야 (선택)",
        value="미장 동전주 급등주",
        placeholder="예: 미장 동전주 급등주, AI 반도체, 바이오",
    )

    if st.button("🎯 내 계좌 맞춤 팩트 추천 실행", type="primary", use_container_width=True):
        with st.spinner("보유 평단가·수익률 및 수급 리스크 정밀 분석 중..."):
            port_data = build_portfolio_summary()
            port_text = json.dumps(port_data, ensure_ascii=False) if port_data else "현재 등록된 보유 종목 없음"

            prompt = f"""
당신은 초공격형 단기 모멘텀 및 미국 페니스톡(동전주·엽전주) 전문 퀀트 애널리스트입니다.
아래 사용자 계좌 현황과 조건을 바탕으로 검증된 공시·수급 팩트 중심의 실전 전략을 한국어로 제시하세요.

[계좌 및 성향 정보]
- 현재 보유 포트폴리오(평단가·현재가·수량·수익률): {port_text}
- 추가 투자 가능 여윳돈: {extra_cash if extra_cash.strip() else "미입력"}
- 선호 투자 성향: {risk_style}
- 관심 분야: {interest_sector if interest_sector.strip() else "전체 시장"}

[필수 작성 항목]
1. **내 계좌 진단 및 여윳돈 배분 전략**: 보유 종목 평단가·수익률 대비 물타기/불타기/현금보유 여부와 여윳돈 투입 비중.
2. **관심 분야 모멘텀 후보 3선 (초공격형 동전주·수급주 기준)**: 각 종목의 핵심 촉매(Catalyst)와 진입·손절 기준.
3. **3대 독소 리스크 체크리스트**:
   - 유상증자 및 워런트·전환사채 희석(Offering / Dilution) 위험
   - 나스닥 $1.00 미만 상장폐지 경고(Nasdaq Minimum Bid Price Deficiency) 여부
   - 액면병합(Reverse Split) 이력 및 가능성
4. **종합 위험도 요약 표**: 마크다운 표로 정리 (구분 | 핵심 모멘텀 | 3대 독소 리스크 수준 | 대응 전략).
"""
            st.markdown(ask_gemini_with_fallback(prompt))

    st.divider()
    st.subheader("🔍 개별 종목 3대 독소 리스크 정밀 진단")
    single_ticker = st.text_input("진단할 종목 티커 입력", placeholder="예: OMH, JEM, ELPW")
    if st.button("개별 종목 리스크 표 출력", use_container_width=True):
        if not single_ticker.strip():
            st.warning("진단할 종목 티커를 먼저 입력해 주세요.")
        else:
            with st.spinner(f"{single_ticker.strip().upper()} 3대 독소 리스크 분석 중..."):
                tk_upper, _ = resolve_ticker(single_ticker)
                prompt = f"""
대상 종목 `{tk_upper}`에 대해 다음 3대 독소 리스크와 단기 모멘텀을 분석해 한국어로 출력하세요:
1. 유상증자·워런트 희석(Offering / Dilution) 이력 및 위험도
2. 나스닥 $1.00 미만 상장폐지 경고 여부 및 유예기간 리스크
3. 액면병합(Reverse Split) 이력 및 향후 가능성
4. 마지막에 반드시 마크다운 표로 요약하세요:
| 종목 | 유상증자·희석 위험 | 상폐 경고 리스크 | 액면병합 위험 | 종합 등급 |
"""
                st.markdown(ask_gemini_with_fallback(prompt))


# =========================================================
# TAB 3: 깃허브 연동 알림 감시 설정 (ntfy 푸시)
# =========================================================
with tab_watch:
    st.subheader("실시간 푸시 알림 감시 목록")
    st.caption("여기서 추가·수정·삭제하면 깃허브 `watchlist.json`에 즉시 저장되어 백그라운드 감시봇이 그대로 사용합니다.")

    watch_items, file_sha, err_msg = load_github_json(WATCHLIST_FILE)

    if err_msg:
        st.warning(err_msg)
    else:
        with st.form("add_watch_form", clear_on_submit=True):
            c1, c2 = st.columns(2)
            with c1:
                w_raw_ticker = st.text_input("티커 / 한국 6자리 코드", placeholder="예: OMH 또는 005930")
            with c2:
                w_name = st.text_input("알림 표시 이름", placeholder="예: 오마이홈")

            c3, c4 = st.columns(2)
            with c3:
                w_target = st.number_input(
                    "목표가 (미설정 시 빈칸)",
                    min_value=0.0,
                    value=None,
                    format="%.4f",
                    step=0.0001,
                    placeholder="예: 2.5000",
                )
            with c4:
                w_stop = st.number_input(
                    "손절가 (미설정 시 빈칸)",
                    min_value=0.0,
                    value=None,
                    format="%.4f",
                    step=0.0001,
                    placeholder="예: 1.2000",
                )

            add_watch_btn = st.form_submit_button("감시 종목 추가 / 수정", use_container_width=True)
            if add_watch_btn and w_raw_ticker.strip():
                resolved, _ = resolve_ticker(w_raw_ticker)
                display_name = w_name.strip() if w_name.strip() else resolved
                goal_val = round(float(w_target), 4) if w_target is not None else 0.0
                stop_val = round(float(w_stop), 4) if w_stop is not None else 0.0

                updated_list = [x for x in watch_items if x.get("ticker") != resolved]
                updated_list.append(
                    {
                        "ticker": resolved,
                        "name": display_name,
                        "target": goal_val,
                        "stop": stop_val,
                    }
                )
                ok, msg = save_github_json(
                    WATCHLIST_FILE, updated_list, file_sha, "Update watchlist from Streamlit app"
                )
                if ok:
                    st.success(f"✅ {display_name}({resolved}) 감시 목록 반영 완료!")
                    st.rerun()
                else:
                    st.error(msg)

        if watch_items:
            st.divider()
            for idx, item in enumerate(watch_items):
                t_code = item.get("ticker", "")
                t_name = item.get("name", t_code)
                t_goal = float(item.get("target", 0.0) or 0.0)
                t_stop = float(item.get("stop", 0.0) or 0.0)

                goal_txt = f"🎯 목표가: {t_goal:.4f}" if t_goal > 0 else "목표가: 미설정"
                stop_txt = f"🚨 손절가: {t_stop:.4f}" if t_stop > 0 else "손절가: 미설정"

                col_info, col_del = st.columns([4, 1])
                with col_info:
                    st.markdown(f"**{t_name} (`{t_code}`)**  \n{goal_txt} | {stop_txt}")
                with col_del:
                    if st.button("삭제", key=f"del_watch_{idx}_{t_code}", use_container_width=True):
                        new_list = [x for i, x in enumerate(watch_items) if i != idx]
                        ok, msg = save_github_json(
                            WATCHLIST_FILE, new
