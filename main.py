"""
main.py
------------------------------------------------------------------
myAssetReport 시즌2 전체 배치 파이프라인의 유일한 진입점(Orchestrator).

[실행 순서]
1. 타임존(KST / NY) 및 구글 시트·환율 초기화
2. 글로벌 매크로 지표 및 텔레그램 '글로벌 주요 뉴스정리' 수집 (market_data)
3. 해외주식 / COIN / 개인연금 탭 1회 시세 조회 -> 시트 갱신 + 4트랙 시그널 판정 (quant_engine)
4. History 탭 스냅샷 누적 및 Today 탭 원화 환산 요약 업데이트 (google_sheet)
5. Gemini AI 1회 통합 호출: 매크로 한 줄 진단 + 뉴스 3줄 요약 + 실행 해설 (ai_service)
6. 웹 대시보드(index.html) 및 일별 마크다운(reports/*.md) 생성 (report_generator)
7. 텔레그램 통합 리포트 발송 (telegram_bot)
------------------------------------------------------------------
"""

from datetime import datetime
from typing import Optional

import pandas as pd
import pytz

from ai_service import generate_daily_ai_analysis
from config import (
    SHEET_COIN,
    SHEET_PENSION,
    SHEET_TODAY,
    SHEET_US_STOCK,
    SPREADSHEET_ID,
    TZ_KST,
    TZ_NY,
    URGENT_SIGNALS,
)
from google_sheet import GoogleSheetManager
from market_data import (
    check_market_open,
    fetch_telegram_macro,
    get_exchange_rate,
    get_fear_and_greed,
    get_market_indices,
    get_treasury_yields,
)
from quant_engine import process_asset_sheet_and_scan
from report_generator import generate_reports
from telegram_bot import send_telegram_message


def _calc_daily_diff(
    prev_today_df: Optional[pd.DataFrame],
    current_val: float,
    asset_label: str,
) -> float:
    """직전 Today 탭의 평가금액(₩)과 오늘 평가금액의 차이를 안전하게 계산한다."""
    if prev_today_df is None or prev_today_df.empty:
        return 0.0
    try:
        matched = prev_today_df[prev_today_df["자산군"] == asset_label]
        if not matched.empty:
            raw_str = str(matched.iloc[0]["평가금액(₩)"]).replace(",", "").replace("₩", "").strip()
            return float(current_val - float(raw_str))
    except Exception:
        pass
    return 0.0


def main() -> None:
    # -------------------------------------------------
    # 1. 기준 시각, 환율, 구글 시트 클라이언트 초기화
    # -------------------------------------------------
    now_kst_str = datetime.now(pytz.timezone(TZ_KST)).strftime("%Y-%m-%d %H:%M:%S")
    us_date_str = datetime.now(pytz.timezone(TZ_NY)).strftime("%Y-%m-%d")

    exchange_rate = get_exchange_rate()
    sheet_manager = GoogleSheetManager(SPREADSHEET_ID)

    print(f"🚀 시즌2 자산 리포트 파이프라인 시작 (US: {us_date_str} / KST: {now_kst_str})")
    print(f"💵 적용 환율: 1달러 = {exchange_rate:,.2f}원")

    # -------------------------------------------------
    # 2. 매크로 지표 및 텔레그램 뉴스정리 수집
    # -------------------------------------------------
    indices_text = get_market_indices()
    yields_text = get_treasury_yields()
    fng_data = get_fear_and_greed()  # {"text", "score", "pc_ratio", "hy_spread"}
    fng_score = int(fng_data["score"])
    telegram_raw = fetch_telegram_macro()

    macro_data = {
        "indices": indices_text,
        "yields": yields_text,
        "fng_text": fng_data["text"],
        "fng_score": fng_score,
        "telegram": telegram_raw,
    }

    # -------------------------------------------------
    # 3. 각 자산 탭 업데이트 + 4트랙 결정론적 퀀트 스캔 (종목당 API 1회)
    # -------------------------------------------------
    is_us_open = check_market_open("해외주식")
    is_kr_open = check_market_open("연금저축")

    df_us, ws_us = sheet_manager.get_sheet_data(SHEET_US_STOCK)
    df_us, us_inv_usd, us_eval_usd, sig_us = process_asset_sheet_and_scan(
        df_us, category="해외주식", is_usd=True, is_open=is_us_open, fng_score=fng_score
    )
    if ws_us:
        sheet_manager.update_sheet(ws_us, df_us)

    df_coin, ws_coin = sheet_manager.get_sheet_data(SHEET_COIN)
    df_coin, coin_inv_krw, coin_eval_krw, sig_coin = process_asset_sheet_and_scan(
        df_coin, category="코인", is_usd=False, is_open=True, fng_score=fng_score
    )
    if ws_coin:
        sheet_manager.update_sheet(ws_coin, df_coin)

    df_pen, ws_pen = sheet_manager.get_sheet_data(SHEET_PENSION)
    df_pen, pen_inv_krw, pen_eval_krw, sig_pen = process_asset_sheet_and_scan(
        df_pen, category="연금저축", is_usd=False, is_open=is_kr_open, fng_score=fng_score
    )
    if ws_pen:
        sheet_manager.update_sheet(ws_pen, df_pen)

    all_signals = sig_us + sig_coin + sig_pen
    urgent_cnt = sum(1 for s in all_signals if s["signal"] in URGENT_SIGNALS)
    print(f"📐 퀀트 스캔 완료: 총 {len(all_signals)}종목 중 긴급 액션 {urgent_cnt}건")

    # -------------------------------------------------
    # 4. History 탭 스냅샷 누적 적재
    # -------------------------------------------------
    history_cols = ["기록일자", "티커", "현재가", "수량", "수익률"]
    history_frames = []
    for df in (df_us, df_coin, df_pen):
        if df is not None and not df.empty:
            snap = df.copy()
            snap["기록일자"] = now_kst_str
            # 시트 컬럼 순서와 일관되게 5개 스냅샷 컬럼만 추출
            history_frames.append(snap[[c for c in history_cols if c in snap.columns]])

    if history_frames:
        df_history_append = pd.concat(history_frames, ignore_index=True)
        sheet_manager.append_rows_to_history(df_history_append)

    # -------------------------------------------------
    # 5. Today 탭 원화 환산 요약 계산 및 덮어쓰기
    # -------------------------------------------------
    us_inv_krw = float(us_inv_usd * exchange_rate)
    us_eval_krw = float(us_eval_usd * exchange_rate)
    total_inv_krw = float(us_inv_krw + coin_inv_krw + pen_inv_krw)
    total_eval_krw = float(us_eval_krw + coin_eval_krw + pen_eval_krw)

    # 덮어쓰기 직전의 Today 탭을 읽어 전일 대비 변동폭 산출
    prev_today_df = sheet_manager.get_previous_today_summary()

    diff_us = _calc_daily_diff(prev_today_df, us_eval_krw, "해외주식 (USD 변환)")
    diff_coin = _calc_daily_diff(prev_today_df, coin_eval_krw, "COIN")
    diff_pen = _calc_daily_diff(prev_today_df, pen_eval_krw, "개인연금")
    diff_total = _calc_daily_diff(prev_today_df, total_eval_krw, "총 자산")

    df_today = pd.DataFrame(
        {
            "자산군": ["해외주식 (USD 변환)", "COIN", "개인연금", "총 자산"],
            "투자원금(₩)": [int(us_inv_krw), int(coin_inv_krw), int(pen_inv_krw), int(total_inv_krw)],
            "평가금액(₩)": [int(us_eval_krw), int(coin_eval_krw), int(pen_eval_krw), int(total_eval_krw)],
            "평가손익(₩)": [
                int(us_eval_krw - us_inv_krw),
                int(coin_eval_krw - coin_inv_krw),
                int(pen_eval_krw - pen_inv_krw),
                int(total_eval_krw - total_inv_krw),
            ],
            "수익률(%)": [
                float((us_eval_krw - us_inv_krw) / us_inv_krw) if us_inv_krw > 0 else 0.0,
                float((coin_eval_krw - coin_inv_krw) / coin_inv_krw) if coin_inv_krw > 0 else 0.0,
                float((pen_eval_krw - pen_inv_krw) / pen_inv_krw) if pen_inv_krw > 0 else 0.0,
                float((total_eval_krw - total_inv_krw) / total_inv_krw) if total_inv_krw > 0 else 0.0,
            ],
            "전일대비 변동폭(₩)": [int(diff_us), int(diff_coin), int(diff_pen), int(diff_total)],
        }
    )

    _, ws_today = sheet_manager.get_sheet_data(SHEET_TODAY)
    if ws_today:
        sheet_manager.update_sheet(ws_today, df_today)
        print("✅ Today 탭 업데이트 완료!")

    # -------------------------------------------------
    # 6. Gemini AI 1회 통합 호출 (매크로 1줄 진단 + 뉴스 요약 + 실행 해설)
    # -------------------------------------------------
    print("🧠 Gemini AI 통합 분석 생성 중...")
    commentary = generate_daily_ai_analysis(
        indices_text=indices_text,
        yields_text=yields_text,
        fng_data=fng_data,
        telegram_raw=telegram_raw,
        signals=all_signals,
        us_date_str=us_date_str,
    )

    # -------------------------------------------------
    # 7. HTML/마크다운 리포트 생성 및 텔레그램 알림 발송
    # -------------------------------------------------
    generate_reports(
        df_today=df_today,
        exchange_rate=exchange_rate,
        macro_data=macro_data,
        us_date_str=us_date_str,
        signals=all_signals,
        commentary=commentary,
    )

    send_telegram_message(
        df_today=df_today,
        exchange_rate=exchange_rate,
        signals=all_signals,
        commentary=commentary,
        us_date_str=us_date_str,
    )

    print("🎯 시즌2 파이프라인 전체 정상 종료!")


if __name__ == "__main__":
    main()
