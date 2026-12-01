"""
config.py
------------------------------------------------------------------
프로젝트 전역에서 사용하는 환경 설정, 구글 시트 구조, 퀀트 룰 임계값,
4개 전략 트랙 기본 매핑, UI 스타일 상수를 중앙에서 관리하는 모듈.
------------------------------------------------------------------
"""
import os
import re

# =====================================================================
# 1. 외부 연동 및 환경 변수 설정
# =====================================================================
def _resolve_spreadsheet_id(default_id: str) -> str:
    """환경변수가 비어 있으면 기본값을 쓰고, 전체 URL이 들어와도 ID만 안전하게 추출한다."""
    raw = os.environ.get("SPREADSHEET_ID", "").strip()
    if not raw:
        return default_id
    match = re.search(r"/spreadsheets/d/([a-zA-Z0-9-_]+)", raw)
    return match.group(1) if match else raw


SPREADSHEET_ID = _resolve_spreadsheet_id(
    "1tZMCE70ZKaSBbh5ls3MlrpQbzpIa278yFT4DPneva6o"
)
# 구글 시트 API 접근 권한 범위 (읽기/쓰기)
GOOGLE_SHEET_SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

# Gemini AI 모델명 (신형 google-genai SDK 기준)
GEMINI_MODEL = "gemini-2.5-flash"

# 타임존 상수 (한국 기록 시각 / 미국 증시 기준일 분리)
TZ_KST = "Asia/Seoul"
TZ_NY = "America/New_York"

# 환율 조회 실패 시 사용할 안전 기본값 (KRW/USD)
DEFAULT_EXCHANGE_RATE = 1350.0


# =====================================================================
# 2. 구글 시트 탭 이름 정의
# =====================================================================
SHEET_US_STOCK = "해외주식"
SHEET_COIN = "COIN"
SHEET_PENSION = "개인연금"
SHEET_TODAY = "Today"
SHEET_HISTORY = "History"


# =====================================================================
# 3. 텔레그램 거시경제 브리핑 크롤링 설정
# =====================================================================
TELEGRAM_CHANNEL_URL = "https://t.me/s/sceret_taver"

# 공백·줄바꿈을 모두 제거한 본문에서 포함 여부를 검사할 키워드 목록
# 문구가 바뀌거나 추가 브리핑을 포함하고 싶을 때 여기만 수정하면 됨
TELEGRAM_TARGET_KEYWORDS = [
    "글로벌주요뉴스정리",
]

TELEGRAM_HOURS_BACK = 48  # 최근 48시간(D-1 ~ D-2) 이내 발행된 글만 수집
TELEGRAM_MAX_PAGES = 3    # 최대 3페이지(약 60개 글)까지 이전 이력 탐색


# =====================================================================
# 4. 5개 전략 트랙 및 퀀트 룰 엔진 임계값
# =====================================================================
VALID_STRATEGIES = ("장기", "추세단기", "역발상우량", "헷징","현금")

# 시세 조회 및 기술적 분석에서 완전히 제외할 현금성 자산(예수금) 티커
DEFAULT_CASH_TICKERS = {
    "USD", "KRW", "CASH", "예수금", "현금",
}

# 구글 시트에 '전략' 컬럼이 없거나 비어 있을 때 사용하는 기본 티커 매핑
# 시트에 직접 '장기' / '추세단기' / '역발상우량' / '헷징'을 적으면 시트 값이 최우선 적용됨
DEFAULT_LONG_TERM_TICKERS = {
    "TLT", "TMF", "IEF", "SHY", "SGOV",
    "SPY", "VOO", "QQQ", "QQQM", "SCHD", "GLD",
}
DEFAULT_HEDGING_TICKERS = {
    "VIXY", "UVXY", "VXX", "SQQQ", "SPXS",
}
DEFAULT_CONTRARIAN_TICKERS = {
    "BTC", "ETH",
    "NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSM",
}

# 지표 계산 및 시그널 판정용 임계값
MIN_CANDLES_FOR_INDICATORS = 35  # MACD(26+9) 등 최소 계산 가능 일봉 수
FNG_BUY_THRESHOLD = 30           # 역발상우량 트랙 매수 허용 공포탐욕 상한
RSI_OVERBOUGHT = 75.0            # 분할 익절 RSI 과열 기준
RSI_OVERSOLD = 30.0              # 역발상 매수 RSI 과매도 기준
HEDGE_RSI_OVERBOUGHT = 70.0      # 헷징 자산 차익 실현 RSI 기준


# =====================================================================
# 5. 시그널 배지 색상 및 출력 우선순위 (숫자가 작을수록 화면 최상단 노출)
# =====================================================================
SIGNAL_STYLES = {
    "[전량 매도]": ("#ff4d4d", 1),
    "[차익 실현]": ("#9b59b6", 2),
    "[분할 익절]": ("#ff9933", 3),
    "[매수]": ("#3399ff", 4),
    "[주의/관망]": ("#6c757d", 5),
    "[홀딩]": ("#2eb82e", 6),
    "[데이터 없음]": ("#95a5a6", 7),
    "[현금 보유]": ("#17a2b8", 8),
}

# 텔레그램 아침 알림에 '즉시 확인 필요 액션'으로 강조 표시할 시그널 집합
URGENT_SIGNALS = {"[전량 매도]", "[차익 실현]", "[분할 익절]", "[매수]"}


# =====================================================================
# 6. 웹 리포트 및 연관 대시보드 링크
# =====================================================================
MY_REPORT_URL = "https://darkmirr-bitcoin.github.io/myAssetReport/"
RELATED_REPORTS = [
    {
        "icon": "📈",
        "text": "미증시 시황 리포트",
        "url": "https://darkmirr-bitcoin.github.io/NasdoqNewsReport/latest.html",
    },
    {
        "icon": "🪙",
        "text": "암호화폐 시황 리포트",
        "url": "https://darkmirr-bitcoin.github.io/CryptoReport/",
    },
]
