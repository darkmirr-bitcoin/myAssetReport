"""
ai_service.py
------------------------------------------------------------------
신형 google-genai SDK만을 사용하는 단일 AI 해설 모듈.
기존 ai_generator.py(매크로 1줄 진단)와 ai_commentator.py(시그널 해설/뉴스 요약)를
단 1회의 Structured JSON API 호출로 통합해 비용·지연·429 에러 가능성을 최소화한다.

※ 원칙: 매매 시그널은 quant_engine.py가 이미 확정했다.
         AI는 시그널을 절대 뒤집지 않고 맥락 연결과 요약만 담당한다.
         API 장애 시에도 시스템이 멈추지 않도록 안전한 폴백(Graceful Degradation)을 제공한다.
------------------------------------------------------------------
"""

import json
import os
import time
from typing import Any, Dict, List

from google import genai
from google.genai import types

from config import GEMINI_MODEL


def _truncate_fallback(text: str, max_lines: int = 6, max_chars: int = 350) -> str:
    """AI 요약 실패 시 텔레그램 원문이 웹/알림에 지나치게 길게 출력되는 것을 방지한다."""
    if not text:
        return "최근 수집된 글로벌 뉴스정리가 없습니다."
    lines = [line.strip() for line in text.splitlines() if line.strip()][:max_lines]
    short = "\n".join(lines)
    if len(short) > max_chars:
        short = short[:max_chars].rstrip() + "..."
    return f"[AI 요약 실패 - 최신 원문 일부]\n{short}"


def generate_daily_ai_analysis(
    indices_text: str,
    yields_text: str,
    fng_data: Dict[str, Any],
    telegram_raw: str,
    signals: List[Dict[str, Any]],
    us_date_str: str,
    max_retries: int = 2,
) -> Dict[str, Any]:
    """
    거시 지표, 텔레그램 뉴스 원문, 확정된 5트랙 시그널을 한 번에 전달해
    4가지 텍스트 산출물을 JSON으로 생성한다.

    Returns:
        {
            "macro_one_liner": "💡 시장 심리·리스크 선호도 한 줄 진단 (50~65자)",
            "telegram_summary": "글로벌 주요 뉴스정리 핵심 3~4줄 요약 (- 불릿)",
            "portfolio_brief": "오늘 포트폴리오 전반에 대한 1~2문장 총평",
            "action_comments": {"티커": "확정 시그널 기반 1~2문장 행동 가이드"}
        }
    """
    fallback = {
        "macro_one_liner": "💡 [AI 진단 생략] 기계적 시장 지표와 룰 시그널을 직접 확인하세요.",
        "telegram_summary": _truncate_fallback(telegram_raw),
        "portfolio_brief": "AI 해설을 불러오지 못해 파이썬 룰 엔진의 확정 시그널과 수치만 표시합니다.",
        "action_comments": {},
    }

    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        print("⚠️ GEMINI_API_KEY 환경 변수가 없어 AI 해설을 생략합니다.")
        return fallback

    # 토큰 절약을 위해 실제 액션/주의가 뜬 종목은 상세 JSON으로, 홀딩·현금은 티커 목록만 전달
    action_targets = [
        s for s in signals
        if s["signal"] not in ("[홀딩]", "[데이터 없음]", "[현금 보유]")
    ]
    holding_tickers = [s["ticker"] for s in signals if s["signal"] == "[홀딩]"]
    cash_tickers = [s["ticker"] for s in signals if s["signal"] == "[현금 보유]"]

    prompt = f"""
    기준일(미국 증시): {us_date_str}
    너는 퀀트 자산관리 시스템의 '수석 매크로·해설 애널리스트'다.
    모든 종목의 매매 시그널은 이미 파이썬 룰 엔진이 100% 확정했다.
    너는 확정된 시그널을 절대 변경하거나 반박하지 말고, 아래 5개 전략 트랙의 의도와
    거시 경제 맥락을 연결해 간결하고 사실 기반의 한국어 해설만 작성하라.

    [전략 트랙별 해설 원칙]
    - 장기: 단기 변동성 무시, 적립 유지 관점
    - 추세단기: 알트코인·고베타주. 추세 이탈([전량 매도]) 시 기계적 손절 강조, 물타기 권유 절대 금지
    - 역발상우량: BTC·핵심 빅테크. 공포 구간 과매도([매수]) 시 분할 진입, 단순 하락([주의/관망]) 시 추격 매수 자제
    - 헷징: 장기 보유 시 음의 복리 위험 경고, 급등([차익 실현]) 시 즉각 청산 강조
    - 현금: USD/KRW 등 현금성 예수금(대기자금). 절대 개별 주식이나 ETF(예: USD 반도체 ETF)로 오인해 매매 의견을 내지 말 것

    [1. 주요 시장 지수]
    {indices_text}

    [2. 미 국채 금리]
    {yields_text}

    [3. 시장 심리 지표]
    {fng_data.get("text", "")}
    (공포탐욕: {fng_data.get("score", 50)}점 / 풋콜비율: {fng_data.get("pc_ratio", 1.0):.2f} / 하이일드 스프레드: {fng_data.get("hy_spread", 2.0):.2f}%)

    [4. 텔레그램 '글로벌 주요 뉴스정리' 원문]
    {telegram_raw}

    [5. 룰 엔진 확정 액션·주의 종목 (JSON)]
    {json.dumps(action_targets, ensure_ascii=False, indent=2)}

    [6. 룰 엔진 확정 홀딩 종목]
    {holding_tickers}

    [7. 보유 현금성 자산(예수금)]
    {cash_tickers}

    반드시 아래 JSON 스키마만 출력하라 (추가 설명·마크다운 코드블록 금지):
    {{
      "macro_one_liner": "💡 지수·금리·시장심리를 종합한 현재 리스크 선호도 한 줄 진단 (50~65자 이내)",
      "telegram_summary": "텔레그램 글로벌 주요 뉴스정리 핵심 3~4줄 팩트 요약 (전체 250자 이내, 각 줄 '- '로 시작, 줄바꿈은 \\n 사용. 원문에 뉴스가 없다면 '최근 수집된 글로벌 뉴스정리가 없습니다.' 출력)",
      "portfolio_brief": "확정된 시그널 분포와 시장 분위기를 종합한 오늘의 포트폴리오 총평 (1~2문장)",
      "action_comments": {{
        "티커명": "확정된 시그널과 실제 지표 수치(EMA/BB/MACD/RSI 등)를 근거로 한 1~2문장 실행 가이드"
      }}
    }}
    """

    client = genai.Client(api_key=api_key)

    for attempt in range(max_retries + 1):
        try:
            response = client.models.generate_content(
                model=GEMINI_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.2,  # 일관된 팩트 위주 어조 유지
                ),
            )
            raw_text = (response.text or "").replace("```json", "").replace("```", "").strip()
            parsed = json.loads(raw_text)

          # 필수 키 누락 시에도 안전하게 동작하도록 변수 분리 후 병합
            macro_line = parsed.get("macro_one_liner") or fallback["macro_one_liner"]
            tg_summary = parsed.get("telegram_summary") or fallback["telegram_summary"]
            pf_brief = parsed.get("portfolio_brief") or fallback["portfolio_brief"]
            comments = parsed.get("action_comments")

            return {
                "macro_one_liner": str(macro_line),
                "telegram_summary": str(tg_summary),
                "portfolio_brief": str(pf_brief),
                "action_comments": comments if isinstance(comments, dict) else {},
            }

        except Exception as e:
            if "429" in str(e) and attempt < max_retries:
                wait_sec = 10 * (attempt + 1)
                print(f"⚠️ Gemini 429 제한, {wait_sec}초 후 재시도 ({attempt + 1}/{max_retries})")
                time.sleep(wait_sec)
                continue

            print(f"❌ Gemini AI 분석 생성 실패 (폴백 모드로 진행): {e}")
            return fallback

    return fallback
