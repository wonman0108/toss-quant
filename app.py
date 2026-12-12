import json, base64, requests
from typing import Optional, Tuple
import pandas as pd
import streamlit as st
import yfinance as yf
from google import genai

st.set_page_config(page_title="토스 퀀트 & AI 분석기", page_icon="📈", layout="centered")
REPO = st.secrets.get("GITHUB_REPO", "wonman0108/toss-quant")
WATCH_FILE, PORT_FILE = "watchlist.json", "portfolio.json"


def resolve_ticker(raw: str) -> Tuple[str, bool]:
    c = raw.strip().upper()
    if c.isdigit() and len(c) == 6:
        for sfx in (".KS", ".KQ"):
            try:
                if not yf.Ticker(c + sfx).history(period="5d").empty:
                    return c + sfx, True
            except Exception:
                pass
        return c + ".KS", True
    return c, False


def get_price(ticker: str) -> float:
    try:
        h = yf.Ticker(ticker).history(period="5d")
        if not h.empty:
            return float(h["Close"].iloc[-1])
    except Exception:
        pass
    return 0.0


def load_gh(fname: str):
    tok = str(st.secrets.get("GITHUB_TOKEN", "")).strip()
    if not tok:
        return None, None, "Secrets에 GITHUB_TOKEN을 등록해 주세요."
    url = f"https://api.github.com/repos/{REPO}/contents/{fname}"
    hd = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
    try:
        r = requests.get(url, headers=hd, timeout=10)
        if r.status_code == 200:
            p = r.json()
            txt = base64.b64decode(p["content"]).decode("utf-8").strip()
            return (json.loads(txt) if txt else []), p.get("sha"), None
        if r.status_code == 404:
            return [], None, None
        return None, None, f"깃허브 조회 오류 ({r.status_code})"
    except Exception as e:
        return None, None, f"통신 오류: {e}"


def save_gh(fname: str, items: list, sha: Optional[str], msg: str):
    tok = str(st.secrets.get("GITHUB_TOKEN", "")).strip()
    if not tok:
        return False, "GITHUB_TOKEN 없음"
    url = f"https://api.github.com/repos/{REPO}/contents/{fname}"
    hd = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json"}
    enc = base64.b64encode(json.dumps(items, ensure_ascii=False, indent=2).encode()).decode()
    body = {"message": msg, "content": enc}
    if sha:
        body["sha"] = sha
    try:
        r = requests.put(url, headers=hd, json=body, timeout=10)
        return (True, "저장 완료") if r.status_code in (200, 201) else (False, f"저장 오류 ({r.status_code})")
    except Exception as e:
        return False, f"통신 오류: {e}"


def ask_ai(prompt: str) -> str:
    key = str(st.secrets.get("GEMINI_API_KEY", "")).strip()
    if not key:
        return "⚠️ Secrets에 GEMINI_API_KEY가 없습니다."
    cli = genai.Client(api_key=key)
    err = ""
    for m in ("gemini-flash-latest", "gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-3-flash-preview"):
        try:
            res = cli.models.generate_content(model=m, contents=prompt)
            return f"*(모델: `{m}`)*\n\n{res.text}"
        except Exception as e:
            err = str(e)
    return f"⚠️ AI 호출 실패: {err}"


if "port_init" not in st.session_state:
    gp, gsha, _ = load_gh(PORT_FILE)
    st.session_state.portfolio = gp if isinstance(gp, list) else []
    st.session_state.port_sha = gsha
    st.session_state.port_sync = isinstance(gp, list)
    st.session_state.port_init = True

st.title("📈 토스 퀀트 & AI 분석기")
t1, t2, t3 = st.tabs(["📊 보유 포트폴리오", "🤖 AI 맞춤 추천·진단", "🔔 알림 감시 설정"])

with t1:
    if st.session_state.port_sync:
        st.caption("☁️ 깃허브 portfolio.json 자동 저장 연결됨")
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
        do_del = b2.button("🗑️ 삭제", use_container_width=True)
    else:
        do_save = st.button("➕ 종목 저장", type="primary", use_container_width=True)
        do_del = False

    if do_save:
        if not raw_tk.strip():
            st.warning("종목 코드를 입력해 주세요.")
        else:
            tk, is_kr = resolve_ticker(raw_tk)
            f_curr = "KRW (₩)" if (is_kr and not is_edit) else curr
            new_p = [x for x in st.session_state.portfolio if x["ticker"] != tk]
            new_p.append({"ticker": tk, "currency": f_curr, "avg_price": round(float(avg_p or 0), 4), "qty": round(float(qty_v or 0), 4)})
            st.session_state.portfolio = new_p
            ok, _ = save_gh(PORT_FILE, new_p, st.session_state.port_sha, f"Update {tk}")
            if ok:
                _, st.session_state.port_sha, _ = load_gh(PORT_FILE)
            st.rerun()

    if do_del and cur_item:
        new_p = [x for x in st.session_state.portfolio if x["ticker"] != cur_item["ticker"]]
        st.session_state.portfolio = new_p
        ok, _ = save_gh(PORT_FILE, new_p, st.session_state.port_sha, f"Delete {cur_item['ticker']}")
        if ok:
            _, st.session_state.port_sha, _ = load_gh(PORT_FILE)
        st.rerun()

    if st.session_state.portfolio:
        st.divider()
        rows = []
        for x in st.session_state.portfolio:
            cp = get_price(x["ticker"])
            u = "$" if "USD" in x["currency"] else "₩"
            inv = x["avg_price"] * x["qty"]
            pnl = (cp * x["qty"] - inv) if cp > 0 else 0.0
            roi = (pnl / inv * 100) if (inv > 0 and cp > 0) else 0.0
            rows.append({"티커": x["ticker"], "평단가": f"{u}{x['avg_price']:.4f}", "현재가": f"{u}{cp:.4f}" if cp > 0 else "조회실패", "수량": f"{x['qty']:.4f}", "손익": f"{u}{pnl:+.4f}", "수익률": f"{roi:+.2f}%"})
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)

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
                    st.rerun()
            except Exception as e:
                st.error(f"파일 오류: {e}")

with t2:
    cash = st.text_input("추가 투자 가능 여윳돈 (선택)", value="20만원")
    style = st.selectbox("선호 투자 성향", ["🔥 초공격형 (동전주·엽전주·거래량 폭발 모멘텀)", "⚡ 공격형 (급등 테마·단기 스윙)", "🛡️ 안정형 (우량주·분할매수)"])
    sector = st.text_input("관심 분야 (선택)", value="미장 동전주 급등주")
    if st.button("🎯 내 계좌 맞춤 팩트 추천 실행", type="primary", use_container_width=True):
        with st.spinner("분석 중..."):
            ptxt = json.dumps(st.session_state.portfolio, ensure_ascii=False) if st.session_state.portfolio else "없음"
            q = f"초공격형 페니스톡(동전주) 퀀트 애널리스트로서 한국어로 답변하세요.\n보유계좌: {ptxt} / 여윳돈: {cash} / 성향: {style} / 관심: {sector}\n1. 계좌 진단 및 여윳돈 배분\n2. 관심 분야 모멘텀 후보 3선(진입·손절 기준)\n3. 3대 독소 리스크(유상증자·희석, 나스닥 $1 상폐경고, 액면병합) 점검 및 마크다운 요약표"
            st.markdown(ask_ai(q))

    st.divider()
    st_tk = st.text_input("개별 종목 3대 독소 리스크 진단", placeholder="OMH, JEM, ELPW")
    if st.button("개별 종목 리스크 표 출력", use_container_width=True) and st_tk.strip():
        with st.spinner("리스크 진단 중..."):
            tk_u, _ = resolve_ticker(st_tk)
            st.markdown(ask_ai(f"종목 {tk_u}의 1.유상증자·희석 2.나스닥 $1 상폐경고 3.액면병합 위험도를 한국어로 분석하고 마지막에 마크다운 표(|종목|희석위험|상폐경고|액면병합|종합등급|)로 요약하세요."))

with t3:
    st.caption("수정 시 깃허브 watchlist.json에 즉시 반영됩니다.")
    w_items, w_sha, w_err = load_gh(WATCH_FILE)
    if w_err:
        st.warning(w_err)
    else:
        with st.form("w_form", clear_on_submit=True):
            wc1, wc2 = st.columns(2)
            wtk = wc1.text_input("티커 / 6자리 코드", placeholder="OMH")
            wnm = wc2.text_input("표시 이름", placeholder="오마이홈")
            wc3, wc4 = st.columns(2)
            wtg = wc3.number_input("목표가", min_value=0.0, value=None, format="%.4f", step=0.0001, placeholder="2.5000")
            wsp = wc4.number_input("손절가", min_value=0.0, value=None, format="%.4f", step=0.0001, placeholder="1.2000")
            if st.form_submit_button("감시 종목 추가 / 수정", use_container_width=True) and wtk.strip():
                rtk, _ = resolve_ticker(wtk)
                nlist = [x for x in w_items if x.get("ticker") != rtk]
                nlist.append({"ticker": rtk, "name": wnm.strip() or rtk, "target": round(float(wtg or 0), 4), "stop": round(float(wsp or 0), 4)})
                ok, msg = save_gh(WATCH_FILE, nlist, w_sha, f"Update watch {rtk}")
                if ok:
                    st.rerun()
                else:
                    st.error(msg)
        if w_items:
            st.divider()
            for i, it in enumerate(w_items):
                ic1, ic2 = st.columns([4, 1])
                g_t = f"목표 {float(it.get('target', 0)):.4f}" if float(it.get("target", 0)) > 0 else "목표 미설정"
                s_t = f"손절 {float(it.get('stop', 0)):.4f}" if float(it.get("stop", 0)) > 0 else "손절 미설정"
                ic1.markdown(f"**{it.get('name', it['ticker'])} (`{it['ticker']}`)** | {g_t} / {s_t}")
                if ic2.button("삭제", key=f"dw_{i}_{it['ticker']}", use_container_width=True):
                    ok, msg = save_gh(WATCH_FILE, [x for j, x in enumerate(w_items) if j != i], w_sha, "Delete watch")
                    if ok:
                        st.rerun()
                    else:
                        st.error(msg)
        else:
            st.info("감시 종목이 없습니다.")
