"""Index for reading one run's track in time order (mission replay). Adds one index; no table or row is changed.
WRITTEN and checked on a fresh SQLite database with `alembic upgrade head`; NOT applied to any real PostgreSQL database (SQLite also adds it itself at startup)."""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op


revision: str = "20261214_flight_track_run_time_index"
down_revision: Union[str, Sequence[str], None] = "20261212_flight_track_samples"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NAME = "ix_flight_track_samples_execution_id_sampled_at"


def upgrade() -> None:
    op.create_index(NAME, "flight_track_samples", ["execution_id", "sampled_at"], if_not_exists=True)


def downgrade() -> None:
    op.drop_index(NAME, table_name="flight_track_samples", if_exists=True)
