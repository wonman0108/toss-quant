import os
import json
import time
import urllib.request
import yfinance as yf

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
TEST_MODE = os.environ.get("TEST_MODE", "false").lower() == "true"

DEFAULT_WATCH_LIST = [
    {"ticker": "OMH", "name": "오마이홈", "target": 0.0, "stop": 0.0},
    {"ticker": "JEM", "name": "제이이엠", "target": 0.0, "stop": 0.0},
    {"ticker": "ELPW", "name": "이엘피더블유", "target": 0.0, "stop": 0.0},
]


def load_watchlist():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    json_path = os.path.join(base_dir, "watchlist.json")
    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list) and len(data) > 0:
                    return data
        except Exception as e:
            print(f"watchlist.json 로드 오류: {e}")
    return DEFAULT_WATCH_LIST


def send_ntfy(message: str):
    if not NTFY_TOPIC:
        print("NTFY_TOPIC 시크릿이 설정되지 않았습니다.")
        return
    url = f"https://ntfy.sh/{NTFY_TOPIC}"
    req = urllib.request.Request(
        url,
        data=message.encode("utf-8"),
        headers={
            "Title": "Toss Quant Alert",
            "Priority": "high",
            "Tags": "chart_with_upwards_trend",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"ntfy 발송 완료 ({resp.status})")
    except Exception as e:
        print(f"ntfy 발송 실패: {e}")


def check_market(watch_list, sent_alerts, is_first_test=False):
    alerts = []
    test_lines = []

    for item in watch_list:
        ticker = item.get("ticker", "").strip().upper()
        name = item.get("name", ticker).strip()
        target = float(item.get("target", 0.0) or 0.0)
        stop = float(item.get("stop", 0.0) or 0.0)

        if not ticker:
            continue

        try:
            tk = yf.Ticker(ticker)
            hist_daily = tk.history(period="25d", interval="1d")
            if hist_daily.empty or len(hist_daily) < 2:
                continue

            prev_close = float(hist_daily["Close"].iloc[-2])
            avg_vol_20 = float(hist_daily["Volume"].iloc[:-1].tail(20).mean())

            hist_1m = tk.history(period="1d", interval="1m")
            if not hist_1m.empty:
                curr_price = float(hist_1m["Close"].iloc[-1])
                curr_vol = float(hist_daily["Volume"].iloc[-1])
            else:
                curr_price = float(hist_daily["Close"].iloc[-1])
                curr_vol = float(hist_daily["Volume"].iloc[-1])

            change_pct = ((curr_price - prev_close) / prev_close) * 100 if prev_close > 0 else 0.0
            vol_ratio = (curr_vol / avg_vol_20) if avg_vol_20 > 0 else 0.0

            if is_first_test:
                test_lines.append(f"• {name}({ticker}): {curr_price:.4f} ({change_pct:+.2f}%)")

            # 1. 목표가 도달
            if target > 0 and curr_price >= target and (ticker, "target") not in sent_alerts:
                alerts.append(f"• {name}({ticker}): {curr_price:.4f} | 🎯 목표가({target:.4f}) 도달!")
                sent_alerts.add((ticker, "target"))

            # 2. 손절가 이탈
            if stop > 0 and curr_price <= stop and (ticker, "stop") not in sent_alerts:
                alerts.append(f"• {name}({ticker}): {curr_price:.4f} | 🚨 손절가({stop:.4f}) 이탈!")
                sent_alerts.add((ticker, "stop"))

            # 3. 일간 등락률 ±5% 이상
            if abs(change_pct) >= 5.0 and (ticker, "pct") not in sent_alerts:
                alerts.append(
                    f"• {name}({ticker}): {curr_price:.4f} ({change_pct:+.2f}%) | ⚡급등락({change_pct:+.1f}%)"
                )
                sent_alerts.add((ticker, "pct"))

            # 4. 거래량 20일 평균 대비 2.5배 이상
            if vol_ratio >= 2.5 and (ticker, "vol") not in sent_alerts:
                alerts.append(
                    f"• {name}({ticker}): {curr_price:.4f} ({change_pct:+.2f}%) | 🔥거래량 {vol_ratio:.1f}배"
                )
                sent_alerts.add((ticker, "vol"))

        except Exception as e:
            print(f"{ticker} 조회 오류: {e}")

    if alerts:
        send_ntfy("\n".join(alerts))
    elif is_first_test and test_lines:
        send_ntfy("✅ [테스트 정상 작동]\n" + "\n".join(test_lines))


def main():
    watch_list = load_watchlist()
    sent_alerts = set()
    start_ts = time.time()
    loop_count = 0

    # 5분 주기 내 약 4분간 15초 간격 연속 감시
    while time.time() - start_ts < 240:
        is_first_test = TEST_MODE and loop_count == 0
        check_market(watch_list, sent_alerts, is_first_test=is_first_test)
        loop_count += 1
        time.sleep(15)


if __name__ == "__main__":
    main()
