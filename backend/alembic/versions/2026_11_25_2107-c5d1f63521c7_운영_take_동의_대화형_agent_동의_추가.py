"""운영 Take 동의 & 대화형 Agent 동의 추가

Revision ID: c5d1f63521c7
Revises: 220b37786136
Create Date: 2026-11-25 21:07:37.167647

"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from alembic_git_revisions import get_down_revision


# revision identifiers, used by Alembic.
revision: str = 'c5d1f63521c7'
down_revision: str | Sequence[str] | None = get_down_revision(revision)
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("privacy_consent_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("privacy_consent_version", sa.Integer(), nullable=True))
    op.add_column(
        "users",
        sa.Column("chat_view_consent", sa.Boolean(), server_default="false", nullable=False),
    )
    op.create_check_constraint(
        "ck_users_privacy_consent",
        "users",
        "(privacy_consent_at IS NULL) = (privacy_consent_version IS NULL)",
    )


def downgrade() -> None:
    op.drop_constraint("ck_users_privacy_consent", "users", type_="check")
    op.drop_column("users", "chat_view_consent")
    op.drop_column("users", "privacy_consent_version")
    op.drop_column("users", "privacy_consent_at")
