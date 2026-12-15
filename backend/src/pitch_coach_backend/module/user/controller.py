import uuid
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Response, status
from sqlalchemy.orm import Session

from pitch_coach_backend.core.database import get_db
from pitch_coach_backend.module import hooks
from pitch_coach_backend.module.auth.controller import clear_session_cookies
from pitch_coach_backend.module.auth.dependencies import CurrentUser
from pitch_coach_backend.module.chat import turn_runner
from pitch_coach_backend.module.chat.service.withdraw import release_user_runs
from pitch_coach_backend.module.pitch.service.pitch import (
    delete_pitch_files,
    reserve_user_pitch_deletions,
)
from pitch_coach_backend.module.user import service
from pitch_coach_backend.module.user.dto import (
    UserConsentRequest,
    UserResponse,
    UserSettingsUpdate,
)

router = APIRouter(prefix="/users", tags=["users"])


async def _stop_turns(run_ids: list[uuid.UUID]) -> None:
    # 대화 턴은 이벤트 루프의 태스크라 응답을 보낸 뒤(커밋이 끝난 뒤) 루프에서 끊는다
    for run_id in run_ids:
        turn_runner.cancel(run_id)


@router.get("/me", response_model=UserResponse, summary="내 정보")
def read_me(current_user: CurrentUser) -> UserResponse:
    """Access JWT 로 인증한다. entity 를 그대로 돌려주고 response_model 이 변환한다."""
    return current_user


@router.post("/me/consents", response_model=UserResponse, summary="로그인 후 동의")
def submit_consents(
    current_user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: UserConsentRequest,
) -> UserResponse:
    return service.save_consents(
        db,
        current_user,
        privacy_consent_version=body.privacy_consent_version,
        chat_view_consent=body.chat_view_consent,
    )


@router.patch("/me", response_model=UserResponse, summary="내 설정 바꾸기")
def update_me(
    current_user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    body: UserSettingsUpdate,
) -> UserResponse:
    """보낸 칸만 바꾼다. Bearer 헤더로 인증하므로 CSRF 검사는 하지 않는다."""
    return service.update_settings(
        db,
        current_user,
        raw_data_consent=body.raw_data_consent,
        test_consent_version=body.test_consent_version,
        chat_view_consent=body.chat_view_consent,
    )


@router.delete("/me", status_code=status.HTTP_204_NO_CONTENT, summary="회원 탈퇴")
def withdraw(
    current_user: CurrentUser,
    db: Annotated[Session, Depends(get_db)],
    response: Response,
    background_tasks: BackgroundTasks,
) -> None:
    """회원과 그 데이터를 바로 지운다. 되살릴 수 없다.

    이미 발급된 Access 는 사용자가 없어 401 이 난다.
    Bearer 헤더로 인증하므로 CSRF 검사는 하지 않는다.
    """
    run_ids = release_user_runs(db, current_user.id)
    pitch_ids, take_ids = reserve_user_pitch_deletions(db, current_user.id)
    service.delete(db, current_user)
    # 발표 삭제와 같다. 진행 중이던 Take 의 실시간 STT 를 끊고, 발표자료 파일은 응답 뒤에 지운다
    hooks.live_takes().discard(take_ids)
    # 돌던 대화 턴도 끊어 열린 AI 연결과 대화 자리를 돌려준다 (chat-agent.md 6-13)
    if run_ids:
        background_tasks.add_task(_stop_turns, run_ids)
    for pitch_id in pitch_ids:
        background_tasks.add_task(delete_pitch_files, pitch_id)
    clear_session_cookies(response)
