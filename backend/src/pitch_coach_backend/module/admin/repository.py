"""관리자 콘솔 집계 쿼리. 읽기만 한다."""

import uuid
from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    ColumnElement,
    Integer,
    Select,
    case,
    cast,
    distinct,
    extract,
    func,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import InstrumentedAttribute, Session

from pitch_coach_backend.core.config import settings
from pitch_coach_backend.module.chat.entity import ChatDiagnostic, ChatRunLog
from pitch_coach_backend.module.pitch.entity import (
    CoachingPlan,
    Pitch,
    ScriptSlide,
    ScriptVersion,
    StandardAnalyses,
    Standards,
)
from pitch_coach_backend.module.service_feedback.entity import TakeSurvey, UserSuggestion
from pitch_coach_backend.module.take.entity import (
    Calibration,
    CoachEvent,
    Take,
    TakeAIResults,
    TakeMetricSecond,
    TakeSummary,
    TakeTranscriptSegment,
)
from pitch_coach_backend.module.take.repository import last_active_at
from pitch_coach_backend.module.take.states import (
    COVERAGE_CANDIDATE_KIND,
    COVERAGE_KIND,
    REVIEW,
    TAKE_RESULT,
)
from pitch_coach_backend.module.user.entity import User

# 일별 집계의 날짜 기준. 사용자가 모두 한국에 있다.
# SQL 은 DB 가 아는 시간대 이름을, 파이썬은 고정 오프셋을 쓴다.
# 컨테이너에 시간대 자료가 없어도 되게. 한국은 일광 절약 시간이 없어 둘이 같다
DAY_TIMEZONE = "Asia/Seoul"

# 실제로 연습한 시간(초). duration_sec 은 분석 결과가 와야 채워진다.
# 그 전에는 시작 · 끝 시각으로 잰다.
_RAW_ELAPSED_SEC = func.coalesce(
    Take.duration_sec, extract("epoch", Take.ended_at - Take.started_at)
)
# 시작 시각은 FE 시계, 자동 종료 · 이탈의 끝 시각은 서버 시계라 어긋나면 음수가 된다.
# 음수는 못 잰 것으로 본다. Take 최대 길이보다 길면 그 길이로 자른다.
# 시각 범위 검사(#621) 전에 저장된 0001년 같은 시작 시각이 합계 · 평균을 망가뜨리지 않게.
# 못 쟀거나 둘 다 없으면(시작 전 · 진행 중) NULL 이라 모든 합계 · 평균에서 똑같이 빠진다
ELAPSED_SEC: ColumnElement[Any] = case(
    (
        _RAW_ELAPSED_SEC >= 0,
        func.least(_RAW_ELAPSED_SEC, settings.take_max_duration_sec),
    )
)
# 입력 검증(#147) 전에 만든 Take 는 목표가 0 이하일 수 있다.
# 0 으로 나누면 쿼리가 실패하니 비율에서 뺀다
_GOAL_SEC = case((Take.goal_time_sec > 0, Take.goal_time_sec))


def count_users(db: Session, since: datetime) -> tuple[int, int]:
    """(전체, `since` 뒤에 가입한 수)."""
    return _count_total_and_since(db, User.created_at, since)


def count_takes(db: Session, since: datetime) -> tuple[int, int]:
    """(전체, `since` 뒤에 만든 수)."""
    return _count_total_and_since(db, Take.created_at, since)


def count_takes_by(
    db: Session, column: InstrumentedAttribute[Any], *, ended_only: bool = False
) -> dict[str | None, int]:
    stmt = select(column, func.count()).group_by(column)
    if ended_only:
        stmt = stmt.where(Take.ended_at.is_not(None))
    return {value: count for value, count in db.execute(stmt).all()}


def take_breakdowns(db: Session) -> dict[str, dict[str | None, int]]:
    """Take 수를 상태 · 모드 · 대본 모드 · 끝난 이유별로 센다."""
    return {
        "by_status": count_takes_by(db, Take.status),
        "by_mode": count_takes_by(db, Take.mode),
        "by_script_mode": count_takes_by(db, Take.script_mode),
        "by_end_reason": count_takes_by(db, Take.end_reason, ended_only=True),
    }


def practice_time(db: Session) -> dict[str, int | float | None]:
    row = db.execute(
        select(
            func.count(ELAPSED_SEC).label("measured_takes"),
            func.coalesce(func.sum(ELAPSED_SEC), 0).label("total_sec"),
            func.avg(ELAPSED_SEC).label("avg_sec"),
            func.percentile_cont(0.5).within_group(ELAPSED_SEC).label("median_sec"),
            func.avg(ELAPSED_SEC / _GOAL_SEC).label("avg_goal_ratio"),
        )
    ).one()
    return dict(row._mapping)


def daily_signups(db: Session, since: datetime) -> dict[date, int]:
    return _count_per_day(db, User.created_at, since)


def daily_takes(db: Session, since: datetime) -> dict[date, int]:
    return _count_per_day(db, Take.created_at, since)


def list_users(db: Session, limit: int) -> list[dict[str, Any]]:
    """사용자별 발표 · 연습 수와 총 연습 시간. 최근에 연습한 사용자부터."""
    last_take_at = func.max(Take.created_at)
    rows = db.execute(
        select(
            User.id,
            User.name,
            User.email,
            User.created_at,
            func.count(distinct(Pitch.id)).label("pitch_count"),
            func.count(Take.id).label("take_count"),
            func.coalesce(func.sum(ELAPSED_SEC), 0).label("total_practice_sec"),
            last_take_at.label("last_take_at"),
        )
        .outerjoin(Pitch, Pitch.user_id == User.id)
        .outerjoin(Take, Take.pitch_id == Pitch.id)
        .group_by(User.id)
        .order_by(last_take_at.desc().nulls_last(), User.created_at.desc())
        .limit(limit)
    ).mappings()
    return [dict(row) for row in rows]


def list_takes(db: Session, *, status: str | None, limit: int) -> list[dict[str, Any]]:
    """최근 Take 부터. status 를 주면 그 상태만."""
    stmt = _take_rows()
    if status is not None:
        stmt = stmt.where(Take.status == status)
    return _fetch(db, stmt.order_by(Take.created_at.desc()).limit(limit))


def list_stuck_takes(db: Session, active_before: datetime, limit: int) -> list[dict[str, Any]]:
    """진행 중(`RUNNING`)인데 `active_before` 뒤로 활동이 없는 Take. 오래된 것부터.

    활동 시각은 앱이 다시 뜰 때 떠난 Take 를 찾는 기준과 같다
    (`TakeRepository.running_takes_last_active`). 시작 시각만으로는 못 잰다.
    FE 가 발표를 끝낼 때에야 보내서 진행 중에는 비어 있다.

    시작 전(`READY`)은 넣지 않는다. 만든 지 10분이 지나면 `ready_sweep` 이 이탈로 끝낸다.
    분석 중(`ANALYZING`)은 `list_stalled_analyses` 가 분석 단계 시각으로 따로 본다.
    """
    active_at = last_active_at()
    stmt = _take_rows().where(Take.status == "RUNNING", active_at < active_before)
    return _fetch(db, stmt.order_by(active_at).limit(limit))


def stuck_take_last_active(
    db: Session, take_id: uuid.UUID, active_before: datetime
) -> datetime | None:
    """`list_stuck_takes` 와 같은 기준으로 멈춘 Take 의 마지막 활동 시각. 멈추지 않았으면 None."""
    active_at = last_active_at()
    return db.scalar(
        select(active_at).where(
            Take.id == take_id, Take.status == "RUNNING", active_at < active_before
        )
    )


def list_stalled_analyses(
    db: Session, *, stage_before: datetime, confirmation_before: datetime, limit: int
) -> list[dict[str, Any]]:
    waited_too_long = case(
        (
            Take.analysis_stage == "AWAITING_CONFIRMATION",
            Take.analysis_stage_at < confirmation_before,
        ),
        else_=Take.analysis_stage_at < stage_before,
    )
    stmt = _take_rows().where(
        Take.status == "ANALYZING",
        or_(
            Take.analysis_hold_reason.is_not(None),
            Take.analysis_stage_at.is_(None),
            waited_too_long,
        ),
    )
    return _fetch(db, stmt.order_by(Take.analysis_stage_at.asc().nulls_first()).limit(limit))


def take_status(db: Session, take_id: uuid.UUID) -> str | None:
    return db.scalar(select(Take.status).where(Take.id == take_id))


def take_view_consented(db: Session, take_id: uuid.UUID) -> bool:
    return bool(
        db.scalar(
            select(User.privacy_consent_at.is_not(None))
            .join(Pitch, Pitch.user_id == User.id)
            .join(Take, Take.pitch_id == Pitch.id)
            .where(Take.id == take_id)
        )
    )


def live_segments(
    db: Session, take_id: uuid.UUID, *, after_seq: int, limit: int
) -> list[dict[str, Any]]:
    stmt = (
        select(
            TakeTranscriptSegment.seq,
            TakeTranscriptSegment.stt_session_no,
            TakeTranscriptSegment.start_ms,
            TakeTranscriptSegment.end_ms,
            TakeTranscriptSegment.transcript,
            TakeTranscriptSegment.confidence,
            TakeTranscriptSegment.speech_final,
            TakeTranscriptSegment.words,
        )
        .where(TakeTranscriptSegment.take_id == take_id, TakeTranscriptSegment.seq > after_seq)
        .order_by(TakeTranscriptSegment.seq)
        .limit(limit)
    )
    return _fetch(db, stmt)


def live_seconds(
    db: Session, take_id: uuid.UUID, *, after_t_ms: int | None, limit: int
) -> list[dict[str, Any]]:
    stmt = select(
        TakeMetricSecond.t_ms,
        TakeMetricSecond.slide_number,
        TakeMetricSecond.gaze,
        TakeMetricSecond.voice,
        TakeMetricSecond.stt_status,
    ).where(TakeMetricSecond.take_id == take_id)
    if after_t_ms is not None:
        stmt = stmt.where(TakeMetricSecond.t_ms > after_t_ms)
    return _fetch(db, stmt.order_by(TakeMetricSecond.t_ms).limit(limit))


AI_RESULT_KINDS = (TAKE_RESULT, COVERAGE_KIND, COVERAGE_CANDIDATE_KIND, REVIEW)


def ai_results(db: Session, take_id: uuid.UUID) -> list[dict[str, Any]]:
    order = case(
        {kind: i for i, kind in enumerate(AI_RESULT_KINDS)},
        value=TakeAIResults.kind,
        else_=len(AI_RESULT_KINDS),
    )
    stmt = (
        select(
            TakeAIResults.kind,
            TakeAIResults.revision,
            TakeAIResults.created_at,
            TakeAIResults.payload,
            TakeAIResults.meta,
        )
        .where(TakeAIResults.take_id == take_id)
        .order_by(order, TakeAIResults.kind)
    )
    return _fetch(db, stmt)


def coach_events(db: Session, take_id: uuid.UUID, limit: int) -> list[dict[str, Any]]:
    stmt = (
        select(
            CoachEvent.seq,
            CoachEvent.t_ms,
            CoachEvent.kind,
            CoachEvent.event_id,
            CoachEvent.payload,
            CoachEvent.meta,
        )
        .where(CoachEvent.take_id == take_id)
        .order_by(CoachEvent.seq)
        .limit(limit)
    )
    return _fetch(db, stmt)


def take_summary(db: Session, take_id: uuid.UUID) -> TakeSummary | None:
    return db.get(TakeSummary, take_id)


def take_settings(db: Session, take_id: uuid.UUID) -> dict[str, Any] | None:
    row = (
        db.execute(
            select(
                Take.script_mode,
                Take.standard_version,
                Take.mission_ids,
                Take.raw_data_consent,
                Take.utterance_ends,
            ).where(Take.id == take_id)
        )
        .mappings()
        .first()
    )
    return None if row is None else dict(row)


def transcript_words(db: Session, take_id: uuid.UUID, limit: int) -> list[dict[str, Any]]:
    stmt = (
        select(
            TakeTranscriptSegment.seq,
            TakeTranscriptSegment.start_ms,
            TakeTranscriptSegment.end_ms,
            TakeTranscriptSegment.final_at_ms,
            TakeTranscriptSegment.words,
        )
        .where(TakeTranscriptSegment.take_id == take_id)
        .order_by(TakeTranscriptSegment.seq)
        .limit(limit)
    )
    return _fetch(db, stmt)


def take_script_slides(db: Session, take_id: uuid.UUID) -> list[dict[str, Any]]:
    stmt = (
        select(ScriptSlide.slide_number, ScriptSlide.full_content)
        .join(Take, Take.script_version_id == ScriptSlide.script_version_id)
        .where(Take.id == take_id)
        .order_by(ScriptSlide.slide_number)
    )
    return _fetch(db, stmt)


def calibration(db: Session, take_id: uuid.UUID) -> Calibration | None:
    return db.scalar(select(Calibration).where(Calibration.take_id == take_id))


def count_metric_seconds(db: Session, take_id: uuid.UUID) -> int:
    stmt = select(func.count()).where(TakeMetricSecond.take_id == take_id)
    return db.scalar(stmt) or 0


def pitch_exists(db: Session, pitch_id: uuid.UUID) -> bool:
    return db.scalar(select(Pitch.id).where(Pitch.id == pitch_id)) is not None


def script_versions(db: Session, pitch_id: uuid.UUID) -> list[dict[str, Any]]:
    slides = (
        select(
            ScriptSlide.script_version_id,
            func.count().label("slide_count"),
            func.count(ScriptSlide.rubric).label("rubric_slide_count"),
            func.array_agg(aggregate_order_by(ScriptSlide.slide_number, ScriptSlide.slide_number))
            .filter(ScriptSlide.rubric.is_(None))
            .label("missing_rubric_slides"),
        )
        # 이 발표의 버전만 센다. 조건 없이 묶으면 모든 사용자의 장을 집계한 뒤 바깥에서 거른다
        .where(
            ScriptSlide.script_version_id.in_(
                select(ScriptVersion.id).where(ScriptVersion.pitch_id == pitch_id)
            )
        )
        .group_by(ScriptSlide.script_version_id)
        .subquery()
    )
    stmt = (
        select(
            ScriptVersion.version,
            ScriptVersion.created_at,
            ScriptVersion.parse_status,
            ScriptVersion.parse_error,
            ScriptVersion.parse_requested_at,
            ScriptVersion.rubric_status,
            ScriptVersion.rubric_requested_at,
            ScriptVersion.rubric_retry_used,
            func.coalesce(slides.c.slide_count, 0).label("slide_count"),
            func.coalesce(slides.c.rubric_slide_count, 0).label("rubric_slide_count"),
            slides.c.missing_rubric_slides,
        )
        .outerjoin(slides, slides.c.script_version_id == ScriptVersion.id)
        .where(ScriptVersion.pitch_id == pitch_id)
        .order_by(ScriptVersion.version.desc())
    )
    return _fetch(db, stmt)


def standard_criteria_counts(db: Session, pitch_id: uuid.UUID) -> dict[int, int]:
    rows = db.execute(
        select(Standards.version, func.count())
        .where(Standards.pitch_id == pitch_id)
        .group_by(Standards.version)
    ).all()
    return {version: count for version, count in rows}


def standard_analyses(db: Session, pitch_id: uuid.UUID) -> list[dict[str, Any]]:
    stmt = select(
        StandardAnalyses.version,
        StandardAnalyses.script_used,
        StandardAnalyses.targets,
        StandardAnalyses.excluded,
        StandardAnalyses.values,
        StandardAnalyses.meta,
        StandardAnalyses.updated_at.label("analyzed_at"),
    ).where(StandardAnalyses.pitch_id == pitch_id)
    return _fetch(db, stmt)


def coaching_plans(db: Session, pitch_id: uuid.UUID, limit: int) -> list[dict[str, Any]]:
    stmt = (
        select(
            CoachingPlan.requested_at,
            CoachingPlan.source_take_id,
            CoachingPlan.script_version_id,
            CoachingPlan.target_ms,
            CoachingPlan.min_ms,
            CoachingPlan.max_ms,
            CoachingPlan.payload["fallback_reason"].astext.label("fallback_reason"),
            CoachingPlan.meta["model"].astext.label("model"),
            CoachingPlan.payload,
            CoachingPlan.meta,
        )
        .where(CoachingPlan.pitch_id == pitch_id)
        .order_by(CoachingPlan.requested_at.desc())
        .limit(limit)
    )
    return _fetch(db, stmt)


def _take_rows() -> Select[Any]:
    return (
        select(
            Take.id,
            Take.take_number,
            Take.pitch_id,
            Pitch.title.label("pitch_title"),
            User.name.label("user_name"),
            User.email.label("user_email"),
            Take.mode,
            Take.script_mode,
            Take.status,
            Take.end_reason,
            Take.created_at,
            Take.started_at,
            Take.ended_at,
            ELAPSED_SEC.label("elapsed_sec"),
            Take.goal_time_sec,
            Take.analysis_stage,
            Take.analysis_stage_at,
            Take.review_status,
            Take.analysis_hold_reason,
        )
        .join(Pitch, Pitch.id == Take.pitch_id)
        .join(User, User.id == Pitch.user_id)
    )


def _fetch(db: Session, stmt: Select[Any]) -> list[dict[str, Any]]:
    return [dict(row) for row in db.execute(stmt).mappings()]


def _fetch_page(db: Session, stmt: Select[Any], limit: int, offset: int) -> list[dict[str, Any]]:
    """한 행 더 읽는다. `service._page` 가 이것으로 다음 쪽이 있는지 안다."""
    return _fetch(db, stmt.offset(offset).limit(limit + 1))


def _count_total_and_since(
    db: Session, created_at: InstrumentedAttribute[datetime], since: datetime
) -> tuple[int, int]:
    total, recent = db.execute(select(func.count(), func.count().filter(created_at >= since))).one()
    return int(total), int(recent)


def _count_per_day(
    db: Session, created_at: InstrumentedAttribute[datetime], since: datetime
) -> dict[date, int]:
    day = func.date(func.timezone(DAY_TIMEZONE, created_at))
    rows = db.execute(select(day, func.count()).where(created_at >= since).group_by(day)).all()
    return {value: count for value, count in rows}


def take_survey_summary(db: Session) -> list[dict[str, Any]]:
    """문항 버전별 (응답 수, 정확도 평균, 유용성 평균). 탈퇴 뒤 보관한 응답도 센다."""
    return _fetch(
        db,
        select(
            TakeSurvey.question_version,
            func.count(TakeSurvey.id).label("survey_count"),
            func.avg(TakeSurvey.accuracy_rating).label("avg_accuracy"),
            func.avg(TakeSurvey.usefulness_rating).label("avg_usefulness"),
        )
        .group_by(TakeSurvey.question_version)
        .order_by(TakeSurvey.question_version.desc()),
    )


def list_take_surveys(db: Session, *, limit: int, offset: int) -> list[dict[str, Any]]:
    stmt = (
        select(
            TakeSurvey.id,
            TakeSurvey.user_id,
            TakeSurvey.take_id,
            Pitch.title.label("pitch_title"),
            Take.take_number,
            TakeSurvey.accuracy_rating,
            TakeSurvey.usefulness_rating,
            TakeSurvey.comment,
            TakeSurvey.question_version,
            TakeSurvey.created_at,
        )
        .outerjoin(Take, Take.id == TakeSurvey.take_id)
        .outerjoin(Pitch, Pitch.id == Take.pitch_id)
    )
    return _fetch_page(
        db, stmt.order_by(TakeSurvey.created_at.desc(), TakeSurvey.id.desc()), limit, offset
    )


def list_suggestions(
    db: Session,
    *,
    limit: int,
    offset: int,
    category: str | None = None,
    user_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    stmt = select(
        UserSuggestion.id,
        UserSuggestion.user_id,
        UserSuggestion.content,
        UserSuggestion.source,
        UserSuggestion.category,
        UserSuggestion.created_at,
    )
    if category is not None:
        stmt = stmt.where(UserSuggestion.category == category)
    if user_id is not None:
        stmt = stmt.where(UserSuggestion.user_id == user_id)
    return _fetch_page(
        db, stmt.order_by(UserSuggestion.created_at.desc(), UserSuggestion.id.desc()), limit, offset
    )


def chat_days(db: Session, since: date) -> list[dict[str, Any]]:
    """코치 대화 실행의 운영 기록을 날짜(한국 시간)별로 모은다. 대화 본문은 없다."""

    def count(status: str) -> ColumnElement[int]:
        return func.count().filter(ChatRunLog.status == status)

    rows = db.execute(
        select(
            ChatRunLog.day,
            func.count(distinct(ChatRunLog.user_id)).label("users"),
            func.count().label("runs"),
            count("DONE").label("done"),
            count("PARTIAL").label("partial"),
            count("REFUSED").label("refused"),
            count("FAILED").label("failed"),
            count("CANCELLED").label("cancelled"),
            count("EXPIRED").label("expired"),
            cast(func.round(func.avg(ChatRunLog.ms)), Integer).label("avg_ms"),
            # 상위 5% 시간은 그날 ms 를 정렬한 ceil(0.95 × N) 번째 값이다(chat-agent.md 12-3).
            # percentile_disc 가 같은 값을 준다
            func.percentile_disc(0.95).within_group(ChatRunLog.ms).label("p95_ms"),
            func.sum(ChatRunLog.input_tokens).label("input_tokens"),
            func.sum(ChatRunLog.output_tokens).label("output_tokens"),
            func.count()
            .filter(or_(ChatRunLog.input_tokens.is_(None), ChatRunLog.output_tokens.is_(None)))
            .label("tokens_missing"),
        )
        .where(ChatRunLog.day >= since)
        .group_by(ChatRunLog.day)
        .order_by(ChatRunLog.day.desc())
    ).mappings()
    return [dict(row) for row in rows]


def chat_view_consented(
    db: Session, *, run_id: uuid.UUID | None, conversation_id: uuid.UUID | None
) -> bool:
    stmt = select(User.chat_view_consent).join(ChatDiagnostic, ChatDiagnostic.user_id == User.id)
    if run_id is not None:
        stmt = stmt.where(ChatDiagnostic.run_id == run_id)
    if conversation_id is not None:
        stmt = stmt.where(ChatDiagnostic.conversation_id == conversation_id)
    return bool(db.scalar(stmt.limit(1)))


def chat_diagnostics(
    db: Session,
    *,
    run_id: uuid.UUID | None,
    conversation_id: uuid.UUID | None,
    limit: int,
    offset: int,
) -> list[ChatDiagnostic]:
    """진단 기록을 최신부터. 다음 쪽이 있는지 보려고 한 행 더 읽는다."""
    stmt = select(ChatDiagnostic)
    if run_id is not None:
        stmt = stmt.where(ChatDiagnostic.run_id == run_id)
    if conversation_id is not None:
        stmt = stmt.where(ChatDiagnostic.conversation_id == conversation_id)
    return list(
        db.scalars(
            stmt.order_by(
                ChatDiagnostic.received_at.desc(),
                ChatDiagnostic.turn_call.desc(),
                ChatDiagnostic.id.desc(),
            )
            .offset(offset)
            .limit(limit + 1)
        )
    )
