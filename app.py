import json, re, time, base64, requests
from datetime import datetime
from typing import Optional, Tuple
import pandas as pd
import streamlit as st
import yfinance as yf
from google import genai
from google.genai import types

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
            val = float(h["Close"].iloc[-1])
            return val if val > 0 else 0.0
    except Exception:
        pass
    return 0.0


def fetch_live_movers(penny_only: bool = True) -> list:
    hd = {"User-Agent": "Mozilla/5.0"}
    raw_list = []
    for scr in ("day_gainers", "most_actives"):
        try:
            url = f"https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved?scrIds={scr}&count=25"
            r = requests.get(url, headers=hd, timeout=8)
            if r.status_code == 200:
                quotes = r.json().get("finance", {}).get("result", [{}])[0].get("quotes", [])
                for q in quotes:
                    sym = str(q.get("symbol", "")).strip().upper()
                    pr = float(q.get("regularMarketPrice") or 0)
                    chg = float(q.get("regularMarketChangePercent") or 0)
                    vol = int(q.get("regularMarketVolume") or 0)
                    nm = str(q.get("shortName") or sym)
                    if sym and "." not in sym and "^" not in sym and pr > 0:
                        if not any(x["ticker"] == sym for x in raw_list):
                            raw_list.append({"ticker": sym, "name": nm, "price": round(pr, 4), "chg_pct": round(chg, 2), "vol": vol})
        except Exception:
            pass
    if penny_only and raw_list:
        pennies = [x for x in raw_list if x["price"] <= 5.0]
        raw_list = pennies if len(pennies) >= 3 else sorted(raw_list, key=lambda x: x["price"])
    verified = []
    for item in raw_list[:10]:
        cp = get_price(item["ticker"])
        if cp > 0:
            item["price"] = round(cp, 4)
            verified.append(item)
        if len(verified) >= 6:
            break
    return verified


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


def ask_ai(prompt: str) -> str:
    key = str(st.secrets.get("GEMINI_API_KEY", "")).strip()
    if not key:
        return "⚠️ Secrets에 GEMINI_API_KEY가 없습니다."
    cli = genai.Client(api_key=key)
    cfg = types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())])
    err = ""
    for m in ("gemini-flash-latest", "gemini-3.5-flash-lite", "gemini-2.5-flash", "gemini-3-flash-preview"):
        try:
            res = cli.models.generate_content(model=m, contents=prompt, config=cfg)
            txt = (res.text or "").strip()
            if txt:
                return f"*(모델: `{m}` | 실시간 시세·검색 검증)*\n\n{txt}"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            try:
                res = cli.models.generate_content(model=m, contents=prompt)
                txt = (res.text or "").strip()
                if txt:
                    return f"*(모델: `{m}`)*\n\n{txt}"
            except Exception as e2:
                err = f"{type(e2).__name__}: {e2}"
    return f"⚠️ AI 호출 실패: {err}"


for k, v in [("ai_out", ""), ("rec_watches", []), ("risk_out", "")]:
    if k not in st.session_state:
        st.session_state[k] = v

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
    st.subheader("🎯 실전 시세 검증 종목 3선 & 계좌 전략")
    with st.form("f_reco"):
        cash = st.text_input("추가 투자 가능 여윳돈 (선택)", value="20만원")
        style = st.selectbox("선호 투자 성향", ["🔥 초공격형 (동전주·엽전주·거래량 폭발 모멘텀)", "⚡ 공격형 (급등 테마·단기 스윙)", "🛡️ 안정형 (우량주·분할매수)"])
        sector = st.text_input("관심 분야 (선택)", value="미장 동전주 급등주")
        run_reco = st.form_submit_button("🚀 실시간 시세 검증 + 종목 3선 뽑기", type="primary", use_container_width=True)

    if run_reco:
        with st.spinner("야후 파이낸스 실시간 급등·거래량 상위 실존 종목 조회 중..."):
            is_penny = ("동전" in style) or ("동전" in sector)
            live_pool = fetch_live_movers(penny_only=is_penny)
            today = datetime.now().strftime("%Y-%m-%d")
            ptxt = json.dumps(st.session_state.portfolio, ensure_ascii=False) if st.session_state.portfolio else "없음"
            pool_txt = json.dumps(live_pool, ensure_ascii=False) if live_pool else "직접 검색 필요"
            rule_txt = (
                f"반드시 아래 [야후 파이낸스 실시간 검증 완료 종목] 목록에 있는 티커 중에서만 3개를 선택하세요. 목록에 없는 티커는 절대 창작하지 마세요.\n[실시간 검증 목록]: {pool_txt}"
                if live_pool
                else "구글 검색으로 현재 나스닥/뉴욕증시에 실제 상장되어 거래 중인 티커 6개를 찾은 뒤 가장 거래량이 많은 3개만 고르세요. 없는 티커는 절대 쓰지 마세요."
            )
            q = (
                f"기준일: {today}. 실전 모멘텀 퀀트 트레이더로서 한국어로 답변하세요.\n{rule_txt}\n"
                f"보유계좌: {ptxt} / 여윳돈: {cash} / 성향: {style} / 관심: {sector}\n"
                f"1. 내 계좌 진단 및 여윳돈 배분 전략\n"
                f"2. 검증된 실존 종목 3선 (정확한 티커, 현재가, 등락률, 핵심 촉매, 목표가·손절가)\n"
                f"3. 선택한 3종목의 3대 독소 리스크(유상증자·희석, 나스닥 $1 상폐경고, 액면병합) 마크다운 요약표\n"
                f'마지막 줄에 선택한 3종목만 <WATCH_JSON>[{{"ticker":"티커","name":"종목명","target":0.0,"stop":0.0}}]</WATCH_JSON> 형식으로 출력하세요.'
            )
            raw_res = ask_ai(q)
            m = re.search(r"<WATCH_JSON>(.*?)</WATCH_JSON>", raw_res, re.S)
            st.session_state.ai_out = re.sub(r"<WATCH_JSON>.*?</WATCH_JSON>", "", raw_res, flags=re.S).strip()
            verified_rw = []
            if m:
                try:
                    for item in json.loads(m.group(1).strip()):
                        rtk = str(item.get("ticker", "")).strip().upper()
                        cp = get_price(rtk)
                        if rtk and cp > 0:
                            item["ticker"] = rtk
                            item["live_price"] = round(cp, 4)
                            verified_rw.append(item)
                except Exception:
                    pass
            st.session_state.rec_watches = verified_rw

    if st.session_state.ai_out:
        st.markdown(st.session_state.ai_out)
        if st.session_state.rec_watches:
            st.info("👇 야후 파이낸스 현재가 검증이 끝난 종목입니다. 누르면 감시목록에 바로 등록됩니다.")
            for idx, rw in enumerate(st.session_state.rec_watches):
                rtk = rw["ticker"]
                rnm = str(rw.get("name", rtk)).strip()
                cp = rw["live_price"]
                rtg = round(float(rw.get("target") or cp * 1.15), 4)
                rsp = round(float(rw.get("stop") or cp * 0.90), 4)
                if st.button(f"➕ {rnm}({rtk}) [현재 {cp:.4f}] 감시 추가 (목표 {rtg} / 손절 {rsp})", key=f"add_rw_{idx}_{rtk}", use_container_width=True):
                    w_cur, w_s, w_e = load_gh(WATCH_FILE)
                    if w_e:
                        st.error(w_e)
                    else:
                        nl = [x for x in w_cur if x.get("ticker") != rtk]
                        nl.append({"ticker": rtk, "name": rnm, "target": rtg, "stop": rsp})
                        ok, msg = save_gh(WATCH_FILE, nl, w_s, f"Add AI watch {rtk}")
                        if ok:
                            st.success(f"✅ {rnm}({rtk}) 감시목록 등록 완료!")
                        else:
                            st.error(msg)

    st.divider()
    st.subheader("🔍 개별 종목 3대 독소 리스크 실전 진단")
    with st.form("f_risk"):
        st_tk = st.text_input("진단할 티커 또는 한국 6자리 코드", placeholder="예: OMH, JEM, ELPW")
        run_risk = st.form_submit_button("📊 공시·상폐·병합 리스크 표 출력", use_container_width=True)

    if run_risk:
        if not st_tk.strip():
            st.warning("종목 티커를 먼저 입력해 주세요.")
        else:
            tk_u, _ = resolve_ticker(st_tk)
            cp_chk = get_price(tk_u)
            if cp_chk <= 0:
                st.error(f"⚠️ `{tk_u}`는 야후 파이낸스에서 시세가 조회되지 않는 티커(상장폐지 또는 오타)입니다.")
            else:
                with st.spinner(f"{tk_u} (현재가 {cp_chk:.4f}) 공시·상폐·병합 이력 검색 중..."):
                    st.session_state.risk_out = ask_ai(
                        f"실존 상장 종목 {tk_u} (현재가 {cp_chk:.4f})에 대해 구글 검색으로 최신 공시와 뉴스를 조회하여 1.유상증자·워런트 희석 이력 2.나스닥 $1.00 미만 상폐경고 여부 3.액면병합(Reverse Split) 이력을 구체적 날짜·수치와 함께 한국어로 분석하고 마지막에 마크다운 표(|종목|희석위험|상폐경고|액면병합|종합등급|)로 요약하세요."
                    )

    if st.session_state.risk_out:
        st.markdown(st.session_state.risk_out)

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
