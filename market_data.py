"""
market_data.py
------------------------------------------------------------------
외부 시장 데이터 수집을 전담하는 단일 계층 모듈.
1. 시장 영업일(휴장일) 판별 및 USD/KRW 환율 조회
2. 종목별 일봉 OHLCV 수집 (국내/연금: FDR, 코인: 업비트 REST -> yfinance 폴백, 미국: yfinance)
3. 글로벌 매크로 데이터 수집 (3대 지수/VIX, 미 국채 10Y/30Y, CNN 공포탐욕 3종)
4. 텔레그램 공개 채널('sceret_taver') 키워드 필터링 크롤링

※ 이 모듈은 오직 '원시 데이터 수집'만 담당하며, AI 호출이나 HTML 렌더링을 절대 수행하지 않는다.
------------------------------------------------------------------
"""

import datetime
import re
from typing import Any, Dict, Optional

import FinanceDataReader as fdr
import holidays
import pandas as pd
import pytz
import requests
import yfinance as yf
from bs4 import BeautifulSoup

from config import (
    DEFAULT_EXCHANGE_RATE,
    TELEGRAM_CHANNEL_URL,
    TELEGRAM_HOURS_BACK,
    TELEGRAM_MAX_PAGES,
    TELEGRAM_TARGET_KEYWORDS,
    TZ_KST,
    TZ_NY,
)

# 외부 웹/API 요청 시 기본 차단 방지를 위한 공통 User-Agent 헤더
HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}


# =====================================================================
# 1. 영업일 체크 및 환율 조회
# =====================================================================
def check_market_open(category: str) -> bool:
    """
    배치 실행 시점의 현지 시각을 기준으로 해당 자산군 시장이 영업일인지 판별한다.
    - 코인: 연중무휴(항상 True)
    - 국내/연금: 한국 시각 기준 주말 또는 한국 공휴일이면 False
    - 해외주식: 뉴욕 시각 기준 주말 또는 미국 공휴일이면 False
      (예: 한국 토요일 아침 8시 배치는 뉴욕 금요일 저녁이므로 True로 정상 판정)
    """
    if category == "코인":
        return True

    if category in ("연금저축", "한국ETF", "국내주식"):
        today_kr = datetime.datetime.now(pytz.timezone(TZ_KST))
        kr_holidays = holidays.KR(years=today_kr.year)
        if today_kr.weekday() >= 5 or today_kr.strftime("%Y-%m-%d") in kr_holidays:
            return False
        return True

    if category == "해외주식":
        today_ny = datetime.datetime.now(pytz.timezone(TZ_NY))
        us_holidays = holidays.US(years=today_ny.year)
        if today_ny.weekday() >= 5 or today_ny.strftime("%Y-%m-%d") in us_holidays:
            return False
        return True

    return True


def get_exchange_rate() -> float:
    """Yahoo Finance에서 최신 USD/KRW 환율을 조회한다. 실패 시 config 기본값 반환."""
    try:
        hist = yf.Ticker("USDKRW=X").history(period="5d")
        if hist is not None and not hist.empty:
            return float(hist["Close"].dropna().iloc[-1])
    except Exception as e:
        print(f"⚠️ 환율 조회 실패 (기본값 {DEFAULT_EXCHANGE_RATE}원 적용): {e}")
    return DEFAULT_EXCHANGE_RATE


# =====================================================================
# 2. 종목별 일봉 OHLCV 수집 (단일 진입점)
# =====================================================================
def normalize_ticker(ticker: str) -> str:
    """
    거래소 접두사나 통화 접미사(NASDAQ:NVDA, KRW-BTC, BTC-USD 등)를 제거하고
    순수 대문자 티커만 추출한다.
    """
    clean = str(ticker).strip().upper()
    if ":" in clean:
        clean = clean.split(":")[-1]
    if clean.startswith("KRW-"):
        clean = clean[4:]
    if clean.endswith("-USD"):
        clean = clean[:-4]
    return clean


def fetch_ohlcv(category: str, ticker: str, count: int = 200) -> Optional[pd.DataFrame]:
    """
    자산군에 맞는 최적의 데이터 소스에서 과거 일봉(Close, Volume)을 1회만 수집한다.
    반환 DataFrame은 과거 -> 최신 오름차순으로 정렬되며, float 타입 ['Close', 'Volume'] 컬럼을 보장한다.

    Args:
        category: '해외주식', '코인', '연금저축' 등
        ticker: 시트에 기재된 티커 문자열
        count: 코인 일봉 조회 개수 (최대 200개, EMA100 계산까지 넉넉히 확보)
    """
    raw_ticker = str(ticker).strip()
    if not raw_ticker or raw_ticker.lower() == "nan":
        return None

    # (A) 국내 ETF / 연금저축 / 국내주식: 6자리 종목코드 추출 후 FinanceDataReader 사용
    if any(kw in category for kw in ("연금저축", "한국ETF", "국내주식", "ISA")):
        match = re.search(r"\d{6}", raw_ticker)
        if not match:
            print(f"⚠️ [{raw_ticker}] 6자리 국내 종목코드를 추출할 수 없습니다.")
            return None
        try:
            # EMA100 및 휴장일 여유분을 고려해 최근 약 1년(365일) 데이터 조회
            start_date = (datetime.date.today() - datetime.timedelta(days=365)).strftime("%Y-%m-%d")
            df = fdr.DataReader(match.group(), start=start_date)
            if df is not None and not df.empty and "Close" in df.columns:
                out = df[["Close", "Volume"]].copy()
                out["Close"] = pd.to_numeric(out["Close"], errors="coerce").ffill()
                out["Volume"] = pd.to_numeric(out["Volume"], errors="coerce").fillna(0.0)
                return out.dropna(subset=["Close"]).astype(float)
        except Exception as e:
            print(f"❌ [{raw_ticker}] FDR 시세 조회 실패: {e}")
        return None

    clean_ticker = normalize_ticker(raw_ticker)

    # (B) 코인: 업비트 원화 마켓 Public REST API 최우선 조회 (인증키·pyupbit 불필요)
    if category == "코인":
        try:
            url = "https://api.upbit.com/v1/candles/days"
            params = {"market": f"KRW-{clean_ticker}", "count": min(count, 200)}
            res = requests.get(url, params=params, headers=HTTP_HEADERS, timeout=10)
            if res.status_code == 200:
                rows = res.json()
                if rows:
                    df = pd.DataFrame(rows)
                    # 업비트 API는 최신봉이 0번 인덱스이므로 역순 정렬해 과거 -> 최신 순으로 맞춤
                    df = df.iloc[::-1].reset_index(drop=True)
                    df = df.rename(
                        columns={
                            "trade_price": "Close",
                            "candle_acc_trade_volume": "Volume",
                        }
                    )
                    return df[["Close", "Volume"]].astype(float)
        except Exception as e:
            print(f"⚠️ [{clean_ticker}] 업비트 조회 실패, yfinance 폴백 시도: {e}")

        # 업비트 미상장 코인은 yfinance USD 페어로 폴백 (주의: 달러 기준 가격)
        print(f"⚠️ [{clean_ticker}] 업비트 원화 마켓 없음 -> yfinance({clean_ticker}-USD) 폴백")
        clean_ticker = f"{clean_ticker}-USD"

    # (C) 해외주식 및 폴백 코인: Yahoo Finance 1년 일봉 조회
    try:
        hist = yf.Ticker(clean_ticker).history(period="1y", interval="1d")
        if hist is not None and not hist.empty and "Close" in hist.columns:
            out = hist[["Close", "Volume"]].copy()
            out["Close"] = pd.to_numeric(out["Close"], errors="coerce").ffill()
            out["Volume"] = pd.to_numeric(out["Volume"], errors="coerce").fillna(0.0)
            return out.dropna(subset=["Close"]).astype(float)
    except Exception as e:
        print(f"❌ [{raw_ticker}] yfinance 시세 조회 실패: {e}")

    return None


# =====================================================================
# 3. 글로벌 매크로 지표 수집 (지수, 국채금리, CNN 시장심리)
# =====================================================================
def get_market_indices() -> str:
    """S&P 500, 나스닥, 러셀 2000, VIX 최신 종가 및 전일 대비 변동률을 텍스트로 수집한다."""
    print("📈 주요 시장 지수 수집 중...")
    indices = {
        "S&P 500": {"ticker": "^GSPC", "desc": "미국 대형주 500개 전반의 흐름"},
        "나스닥 (NASDAQ)": {"ticker": "^IXIC", "desc": "기술주 및 성장주 중심의 흐름"},
        "러셀 2000 (Russell 2000)": {"ticker": "^RUT", "desc": "미국 중소형주 흐름 (경기 민감도 반영)"},
        "VIX (공포지수)": {"ticker": "^VIX", "desc": "S&P 500 옵션 기반 향후 30일 변동성 기대치"},
    }

    lines = []
    for name, info in indices.items():
        try:
            # 휴장일·주말이 끼어 있어도 최소 2거래일 종가를 확보하기 위해 5일치 조회
            hist = yf.Ticker(info["ticker"]).history(period="5d")
            closes = hist["Close"].dropna() if hist is not None and not hist.empty else pd.Series(dtype=float)

            if len(closes) >= 2:
                prev_close = float(closes.iloc[-2])
                curr_close = float(closes.iloc[-1])
                change = curr_close - prev_close
                pct_change = (change / prev_close) * 100 if prev_close != 0 else 0.0
                sign = "+" if change > 0 else ""
                lines.append(
                    f"- {name}: {curr_close:,.2f} (전일 대비 {sign}{change:,.2f}, {sign}{pct_change:.2f}%) [{info['desc']}]"
                )
            elif len(closes) == 1:
                lines.append(f"- {name}: {float(closes.iloc[-1]):,.2f} (전일 대비 계산 불가) [{info['desc']}]")
            else:
                lines.append(f"- {name}: 데이터 없음")
        except Exception as e:
            print(f"❌ {name} 조회 실패: {e}")
            lines.append(f"- {name}: 데이터를 불러오지 못했습니다.")

    result = "\n".join(lines)
    print(f"✅ 시장 지수 확인 완료:\n{result}")
    return result


def get_treasury_yields() -> str:
    """미국 10년물(^TNX) 및 30년물(^TYX) 국채 금리와 전일 대비 변동폭을 텍스트로 수집한다."""
    print("🏦 미 국채 금리(10년물, 30년물) 수집 중...")
    targets = [
        ("미국 10년물 국채 금리", "^TNX"),
        ("미국 30년물 국채 금리", "^TYX"),
    ]

    lines = []
    for label, symbol in targets:
        try:
            hist = yf.Ticker(symbol).history(period="5d")
            closes = hist["Close"].dropna() if hist is not None and not hist.empty else pd.Series(dtype=float)

            if len(closes) >= 2:
                prev_val = float(closes.iloc[-2])
                curr_val = float(closes.iloc[-1])
                change = curr_val - prev_val
                pct_change = (change / prev_val) * 100 if prev_val != 0 else 0.0
                sign = "+" if change > 0 else ""
                lines.append(
                    f"- {label}: {curr_val:.3f}% (전일 대비 {sign}{change:.3f}%p, {sign}{pct_change:.2f}%)"
                )
            elif len(closes) == 1:
                lines.append(f"- {label}: {float(closes.iloc[-1]):.3f}% (전일 대비 변동폭 계산 불가)")
        except Exception as e:
            print(f"❌ {label} 조회 실패: {e}")

    result = "\n".join(lines) if lines else "국채 금리 데이터를 불러오지 못했습니다."
    print(f"✅ 국채 금리 확인 완료:\n{result}")
    return result


def _extract_prev_day_value(series_data: list) -> tuple[float, float]:
    """
    CNN 그래프 시계열 배열([{x: ms_timestamp, y: value}, ...])에서
    최신값과 직전 거래일(날짜가 달라지는 첫 지점) 값을 추출하는 내부 헬퍼 함수.
    """
    curr_node = series_data[-1]
    curr_val = float(curr_node["y"])
    curr_date = datetime.datetime.fromtimestamp(curr_node["x"] / 1000).date()

    prev_val = curr_val
    for i in range(2, min(30, len(series_data)) + 1):
        prev_node = series_data[-i]
        prev_date = datetime.datetime.fromtimestamp(prev_node["x"] / 1000).date()
        if prev_date < curr_date:
            prev_val = float(prev_node["y"])
            break

    return curr_val, prev_val


def get_fear_and_greed() -> Dict[str, Any]:
    """
    CNN Fear & Greed API에서 3대 시장 심리 지표(공포탐욕, 풋/콜 비율, 하이일드 스프레드)를 수집한다.
    HTML 태그나 AI 호출을 섞지 않고 구조화된 딕셔너리만 반환한다.

    Returns:
        {
            "text": 포맷된 3줄 텍스트,
            "score": 공포탐욕 정수(0~100, 실패 시 50),
            "pc_ratio": 풋/콜 비율,
            "hy_spread": 하이일드 스프레드(%)
        }
    """
    print("🧭 CNN 시장 심리 지표 수집 중...")
    result = {
        "text": "- 시장 심리 지표: 데이터를 불러올 수 없습니다.",
        "score": 50,
        "pc_ratio": 1.0,
        "hy_spread": 2.0,
    }

    try:
        url = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"
        res = requests.get(url, headers=HTTP_HEADERS, timeout=10)
        if res.status_code != 200:
            print(f"❌ CNN API 응답 오류 (status={res.status_code})")
            return result

        data = res.json()
        lines = []

        # 1) 메인 공포탐욕 지수
        fng_block = data.get("fear_and_greed", {})
        score = round(float(fng_block.get("score", 50)))
        rating = str(fng_block.get("rating", "neutral"))
        prev_close = round(float(fng_block.get("previous_close", score)))

        change = score - prev_close
        pct_change = (change / prev_close) * 100 if prev_close != 0 else 0.0
        sign = "+" if change > 0 else ""

        rating_ko = {
            "extreme fear": "극도의 공포 😱",
            "fear": "공포 😨",
            "neutral": "중립 😐",
            "greed": "탐욕 😎",
            "extreme greed": "극도의 탐욕 🤑",
        }.get(rating.lower(), rating)

        lines.append(
            f"- CNN 공포탐욕 지수: {score}점 ({rating_ko}) / 전일 대비 {sign}{change}점 ({sign}{pct_change:.2f}%)"
        )
        result["score"] = score

        # 2) 풋/콜 비율 (Put/Call Ratio)
        pc_series = data.get("put_call_options", {}).get("data", [])
        if pc_series:
            curr_pc, prev_pc = _extract_prev_day_value(pc_series)
            pc_change = curr_pc - prev_pc
            pc_sign = "+" if pc_change > 0 else ""
            pc_status = "공포 (하락 베팅)" if curr_pc > 1.0 else "탐욕 (상승 베팅)" if curr_pc < 0.8 else "중립"
            lines.append(
                f"- 풋/콜 비율 (P/C Ratio): {curr_pc:.2f} [{pc_status}] / 전일 대비 {pc_sign}{pc_change:.2f}"
            )
            result["pc_ratio"] = curr_pc

        # 3) 하이일드 스프레드 (Junk Bond Demand)
        hy_series = data.get("junk_bond_demand", {}).get("data", [])
        if hy_series:
            curr_hy, prev_hy = _extract_prev_day_value(hy_series)
            hy_change = curr_hy - prev_hy
            hy_sign = "+" if hy_change > 0 else ""
            hy_status = "위험 회피" if curr_hy > 3.0 else "위험 선호" if curr_hy < 2.0 else "중립"
            lines.append(
                f"- 하이일드 스프레드: {curr_hy:.2f}% [{hy_status}] / 전일 대비 {hy_sign}{hy_change:.2f}%p"
            )
            result["hy_spread"] = curr_hy

        result["text"] = "\n".join(lines)
        print(f"✅ 시장 심리 확인 완료:\n{result['text']}")

    except Exception as e:
        print(f"❌ CNN 시장 심리 수집 실패: {e}")

    return result


# =====================================================================
# 4. 텔레그램 공개 채널 브리핑 크롤링
# =====================================================================
def fetch_telegram_macro(
    hours_back: int = TELEGRAM_HOURS_BACK,
    max_pages: int = TELEGRAM_MAX_PAGES,
) -> str:
    """
    텔레그램 공개 채널 웹 미리보기(/s/)를 페이지네이션(?before=ID)하며
    최근 hours_back 시간 이내에 발행된 키워드 일치 게시글('글로벌 주요 뉴스정리')만 추출한다.
    일치 게시글이 0건이면 제목 패턴 변경을 바로 파악할 수 있도록 최근 글 첫 줄 샘플을 로그에 출력한다.
    """
    print("📱 텔레그램 거시경제 브리핑 크롤링 중...")
    kst = pytz.timezone(TZ_KST)
    now = datetime.datetime.now(kst)
    target_time_limit = now - datetime.timedelta(hours=hours_back)

    collected: Dict[Any, tuple[datetime.datetime, str]] = {}
    recent_titles_debug = []  # 0건 매칭 시 디버깅용 최근 글 첫 줄 저장
    before_id: Optional[int] = None
    total_scanned = 0

    try:
        for page in range(max_pages):
            url = f"{TELEGRAM_CHANNEL_URL}?before={before_id}" if before_id else TELEGRAM_CHANNEL_URL
            response = requests.get(url, headers=HTTP_HEADERS, timeout=10)
            if response.status_code != 200:
                print(f"❌ 텔레그램 페이지 응답 오류 (status={response.status_code})")
                break

            soup = BeautifulSoup(response.text, "html.parser")
            messages = soup.find_all("div", class_="tgme_widget_message")
            if not messages:
                print(f"⚠️ 텔레그램 메시지 블록 없음 (page={page + 1})")
                break

            page_post_ids = []
            oldest_time_on_page = None

            for msg in messages:
                total_scanned += 1

                # data-post="sceret_taver/12345" 형태에서 게시글 고유 ID 추출
                post_attr = msg.get("data-post", "")
                post_id = None
                if "/" in post_attr:
                    try:
                        post_id = int(post_attr.split("/")[-1])
                        page_post_ids.append(post_id)
                    except ValueError:
                        pass

                # 메시지 발행 시각(UTC)을 KST로 변환
                time_tag = msg.find("time")
                if not time_tag or not time_tag.has_attr("datetime"):
                    continue

                msg_time_utc = datetime.datetime.fromisoformat(
                    time_tag["datetime"].replace("Z", "+00:00")
                )
                msg_time_kst = msg_time_utc.astimezone(kst)

                if oldest_time_on_page is None or msg_time_kst < oldest_time_on_page:
                    oldest_time_on_page = msg_time_kst

                if msg_time_kst < target_time_limit:
                    continue

                text_div = msg.find("div", class_="tgme_widget_message_text")
                if not text_div:
                    continue

                text = text_div.get_text(separator="\n", strip=True)
                first_line = text.splitlines()[0][:60] if text else ""
                if len(recent_titles_debug) < 10:
                    recent_titles_debug.append(f"[{msg_time_kst.strftime('%m/%d %H:%M')}] {first_line}")

                # 띄어쓰기·줄바꿈 편차를 없애기 위해 공백 전부 제거 후 키워드 검사
                normalized_text = "".join(text.split())
                if any(kw in normalized_text for kw in TELEGRAM_TARGET_KEYWORDS):
                    key = post_id if post_id is not None else msg_time_kst.isoformat()
                    collected[key] = (
                        msg_time_kst,
                        f"[{msg_time_kst.strftime('%m월 %d일 %H:%M')} 발행]\n{text}",
                    )

            # 기준 시간(48시간 전)보다 오래된 글에 도달했거나 더 이전 페이지가 없으면 중단
            if oldest_time_on_page and oldest_time_on_page < target_time_limit:
                break
            if not page_post_ids:
                break

            next_before = min(page_post_ids)
            if next_before == before_id:
                break
            before_id = next_before

        print(f"🔎 텔레그램 스캔 완료: 총 {total_scanned}건 확인 / 키워드 일치 {len(collected)}건")

        if collected:
            sorted_items = sorted(collected.values(), key=lambda x: x[0])
            return "\n\n========================\n\n".join(item[1] for item in sorted_items)

        # 키워드 일치 글이 없을 경우 액션 로그에서 바로 제목 변화를 확인할 수 있게 출력
        if recent_titles_debug:
            print("📝 [디버그] 최근 48시간 게시글 첫 줄 샘플:\n  - " + "\n  - ".join(recent_titles_debug))

        return f"최근 {hours_back}시간 내 지정 키워드({', '.join(TELEGRAM_TARGET_KEYWORDS)}) 게시글을 찾을 수 없습니다."

    except Exception as e:
        print(f"❌ 텔레그램 크롤링 에러: {e}")
        return "텔레그램 데이터 연동 실패"
