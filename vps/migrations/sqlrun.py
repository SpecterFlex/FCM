"""Execute a .sql migration file statement by statement.

Rules (spec section 13.5):
- statements are separated by ';' followed by a newline;
- lines whose first non-space characters are '--' are comments and are dropped;
- the SQL files must not contain ';' inside string literals or function bodies.
"""
from pathlib import Path

from sqlalchemy import text


def split_statements(sql: str) -> list[str]:
    """Split raw SQL text into individual statements."""
    text = sql.replace("\r\n", "\n").replace("\r", "\n")
    kept = [line for line in text.split("\n") if not line.strip().startswith("--")]
    statements: list[str] = []
    for chunk in "\n".join(kept).split(";\n"):
        chunk = chunk.strip()
        if chunk:
            if chunk.endswith(";"):
                chunk = chunk[:-1].strip()
            if chunk:
                statements.append(chunk)
    # A trailing statement may end with ';' at end-of-file without a newline.
    return statements


def execute_sql_file(connection, path: str | Path) -> int:
    """Run every statement of the file on the given connection. Returns count."""
    sql = Path(path).read_text(encoding="utf-8")
    count = 0
    for statement in split_statements(sql):
        connection.execute(text(statement))
        count += 1
    return count