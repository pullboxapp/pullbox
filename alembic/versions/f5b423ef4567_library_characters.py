"""Index verified character observations without fetching profiles or artwork."""

import sqlalchemy as sa

from alembic import op

revision = "f5b423ef4567"
down_revision = "e4a312df3456"
branch_labels = None
depends_on = None


def _standard():
    return (
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def upgrade():
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE issue_contents SET id=id WHERE 1=0")
    people = op.create_table(
        "library_characters",
        *_standard(),
        sa.Column("source", sa.String(50), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("universe_id", sa.String(255), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("alternate_name", sa.String(255)),
        sa.Column("resource_url", sa.String(2048)),
        sa.Column("image_url", sa.String(2048)),
        sa.Column("description", sa.Text),
        sa.Column("aliases", sa.JSON),
        sa.Column("relationships", sa.JSON),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint(
            "source", "external_id", "universe_id", name="uq_library_character_scope"
        ),
        sa.CheckConstraint("source IN ('locg','metron_api')", name="ck_library_character_source"),
        sqlite_autoincrement=True,
    )
    links = op.create_table(
        "character_occurrences",
        *_standard(),
        sa.Column(
            "identity_id",
            sa.Integer,
            sa.ForeignKey("issue_external_identities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "parent_id",
            sa.Integer,
            sa.ForeignKey("series_external_identities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "character_id",
            sa.Integer,
            sa.ForeignKey("library_characters.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "appearance_id", sa.Integer, sa.ForeignKey("content_appearances.id", ondelete="CASCADE")
        ),
        sa.Column("occurrence_key", sa.String(255), nullable=False),
        sa.UniqueConstraint("identity_id", "occurrence_key", name="uq_character_occurrence"),
    )
    for key in ("parent_id", "character_id", "appearance_id"):
        op.create_index("ix_character_occurrences_" + key, "character_occurrences", [key])
    op.execute("""
        INSERT INTO library_characters(source, external_id, universe_id, name,
                                       alternate_name, resource_url, image_url)
        SELECT 'locg', resource_external_id, COALESCE(universe_external_id,''),
               name, alternate_name, resource_url, image_url
        FROM (
            SELECT a.*, ROW_NUMBER() OVER (
                PARTITION BY resource_external_id, COALESCE(universe_external_id,'')
                ORDER BY CASE WHEN image_url IS NULL THEN 1 ELSE 0 END, a.id DESC
            ) AS preferred
            FROM content_appearances a JOIN issue_contents c ON c.id=a.content_id
            JOIN issues i ON i.id=c.issue_id
            JOIN issue_external_identities e ON e.issue_id=i.id
                AND e.external_id=c.issue_external_id
            JOIN series_external_identities p ON p.series_id=i.series_id
                AND p.external_id=c.series_external_id
            WHERE a.kind='characters' AND c.source='locg'
                AND e.identity_namespace='locg' AND p.identity_namespace='locg'
                AND e.verification_state='verified' AND p.verification_state='verified'
        ) ranked WHERE preferred=1
    """)
    op.execute("""
        INSERT INTO character_occurrences(identity_id,parent_id,character_id,
                                          appearance_id,occurrence_key)
        SELECT e.id,p.id,r.id,a.id,CAST(a.id AS VARCHAR(255))
        FROM content_appearances a JOIN issue_contents c ON c.id=a.content_id
        JOIN issues i ON i.id=c.issue_id
        JOIN issue_external_identities e ON e.issue_id=i.id AND e.external_id=c.issue_external_id
        JOIN series_external_identities p ON p.series_id=i.series_id
            AND p.external_id=c.series_external_id
        JOIN library_characters r ON r.source='locg' AND r.external_id=a.resource_external_id
            AND r.universe_id=COALESCE(a.universe_external_id,'')
        WHERE a.kind='characters' AND c.source='locg'
            AND e.identity_namespace='locg' AND p.identity_namespace='locg'
            AND e.verification_state='verified' AND p.verification_state='verified'
    """)
    _metron(op.get_bind(), people, links)


def _metron(db, people, links):
    # Do not use the transient request cache as evidence of a library link.
    observations = sa.text("""
        SELECT o.identity_id,o.parent_id,o.values_json,
               e.external_id AS issue_key,p.external_id AS parent_key
        FROM issue_provider_observations o
        JOIN issue_external_identities e ON e.id=o.identity_id AND e.revision=o.identity_revision
        JOIN issues i ON i.id=e.issue_id
        JOIN series_external_identities p ON p.id=o.parent_id AND p.series_id=i.series_id
            AND p.revision=o.parent_revision
        WHERE o.source='metron_api' AND e.identity_namespace='metron'
          AND p.identity_namespace='metron'
          AND e.verification_state='verified' AND p.verification_state='verified'
        ORDER BY o.id
    """).columns(values_json=sa.JSON())
    for observation in db.execute(observations).mappings():
        data = observation["values_json"]
        if (
            not isinstance(data, dict)
            or data.get("external_id") != observation["issue_key"]
            or data.get("series_external_id") != observation["parent_key"]
        ):
            continue
        ids = data.get("resource_ids")
        names = data.get("list_choices")
        if not isinstance(ids, dict) or not isinstance(names, dict):
            continue
        ids, names = ids.get("characters"), names.get("characters")
        if (
            not isinstance(ids, list)
            or not isinstance(names, list)
            or not 0 < len(ids) == len(names) <= 128
        ):
            continue
        pairs = {
            key: name
            for key, name in zip(ids, names, strict=True)
            if isinstance(key, str)
            and key.isascii()
            and key.isdigit()
            and len(key) <= 32
            and not key.startswith("0")
            and isinstance(name, str)
            and 0 < len(name) <= 255
        }
        if len(pairs) != len(ids):
            continue
        existing = dict(
            db.execute(
                sa.select(people.c.external_id, people.c.id).where(
                    people.c.source == "metron_api", people.c.external_id.in_(pairs.keys())
                )
            ).all()
        )
        missing = [
            dict(source="metron_api", external_id=k, universe_id="", name=v)
            for k, v in pairs.items()
            if k not in existing
        ]
        if missing:
            existing.update(
                db.execute(
                    people.insert().returning(people.c.external_id, people.c.id), missing
                ).all()
            )
        db.execute(
            links.insert(),
            [
                dict(
                    identity_id=observation["identity_id"],
                    parent_id=observation["parent_id"],
                    character_id=existing[key],
                    occurrence_key=key,
                )
                for key in pairs
            ],
        )


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM library_characters LIMIT 1")):
        raise RuntimeError("Downgrade would lose character profiles. Restore the backup.")
    op.drop_table("character_occurrences")
    op.drop_table("library_characters")
