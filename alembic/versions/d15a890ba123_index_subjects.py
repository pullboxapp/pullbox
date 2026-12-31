"""Index existing issue and story rows without changing their ownership or labels."""

import sqlalchemy as sa

from alembic import op
from pullbox.services.subject_index_v1 import index_subjects

revision = "d15a890ba123"
down_revision = "c04978fa9012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    issues = sa.table("issues", sa.column("id"))
    cursor = None
    while True:
        stmt = sa.select(issues.c.id).order_by(issues.c.id).limit(200)
        if cursor is not None:
            stmt = stmt.where(issues.c.id > cursor)
        ids = tuple(db.scalars(stmt))
        if not ids:
            return
        index_subjects(db, ids)
        cursor = ids[-1]


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT 1 FROM library_subjects LIMIT 1")):
        raise RuntimeError("Downgrade would discard subject identities. Restore the backup.")
