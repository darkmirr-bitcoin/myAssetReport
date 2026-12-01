"""
quant_engine.py
------------------------------------------------------------------
포트폴리오 시트 정제, 순수 pandas 기술적 지표 계산, 4개 전략 트랙 기반
결정론적 매매 시그널 판정을 단일 패스(Single-Pass)로 처리하는 핵심 엔진.

[4개 전략 트랙 규칙 요약]
1. 장기       : 단기 노이즈 무시, 항상 [홀딩] (시세 API 호출 최소화)
2. 헷징       : BB 상단 돌파 OR RSI 70+ -> [차익 실현], 그 외 [주의/관망]
3. 추세단기   : (EMA20 이탈 AND MACD < 0) -> [전량 매도]
                (BB 상단 돌파 OR RSI 75+) -> [분할 익절]
                (EMA5 이탈 OR MACD 신규 데드크로스 OR EMA20 단독 하회) -> [주의/관망]
                ※ [매수] 분기 없음 (추세 붕괴 알트코인·고베타주 물타기 원천 차단)
4. 역발상우량 : (공포탐욕 <= 30 AND (BB 하단 이탈 OR RSI <= 30)) -> [매수]
                (BB 상단 돌파 OR RSI 75+) -> [분할 익절]
                (EMA20 이탈 AND MACD < 0) -> [주의/관망] (공포지수 30 전 추격 매수 금지)
------------------------------------------------------------------
"""

from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from config import (
    DEFAULT_CASH_TICKERS,
    DEFAULT_CONTRARIAN_TICKERS,
    DEFAULT_HEDGING_TICKERS,
    DEFAULT_LONG_TERM_TICKERS,
    FNG_BUY_THRESHOLD,
    HEDGE_RSI_OVERBOUGHT,
    MIN_CANDLES_FOR_INDICATORS,
    RSI_OVERBOUGHT,
    RSI_OVERSOLD,
    VALID_STRATEGIES,
)
from market_data import fetch_ohlcv, normalize_ticker


@dataclass
class AssetSignal:
    """종목별 결정론적 판정 결과를 구조화해 모듈 간에 전달하는 데이터 객체."""

    ticker: str
    asset_type: str        # '해외주식', '코인', '연금저축'
    strategy: str          # '장기', '추세단기', '역발상우량', '헷징'
    signal: str            # '[전량 매도]', '[차익 실현]', '[분할 익절]', '[매수]', '[주의/관망]', '[홀딩]', '[데이터 없음]'
    reasons: List[str]     # 기계적으로 발동된 룰 사유 목록
    return_pct: float      # 현재 평가수익률(%, 예: 12.34)
    metrics: Dict[str, Any]


# =====================================================================
# 1. 숫자 반올림 및 전략 트랙 해석 헬퍼
# =====================================================================
def _smart_round(val: float, is_usd: bool) -> float:
    """
    통화 및 가격대에 맞춰 소수점 자릿수를 동적으로 반올림한다.
    - USD 자산: 1달러 미만 초저가 종목은 소수점 4자리, 일반 종목은 2자리
    - KRW 자산: 100원 미만 저가 코인은 소수점 2자리, 일반 자산은 정수 반올림
    """
    if pd.isna(val):
        return 0.0
    if is_usd:
        return round(float(val), 4) if abs(val) < 1.0 else round(float(val), 2)
    return round(float(val), 2) if abs(val) < 100.0 else round(float(val), 0)


def resolve_strategy(
    ticker: str,
    asset_type: str,
    sheet_strategy: Optional[str] = None,
) -> str:
    """
    종목의 전략 트랙을 확정한다.
    1순위: 구글 시트의 '전략' 컬럼에 직접 기재된 값 ('장기'/'추세단기'/'역발상우량'/'헷징')
    2순위: config.py에 정의된 자산군 및 대표 티커 기본 매핑
    """
    if sheet_strategy is not None and pd.notna(sheet_strategy):
        raw = str(sheet_strategy).strip()
        if raw in VALID_STRATEGIES:
            return raw
        # 구버전 시트에 '단기'라고 남아있을 경우 보수적으로 '추세단기'로 취급
        if raw == "단기":
            return "추세단기"

    clean = normalize_ticker(ticker)
    if clean in DEFAULT_CASH_TICKERS:
        return "현금"
    if asset_type == "연금저축" or clean in DEFAULT_LONG_TERM_TICKERS:
        return "장기"
    if clean in DEFAULT_HEDGING_TICKERS:
        return "헷징"
    if clean in DEFAULT_CONTRARIAN_TICKERS:
        return "역발상우량"

    # 알트코인(SOL, SUI, STX 등) 및 고베타 개별주(MSTR, COIN 등)는 기본 '추세단기'
    return "추세단기"


# =====================================================================
# 2. 순수 pandas 기반 기술적 지표 계산 (시트 기록용 + 시그널 판정용 통합)
# =====================================================================
def calculate_indicators(
    df: pd.DataFrame,
    is_usd: bool = False,
    use_prev_closed: bool = False,
) -> Dict[str, Any]:
    """
    OHLCV DataFrame(['Close', 'Volume'])에서 모든 기술적 지표를 순수 pandas로 계산한다.
    - pandas_ta 의존성을 제거해 Python/NumPy 버전 충돌 위험을 원천 차단한다.
    - use_prev_closed=True(코인)일 경우 미완성 당일봉 휩소를 막기 위해 직전 마감봉(-2) 기준으로 지표를 추출한다.
    """
    close = df["Close"].astype(float)
    volume = df["Volume"].astype(float)

    # 1) 지수이동평균선 (EMA 5, 20, 50, 100)
    ema5 = close.ewm(span=5, adjust=False).mean()
    ema20 = close.ewm(span=20, adjust=False).mean()
    ema50 = close.ewm(span=50, adjust=False).mean() if len(close) >= 50 else None
    ema100 = close.ewm(span=100, adjust=False).mean() if len(close) >= 100 else None

    # 2) 볼린저 밴드 (20일 단순이동평균, 표준편차 2배, 모표준편차 ddof=0)
    sma20 = close.rolling(window=20).mean()
    std20 = close.rolling(window=20).std(ddof=0)
    bb_upper = sma20 + (2.0 * std20)
    bb_lower = sma20 - (2.0 * std20)
    bb_width = (bb_upper - bb_lower).replace(0, pd.NA)
    # %B: 현재가가 밴드 하단(0%)과 상단(100%) 사이 어디에 위치하는지 나타내는 백분율
    bb_pct_b = ((close - bb_lower) / bb_width) * 100.0

    # 3) MACD (12, 26, 9)
    ema12 = close.ewm(span=12, adjust=False).mean()
    ema26 = close.ewm(span=26, adjust=False).mean()
    macd_line = ema12 - ema26
    macd_signal = macd_line.ewm(span=9, adjust=False).mean()
    macd_hist = macd_line - macd_signal

    # 4) RSI (14일, Wilder 지수평활 방식 — TradingView/증권사 차트 표준과 동일)
    delta = close.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / 14.0, adjust=False).mean()
    rs = gain / loss.replace(0, pd.NA)
    rsi = 100.0 - (100.0 / (1.0 + rs))

    # 5) OBV (누적 거래량 지표) 및 5일 OBV 이동평균 돌파 여부
    price_diff = close.diff().fillna(0.0)
    direction = price_diff.apply(lambda x: 1.0 if x > 0 else (-1.0 if x < 0 else 0.0))
    obv = (direction * volume).cumsum()
    obv_sma5 = obv.rolling(window=5).mean()

    # 6) 거래량 강도 (20일 평균 거래량 대비 %)
    vol_ma20 = volume.rolling(window=20).mean().replace(0, pd.NA)
    vol_ratio = (volume / vol_ma20) * 100.0

    # 기준 봉 인덱스 선택 (코인은 직전 마감봉 -2, 주식은 최신 마감봉 -1)
    idx = -2 if (use_prev_closed and len(df) >= 2) else -1
    prev_idx = idx - 1

    c_val = float(close.iloc[idx])
    e5_val = float(ema5.iloc[idx])
    e20_val = float(ema20.iloc[idx])
    e50_val = float(ema50.iloc[idx]) if ema50 is not None else 0.0
    e100_val = float(ema100.iloc[idx]) if ema100 is not None else 0.0
    bbu_val = float(bb_upper.iloc[idx])
    bbm_val = float(sma20.iloc[idx])
    bbl_val = float(bb_lower.iloc[idx])
    pct_b_val = float(bb_pct_b.iloc[idx]) if pd.notna(bb_pct_b.iloc[idx]) else 50.0
    macd_val = float(macd_line.iloc[idx])
    macdh_val = float(macd_hist.iloc[idx])
    prev_macdh_val = float(macd_hist.iloc[prev_idx])
    rsi_val = float(rsi.iloc[idx]) if pd.notna(rsi.iloc[idx]) else 50.0
    obv_val = float(obv.iloc[idx])
    obv_sma5_val = float(obv_sma5.iloc[idx]) if pd.notna(obv_sma5.iloc[idx]) else obv_val
    vol_val = float(vol_ratio.iloc[idx]) if pd.notna(vol_ratio.iloc[idx]) else 100.0

    return {
        # 룰 엔진 판정 및 웹 리포트 노출용 수치
        "close": _smart_round(c_val, is_usd),
        "ema5": _smart_round(e5_val, is_usd),
        "ema20": _smart_round(e20_val, is_usd),
        "ema50": _smart_round(e50_val, is_usd),
        "ema100": _smart_round(e100_val, is_usd),
        "bb_upper": _smart_round(bbu_val, is_usd),
        "bb_mid": _smart_round(bbm_val, is_usd),
        "bb_lower": _smart_round(bbl_val, is_usd),
        "bb_pct_b": round(pct_b_val, 1),
        "macd": round(macd_val, 4 if is_usd else 2),
        "macd_hist": round(macdh_val, 4 if is_usd else 2),
        "prev_macd_hist": round(prev_macdh_val, 4 if is_usd else 2),
        "rsi": round(rsi_val, 1),
        "obv": round(obv_val, 0),
        "obv_trend": "🚩 돌파" if obv_val > obv_sma5_val else "➖ 정체",
        "trend_status": "▲ 상승" if c_val > e20_val else "▼ 하락",
        "vol_ratio": round(vol_val, 1),
    }


# =====================================================================
# 3. 4개 전략 트랙 결정론적 시그널 판정 엔진
# =====================================================================
def evaluate_signal(
    ticker: str,
    asset_type: str,
    strategy: str,
    return_pct: float,
    metrics: Dict[str, Any],
    fng_score: int,
) -> AssetSignal:
    """
    계산된 지표를 4개 전략 트랙의 엄격한 우선순위에 대입해 최종 매매 시그널을 확정한다.
    LLM을 거치지 않으므로 동일한 차트 수치에 대해 언제나 100% 일관된 판정을 보장한다.
    """
    # -------------------------------------------------
    # [트랙 0] 현금 (USD/KRW 예수금 및 대기자금)
    # -------------------------------------------------
    if strategy == "현금":
        return AssetSignal(
            ticker=ticker,
            asset_type=asset_type,
            strategy=strategy,
            signal="[현금 보유]",
            reasons=["현금성 자산(예수금): 기술적 분석 제외, 역발상 매수 대기자금"],
            return_pct=0.0,
            metrics={},
        )
    # -------------------------------------------------
    # [트랙 1] 장기 (연금/ISA ETF, 국채 등)
    # -------------------------------------------------
    if strategy == "장기":
        return AssetSignal(
            ticker=ticker,
            asset_type=asset_type,
            strategy=strategy,
            signal="[홀딩]",
            reasons=["장기 적립 트랙: 단기 기술적 노이즈 무시"],
            return_pct=return_pct,
            metrics=metrics,
        )

    close = metrics["close"]
    ema5 = metrics["ema5"]
    ema20 = metrics["ema20"]
    bb_upper = metrics["bb_upper"]
    bb_lower = metrics["bb_lower"]
    bb_pct_b = metrics["bb_pct_b"]
    macd_hist = metrics["macd_hist"]
    prev_macd_hist = metrics["prev_macd_hist"]
    rsi = metrics["rsi"]

    # -------------------------------------------------
    # [트랙 2] 헷징 (VIXY, SQQQ 등 변동성·인버스 상품)
    # -------------------------------------------------
    if strategy == "헷징":
        reasons = []
        if close >= bb_upper:
            reasons.append(f"볼린저 상단({bb_upper}) 돌파")
        if rsi >= HEDGE_RSI_OVERBOUGHT:
            reasons.append(f"RSI 과열({rsi} >= {HEDGE_RSI_OVERBOUGHT})")

        if reasons:
            return AssetSignal(ticker, asset_type, strategy, "[차익 실현]", reasons, return_pct, metrics)

        return AssetSignal(
            ticker=ticker,
            asset_type=asset_type,
            strategy=strategy,
            signal="[주의/관망]",
            reasons=["헷징 자산 장기 보유 시 음의 복리 위험, 변동성 급등 시 즉시 청산 대기"],
            return_pct=return_pct,
            metrics=metrics,
        )

    # -------------------------------------------------
    # [트랙 3] 추세단기 (알트코인, 고베타 개별주)
    #  - [매수] 분기 자체가 없어 하락 추세 종목 물타기를 원천 차단
    #  - 중기 추세(EMA20 + MACD)가 동시에 꺾일 때만 [전량 매도] 확정
    # -------------------------------------------------
    if strategy == "추세단기":
        # 1순위: 중기 추세 붕괴 확정 -> 전량 매도
        if close < ema20 and macd_hist < 0:
            macd_tag = "MACD 데드크로스 신규" if prev_macd_hist >= 0 else "MACD 음수 추세"
            return AssetSignal(
                ticker=ticker,
                asset_type=asset_type,
                strategy=strategy,
                signal="[전량 매도]",
                reasons=[f"중기 추세 붕괴: EMA20({ema20}) 하향 이탈 + {macd_tag}({macd_hist})"],
                return_pct=return_pct,
                metrics=metrics,
            )

        # 2순위: 단기 과열 구간 -> 30~50% 분할 익절
        tp_reasons = []
        if close >= bb_upper:
            tp_reasons.append(f"볼린저 상단({bb_upper}) 돌파 (BB {bb_pct_b}%)")
        if rsi >= RSI_OVERBOUGHT:
            tp_reasons.append(f"RSI 과열({rsi} >= {RSI_OVERBOUGHT})")
        if tp_reasons:
            tp_reasons.append("30~50% 분할 익절 구간")
            return AssetSignal(ticker, asset_type, strategy, "[분할 익절]", tp_reasons, return_pct, metrics)

        # 3순위: 단기 흔들림 1차 경고 -> 주의/관망
        warn_reasons = []
        if close < ema5:
            warn_reasons.append(f"단기 EMA5({ema5}) 이탈")
        if prev_macd_hist >= 0 and macd_hist < 0:
            warn_reasons.append(f"MACD 데드크로스 신규 발생({macd_hist})")
        if close < ema20:
            warn_reasons.append(f"EMA20({ema20}) 단독 하회 (MACD 아직 양수)")
        if warn_reasons:
            return AssetSignal(ticker, asset_type, strategy, "[주의/관망]", warn_reasons, return_pct, metrics)

        # 4순위: 정상 상승/횡보 추세 유지
        return AssetSignal(
            ticker=ticker,
            asset_type=asset_type,
            strategy=strategy,
            signal="[홀딩]",
            reasons=[f"단기·중기 추세 정상 유지 (EMA5 {ema5} / EMA20 {ema20} 상단)"],
            return_pct=return_pct,
            metrics=metrics,
        )

    # -------------------------------------------------
    # [트랙 4] 역발상우량 (BTC, ETH, 핵심 빅테크 등)
    #  - 시장 공포 + 과매도 구간에서 [매수]를 최우선 평가
    #  - 일반 하락 추세에서는 손절 대신 공포지수 도달 전까지 추격 매수 금지([주의/관망])
    # -------------------------------------------------
    if strategy == "역발상우량":
        oversold_reasons = []
        if close <= bb_lower:
            oversold_reasons.append(f"볼린저 하단({bb_lower}) 이탈 (BB {bb_pct_b}%)")
        if rsi <= RSI_OVERSOLD:
            oversold_reasons.append(f"RSI 과매도({rsi} <= {RSI_OVERSOLD})")

        # 1순위: 시장 극도 공포 + 개별 과매도 동시 충족 -> 역발상 분할 매수
        if fng_score <= FNG_BUY_THRESHOLD and oversold_reasons:
            buy_reasons = [f"CNN 공포탐욕 {fng_score}점(<= {FNG_BUY_THRESHOLD})"] + oversold_reasons
            return AssetSignal(ticker, asset_type, strategy, "[매수]", buy_reasons, return_pct, metrics)

        # 2순위: 과열 구간 일부 익절 고려
        tp_reasons = []
        if close >= bb_upper:
            tp_reasons.append(f"볼린저 상단({bb_upper}) 돌파 (BB {bb_pct_b}%)")
        if rsi >= RSI_OVERBOUGHT:
            tp_reasons.append(f"RSI 과열({rsi} >= {RSI_OVERBOUGHT})")
        if tp_reasons:
            tp_reasons.append("과열 구간 일부 분할 익절 고려")
            return AssetSignal(ticker, asset_type, strategy, "[분할 익절]", tp_reasons, return_pct, metrics)

        # 3순위: 추세 약화 구간 (공포지수 기준 미도달 시 추격 물타기 방지)
        if close < ema20 and macd_hist < 0:
            return AssetSignal(
                ticker=ticker,
                asset_type=asset_type,
                strategy=strategy,
                signal="[주의/관망]",
                reasons=[
                    f"중기 추세 약화(EMA20 {ema20} 하회 + MACD {macd_hist}) — "
                    f"공포지수 {FNG_BUY_THRESHOLD} 이하(현재 {fng_score}점) 도달 전 추격 물타기 금지"
                ],
                return_pct=return_pct,
                metrics=metrics,
            )

        # 4순위: 우량 자산 안정 추세
        return AssetSignal(
            ticker=ticker,
            asset_type=asset_type,
            strategy=strategy,
            signal="[홀딩]",
            reasons=[f"우량 자산 추세 안정 유지 (BB {bb_pct_b}% / RSI {rsi})"],
            return_pct=return_pct,
            metrics=metrics,
        )

    return AssetSignal(ticker, asset_type, strategy, "[홀딩]", ["기본 홀딩"], return_pct, metrics)


# =====================================================================
# 4. 자산 탭 통합 처리 (시트 정규화 + 1회 시세 조회 + 평가손익 + 시그널 스캔)
# =====================================================================
def process_asset_sheet_and_scan(
    df: pd.DataFrame,
    category: str,
    is_usd: bool,
    is_open: bool,
    fng_score: int,
) -> Tuple[pd.DataFrame, float, float, List[Dict[str, Any]]]:
    """
    구글 시트 자산 탭 DataFrame을 받아 다음 3단계를 한 번의 종목 순회로 처리한다.
    1) 컬럼명 정규화 및 숫자형 파싱 (콤마/통화기호 제거)
    2) 시세 1회 조회 -> 시트용 최신가/보조지표 갱신 + 4트랙 시그널 판정
    3) 평가금액, 평가손익, 수익률(소수 비율) 재계산

    Returns:
        (갱신된 DataFrame, 투자원금 합계, 평가금액 합계, 종목별 AssetSignal 딕셔너리 리스트)
    """
    if df is None or df.empty:
        return pd.DataFrame(), 0.0, 0.0, []

    # 중복 컬럼 제거 및 복사본 작업
    df = df.loc[:, ~df.columns.duplicated()].copy()

    # 시트마다 미세하게 다를 수 있는 핵심 컬럼명 표준화
    rename_dict = {}
    for col in df.columns:
        col_str = str(col).strip()
        if "매수가" in col_str and "매수가" not in rename_dict.values():
            rename_dict[col] = "매수가"
        elif "현재가" in col_str and "현재가" not in rename_dict.values():
            rename_dict[col] = "현재가"
        elif "수량" in col_str and "수량" not in rename_dict.values():
            rename_dict[col] = "수량"
        elif ("티커" in col_str or "종목코드" in col_str) and "티커" not in rename_dict.values():
            rename_dict[col] = "티커"

    df.rename(columns=rename_dict, inplace=True)
    df = df.loc[:, ~df.columns.duplicated()].copy()

    # 필수 컬럼 기본값 보장
    for base_col, default_val in (("매수가", 0.0), ("수량", 0.0), ("티커", "")):
        if base_col not in df.columns:
            df[base_col] = default_val

    # 숫자형 컬럼에서 콤마(,)·통화기호(₩, $) 등 비숫자 문자 제거 후 안전 변환
    numeric_cols = [
        "매수가", "수량", "현재가", "RSI", "EMA5", "EMA20", "EMA50", "EMA100",
        "BB상단", "BB하단", "MACD", "MACD히스토그램", "OBV", "거래량강도(%)",
    ]
    for col in numeric_cols:
        if col not in df.columns:
            df[col] = 0.0
        df[col] = (
            pd.to_numeric(
                df[col].astype(str).str.replace(r"[^\d.-]", "", regex=True),
                errors="coerce",
            )
            .fillna(0.0)
            .astype(float)
        )

    for text_col in ("추세상태", "OBV추세"):
        if text_col not in df.columns:
            df[text_col] = ""
        df[text_col] = df[text_col].astype(str)

    if not is_open:
        print(f"💤 [{category}] 현지 휴장일입니다. 시트 가격은 유지하고(신규 0원 종목 제외) 시그널만 점검합니다.")

    signals: List[Dict[str, Any]] = []

    for idx, row in df.iterrows():
        ticker = str(row.get("티커", "")).strip()
        if not ticker or ticker.lower() == "nan":
            continue

        strategy = resolve_strategy(ticker, category, row.get("전략"))

        # 현금성 자산(USD, KRW 등): 시세 API 호출 차단 + 오염된 현재가/보조지표 원복
        if strategy == "현금":
            buy_price = float(df.at[idx, "매수가"])
            qty = float(df.at[idx, "수량"])

            # 매수가가 있으면 원금=평가금(1:1)으로 복구 (매수가=1·수량=보유달러, 매수가=보유달러·수량=1 모두 호환)
            if buy_price > 0:
                df.at[idx, "현재가"] = _smart_round(buy_price, is_usd)
            elif qty != 1.0 or float(df.at[idx, "현재가"]) == 0.0:
                df.at[idx, "현재가"] = 1.0

            for ind_col in (
                "RSI", "EMA5", "EMA20", "EMA50", "EMA100",
                "BB상단", "BB하단", "MACD", "MACD히스토그램", "OBV", "거래량강도(%)",
            ):
                df.at[idx, ind_col] = 0.0
            df.at[idx, "추세상태"] = "💵 현금"
            df.at[idx, "OBV추세"] = "-"

            sig = evaluate_signal(ticker, category, strategy, 0.0, {}, fng_score)
            signals.append(asdict(sig))
            continue
          
        need_sheet_update = is_open or (float(df.at[idx, "현재가"]) == 0.0)

        # 장기 트랙이면서 휴장일 + 기존 현재가가 있으면 불필요한 API 호출을 완전히 생략
        need_fetch = need_sheet_update or (strategy != "장기")
        ohlcv = fetch_ohlcv(category, ticker) if need_fetch else None

        metrics: Dict[str, Any] = {}
        if ohlcv is not None and not ohlcv.empty:
            # 1) 시트 평가금액 계산용 최신가 갱신 (코인은 실시간 현재가 사용)
            if need_sheet_update:
                live_price = float(ohlcv["Close"].iloc[-1])
                if live_price > 0:
                    df.at[idx, "현재가"] = _smart_round(live_price, is_usd)

            # 2) 일봉 개수가 충분할 때만 기술적 지표 계산 (신규 상장 ETF 등 방어)
            if len(ohlcv) >= MIN_CANDLES_FOR_INDICATORS:
                metrics = calculate_indicators(
                    ohlcv,
                    is_usd=is_usd,
                    use_prev_closed=(category == "코인"),
                )
                if need_sheet_update:
                    df.at[idx, "추세상태"] = metrics["trend_status"]
                    df.at[idx, "RSI"] = metrics["rsi"]
                    df.at[idx, "EMA5"] = metrics["ema5"]
                    df.at[idx, "EMA20"] = metrics["ema20"]
                    df.at[idx, "EMA50"] = metrics["ema50"]
                    df.at[idx, "EMA100"] = metrics["ema100"]
                    df.at[idx, "BB상단"] = metrics["bb_upper"]
                    df.at[idx, "BB하단"] = metrics["bb_lower"]
                    df.at[idx, "MACD"] = metrics["macd"]
                    df.at[idx, "MACD히스토그램"] = metrics["macd_hist"]
                    df.at[idx, "OBV"] = metrics["obv"]
                    df.at[idx, "OBV추세"] = metrics["obv_trend"]
                    df.at[idx, "거래량강도(%)"] = metrics["vol_ratio"]
            else:
                print(f"⚠️ [{ticker}] 과거 일봉 부족({len(ohlcv)}일 < {MIN_CANDLES_FOR_INDICATORS}일): 현재가만 반영")

        # 종목별 현재 수익률(%) 계산 (갱신된 현재가 기준)
        buy_price = float(df.at[idx, "매수가"])
        curr_price = float(df.at[idx, "현재가"])
        return_pct = round(((curr_price - buy_price) / buy_price) * 100.0, 2) if buy_price > 0 else 0.0

        # 3) 결정론적 4트랙 시그널 판정
        if strategy == "장기":
            sig = evaluate_signal(ticker, category, strategy, return_pct, {}, fng_score)
        elif not metrics:
            sig = AssetSignal(
                ticker=ticker,
                asset_type=category,
                strategy=strategy,
                signal="[데이터 없음]",
                reasons=["차트 시세 조회 실패 또는 상장 기간 부족"],
                return_pct=return_pct,
                metrics={},
            )
        else:
            sig = evaluate_signal(ticker, category, strategy, return_pct, metrics, fng_score)

        signals.append(asdict(sig))

    # 4) 탭 전체 평가금액, 평가손익, 수익률(구글 시트 % 서식 호환용 소수 비율) 일괄 계산
    if is_usd:
        df["평가금액(USD)"] = (df["현재가"] * df["수량"]).round(2)
        df["평가손익(USD)"] = ((df["현재가"] - df["매수가"]) * df["수량"]).round(2)
        invest_total = float((df["매수가"] * df["수량"]).sum())
        eval_total = float(df["평가금액(USD)"].sum())
    else:
        df["평가금액(KRW)"] = (df["현재가"] * df["수량"]).round(0)
        df["평가손익(KRW)"] = ((df["현재가"] - df["매수가"]) * df["수량"]).round(0)
        invest_total = float((df["매수가"] * df["수량"]).sum())
        eval_total = float(df["평가금액(KRW)"].sum())

    df["수익률"] = df.apply(
        lambda r: float((r["현재가"] - r["매수가"]) / r["매수가"]) if r["매수가"] > 0 else 0.0,
        axis=1,
    )

    return df, invest_total, eval_total, signals
