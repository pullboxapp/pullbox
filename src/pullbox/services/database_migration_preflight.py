"""Offline source checks only: no engine, application startup, DDL or target writes."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import func, select, text

from pullbox import __version__
from pullbox.models import Base
from pullbox.models.issue import IssueType
from pullbox.services.migration_backup_input import BackupInputError, database_snapshot
from pullbox.services.migration_upgrade import UpgradePlan, plan_upgrade

if TYPE_CHECKING:
    from pathlib import Path

SOURCE_REVISION = "e26b901cb234"
# Shape fingerprints from clean Alembic upgrades. Only the current revision
# can pass preflight; historical fingerprints admit a copy-only upgrade plan.
_PREVIOUS_LAYOUT = "e7cba84ac733597272281907576d8c689dc1db888b33f15e9c91f0112ebe0d66"
_SQLITE_LAYOUTS = {
    SOURCE_REVISION: "147c48ecb8dac603d9ef2d92d746422f9bb4bcf7a71db187f300e0843d68a24f",
    "d15a890ba123": "ca5ec7f401c49337a427768d5b86866116df0879461b6bcbf321cbe92557f257",
    "c04978fa9012": "ca5ec7f401c49337a427768d5b86866116df0879461b6bcbf321cbe92557f257",
    "b93867ef8901": "fdd2e25d84e56536310515f042e54dc2b63faf9f42f632fa462f07284daf70d7",
    "b82756de7890": "52576a7f1e93ef3dbbfa14c8ce52105912d982dc1036591f3f0348bd62eb73c1",
    "b71645cd6789": "b8589ee5444e97ee08aa92fa34fca692d9059237415d5a3f893fa20ef8297bfb",
    "a60534bc5678": "8ff1069062ba7b751fb50e1a92b881ec584ea2d09a2a178099ceecab765c2f35",
    "z59423ab4567": "dfef73458060394d486b543cd9a9445b72a3d5139a7f4f9adc68df698f63ff03",
    "y48312fa3456": "75502ad2311c09221810fe1422790c799a6d93b5301e623c573aef86e17112ff",
    "x37201ef2345": "c1d0e1ab641f9f2b5c4bb235d44f19cb30e5901509f9a622152c50570b89aedc",
    "w26190de1234": "cf8a9e986ef3a8754771bdf8568f3caf139a30c6c0d35063eadb142155ddf996",
    "v15089cd0123": "cf8a9e986ef3a8754771bdf8568f3caf139a30c6c0d35063eadb142155ddf996",
    "u04978bc9012": "483a663b5e7f8fba146a4ef98043028a13439cd11e72ff3a008d89ec3c9b70f7",
    "t93867ab8901": "418e2718d504a85fa9fbf1d97456cbc3832b834817fee0b261b6e9a6f68638be",
    "s82756fa7890": "418e2718d504a85fa9fbf1d97456cbc3832b834817fee0b261b6e9a6f68638be",
    "r71645ef6789": "d07aea59bcbbb413b75413509db3cbaf9dedfd43df0cdeb92d1c11549a401c01",
    "q60534de5678": "c99e96f09cb13334a6dbcf46389ef026652767a4dad34b9f011654d1fcdf48f5",
    "p5f423cd4567": "47c6d1a3143735a6ff1e17c3a4738ec30cf1e1ccb5ac8ad2a2abaf6056721178",
    "o4e312bc3456": "c8f0908bc4f15d765d6a16a3ae0255494a9ad425491e9aeea79ca43266e03e45",
    "n3d201ab2345": "09e88b62bf356dacc6e8d0749b163384f3601633c440ae4d34c60187c8e32510",
    "m2c190fa1234": "09e88b62bf356dacc6e8d0749b163384f3601633c440ae4d34c60187c8e32510",
    "l1b089ef0123": "4f7da6b5227752a90470ee203b0a65633dbced69d3c1a61be85541eb3eb13523",
    "k0a978de9012": "68aa5f0f36d55bc1707dbc44ef94e01b1838afb511019be5f192d44aa4f5de35",
    "j9f867cd8901": "50bce62a718363938ba35ce8c7697e0a3c24319def82b928c8e35f881de628d3",
    "i8e756bc7890": "a5a810ce375b825d394e4b9f031cac03bcc0d0114b519446985b4b22b6d87092",
    "h7d645ab6789": "60d3f34d1301eed1b26d703358cb117214090222335600beaa9a07ea55e712c9",
    "g6c534fa5678": "8c2bbeb1bb4ad069f8f92c439cc027c0dbc52c6b31efe7ec5af8eb3b06d402f5",
    "f5b423ef4567": "a94518264b98cf41d6df571fce78e53c8fe6fa20a7eb40fc6af22c098051040f",
    "e4a312df3456": "c874a672afabca94e6f918e62cbdc8ce0d0cbd5d6b2c4bb36bfd0e58eca61997",
    "d39201cf2345": "c874a672afabca94e6f918e62cbdc8ce0d0cbd5d6b2c4bb36bfd0e58eca61997",
    "c28190be1234": "0103f7e627bf8c798de079f925e60ff8ea1e81c63e38b62fb320044d312ab6e8",
    "b17089ad0123": "5f2c798ee347602ee63f8bc5dbc4c0755faaf54a8ae7f957e8ed6bb32defb642",
    "a06f789c9012": "5f2c798ee347602ee63f8bc5dbc4c0755faaf54a8ae7f957e8ed6bb32defb642",
    "z95e678b8901": "d2092698e86dbc84a33829ad3de67b2c51e9e5a6d5b63234544e92fa26ca8de4",
    "y84d567a7890": "c3434eae0bc2601c9e5184164a196c494d8b47cf12efa16ce188025dd38f40c0",
    "x73c456f6789": "fadbc930573cc2b68abc4b0ca5493410ac327bcaf7e09b82201ab39bddf4d9f0",
    "w62b345e5678": "0bf0c746b49974bfe126fd6adde4478056a6fb96e93ca6a2a8c9ae27a644feaf",
    "v51a234d4567": "41f501c998c48a9330ff0f29236a920944fb9d0a252daac708ada13c48e50ca4",
    "u40f123c3456": "6449cf52ee0a5a50a1d3b6daad283117eedc5f4eead6a1178f1f118f24c0b067",
    "t39e012b2345": "f29c5afa1b13e597b1bc2d64baa533a390905604d3d4fd6667d007612a56dad0",
    "s28d901a1234": "55aef0429c53be1e16c018b24f7b37f66c02af899388d36af64bd8c970c82f81",
    "r17c890f0123": "6e851f20b7cd49f41db369a5dca434d790e47f4a2067da87a2f72cb7960574c7",
    "q06b789ef012": "13f9f76649160e57252a645d8ca854986b26626f0f73e6c53bec6cf5ad913d69",
    "p95a678def01": "504cb7ba6ca757a2ca5adcf5e068dd2e5c0103b2dd6d57ad5debebfef71bcfd3",
    "o849567cdef0": "7911301b04a15ee1101263ea4fe70db2148a768c81af004861ba2cd57cb128f3",
    "n738456bcdef": "0e55a6f1502a20a37044a8e5d179dc78200cfbd6e89865ad9670c08ec5f7c564",
    "m627345abcde": "63c2044aaaf36a0f6480a15e563178bc06955b7aff3448f095c77c46c128eb8d",
    "l5162349abcd": "63c2044aaaf36a0f6480a15e563178bc06955b7aff3448f095c77c46c128eb8d",
    "k40512389abc": "660bb394628b7f905128571602d7728304b8d2764fb4542ae2aeda4849012d2f",
    "j3f4012789ab": "5b1a1456c03278843083426f8269fbad97c8bb466a6f256c0c5fa954682bf393",
    "i2e3f016789a": "bf88a8dd5beaceb5a599a3323acaf1691841f881b89763421259b1d4a0cce08a",
    "h1d2ef056789": "3f79a4d406cdcfe361a573b2658d219cc4b466cb19e2bf392c931b0a063fcb70",
    "g0c1def45678": "b21a44de7509fd8e2b729906142bbc94e761a5d5e19fc8c05f60203e1dd0bef8",
    "f9b0cdef3456": "9bc6d1c45b6896ce6d6d9d39255ec9d5b1e659d8403694276b8b50b68ac1c01a",
    "e8a9bcde2345": "a32c9ce440ced32b4cc3b13c391b2961121f967c334b265774eae49e21a79e90",
    "d7f89abc1234": "796c689ed309cfdc247edd600a11db5cc2e5f6c2c15185da29591319444ec74c",
    "c6e789ab0123": "587d662c5c1730a25413a1f95727678eaf5036783b9b14ee57bb2f6a30e4374a",
    "b5d6789af012": "74a24b325774c8026e8e0ff41bf3fc6816bcc129cb536b540a254403e0b47cd1",
    "a4c56789ef01": "a67823207f14548e41f2a12d852774977e457ebb9f4be0db80e80834db6178b5",
    "z3b45678def0": "c2ecf42c2a7a570c016aae67727ae152c67d77292537380537c12e59e9450502",
    "y2a34567cdef": "5b8ab5b313fcb7ccf405d79c8a749555bdb52d6d21585f6f9b1b281fe75a6b52",
    "x1f23456bcde": "c2055b81ed455bdae2a46250ef4eb48236ea505ed4426a460d2de88e158358b2",
    "w0e12345abcd": "14097abfd843c3fac3e123559db424475c9f1e22bb9844215beee0cd61d18abf",
    "v9d01234fabc": "939c739402c280036cced0ce4f5ea564d6228e838ec5166c02df2e9fbf7aebd2",
    "u8c90123efab": "04d0228dd5404e6799958cd0e3b04324c3744424ef20d6996333160efca0feab",
    "t7b89012defa": "fbe6d05c28032f1e602dbbdcaa0e92b174f72617857a6028691284e64f3daff2",
    "s6a78901cdef": "8e5f88f006452f53b92e4b2b27b291f9c09b0fb6ca5551d89156389c77efad97",
    "r5f67890bcde": "476b38b1ea07d2b2b3e7c800ee4c38b45b8dfec992f403c7023373fa2c5247d5",
    "q4e56789abcd": "085985140f6f6d54557a8eb41dfdb10ca6b3d3cccb3d0a266f35410d229c2728",
    "p3d456789abc": "d0349255ba2d818481963d88ff371487866cd8eda447d4ab4fd776eb45f91721",
    "o2c3456789ab": _PREVIOUS_LAYOUT,
    "n1b23456789a": _PREVIOUS_LAYOUT,
    "n5h6i7j8k901": "2b3e348156b4d1e70b24af07f3bbae61b907301ba504dd87dc76e6cf3e6c1e97",
}
_NEXT = (
    "Source inspection only. Live writer shutdown, storage, secrets, PostgreSQL "
    "target and transfer verification are separate checks. Do not switch databases."
)
_BLOCKERS = {
    "not_a_backup": "Select a readable regular backup file, not a directory or symlink.",
    "database_config": "Cannot identify the configured database. Check the database URL.",
    "configured_database": "This is the configured database. Select a separate verified backup.",
    "invalid_backup_archive": "Use a complete Pullbox backup ZIP with its original manifest.",
    "scratch_space": (
        "Provide temporary space for the database plus 256 MiB, or inspect an extracted "
        "standalone database (required above 32 GiB)."
    ),
    "snapshot_sidecars": "Make a fresh consistent backup. Do not delete SQLite journals.",
    "invalid_database": "The file did not pass SQLite validation. Make a fresh backup.",
    "backup_changed": "The backup changed during inspection. Retry with a stable copy.",
    "unsupported_revision": (
        "Use a backup matching this Pullbox schema. Upgrade a separate restored copy first, "
        "never the original."
    ),
    "schema_mismatch": "The source layout is not recognized. Do not transfer this backup.",
    "upgrade_required": (
        "An older SQLite schema needs a rehearsal on a temporary upgraded copy. "
        "Review the plan before confirming. Keep the original backup."
    ),
    "upgrade_space": "Not enough temporary disk space to safely upgrade a copy of this backup.",
    "upgrade_unavailable": "Could not verify the upgrade steps. Use a complete Pullbox checkout.",
    "foreign_key_violation": "Broken database relationships. Investigate on a separate copy.",
    "inspection_io": "Check input permissions and temporary disk space, then retry.",
}

# These are durable owners and reservations, not transient UI badges. A quiet
# snapshot is useful evidence, but cannot prove that live writers have stopped.
_WORK = {
    "utility_jobs": (
        text("upper(state) NOT IN ('COMPLETED','FAILED','CANCELLED','ROLLED_BACK')"),
        "Finish or cancel outstanding Utilities jobs.",
    ),
    "import_jobs": (
        text(
            "upper(status) NOT IN ('COMPLETED','FAILED','CANCELLED','ROLLED_BACK') "
            "OR story_arc_rollback_waiting_work_id IS NOT NULL"
        ),
        "Finish or cancel outstanding imports and rollbacks.",
    ),
    "import_job_actions": (
        text("upper(status) = 'ROLLBACK_FAILED'"),
        "Resolve the failed import rollback in Import History.",
    ),
    "download_history": (
        text(
            "upper(state) NOT IN ('COMPLETED','FAILED','IMPORTED') "
            "OR (upper(state)='COMPLETED' AND imported_at IS NULL) "
            "OR post_processing_claim_token IS NOT NULL OR post_processing_claimed_at IS NOT NULL"
        ),
        "Settle active downloads and post-processing in Downloads or Recovery.",
    ),
    "direct_acquisition_attempts": (
        text(
            "upper(state) NOT IN ('DISCOVERED','COMPLETED','FAILED','CANCELLED','INTERVENTION') "
            "OR (upper(state)='DISCOVERED' AND (started_at IS NOT NULL "
            "OR next_retry_at IS NOT NULL OR plan_revision <> 0))"
        ),
        "Settle outstanding direct downloads before cutover.",
    ),
    "direct_artifact_attempts": (
        text("upper(state) NOT IN ('COMPLETED','FAILED','CANCELLED','INTERVENTION')"),
        "Settle outstanding direct download artifacts.",
    ),
    "archive_metadata_publications": (
        text(
            "active_path_key IS NOT NULL OR upper(state) NOT IN ('ABANDONED','FINALIZED','SETTLED')"
        ),
        "Resolve pending archive metadata publication or recovery.",
    ),
    "library_conversions": (
        text("active OR upper(state) NOT IN ('COMPLETE','ABANDONED')"),
        "Finish or recover pending library conversions.",
    ),
    "library_removals": (
        text("active OR upper(state) NOT IN ('COMPLETE','ABANDONED')"),
        "Finish or recover pending library file removals.",
    ),
    "story_arc_sync_work": (
        text("upper(state) NOT IN ('COMPLETED','FAILED','CANCELLED') OR claim_token IS NOT NULL"),
        "Settle outstanding Story Arc file synchronization.",
    ),
    "story_arc_placements": (
        text(
            "operation_token IS NOT NULL "
            "OR json_extract(last_result, '$.trash_receipt') IS NOT NULL"
        ),
        "Finish interrupted Story Arc file operations.",
    ),
    "story_arcs": (
        text("json_type(diagnostics,'$.pending_member_cleanup')='object'"),
        "Finish interrupted Story Arc comic cleanup.",
    ),
}


@dataclass
class PreflightReport:
    inspector_version: str = __version__
    backup_version: str | None = None
    source_revision: str | None = None
    supported_revision: str = SOURCE_REVISION
    database_bytes: int | None = None
    integrity_ok: bool | None = None
    foreign_keys_ok: bool | None = None
    tables: dict[str, int] = field(default_factory=dict)
    blockers: dict[str, str] = field(default_factory=dict)
    source_checks_passed: bool = False
    cutover_ready: bool = False
    next_step: str = _NEXT
    upgrade_plan: UpgradePlan | None = None


def _verified_tables(db: sqlite3.Connection, revision: str) -> set[str]:
    tables = set(Base.metadata.tables) | {"alembic_version"}
    public = {
        name
        for schema, name, kind, *_ in db.execute("PRAGMA table_list")
        if schema == "main" and not name.startswith("sqlite_") and kind == "table"
    }
    if (
        not public.issubset(tables)
        or (revision == SOURCE_REVISION and public != tables)
        or db.execute(
            "SELECT 1 FROM sqlite_schema WHERE type NOT IN ('table','index') LIMIT 1"
        ).fetchone()
        or db.execute(
            "SELECT 1 FROM pragma_table_list WHERE schema='main' "
            "AND type IN ('virtual','shadow') LIMIT 1"
        ).fetchone()
    ):
        raise BackupInputError("schema_mismatch")
    shape: list[object] = []
    for name in sorted(public):
        columns = db.execute(
            'SELECT name,upper(type),"notnull",dflt_value,pk,hidden '
            "FROM pragma_table_xinfo(?) ORDER BY cid",
            (name,),
        ).fetchall()
        groups: dict[int, list[tuple[object, ...]]] = {}
        for fid, seq, *edge in db.execute(
            "SELECT * FROM pragma_foreign_key_list(?) ORDER BY id,seq", (name,)
        ):
            groups.setdefault(fid, []).append((seq, *edge))
        indexes = []
        for idx, unique, origin, partial in db.execute(
            'SELECT name,"unique",origin,partial FROM pragma_index_list(?)', (name,)
        ):
            keys = db.execute(
                "SELECT cid,name,desc,coll FROM pragma_index_xinfo(?) WHERE key=1 ORDER BY seqno",
                (idx,),
            ).fetchall()
            ddl = db.execute(
                "SELECT sql FROM sqlite_schema WHERE type='index' AND name=?", (idx,)
            ).fetchone()
            indexes.append(json.dumps([unique, origin, partial, keys, ddl[0] if ddl else None]))
        shape.append([name, columns, sorted(groups.values(), key=str), sorted(indexes)])
    if hashlib.sha256(json.dumps(shape).encode()).hexdigest() != _SQLITE_LAYOUTS[revision]:
        raise BackupInputError("schema_mismatch")
    return public - {"alembic_version"}


def verified_sqlite_layout(db: sqlite3.Connection) -> tuple[str, set[str]]:
    """Require an exact Pullbox schema, including for historical restore points."""
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA query_only=ON")
    if not db.execute(
        "SELECT 1 FROM pragma_table_list WHERE schema='main' "
        "AND name='alembic_version' AND type='table'"
    ).fetchone():
        raise BackupInputError("unsupported_revision")
    versions = db.execute("SELECT version_num FROM alembic_version LIMIT 2").fetchall()
    if not (
        len(versions) == 1
        and isinstance(versions[0][0], str)
        and re.fullmatch(r"[a-z0-9]{12}", versions[0][0])
    ):
        raise BackupInputError("unsupported_revision")
    revision = versions[0][0]
    if revision not in _SQLITE_LAYOUTS:
        raise BackupInputError("unsupported_revision")
    return revision, _verified_tables(db, revision)


def inspect_snapshot_connection(db: sqlite3.Connection, report: PreflightReport) -> None:
    """Inspect the same immutable backup connection that an offline rehearsal will read."""
    revision, tables = verified_sqlite_layout(db)
    report.source_revision = revision
    names = tuple(kind.name for kind in IssueType)
    if revision in {"n5h6i7j8k901", "n1b23456789a", "o2c3456789ab"}:
        names += tuple(kind.value for kind in IssueType)
    if db.execute(
        "SELECT 1 FROM issues WHERE issue_type NOT IN ("
        + ",".join("?" for _ in names)
        + ") LIMIT 1",
        names,
    ).fetchone():
        report.blockers["issue_classification"] = (
            "An issue classification is not readable by Pullbox. Upgrade a separately restored "
            "copy to normalize known classifications, review any unknown values, then check again."
        )
    report.integrity_ok = db.execute("PRAGMA integrity_check(1)").fetchone() == ("ok",)
    if not report.integrity_ok:
        raise BackupInputError("invalid_database")
    report.foreign_keys_ok = db.execute("PRAGMA foreign_key_check").fetchone() is None
    if not report.foreign_keys_ok:
        report.blockers["foreign_key_violation"] = _BLOCKERS["foreign_key_violation"]
    if db.execute(
        "SELECT 1 FROM import_jobs WHERE NOT json_valid(source_layout_snapshot) LIMIT 1"
    ).fetchone():
        report.blockers["invalid_import_layout"] = (
            "An import job has malformed source layout JSON. Keep the backup intact "
            "and review the import history on a separately restored copy before transfer."
        )
    # Only application-owned identifiers and fixed predicates, never input names or values.
    inventory = {
        name: select(func.count()).select_from(table)
        for name, table in sorted(Base.metadata.tables.items())
        if name in tables
    }
    for name, query in inventory.items():
        report.tables[name] = db.execute(str(query)).fetchone()[0]
    for name, (predicate, action) in _WORK.items():
        if name not in inventory:
            continue  # Only a verified legacy schema can lack these journals.
        count = db.execute(str(inventory[name].where(predicate))).fetchone()[0]
        if count:
            if name == "import_jobs":
                reviews = db.execute(
                    "SELECT count(*) FROM import_jobs WHERE upper(status)='REVIEW' "
                    "AND story_arc_rollback_waiting_work_id IS NULL"
                ).fetchone()[0]
                if reviews:
                    guidance = (
                        f"{reviews} awaiting Step 3. In the original SQLite instance, go to "
                        "Import > History and choose Open review. Resolve decisions or import "
                        "the ready files; deferred files stay in Follow-up after completion."
                    )
                    action = f"{guidance} {action}" if reviews < count else guidance
            report.blockers[name] = f"{count} outstanding. {action} Then take a fresh backup."
    if revision != SOURCE_REVISION and not report.blockers:
        report.blockers["upgrade_required"] = _BLOCKERS["upgrade_required"]


def inspection_plan(snapshot: Path, report: PreflightReport) -> None:
    """An upgrade plan is never a passed source check or staging approval."""
    if report.source_revision and set(report.blockers) == {"upgrade_required"}:
        report.upgrade_plan = plan_upgrade(snapshot, report.source_revision, SOURCE_REVISION)


def inspect_migration_backup(path: Path, *, configured_url: str) -> PreflightReport:
    report = PreflightReport()
    try:
        with database_snapshot(path, configured_url) as (snapshot, report.backup_version):
            report.database_bytes = snapshot.stat().st_size
            # immutable forbids SQLite from creating auxiliary files even for a backup
            # carrying a WAL-mode header. The boundary rejects adjacent journals.
            uri = snapshot.as_uri() + "?mode=ro&immutable=1"
            with closing(sqlite3.connect(uri, uri=True)) as db:
                inspect_snapshot_connection(db, report)
                inspection_plan(snapshot, report)
    except BackupInputError as exc:
        code = str(exc)
        report.blockers[code] = _BLOCKERS[code]
    except sqlite3.Error:
        report.blockers["invalid_database"] = _BLOCKERS["invalid_database"]
    except OSError:
        report.blockers["inspection_io"] = _BLOCKERS["inspection_io"]
    if set(report.blockers) != {"upgrade_required"}:
        report.upgrade_plan = None
    report.source_checks_passed = not report.blockers
    return report
