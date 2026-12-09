"""0002: settings, price index, price reports, admin log, pending_fee, commands.lot_id."""
from pathlib import Path

import sqlrun
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

_SQL_FILE = Path(__file__).resolve().parent.parent / "sql" / "0002_step2.sql"


def upgrade() -> None:
    sqlrun.execute_sql_file(op.get_bind(), _SQL_FILE)


def downgrade() -> None:
    raise RuntimeError("Down migrations are not supported; recreate the database instead")