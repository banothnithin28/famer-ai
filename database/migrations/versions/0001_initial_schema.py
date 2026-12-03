from __future__ import annotations

from pathlib import Path

from alembic import op


revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    if op.get_bind().dialect.name != "postgresql":
        raise RuntimeError("The initial schema migration requires PostgreSQL.")

    schema_file = (
        Path(__file__).resolve().parents[1]
        / "staging"
        / "001_initial_schema.sql"
    )
    schema_sql = "\n".join(
        line
        for line in schema_file.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("--")
    )
    for statement in schema_sql.split(";"):
        statement = statement.strip()
        if statement:
            op.execute(statement)


def downgrade() -> None:
    raise RuntimeError("The initial schema migration is intentionally irreversible.")
