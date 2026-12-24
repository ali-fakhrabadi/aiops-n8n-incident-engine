"""notification redelivery, append-only timeline

Revision ID: c81f5d0a9e37
Revises: 9b4e1d7c2a60
Create Date: 2026-12-24 09:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c81f5d0a9e37"
down_revision: str | Sequence[str] | None = "9b4e1d7c2a60"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "aiops_app"


def _for_the_app_role(statement: str) -> None:
    """Run it if the role exists: a test database may have the owner only."""
    op.execute(
        f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = '{APP_ROLE}') THEN
                {statement};
            END IF;
        END
        $$
        """
    )


def upgrade() -> None:
    op.add_column(
        "notifications",
        sa.Column("redeliveries", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("notifications", sa.Column("retry_at", sa.DateTime(timezone=True)))
    op.add_column(
        "notifications",
        sa.Column("silent", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_notifications_redeliveries"), "notifications", "redeliveries >= 0"
    )
    op.create_index(
        "ix_notifications_open",
        "notifications",
        ["created_at"],
        postgresql_where=sa.text("status IN ('pending', 'processing') OR retry_at IS NOT NULL"),
    )
    # The timeline is evidence: the application can add to it, not rewrite it. Nothing in
    # the application deletes incidents or notifications either.
    _for_the_app_role(f"REVOKE UPDATE, DELETE, TRUNCATE ON incident_events FROM {APP_ROLE}")
    _for_the_app_role(f"REVOKE DELETE, TRUNCATE ON incidents, notifications FROM {APP_ROLE}")


def downgrade() -> None:
    _for_the_app_role(f"GRANT DELETE ON incidents, notifications TO {APP_ROLE}")
    _for_the_app_role(f"GRANT UPDATE, DELETE ON incident_events TO {APP_ROLE}")
    op.drop_index("ix_notifications_open", table_name="notifications")
    op.drop_constraint(op.f("ck_notifications_redeliveries"), "notifications", type_="check")
    op.drop_column("notifications", "silent")
    op.drop_column("notifications", "retry_at")
    op.drop_column("notifications", "redeliveries")
