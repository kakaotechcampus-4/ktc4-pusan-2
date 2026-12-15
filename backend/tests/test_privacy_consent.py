import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from pitch_coach_backend.module.user.entity import User

CONSENTS = "/api/users/me/consents"


def test_consents_are_empty_until_the_user_agrees(client: TestClient, auth_headers: dict[str, str]):
    me = client.get("/api/users/me", headers=auth_headers).json()
    assert (me["privacy_consent_at"], me["privacy_consent_version"]) == (None, None)
    assert me["chat_view_consent"] is False

    body = {"privacy_consent_version": 1, "chat_view_consent": True}
    agreed = client.post(CONSENTS, json=body, headers=auth_headers)

    assert agreed.status_code == 200
    assert agreed.json()["privacy_consent_version"] == 1
    assert agreed.json()["privacy_consent_at"] is not None
    assert agreed.json()["chat_view_consent"] is True


def test_same_version_keeps_first_time_and_new_version_renews(
    client: TestClient, auth_headers: dict[str, str], db_session: Session, user_id: uuid.UUID
):
    past = datetime(2026, 10, 1, tzinfo=UTC)
    user = db_session.get(User, user_id)
    user.privacy_consent_version, user.privacy_consent_at = 1, past
    db_session.flush()

    body = {"privacy_consent_version": 1, "chat_view_consent": False}
    again = client.post(CONSENTS, json=body, headers=auth_headers)
    assert datetime.fromisoformat(again.json()["privacy_consent_at"]) == past

    renewed = client.post(
        CONSENTS, json={**body, "privacy_consent_version": 2}, headers=auth_headers
    )
    assert renewed.json()["privacy_consent_version"] == 2
    assert datetime.fromisoformat(renewed.json()["privacy_consent_at"]) > past


@pytest.mark.parametrize(
    "body",
    [
        {"privacy_consent_version": 1},
        {"chat_view_consent": True},
        {"privacy_consent_version": 0, "chat_view_consent": True},
    ],
)
def test_incomplete_or_invalid_consents_are_422(
    client: TestClient, auth_headers: dict[str, str], body
):
    assert client.post(CONSENTS, json=body, headers=auth_headers).status_code == 422


def test_my_page_changes_only_the_chat_view_consent(
    client: TestClient, auth_headers: dict[str, str]
):
    body = {"privacy_consent_version": 1, "chat_view_consent": True}
    client.post(CONSENTS, json=body, headers=auth_headers)

    changed = client.patch(
        "/api/users/me",
        json={"privacy_consent_version": 2, "chat_view_consent": False},
        headers=auth_headers,
    )

    assert changed.json()["chat_view_consent"] is False
    assert changed.json()["privacy_consent_version"] == 1


def test_db_keeps_time_and_version_together(db_session: Session, user_id: uuid.UUID):
    user = db_session.get(User, user_id)
    with pytest.raises(IntegrityError), db_session.begin_nested():
        user.privacy_consent_version = 1
        db_session.flush()
