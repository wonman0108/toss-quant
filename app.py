import json
import base64
from typing import Optional, Tuple
import requests
import pandas as pd
import streamlit as st
import yfinance as yf
from google import genai

st.set_page_config(page_title="토스 퀀트 & AI 분석기", page_icon="📈", layout="centered")

GITHUB_REPO = st.secrets.get("GITHUB_REPO", "wonman0108/toss-quant")
WATCHLIST_FILE = "watchlist.json"
PORTFOLIO_FILE = "portfolio.json"


def resolve_ticker(raw_code: str) -> Tuple[str, bool]:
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
    token = str(st.secrets.get("GITHUB_TOKEN", "")).strip()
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
            content = base64.b64decode(payload["content"]).decode("utf-8").strip()
            data = json.loads(content) if content else []
            return data, payload.get("sha"), None
        if res.status_code == 404:
            return [], None, None
        return None, None, f"깃허브 조회 실패 ({res.status_code}): {res.text}"
    except Exception as e:
        return None, None, f"통신 오류: {e}"


def save_github_json(filename: str, items: list, sha: Optional[str], commit_msg: str):
    token = str(st.secrets.get("GITHUB_TOKEN", "")).strip()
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
    api_key = str(st.secrets.get("GEMINI_API_KEY", "")).strip()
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


if "portfolio_loaded" not in st.session_state:
    gh_port, gh_port_sha, _ = load_github_json(PORTFOLIO_FILE)
    if isinstance(gh_port, list):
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
# TAB 1: 보유 포트폴리오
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

    if edit_mode:
        btn_col1, btn_col2 = st.columns([3, 1])
        with btn_col1:
            save_clicked = st.button("💾 수정 내용 저장", type="primary", use_container_width=True)
        with btn_col2:
            del_clicked = st.button("🗑️ 삭제", use_container_width=True)
    else:
        save_clicked = st.button("➕ 보유 종목 저장", type="primary", use_container_width=True)
        del_clicked = False

    if save_clicked:
        if not raw_ticker.strip():
            st.warning("티
