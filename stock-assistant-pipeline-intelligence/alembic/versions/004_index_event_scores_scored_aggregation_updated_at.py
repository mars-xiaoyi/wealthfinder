"""Index event_scores on scored_aggregation_updated_at

Revision ID: 004
Revises: 003
Create Date: 2026-12-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "004"
down_revision: str | None = "003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # For the cache's full build, which reads only the scores inside its retention window.
    op.execute(
        "CREATE INDEX idx_event_scores_scored_aggregation_updated_at "
        "ON event_scores (scored_aggregation_updated_at)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX idx_event_scores_scored_aggregation_updated_at")
