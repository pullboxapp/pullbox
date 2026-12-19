"""Pullbox CLI — management commands for Docker and production environments.

Provides commands that can be run via ``docker exec`` when the web UI is
inaccessible (e.g., locked out, forgot password).

Usage::

    printf '%s\n' 'NewPass1!' | docker exec -i pullbox \
        python -m pullbox.cli reset-password --user admin --password-stdin
"""

import argparse
import asyncio
import getpass
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullbox.config import get_settings
from pullbox.core.password_policy import validate_password
from pullbox.models.user import User
from pullbox.services.auth_service import AuthService
from pullbox.services.import_path_reconciliation import reconcile_saved_mylar_paths
from pullbox.services.import_review_recheck import prepare_import_recheck


async def _reset_password(username: str, candidate_secret: str) -> None:
    """Validate password, update the user's hash, and invalidate all sessions."""
    violations = validate_password(candidate_secret)
    if violations:
        # These are static policy requirement strings; candidate_secret is never printed.
        # codeql[py/clear-text-logging-sensitive-data]
        print("Password does not meet requirements:", file=sys.stderr)
        for v in violations:
            print(f"  - {v}", file=sys.stderr)
        sys.exit(1)

    settings = get_settings()
    engine = create_async_engine(settings.db_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    try:
        async with factory() as session:
            result = await session.execute(select(User).where(User.username == username))
            user = result.scalar_one_or_none()

            if not user:
                print(f"Error: user '{username}' not found.", file=sys.stderr)
                sys.exit(1)

            user.password_hash = AuthService.hash_password(candidate_secret)
            user.session_version += 1
            await session.commit()

            print(f"Password reset for user '{username}'.")
            print(
                f"Session version bumped to {user.session_version}"
                " — all existing sessions invalidated."
            )
    finally:
        await engine.dispose()


def _read_password(*, password_stdin: bool) -> str:
    """Read a password without exposing it in process arguments."""
    if password_stdin:
        secret = sys.stdin.readline().rstrip("\r\n")
        if not secret:
            print("Error: no password was provided on stdin.", file=sys.stderr)
            sys.exit(1)
        return secret

    secret = getpass.getpass("New password: ")
    confirmation = getpass.getpass("Confirm new password: ")
    if secret != confirmation:
        print("Error: passwords do not match.", file=sys.stderr)
        sys.exit(1)
    return secret


async def _recheck_import(args: argparse.Namespace) -> None:
    """Run maintenance against a stopped app; default is a non-mutating preview."""
    engine = create_async_engine(get_settings().db_url)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            options = dict(
                source_roots=[Path(root) for root in args.source_root],
                series_ids=args.series_id,
                apply=args.apply,
            )
            if args.command == "reconcile-import-paths":
                report = await reconcile_saved_mylar_paths(session, args.job, **options)
            else:
                report = await prepare_import_recheck(
                    session,
                    args.job,
                    **options,
                    accept_replaced_files=args.accept_replaced_files,
                )
            if args.apply:
                await session.commit()
            else:
                await session.rollback()
            print(json.dumps({"applied": args.apply, **report}, sort_keys=True))
            if args.apply:
                if report.get("series_prepared"):
                    print(
                        "Restart Pullbox to resume local matching of the saved review. "
                        "Sources were not modified."
                    )
                elif report.get("files_prepared"):
                    print(
                        "Restart Pullbox, open the completed import, and choose Retry failed. "
                        "Only rechecked failures will run again."
                    )
    finally:
        await engine.dispose()


def build_parser() -> argparse.ArgumentParser:
    """Build the Pullbox management CLI parser."""
    parser = argparse.ArgumentParser(
        prog="pullbox",
        description="Pullbox management commands",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    preflight = subparsers.add_parser(
        "migration-preflight", help="Inspect a SQLite backup before a planned PostgreSQL migration"
    )
    preflight.add_argument(
        "--backup",
        type=Path,
        required=True,
        help="Pullbox backup ZIP or standalone SQLite backup; never a live database",
    )
    preflight.add_argument(
        "--json", action="store_true", help="Print the full table inventory and blockers as JSON"
    )
    target = subparsers.add_parser(
        "migration-check-target", help="Check an explicitly selected empty PostgreSQL database"
    )
    target.add_argument(
        "--url-stdin",
        required=True,
        action="store_true",
        help="Read the dedicated target URL from standard input, never the app configuration",
    )
    target.add_argument("--json", action="store_true", help="Print a redacted target report")
    binding = subparsers.add_parser(
        "migration-check-first-start",
        help="Check this deployment against a reviewed offline target",
    )
    binding.add_argument("--token-file", type=Path, required=True)
    binding.add_argument("--snapshot-sha256", required=True)
    binding.add_argument("--approval-file", type=Path, help="Private operator approval")
    binding.add_argument(
        "--restored-backup", type=Path, help="Read-only mount of the restored SQLite backup"
    )
    activate = subparsers.add_parser(
        "migration-start", help="Verify the approved stage and launch this Pullbox instance"
    )
    activate.add_argument("--token-file", type=Path, required=True)
    activate.add_argument("--snapshot-sha256", required=True)
    activate.add_argument("--approval-file", type=Path, required=True)
    activate.add_argument("--restored-backup", type=Path, required=True)
    restore = subparsers.add_parser(
        "migration-check-restore", help="Check independently restored deployment settings and key"
    )
    restore.add_argument("--backup", type=Path, required=True)
    restore.add_argument("--snapshot-sha256", required=True)
    restore.add_argument("--original-settings", type=Path, required=True)
    restore.add_argument("--restored-settings", type=Path, required=True)
    restore.add_argument("--key-source", choices=("config-xml", "secret-file"), required=True)
    restore.add_argument(
        "--deployment-file",
        default="compose.yaml",
        help="Relative pathname of the saved deployment definition",
    )
    assets = subparsers.add_parser(
        "migration-check-assets", help="Check the key and comic mounts for a staged backup offline"
    )
    assets.add_argument("--backup", type=Path, required=True)
    assets.add_argument(
        "--snapshot-sha256", required=True, help="Fingerprint from the stage report"
    )
    assets.add_argument("--root", action="append", default=[], help="Library root ID=absolute path")
    assets.add_argument(
        "--compare-sample", help="Expected sample fingerprint from the original mount"
    )
    assets.add_argument("--all-files", action="store_true", help="Hash every registered file")
    assets.add_argument(
        "--covers-dir", type=Path, help="Effective cover-cache directory on this mount"
    )
    assets.add_argument(
        "--legacy-covers-dir", type=Path, help="Separate legacy covers directory, if configured"
    )

    creators = subparsers.add_parser(
        "index-creators", help="Preview missing creator credits from saved metadata only"
    )
    creators.add_argument("--series-id", type=int, help="Limit to one library series")
    creators.add_argument(
        "--apply", action="store_true", help="Index the missing credits in batches"
    )

    # reset-password
    rp = subparsers.add_parser(
        "reset-password",
        help="Reset a user's password (use when locked out of the web UI)",
    )
    rp.add_argument("--user", "-u", required=True, help="Username to reset")
    rp.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the new password from stdin instead of prompting",
    )
    recheck = subparsers.add_parser(
        "recheck-import", help="Recheck saved import evidence while Pullbox is stopped"
    )
    recheck.add_argument("--job", required=True, type=int, help="Saved REVIEW or COMPLETED job ID")
    recheck.add_argument(
        "--source-root",
        required=True,
        action="append",
        help="Permitted container-visible source directory; repeat as needed",
    )
    recheck.add_argument(
        "--series-id",
        type=int,
        action="append",
        help="Limit to these review series IDs; otherwise check automatic identity conflicts",
    )
    recheck.add_argument(
        "--offline",
        required=True,
        action="store_true",
        help="Acknowledge the Pullbox app is stopped and its database is backed up",
    )
    recheck.add_argument(
        "--apply", action="store_true", help="Persist changes; omitted means dry run"
    )
    recheck.add_argument(
        "--accept-replaced-files",
        action="store_true",
        help=(
            "Explicitly re-inspect changed or formerly missing files "
            "rather than retain a source-changed block"
        ),
    )
    reconcile = subparsers.add_parser(
        "reconcile-import-paths",
        help="Reconcile proven stale Mylar paths in an offline saved review",
    )
    reconcile.add_argument("--job", required=True, type=int)
    reconcile.add_argument("--source-root", required=True, action="append")
    reconcile.add_argument("--series-id", type=int, action="append")
    reconcile.add_argument(
        "--offline",
        required=True,
        action="store_true",
        help="Acknowledge Pullbox is stopped and its database is backed up",
    )
    reconcile.add_argument(
        "--apply", action="store_true", help="Persist repairs; default is preview only"
    )
    return parser


def main() -> None:
    """CLI entry point."""
    parser = build_parser()

    args = parser.parse_args()

    if args.command == "index-creators":
        from pullbox.database import dispose_engine, get_session_factory
        from pullbox.services.creator_index import index_saved

        async def run() -> None:
            try:
                result = await index_saved(
                    get_session_factory(), series_id=args.series_id, apply=args.apply
                )
                print(json.dumps(dict(applied=args.apply, **asdict(result))))
            finally:
                await dispose_engine()

        asyncio.run(run())
        return

    if args.command == "migration-check-target":
        from pullbox.services.migration_target_preflight import inspect_target

        if sys.stdin.isatty():
            raw = getpass.getpass("PostgreSQL target URL (hidden): ")
        else:
            raw = sys.stdin.readline(4098).rstrip("\r\n")
        target = asyncio.run(inspect_target(raw))
        if args.json:
            print(json.dumps(asdict(target), sort_keys=True))
        else:
            print(
                "PostgreSQL target: "
                + ("checks passed" if target.target_checks_passed else "blocked")
            )
            if target.server_major is not None:
                print(f"Server major: {target.server_major}")
            for reason in target.blockers.values():
                print(f"- {reason}")
            print(target.next_step)
        if not target.target_checks_passed:
            sys.exit(1)
    elif args.command == "migration-start":
        from pullbox.services.migration_approval import verify_deployment
        from pullbox.services.migration_cutover import admit_verified_stage
        from pullbox.services.migration_first_start import BindingError

        async def first_start() -> None:
            settings = get_settings()
            print(
                "Checking the restored backup, key and media. Workers are off.",
                file=sys.stderr,
                flush=True,
            )
            binding, expires = await verify_deployment(
                settings,
                args.restored_backup,
                args.approval_file,
                args.token_file,
                args.snapshot_sha256,
            )
            print(
                "Comparing staged rows, relationships and generated IDs. Large libraries can "
                "take time; no comic files are written.",
                file=sys.stderr,
                flush=True,
            )

            await admit_verified_stage(
                settings.db_url,
                args.restored_backup,
                args.token_file,
                args.snapshot_sha256,
                binding,
                expires,
            )

        try:
            asyncio.run(first_start())
        except BindingError as exc:
            print(str(exc), file=sys.stderr)
            sys.exit(1)
        except (KeyboardInterrupt, Exception):
            print(
                "First start interrupted or unavailable. Check the target status before retrying. "
                "Keep the SQLite installation stopped.",
                file=sys.stderr,
            )
            sys.exit(1)
        print("Cutover committed. Starting Pullbox on PostgreSQL. Keep SQLite stopped.", flush=True)
        os.execv(sys.executable, [sys.executable, "-m", "pullbox.docker_entrypoint"])
    elif args.command == "migration-check-first-start":
        from pullbox.services.migration_approval import verify_deployment
        from pullbox.services.migration_first_start import BindingError, check_binding

        blockers = {}
        if bool(args.approval_file) != bool(args.restored_backup):
            parser.error("--approval-file and --restored-backup must be used together")
        try:
            if args.approval_file:
                asyncio.run(
                    verify_deployment(
                        get_settings(),
                        args.restored_backup,
                        args.approval_file,
                        args.token_file,
                        args.snapshot_sha256,
                    )
                )
            else:
                asyncio.run(
                    check_binding(get_settings().db_url, args.token_file, args.snapshot_sha256)
                )
        except BindingError as exc:
            blockers["first_start_binding"] = str(exc)
        except Exception:
            # Connection and settings exceptions can contain credentials.
            blockers["configuration"] = "Could not verify the deployment settings or connection."
        print(
            json.dumps(
                {
                    "first_start_binding_verified": not blockers,
                    "deployment_approval_verified": bool(args.approval_file) and not blockers,
                    "cutover_ready": False,
                    "blockers": blockers,
                },
                sort_keys=True,
            )
        )
        if blockers:
            sys.exit(1)
    elif args.command == "migration-check-restore":
        from pullbox.services.migration_restore_config import check_restore

        recovery = check_restore(
            args.backup,
            args.snapshot_sha256,
            args.original_settings,
            args.restored_settings,
            args.key_source,
            get_settings().db_url,
            deployment_file=args.deployment_file,
        )
        print(json.dumps({**asdict(recovery), "next_step": recovery.next_step}, sort_keys=True))
        if not recovery.restore_verified:
            sys.exit(1)
    elif args.command == "migration-check-assets":
        from pullbox.services.migration_assets import check_assets

        settings = get_settings()
        assets = check_assets(
            args.backup,
            args.snapshot_sha256,
            args.root,
            compare=args.compare_sample,
            all_files=args.all_files,
            covers_dir=args.covers_dir,
            legacy_covers_dir=args.legacy_covers_dir,
            configured_url=settings.db_url,
            config_path=settings.data_dir / "config.xml",
        )
        output = asdict(assets)
        output["credential_stores_with_errors"] = sorted(assets.credential_stores_with_errors)
        output["next_step"] = assets.next_step
        print(json.dumps(output, sort_keys=True))
        if not assets.checks_passed:
            sys.exit(1)
    elif args.command == "migration-preflight":
        from pullbox.services.database_migration_preflight import inspect_migration_backup

        report = inspect_migration_backup(args.backup, configured_url=get_settings().db_url)
        if args.json:
            print(json.dumps(asdict(report), sort_keys=True))
        else:
            print(
                "SQLite backup: "
                + ("source checks passed" if report.source_checks_passed else "blocked")
            )
            print(
                f"Schema: {report.source_revision or 'unknown'} "
                f"(supported: {report.supported_revision})"
            )
            if report.tables:
                print(
                    f"{len(report.tables)} application tables; "
                    f"{sum(report.tables.values()):,} rows; "
                    f"{report.database_bytes:,} database bytes."
                )
            for reason in report.blockers.values():
                print(f"- {reason}")
            if plan := report.upgrade_plan:
                if report.backup_version:
                    print(f"Backup created by Pullbox {report.backup_version}")
                print("Pending migrations on a temporary copy:")
                for revision in plan.revisions:
                    print(f"- {revision}: {plan.descriptions[revision]}")
                print(
                    f"Temporary space: {plan.required_bytes:,} bytes estimated; "
                    f"{plan.available_bytes:,} available here."
                )
                print(f"Backup database SHA-256: {plan.source_sha256}")
                print(f"Rehearsal only: add --confirm-upgrade {plan.confirmation}")
            print(report.next_step)
        if not report.source_checks_passed:
            sys.exit(1)
    elif args.command == "reset-password":
        candidate_secret = _read_password(password_stdin=args.password_stdin)
        asyncio.run(_reset_password(args.user, candidate_secret))
    elif args.command in {"recheck-import", "reconcile-import-paths"}:
        asyncio.run(_recheck_import(args))


if __name__ == "__main__":
    main()
