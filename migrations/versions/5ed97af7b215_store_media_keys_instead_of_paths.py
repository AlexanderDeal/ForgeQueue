"""store media keys instead of paths

Revision ID: 5ed97af7b215
Revises: 8ab29cdfe7fc

Jobs now record object keys such as ``uploads/<uuid>.png``, which mean the
same thing on local disk and in S3, instead of filesystem paths that only
work where the API and workers share a directory.
"""

from collections.abc import Sequence

from alembic import op


revision: str = "5ed97af7b215"
down_revision: str | None = "8ab29cdfe7fc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Earlier versions wrote paths under a "storage" directory: relative from the
# API (storage/uploads/...), absolute from the Compose worker
# (/app/storage/results/...), and with backslashes when run on Windows.
# Normalize separators, then keep only what follows "storage/".
_LEGACY_PATH = r"'^(.*/)?storage/(uploads|results)/'"


def _paths_to_keys(column: str) -> None:
    normalized = f"replace({column}, '\\', '/')"
    op.execute(
        f"UPDATE jobs SET {column} = regexp_replace({normalized}, {_LEGACY_PATH}, '\\2/') "
        f"WHERE {normalized} ~ {_LEGACY_PATH}"
    )


def _keys_to_paths(column: str) -> None:
    # Relative paths resolve from the app's working directory (/app).
    op.execute(
        f"UPDATE jobs SET {column} = 'storage/' || {column} "
        f"WHERE {column} ~ '^(uploads|results)/'"
    )


def upgrade() -> None:
    op.alter_column("jobs", "input_path", new_column_name="input_key")
    op.alter_column("jobs", "output_path", new_column_name="output_key")
    _paths_to_keys("input_key")
    _paths_to_keys("output_key")


def downgrade() -> None:
    _keys_to_paths("input_key")
    _keys_to_paths("output_key")
    op.alter_column("jobs", "input_key", new_column_name="input_path")
    op.alter_column("jobs", "output_key", new_column_name="output_path")
