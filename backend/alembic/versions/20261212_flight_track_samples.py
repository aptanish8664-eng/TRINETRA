"""Flown positions for mission replay: one sample per second per aircraft while its run is active. Creates one new table only.
WRITTEN and checked on a fresh SQLite database with `alembic upgrade head`; NOT applied to any real PostgreSQL database (SQLite also creates it itself at startup)."""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261212_flight_track_samples"
down_revision: Union[str, Sequence[str], None] = "20261119_operator_state"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "flight_track_samples",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("execution_id", sa.String(), sa.ForeignKey("mission_executions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("deployment_id", sa.String(64), nullable=False),
        sa.Column("aircraft_id", sa.String(16), nullable=False),
        sa.Column("sampled_at", sa.DateTime(), nullable=False),
        sa.Column("latitude", sa.Float(), nullable=False),
        sa.Column("longitude", sa.Float(), nullable=False),
        sa.Column("relative_altitude_m", sa.Float(), nullable=True),
        sa.Column("armed", sa.Boolean(), nullable=True),
    )
    for column in ("execution_id", "deployment_id", "sampled_at"):
        op.create_index(f"ix_flight_track_samples_{column}", "flight_track_samples", [column])


def downgrade() -> None:
    op.drop_table("flight_track_samples")
