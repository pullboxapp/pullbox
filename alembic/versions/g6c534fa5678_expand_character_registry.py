"""Index linked Comic Vine and GCD credits using only permanent library evidence."""

import json

import sqlalchemy as sa

from alembic import op

revision = "g6c534fa5678"
down_revision = "f5b423ef4567"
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


def _scope(expand):
    if op.get_bind().dialect.name == "sqlite":
        op.execute("UPDATE library_characters SET id=id WHERE 1=0")
    check = "ck_library_character_source"
    with op.batch_alter_table(
        "library_characters", table_kwargs={"sqlite_autoincrement": True}
    ) as batch:
        batch.drop_constraint(check, type_="check")
        batch.create_check_constraint(
            check,
            "source IN ('locg','metron_api','comicvine_api','gcd_local')"
            if expand
            else "source IN ('locg','metron_api')",
        )


def upgrade():
    _scope(True)
    op.create_table(
        "character_relations",
        *_standard(),
        sa.Column(
            "character_id",
            sa.Integer,
            sa.ForeignKey("library_characters.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("relation_id", sa.String(255), nullable=False),
        sa.Column("type_id", sa.String(255), nullable=False),
        sa.Column("reverse", sa.Boolean, nullable=False),
        sa.Column("kind", sa.String(255), nullable=False),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("disambiguation", sa.String(255)),
        sa.Column("notes", sa.Text),
        sa.UniqueConstraint("character_id", "relation_id", name="uq_character_relation"),
    )
    op.create_table(
        "character_teams",
        *_standard(),
        sa.Column(
            "appearance_id",
            sa.Integer,
            sa.ForeignKey("content_appearances.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("external_id", sa.String(255), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("universe_id", sa.String(255)),
        sa.UniqueConstraint("appearance_id", "external_id", name="uq_character_team"),
    )
    # Only the story record resolves a GCD credited-name ID to its character.
    roster = """
        SELECT a.id AS aid, a.resource_external_id AS person,
            COALESCE(a.universe_external_id,'') AS world,a.name,e.id AS link,p.id AS parent
        FROM content_appearances a JOIN issue_contents c ON c.id=a.content_id
        JOIN issues i ON i.id=c.issue_id
        JOIN issue_external_identities e ON e.issue_id=i.id AND e.external_id=c.issue_external_id
        JOIN series_external_identities p ON p.series_id=i.series_id
            AND p.external_id=c.series_external_id
        WHERE c.source='gcd_local' AND a.kind='characters'
            AND e.identity_namespace='gcd' AND p.identity_namespace='gcd'
            AND e.verification_state='verified' AND p.verification_state='verified'
    """
    op.execute(f"""INSERT INTO library_characters(source,external_id,universe_id,name)
        SELECT 'gcd_local',person,world,MIN(name) FROM ({roster}) r GROUP BY person,world""")
    op.execute(f"""INSERT INTO character_occurrences(
        identity_id,parent_id,character_id,appearance_id,occurrence_key)
        SELECT r.link,r.parent,c.id,r.aid,CAST(r.aid AS VARCHAR(255)) FROM ({roster}) r
        JOIN library_characters c ON c.source='gcd_local' AND c.external_id=r.person
        AND c.universe_id=r.world""")
    _comicvine(op.get_bind())


def _pairs(names, keys):
    if (
        not isinstance(names, list)
        or not isinstance(keys, list)
        or not 0 < len(names) == len(keys) <= 128
    ):
        return {}
    pairs = {
        k: v
        for k, v in zip(keys, names, strict=True)
        if isinstance(k, str)
        and k.isascii()
        and k.isdigit()
        and len(k) <= 32
        and not k.startswith("0")
        and isinstance(v, str)
        and v.strip()
        and len(v) <= 255
        and "\x00" not in v
    }
    return pairs if len(pairs) == len(keys) else {}


def _saved(raw, external, credits):
    if not raw or not credits:
        return {}
    try:
        snapshot = json.loads(raw)
        if not any(
            i.get("namespace") == "comicvine"
            and i.get("entity_kind") == "issue"
            and i.get("external_id") == external
            for i in snapshot["identities"]
        ):
            return {}
        (origin,) = [o for o in snapshot["origins"] if o.get("field") == "characters"]
        if origin.get("copied_from") != "comicvine_api" or not (
            origin.get("provider_managed") is True or origin.get("user_override") is True
        ):
            return {}
        pairs = _pairs(snapshot["values"]["characters"], origin["resource_ids"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return {}
    return pairs if credits == [(pos, k, v) for pos, (k, v) in enumerate(pairs.items())] else {}


def _comicvine(db):
    # Only read observations for the current binding and revision. A cached HTTP
    # response or the character's spelling is not a durable identity.
    query = sa.text("""
        SELECT e.id AS eid,p.id AS pid,i.id AS iid,e.external_id AS issue_key,
               p.external_id AS parent_key,b.snapshot_json,o.values_json
        FROM issue_external_identities e JOIN issues i ON i.id=e.issue_id
        JOIN series_external_identities p ON p.series_id=i.series_id
        LEFT JOIN issue_metadata_baselines b ON b.issue_id=i.id
        LEFT JOIN issue_provider_observations o ON o.identity_id=e.id
            AND o.parent_id=p.id AND o.source='comicvine_api'
            AND o.identity_revision=e.revision AND o.parent_revision=p.revision
        WHERE e.id>:after AND e.identity_namespace='comicvine' AND p.identity_namespace='comicvine'
            AND e.verification_state='verified' AND p.verification_state='verified'
            AND (o.id IS NOT NULL OR EXISTS (SELECT 1 FROM issue_appearances a
                WHERE a.issue_id=i.id AND a.kind='characters' AND a.source='comicvine_api'))
        ORDER BY e.id LIMIT 32""").columns(values_json=sa.JSON())
    credits = sa.text("""SELECT issue_id,position,resource_id,name FROM issue_appearances
        WHERE issue_id IN :ids AND kind='characters' AND source='comicvine_api'
        ORDER BY issue_id,position""").bindparams(sa.bindparam("ids", expanding=True))
    people = sa.table(
        "library_characters",
        *map(sa.column, ("id", "source", "external_id", "universe_id", "name")),
    )
    links = sa.table(
        "character_occurrences",
        *map(sa.column, ("character_id", "identity_id", "parent_id", "occurrence_key")),
    )
    after = 0
    while batch := db.execute(query, dict(after=after)).all():
        after = batch[-1].eid
        rows = {}
        for iid, pos, k, v in db.execute(credits, dict(ids=[r.iid for r in batch])):
            rows.setdefault(iid, []).append((pos, k, v))
        for row in batch:
            pairs = _saved(row.snapshot_json, row.issue_key, rows.get(row.iid))
            data = row.values_json
            if (
                isinstance(data, dict)
                and data.get("source") == "comicvine_api"
                and data.get("external_id") == row.issue_key
                and data.get("series_external_id") == row.parent_key
                and isinstance(data.get("resource_ids"), dict)
                and isinstance(data.get("list_choices"), dict)
            ):
                pairs.update(
                    _pairs(
                        data["list_choices"].get("characters"),
                        data["resource_ids"].get("characters"),
                    )
                )
            if not pairs:
                continue
            existing = dict(
                db.execute(
                    sa.select(people.c.external_id, people.c.id).where(
                        people.c.source == "comicvine_api", people.c.external_id.in_(pairs.keys())
                    )
                ).all()
            )
            missing = [
                dict(source="comicvine_api", external_id=k, universe_id="", name=v)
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
                        character_id=existing[k],
                        identity_id=row.eid,
                        parent_id=row.pid,
                        occurrence_key=k,
                    )
                    for k in pairs
                ],
            )


def downgrade():
    db = op.get_bind()
    if db.scalar(
        sa.text("""SELECT 1 FROM library_characters WHERE source IN ('comicvine_api','gcd_local')
        UNION ALL SELECT 1 FROM character_relations
        UNION ALL SELECT 1 FROM character_teams LIMIT 1""")
    ):
        raise RuntimeError(
            "Downgrade would lose character credits or relationships. Restore the backup."
        )
    op.drop_table("character_teams")
    op.drop_table("character_relations")
    _scope(False)
