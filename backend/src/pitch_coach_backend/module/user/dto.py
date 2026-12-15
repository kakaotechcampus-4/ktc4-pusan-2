import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from pitch_coach_backend.core.limits import INT4_MAX


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    email: str
    name: str
    # 1초 원자료를 Take 가 끝난 뒤에도 남겨 다시 쓰는 것에 대한 동의 (마이페이지)
    raw_data_consent: bool
    # 사용자 테스트 참여 동의. 동의하지 않았으면 둘 다 null 이다
    test_consent_at: datetime | None
    test_consent_version: int | None
    privacy_consent_at: datetime | None
    privacy_consent_version: int | None
    chat_view_consent: bool
    # First Take 튜토리얼 리포트를 받은 시각. 계정당 한 번이고 받지 않았으면 null 이다.
    # FE 홈이 튜토리얼을 아직 권할지 가린다 (샘플 발표를 지워도 남는다)
    tutorial_report_at: datetime | None


class UserConsentRequest(BaseModel):
    privacy_consent_version: Annotated[int, Field(strict=True, ge=1, le=INT4_MAX)]
    chat_view_consent: bool


class UserSettingsUpdate(BaseModel):
    """마이페이지 설정. 보낸 칸만 바꾼다."""

    raw_data_consent: bool | None = None
    # 동의한 안내문 버전. 철회는 받지 않는다
    test_consent_version: Annotated[int, Field(strict=True, ge=1, le=INT4_MAX)] | None = None
    chat_view_consent: bool | None = None
