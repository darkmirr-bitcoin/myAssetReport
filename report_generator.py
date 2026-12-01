"""
report_generator.py
------------------------------------------------------------------
웹 대시보드(index.html) 및 일별 마크다운 아카이브(reports/YYYY-MM-DD.md) 생성 전담 모듈.
- 기존 main.py에 혼재하던 액션 보드 HTML 렌더링 로직을 이 모듈로 완전히 분리
- AI 요약·해설 텍스트는 html.escape() 처리해 HTML 태그 깨짐 방지
------------------------------------------------------------------
"""

import html
import os
import re
from typing import Any, Dict, List

import pandas as pd

from config import RELATED_REPORTS, SIGNAL_STYLES


def _make_signal_badge(signal: str) -> str:
    """시그널 문자열에 대응하는 색상 배지 HTML span 태그를 생성한다."""
    color, _ = SIGNAL_STYLES.get(signal, ("#6c757d", 99))
    safe_signal = html.escape(signal)
    return (
        f'<span style="background-color: {color}; color: white; '
        f'padding: 3px 8px; border-radius: 5px; font-weight: bold; '
        f'font-size: 0.85em; margin-right: 6px;">{safe_signal}</span>'
    )


def _format_macro_lines(text: str) -> str:
    """줄바꿈으로 구분된 매크로 텍스트를 색상 하이라이트가 적용된 <li> 목록으로 변환한다."""
    if not text:
        return "<li>데이터 없음</li>"

    lines = [line.strip() for line in text.split("\n") if line.strip()]
    html_items = []

    for line in lines:
        if line.startswith("- "):
            line = line[2:]

        safe_line = html.escape(line)
        # 전일 대비 플러스(+)/마이너스(-) 수치에 상승 빨강 / 하락 파랑 클래스 적용
        safe_line = re.sub(r"(\+[0-9.,]+%?p?)", r'<span class="pos">\1</span>', safe_line)
        safe_line = re.sub(r"(-[0-9.,]+%?p?)", r'<span class="neg">\1</span>', safe_line)
        html_items.append(f"<li>{safe_line}</li>")

    return "\n".join(html_items)


def render_action_board_html(
    signals: List[Dict[str, Any]],
    commentary: Dict[str, Any],
) -> str:
    """
    결정론적 4트랙 시그널과 AI 해설을 조합해 화면 최상단 '핵심 액션 플랜' 내부 HTML을 조립한다.
    우선순위: [전량 매도] -> [차익 실현] -> [분할 익절] -> [매수] -> [주의/관망] 순 정렬.
    """
    action_comments = commentary.get("action_comments", {}) or {}
    portfolio_brief = commentary.get("portfolio_brief", "")

    action_items = [
        s for s in signals
        if s["signal"] not in ("[홀딩]", "[데이터 없음]", "[현금 보유]")
    ]
    holding_items = [s for s in signals if s["signal"] == "[홀딩]"]
    cash_items = [s for s in signals if s["signal"] == "[현금 보유]"]
    error_items = [s for s in signals if s["signal"] == "[데이터 없음]"]

    # config.SIGNAL_STYLES의 우선순위 숫자 기준으로 오름차순 정렬
    action_items.sort(key=lambda x: SIGNAL_STYLES.get(x["signal"], ("#6c757d", 99))[1])

    blocks = []

    if portfolio_brief:
        blocks.append(
            f'<p style="margin-top: 0; margin-bottom: 14px; color: #2c3e50;">'
            f'<strong>🧭 오늘의 총평:</strong> {html.escape(str(portfolio_brief))}</p>'
        )

    if action_items:
        li_tags = []
        for item in action_items:
            ticker = item["ticker"]
            badge = _make_signal_badge(item["signal"])
            reasons_str = " / ".join(item.get("reasons", []))
            metrics = item.get("metrics", {}) or {}
            ai_comment = action_comments.get(ticker, "")
            ret_pct = item.get("return_pct", 0.0)
            ret_cls = "pos" if ret_pct > 0 else "neg" if ret_pct < 0 else ""
            ret_sign = "+" if ret_pct > 0 else ""

            # 종목별 핵심 차트 지표 요약 줄
            metric_line = ""
            if metrics:
                metric_line = (
                    f"<div style='font-size: 0.85em; color: #666; margin-top: 3px;'>"
                    f"종가 {metrics.get('close')} | EMA5 {metrics.get('ema5')} | "
                    f"EMA20 {metrics.get('ema20')} | BB위치 {metrics.get('bb_pct_b')}% | "
                    f"RSI {metrics.get('rsi')} | MACD {metrics.get('macd_hist')}</div>"
                )

            comment_line = ""
            if ai_comment:
                comment_line = (
                    f"<div style='font-size: 0.92em; color: #333; margin-top: 4px;'>"
                    f"💬 {html.escape(str(ai_comment))}</div>"
                )

            li_tags.append(
                f"<li style='margin-bottom: 12px; list-style: none;'>"
                f"{badge}<strong>{html.escape(ticker)}</strong> "
                f"<span style='font-size: 0.85em; color: #888;'>"
                f"({html.escape(item['asset_type'])} · {html.escape(item['strategy'])} · "
                f"<span class='{ret_cls}'>{ret_sign}{ret_pct:.2f}%</span>)</span>"
                f"<div style='font-size: 0.9em; color: #444; margin-top: 3px;'>"
                f"📌 룰 근거: {html.escape(reasons_str)}</div>"
                f"{metric_line}"
                f"{comment_line}"
                f"</li>"
            )

        blocks.append(f"<ul style='padding-left: 0; margin: 0;'>{''.join(li_tags)}</ul>")
    else:
        blocks.append(
            "<p style='margin: 8px 0; color: #2eb82e; font-weight: bold;'>"
            "✅ 오늘 즉각 매매 액션이 필요한 종목이 없습니다. 전 종목 추세 유지 중입니다.</p>"
        )

    if holding_items:
        hold_tickers = ", ".join(html.escape(s["ticker"]) for s in holding_items)
        blocks.append(
            f"<div style='margin-top: 12px; padding-top: 10px; border-top: 1px dashed #ddd; "
            f"font-size: 0.9em; color: #555;'>"
            f"{_make_signal_badge('[홀딩]')} {hold_tickers}</div>"
        )
     if cash_items:
        cash_tickers = ", ".join(html.escape(s["ticker"]) for s in cash_items)
        blocks.append(
            f"<div style='margin-top: 8px; font-size: 0.9em; color: #555;'>"
            f"{_make_signal_badge('[현금 보유]')} {cash_tickers} (대기자금 · 기술적 분석 제외)</div>"
        )   

    if error_items:
        err_tickers = ", ".join(html.escape(s["ticker"]) for s in error_items)
        blocks.append(
            f"<div style='margin-top: 8px; font-size: 0.85em; color: #95a5a6;'>"
            f"⚠️ 시세 조회 실패(수동 확인 필요): {err_tickers}</div>"
        )

    return "\n".join(blocks)


def generate_reports(
    df_today: pd.DataFrame,
    exchange_rate: float,
    macro_data: Dict[str, Any],
    us_date_str: str,
    signals: List[Dict[str, Any]],
    commentary: Dict[str, Any],
) -> None:
    """
    GitHub Pages용 index.html과 일별 아카이브 reports/YYYY-MM-DD.md 파일을 생성한다.
    """
    now = pd.Timestamp.now("Asia/Seoul")
    date_str = us_date_str or now.strftime("%Y-%m-%d")
    time_str = now.strftime("%Y-%m-%d %H:%M:%S")

    # 1) 자산 요약 테이블 HTML 변환
    df_html = df_today.copy()
    for col in ("투자원금(₩)", "평가금액(₩)", "평가손익(₩)", "전일대비 변동폭(₩)"):
        df_html[col] = df_html[col].apply(lambda x: f"₩{int(x):,}")

    df_html["수익률(%)"] = df_html["수익률(%)"].apply(
        lambda x: f"<span class='pos'>+{(float(x) * 100):.2f}%</span>"
        if float(x) > 0
        else f"<span class='neg'>{(float(x) * 100):.2f}%</span>"
        if float(x) < 0
        else "0.00%"
    )
    html_table = df_html.to_html(index=False, classes="asset-table", escape=False)

    # 2) 액션 보드 HTML 조립
    inner_action_html = render_action_board_html(signals, commentary)
    action_board_html = f"""
    <div class="action-board" style="max-width: 1000px; margin: 0 auto 30px auto; background-color: #ffffff; padding: 25px; border-left: 8px solid #ff4d4d; border-radius: 12px; box-shadow: 0 4px 12px rgba(0,0,0,0.08);">
        <h2 style="margin-top: 0; text-align: left; color: #d32f2f; font-size: 1.5em;">🚨 오늘의 핵심 액션 플랜</h2>
        <p style="font-size: 1.0em; color: #555; margin-bottom: 15px;"><strong>4개 전략 트랙 룰 엔진의 확정 시그널입니다.</strong></p>
        <div style="background-color: #fcfcfc; padding: 15px; border-radius: 8px; border: 1px solid #eee; line-height: 1.8;">
            {inner_action_html}
        </div>
    </div>
    """

    # 3) 매크로 대시보드 및 텔레그램 브리핑 카드 HTML 조립
    macro_one_liner = html.escape(str(commentary.get("macro_one_liner", "")))
    telegram_summary = html.escape(
        str(commentary.get("telegram_summary") or macro_data.get("telegram", "브리핑 데이터 없음"))
    )

    macro_html = f"""
    <div class="macro-dashboard">
        <h3>🌍 글로벌 매크로 지표</h3>
        <div class="macro-cards">
            <div class="macro-card">
                <h4>📈 주요 시장 지수</h4>
                <ul>{_format_macro_lines(macro_data.get("indices", ""))}</ul>
            </div>
            <div class="macro-card">
                <h4>🏦 국채 금리</h4>
                <ul>{_format_macro_lines(macro_data.get("yields", ""))}</ul>
            </div>
            <div class="macro-card">
                <h4>🧭 시장 심리</h4>
                <ul>{_format_macro_lines(macro_data.get("fng_text", ""))}</ul>
                <div class="ai-summary-line"><strong style="color:#d35400;">{macro_one_liner}</strong></div>
            </div>
        </div>

        <div class="telegram-board" style="background-color: #f8f9fa; padding: 15px; border-left: 5px solid #0088cc; margin-top: 20px; border-radius: 5px; box-shadow: 0 2px 4px rgba(0,0,0,0.05);">
            <h4 style="color: #0088cc; margin-top: 0; font-size: 1.1em;">📱 글로벌 주요 뉴스정리 (AI 요약)</h4>
            <p style="white-space: pre-line; margin-bottom: 0; font-size: 0.95em; color: #444;">{telegram_summary}</p>
        </div>
    </div>
    """

    # 4) 연관 리포트 링크 카드 생성
    link_cards_html = "\n".join(
        f'<a href="{html.escape(link["url"])}" target="_blank" class="link-card">'
        f'<span class="icon">{link["icon"]}</span><span class="text">{html.escape(link["text"])}</span></a>'
        for link in RELATED_REPORTS
    )

    # 5) 최종 index.html 저장
    html_content = f"""<!DOCTYPE html>
<html lang="ko">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>일일 자산 리포트 ({html.escape(date_str)})</title>
    <link rel="stylesheet" href="style.css">
</head>
<body>
    <h2>📊 일일 자산 리포트</h2>
    <div class="summary-header">
        <p>🕒 <strong>업데이트:</strong> {time_str} (KST) / 미국 기준일: {html.escape(date_str)}</p>
        <p>💵 <strong>적용 환율:</strong> 1달러 = <strong>{exchange_rate:,.2f}원</strong></p>
    </div>

    {action_board_html}
    {macro_html}

    <h3 style="text-align: center; color: #2c3e50; margin-top: 40px;">💰 내 자산 현황</h3>
    {html_table}

    <div class="report-links">
        <h3>🔗 연관 시황 리포트 바로가기</h3>
        <div class="link-cards">
            {link_cards_html}
        </div>
    </div>
</body>
</html>
"""
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html_content)

    # 6) 일별 마크다운 아카이브 저장
    os.makedirs("reports", exist_ok=True)
    df_md = df_today.copy()
    df_md["수익률(%)"] = (df_md["수익률(%)"] * 100).round(2).astype(str) + "%"
    md_content = f"# 📅 자산 기록 ({date_str})\n\n" + df_md.to_markdown(index=False)

    with open(f"reports/{date_str}.md", "w", encoding="utf-8") as f:
        f.write(md_content)

    print(f"✅ 웹/마크다운 리포트 생성 완료 (index.html, reports/{date_str}.md)")
