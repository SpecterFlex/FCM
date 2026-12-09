"""0001: base schema, reference data and placeholder prices."""
from pathlib import Path

import sqlrun
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

_SQL_FILE = Path(__file__).resolve().parent.parent / "sql" / "0001_initial.sql"


def upgrade() -> None:
    sqlrun.execute_sql_file(op.get_bind(), _SQL_FILE)


def downgrade() -> None:
    raise RuntimeError("Down migrations are not supported; recreate the database instead")