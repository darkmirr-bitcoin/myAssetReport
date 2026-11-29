"""
telegram_bot.py
------------------------------------------------------------------
아침 자산 리포트 및 긴급 매매 시그널을 텔레그램 봇으로 전송하는 모듈.
- 기존 Markdown 파서 대신 HTML 모드 + html.escape()를 사용해 특수문자(_, *, [])로 인한
  전송 실패(400 Bad Request)를 원천 방지한다.
- 텔레그램 단일 메시지 길이 상한(4,096자) 초과 시 안전하게 말줄임 처리한다.
------------------------------------------------------------------
"""

import html
import os
from typing import Any, Dict, List

import pandas as pd
import requests

from config import MY_REPORT_URL, SIGNAL_STYLES, URGENT_SIGNALS

TELEGRAM_MAX_LEN = 3900  # 4096자 제한 대비 여유 버퍼


def send_telegram_message(
    df_today: pd.DataFrame,
    exchange_rate: float,
    signals: List[Dict[str, Any]],
    commentary: Dict[str, Any],
    us_date_str: str,
) -> None:
    """
    총자산 요약, 4트랙 긴급 액션 시그널, 글로벌 뉴스 요약을 조합해 텔레그램으로 발송한다.
    """
    token = os.environ.get("TELEGRAM_TOKEN")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID")

    if not token or not chat_id:
        print("⚠️ TELEGRAM_TOKEN 또는 TELEGRAM_CHAT_ID가 없어 알림 발송을 생략합니다.")
        return

    print("📱 텔레그램 통합 리포트 발송 중...")

    # 1) 총 자산 행 추출
    total_rows = df_today[df_today["자산군"] == "총 자산"]
    if total_rows.empty:
        print("❌ df_today에 '총 자산' 행이 없어 텔레그램 발송을 중단합니다.")
        return

    total_row = total_rows.iloc[0]
    total_eval = float(total_row["평가금액(₩)"])
    total_profit = float(total_row["평가손익(₩)"])
    total_rate = float(total_row["수익률(%)"]) * 100.0
    daily_diff = float(total_row["전일대비 변동폭(₩)"])

    profit_icon = "🔴" if total_profit > 0 else "🔵" if total_profit < 0 else "⚪"
    diff_icon = "📈" if daily_diff > 0 else "📉" if daily_diff < 0 else "➖"
    diff_sign = "+" if daily_diff > 0 else ""

    lines = [
        f"📊 <b>일일 자산 리포트 ({html.escape(us_date_str)})</b>",
        "",
        f"💵 환율: {exchange_rate:,.2f}원",
        f"💰 총 자산: <b>{total_eval:,.0f}원</b>",
        f"{profit_icon} 총 손익: {total_profit:+,.0f}원 ({total_rate:+.2f}%)",
        f"{diff_icon} 전일 대비: {diff_sign}{daily_diff:,.0f}원",
        "",
    ]

    # 2) 긴급 액션 시그널 섹션 (전량 매도 / 차익 실현 / 분할 익절 / 매수)
    urgent_items = [s for s in signals if s["signal"] in URGENT_SIGNALS]
    warn_items = [s for s in signals if s["signal"] == "[주의/관망]"]
    urgent_items.sort(key=lambda x: SIGNAL_STYLES.get(x["signal"], ("#6c757d", 99))[1])

    action_comments = commentary.get("action_comments", {}) or {}

    lines.append("🚨 <b>오늘의 매매 액션</b>")
    if urgent_items:
        for item in urgent_items:
            ticker = item["ticker"]
            sig_tag = html.escape(item["signal"])
            strat = html.escape(item["strategy"])
            reason = html.escape(" / ".join(item.get("reasons", [])))
            ai_tip = action_comments.get(ticker, "")

            lines.append(f"• <b>{sig_tag} {html.escape(ticker)}</b> ({strat})")
            lines.append(f"  └ {reason}")
            if ai_tip:
                lines.append(f"  └ 💬 {html.escape(str(ai_tip))}")
    else:
        lines.append("• ✅ 즉각 매매 액션 없음 (전 종목 추세 유지)")

    if warn_items:
        warn_names = ", ".join(html.escape(s["ticker"]) for s in warn_items)
        lines.append(f"• 👀 주의/관망({len(warn_items)}): {warn_names}")

    # 3) 매크로 한 줄 진단 및 글로벌 뉴스정리 요약
    macro_one_liner = str(commentary.get("macro_one_liner", "")).strip()
    telegram_summary = str(commentary.get("telegram_summary", "")).strip()

    if macro_one_liner:
        lines.extend(["", f"🧭 <b>시장 진단</b>", html.escape(macro_one_liner)])

    if telegram_summary:
        lines.extend(["", "📰 <b>글로벌 주요 뉴스 요약</b>", html.escape(telegram_summary)])

    lines.extend(["", f'🌐 <a href="{html.escape(MY_REPORT_URL)}">상세 웹 리포트 열기</a>'])

    msg = "\n".join(lines)
    if len(msg) > TELEGRAM_MAX_LEN:
        msg = msg[:TELEGRAM_MAX_LEN] + "\n...\n(이하 상세 웹 리포트 참조)"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": msg,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    try:
        response = requests.post(url, json=payload, timeout=10)
        response.raise_for_status()
        print("✅ 텔레그램 통합 메시지 발송 완료!")
    except Exception as e:
        print(f"❌ 텔레그램 발송 실패: {e}")
