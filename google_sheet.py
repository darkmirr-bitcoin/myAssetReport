"""
google_sheet.py
------------------------------------------------------------------
구글 스프레드시트(Google Sheets) 읽기/쓰기를 전담하는 모듈.
- 구형 oauth2client 대신 gspread 내장 google-auth 인증 방식 사용
- 시트 쓰기 시 호출 측 DataFrame을 변형(mutate)하지 않도록 복사본 처리
------------------------------------------------------------------
"""

import json
import os
from typing import Optional, Tuple

import gspread
import pandas as pd

from config import GOOGLE_SHEET_SCOPES, SHEET_HISTORY, SHEET_TODAY


class GoogleSheetManager:
    """구글 시트 API와 통신하여 각 자산 탭, Today, History 탭을 관리하는 클래스."""

    def __init__(self, spreadsheet_id: str):
        """
        환경 변수(GCP_CREDENTIALS)에 저장된 서비스 계정 JSON으로 인증 후 문서를 연다.

        Args:
            spreadsheet_id: 구글 스프레드시트 고유 키
        """
        creds_json = os.environ.get("GCP_CREDENTIALS")
        if not creds_json:
            raise ValueError("❌ GCP_CREDENTIALS 환경 변수가 설정되지 않았습니다.")

        creds_dict = json.loads(creds_json)
        # gspread 공식 인증 메서드 (google-auth 기반, oauth2client 불필요)
        self.client = gspread.service_account_from_dict(
            creds_dict,
            scopes=GOOGLE_SHEET_SCOPES,
        )
        self.doc = self.client.open_by_key(spreadsheet_id)

    def get_sheet_data(self, sheet_name: str) -> Tuple[pd.DataFrame, Optional[gspread.Worksheet]]:
        """
        특정 탭의 전체 셀을 읽어 첫 행을 컬럼으로 하는 DataFrame과 Worksheet 객체를 반환한다.
        탭이 없거나 비어 있으면 빈 DataFrame을 안전하게 반환한다.
        """
        try:
            worksheet = self.doc.worksheet(sheet_name)
            values = worksheet.get_all_values()
            if not values:
                return pd.DataFrame(), worksheet

            # 빈 헤더 셀이 있을 경우 컬럼 충돌 방지를 위해 Unnamed_인덱스 부여
            headers = [
                str(col).strip() if str(col).strip() != "" else f"Unnamed_{i}"
                for i, col in enumerate(values[0])
            ]
            df = pd.DataFrame(values[1:], columns=headers)
            return df, worksheet

        except gspread.exceptions.WorksheetNotFound:
            print(f"⚠️ [{sheet_name}] 시트 탭을 찾을 수 없습니다.")
            return pd.DataFrame(), None

    def update_sheet(self, worksheet: Optional[gspread.Worksheet], df: pd.DataFrame) -> None:
        """
        DataFrame 전체를 해당 워크시트에 덮어쓴다.
        원본 DataFrame의 숫자형 타입이 망가지지 않도록 복사본에서 결측치(NaN)를 빈 문자열로 치환한다.
        """
        if worksheet is None or df is None or df.empty:
            return

        # 원본 보호를 위해 복사 후 object 타입 변환 및 NaN 치환
        safe_df = df.copy().astype(object).where(pd.notna(df), "")
        update_data = [safe_df.columns.tolist()] + safe_df.values.tolist()

        worksheet.clear()
        worksheet.update(values=update_data, range_name="A1")

    def get_previous_today_summary(self) -> Optional[pd.DataFrame]:
        """
        전일 대비 평가금액 변동폭 계산을 위해 갱신 직전의 'Today' 탭 데이터를 읽어온다.
        """
        df, _ = self.get_sheet_data(SHEET_TODAY)
        if not df.empty:
            return df
        return None

    def append_rows_to_history(self, df_to_append: pd.DataFrame) -> None:
        """
        종목별 스냅샷 DataFrame을 'History' 탭 맨 아래에 일괄 추가한다.
        """
        if df_to_append is None or df_to_append.empty:
            return

        try:
            worksheet = self.doc.worksheet(SHEET_HISTORY)
            safe_df = df_to_append.copy().astype(object).where(pd.notna(df_to_append), "")
            data_list = safe_df.values.tolist()
            worksheet.append_rows(data_list)
            print(f"✅ History 탭에 {len(data_list)}개 종목 스냅샷 누적 완료!")
        except Exception as e:
            print(f"⚠️ History 탭 업데이트 실패: {e}")
