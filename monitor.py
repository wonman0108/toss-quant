import os
import time
import urllib.request
import yfinance as yf

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
TEST_MODE = os.environ.get("TEST_MODE", "") == "true"

# 감시할 종목: ("티커", "종목명", 목표가_이상, 손절가_이하)
WATCH_LIST = [
    ("OMH", "오마이홈", None, None),
    ("JEM", "707케이멘", None, None),
    ("ELPW", "이룽파워", None, None),
]

def send_push(message):
    if not NTFY_TOPIC:
        return
    try:
        req = urllib.request.Request(
            f"https://ntfy.sh/{NTFY_TOPIC}",
            data=message.encode("utf-8"),
            headers={"Title": "Toss Quant Alert", "Priority": "high"},
        )
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass

def check_stock(ticker):
    t = ticker.strip().upper()
    cands = [f"{t}.KS", f"{t}.KQ"] if (t.isdigit() and len(t) == 6) else [t]
    for c in cands:
        try:
            h = yf.Ticker(c).history(period="1mo", timeout=8)
            if not h.empty:
                cl, vl = h["Close"], h["Volume"]
                cp = float(cl.iloc[-1])
                pp = float(cl.iloc[-2]) if len(cl) >= 2 else cp
                pct = ((cp / pp) - 1) * 100 if pp > 0 else 0.0
                cv = float(vl.iloc[-1]) if len(vl) >= 1 else 0.0
                av = float(vl.iloc[:-1].tail(20).mean()) if len(vl) > 1 else cv
                vr = (cv / av) if av > 0 else 1.0
                return cp, pct, vr
        except Exception:
            continue
    return None, 0.0, 0.0

sent_keys = set()
end_time = time.time() + (1 if TEST_MODE else 275)  # 4분 35초 동안 15초마다 감시

while True:
    alerts = []
    for ticker, name, target_p, stop_p in WATCH_LIST:
        cp, pct, vr = check_stock(ticker)
        if cp is None:
            continue

        reasons = []
        if target_p is not None and cp >= target_p:
            key = f"{ticker}:target"
            if key not in sent_keys:
                sent_keys.add(key)
                reasons.append(f"🎯목표가({target_p}) 도달")

        if stop_p is not None and cp <= stop_p:
            key = f"{ticker}:stop"
            if key not in sent_keys:
                sent_keys.add(key)
                reasons.append(f"🚨손절가({stop_p}) 이탈")

        if abs(pct) >= 5.0:
            step = int(abs(pct) // 5) * 5
            key = f"{ticker}:pct:{'+' if pct > 0 else '-'}{step}"
            if key not in sent_keys:
                sent_keys.add(key)
                reasons.append(f"⚡급등락({pct:+.1f}%)")

        if vr >= 2.5:
            v_step = int(vr)
            key = f"{ticker}:vol:{v_step}"
            if key not in sent_keys:
                sent_keys.add(key)
                reasons.append(f"🔥거래량 {vr:.1f}배")

        if reasons or TEST_MODE:
            tag = ", ".join(reasons) if reasons else "5분 백그라운드 실시간 감시 정상"
            alerts.append(f"• {name}({ticker}): {cp:,.4f} ({pct:+.2f}%) | {tag}")

    if alerts:
        send_push("\n".join(alerts))

    if TEST_MODE or time.time() >= end_time:
        break
    time.sleep(15)
