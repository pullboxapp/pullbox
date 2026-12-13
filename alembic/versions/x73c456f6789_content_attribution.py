"""Keep credited names, literal credits and labels on their exact issue content."""

import sqlalchemy as sa

from alembic import op

revision = "x73c456f6789"
down_revision = "w62b345e5678"
branch_labels = None
depends_on = None


def _base_columns() -> list[sa.Column]:
    return [
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "content_id",
            sa.Integer,
            sa.ForeignKey("issue_contents.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("position", sa.Integer, nullable=False),
    ]


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE issue_contents SET id=id WHERE 1=0")
    op.create_table(
        "content_credits",
        *_base_columns(),
        sa.Column("role", sa.String(100), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=True),
        sa.Column("role_external_id", sa.String(255), nullable=True),
        sa.Column("creator_external_id", sa.String(255), nullable=True),
        sa.Column("name_external_id", sa.String(255), nullable=True),
        sa.Column("creator_name", sa.String(255), nullable=True),
        sa.Column("credit_name", sa.String(255), nullable=True),
        sa.Column("literal_text", sa.Text, nullable=True),
        sa.Column("credited_as", sa.String(255), nullable=True),
        sa.Column("signed_as", sa.String(255), nullable=True),
        sa.Column("signature_external_id", sa.String(255), nullable=True),
        sa.Column("sourced_by", sa.String(255), nullable=True),
        sa.Column(
            "uncertain", sa.Boolean(create_constraint=True, name="ck_cc_uncertain"), nullable=True
        ),
        sa.Column(
            "is_credited",
            sa.Boolean(create_constraint=True, name="ck_cc_is_credited"),
            nullable=True,
        ),
        sa.Column(
            "is_signed", sa.Boolean(create_constraint=True, name="ck_cc_is_signed"), nullable=True
        ),
        sa.Column(
            "is_sourced", sa.Boolean(create_constraint=True, name="ck_cc_is_sourced"), nullable=True
        ),
        sa.UniqueConstraint("content_id", "position", name="uq_content_credit_position"),
        sa.UniqueConstraint("content_id", "external_id", name="uq_content_credit_external"),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_content_credit_position"),
        sa.CheckConstraint("length(role) BETWEEN 1 AND 100", name="ck_content_credit_role"),
        sa.CheckConstraint(
            "(external_id IS NOT NULL AND creator_external_id IS NOT NULL "
            "AND name_external_id IS NOT NULL AND role_external_id IS NOT NULL "
            "AND creator_name IS NOT NULL AND literal_text IS NULL) OR "
            "(external_id IS NULL AND creator_external_id IS NULL AND name_external_id IS NULL "
            "AND role_external_id IS NULL AND creator_name IS NULL AND literal_text IS NOT NULL)",
            name="ck_content_credit_evidence",
        ),
    )
    op.create_table(
        "content_labels",
        *_base_columns(),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column(
            "label_id",
            sa.Integer,
            sa.ForeignKey("issue_label_names.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("external_id", sa.String(255), nullable=True),
        sa.UniqueConstraint("content_id", "kind", "position", name="uq_content_label_position"),
        sa.UniqueConstraint("content_id", "kind", "label_id", name="uq_content_label_name"),
        sa.UniqueConstraint("content_id", "kind", "external_id", name="uq_content_label_external"),
        sa.CheckConstraint("position BETWEEN 0 AND 127", name="ck_content_label_position"),
        sa.CheckConstraint(
            "(kind='genres' AND external_id IS NULL) OR "
            "(kind='keywords' AND external_id IS NOT NULL)",
            name="ck_content_label_kind",
        ),
    )


def downgrade() -> None:
    db = op.get_bind()
    if db.execute(
        sa.text("SELECT 1 FROM content_credits UNION ALL SELECT 1 FROM content_labels LIMIT 1")
    ).first():
        raise RuntimeError("Downgrade would lose content attribution. Restore the backup.")
    if db.dialect.name == "sqlite":
        op.execute("UPDATE issue_contents SET id=id WHERE 1=0")
    op.drop_table("content_labels")
    op.drop_table("content_credits")
