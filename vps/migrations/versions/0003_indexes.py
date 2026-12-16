"""0003: indexes for the sweep, audit and admin queries (review m1)."""
from pathlib import Path

import sqlrun
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_SQL_FILE = Path(__file__).resolve().parent.parent / "sql" / "0003_indexes.sql"


def upgrade() -> None:
    sqlrun.execute_sql_file(op.get_bind(), _SQL_FILE)


def downgrade() -> None:
    raise RuntimeError("Down migrations are not supported; recreate the database instead")