"""Build reviewable rename targets without creating directories or changing the catalog."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.exceptions import ConfigurationError, ValidationError
from pullbox.core.library_policy import load_effective_library_ingest_policy
from pullbox.core.naming_identity import naming_ids
from pullbox.models.library import (
    LibraryFile,
    LibraryFileStorageMode,
    LibraryRoot,
    LibraryRootPolicy,
)
from pullbox.models.series import Series
from pullbox.services.rename_targets import (
    check_target,
    occupied,
    path_key,
    rename_identity,
    source_root,
)
from pullbox.utilities.schemas import MassRenamePreviewItem, MassRenamePreviewRequest

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.naming_fields import NamingDiagnostics


class RenamePlan:
    def __init__(self, default: dict[str, str]) -> None:
        self.default = default
        self.roots: list[LibraryRoot] = []
        self.configs: dict[int, dict[str, str]] = {}
        self.invalid: set[int] = set()
        self.reserved: set[str] = set()
        self.references: set[Path] = set()
        self.series: Counter[Path] = Counter()
        self.series_keys: set[str] = set()
        self.descendants: set[Path] = set()
        self.files: dict[Path, list[tuple[int, str]]] = defaultdict(list)

    @classmethod
    async def load(cls, db: AsyncSession, default: dict[str, str], *, folders: bool) -> RenamePlan:
        plan = cls(default)
        plan.roots = list(await db.scalars(select(LibraryRoot)))
        for rid in await db.scalars(select(LibraryRootPolicy.library_root_id)):
            try:
                policy = await load_effective_library_ingest_policy(db, rid)
            except ConfigurationError:
                plan.invalid.add(rid)
                continue
            plan.configs[rid] = {
                "series_folder_template": policy.series_path_template,
                "comic_file_template": policy.comic_file_template,
                "annual_file_template": policy.annual_file_template,
                "non_standard_file_template": policy.non_standard_file_template,
                "single_non_standard_file_template": policy.single_non_standard_file_template,
                "replace_illegal_characters": str(policy.replace_illegal_characters),
                "colon_replacement": policy.colon_replacement,
            }
        for raw in await db.scalars(select(Series.path).where(Series.path.is_not(None))):
            if raw:
                path = Path(raw)
                plan.series[path] += 1
                plan.series_keys.add(path_key(path))
                plan.reserved.add(path_key(path))
                plan.descendants.update(path.parents)
                if folders:
                    plan.reserved.update(path_key(parent) for parent in path.parents)
        for fid, raw, storage in await db.execute(
            select(
                LibraryFile.id,
                LibraryFile.file_path,
                LibraryFile.storage_mode,
            )
        ):
            path = Path(raw)
            plan.reserved.add(path_key(path))
            if folders:
                if storage == LibraryFileStorageMode.REFERENCED:
                    plan.references.update(path.parents)
                for parent in path.parents:
                    if parent in plan.series:
                        plan.files[parent].append((fid, str(path.relative_to(parent))))
                    plan.reserved.add(path_key(parent))
        return plan

    def templates(self, *, folders: bool) -> str:
        return " ".join(
            {
                v
                for cfg in (self.default, *self.configs.values())
                for k, v in cfg.items()
                if (k == "series_folder_template" if folders else k.endswith("_file_template"))
            }
        )

    def policy(
        self, path: Path, rid: int | None, *, folder: bool
    ) -> tuple[LibraryRoot, dict[str, str]]:
        root = source_root(path, self.roots, folder, rid)
        if root.id in self.invalid:
            raise ValidationError("Review this library's naming templates before renaming.")
        if folder:
            if path in self.references:
                raise ValidationError(
                    "This folder contains referenced files that stay unchanged on disk."
                )
            if self.series[path] > 1:
                raise ValidationError(
                    "Multiple series or editions share this folder. Review them before renaming."
                )
            if path in self.descendants:
                raise ValidationError("This folder contains another registered series.")
        return root, self.configs.get(root.id, self.default)

    def evaluate(
        self,
        item: MassRenamePreviewItem,
        target: Path,
        root: LibraryRoot,
        diagnostics: NamingDiagnostics,
        record_id: int,
        *,
        folder: bool,
    ) -> None:
        source = Path(item.file_path)
        item.target_path = str(target)
        if root.id in self.configs:
            item.template_label = f"{item.template_label} (library override)"
        if diagnostics.missing:
            item.warnings.append("Missing: " + ", ".join(sorted(diagnostics.missing)))
        if diagnostics.truncated:
            item.warnings.append("A name exceeded 240 bytes and was shortened.")
        if source.parent != target.parent:
            item.warnings.append(f"Move to: {target.parent}")
        old, new = (
            naming_ids(p.name) if folder else naming_ids("", p.name) for p in (source, target)
        )
        for label, first, second in (("Add", new, old), ("Remove", old, new)):
            tags = [
                r for r in (*first.series, *first.file) if r not in (*second.series, *second.file)
            ]
            if tags:
                from pullbox.core.naming_fields import NAMING_PROVIDERS

                prefixes = {ns: prefix for ns, _, prefix in NAMING_PROVIDERS}
                item.warnings.append(
                    label
                    + ": "
                    + " ".join(f"[{prefixes[r.namespace]}-{r.external_id}]" for r in tags)
                )
        children = sorted(self.files.get(source, ()))
        longest = max((len(str(target / child)) for _, child in children), default=len(str(target)))
        if longest >= 260:
            item.warnings.append(
                f"Longest path: {longest} characters. Some apps have a 260-character limit."
            )
        try:
            check_target(source, target, root, self.roots)
            if longest > 1000:
                raise ValidationError("A comic path would exceed the library path limit.")
            if source == target:
                item.status = "unchanged"
                item.reason = "Already matches the current naming template."
                return
            if occupied(source, target):
                item.status = "conflict"
                item.reason = f"Target already exists: {target.name}"
                return
            if folder and any(path_key(p) in self.series_keys for p in target.parents):
                item.status = "conflict"
                item.reason = "The destination is inside another series folder."
                return
            if path_key(source) != path_key(target) and path_key(target) in self.reserved:
                item.status = "conflict"
                item.reason = "The destination is already registered in the library."
                return
            item._source_identity = rename_identity(source)
            proof = [
                root.id,
                record_id,
                str(source),
                str(target),
                item._source_identity,
                children,
                item.template,
                item.warnings,
            ]
            item.preview_key = hashlib.sha256(json.dumps(proof).encode()).hexdigest()
        except (OSError, ValueError, ValidationError) as exc:
            item.status = "blocked"
            item.reason = (
                str(exc)
                if isinstance(exc, ValidationError)
                else "Check the folder and file permissions."
            )
            return
        item.status = "ready"
        item.actionable = True


def check_collisions(items: list[MassRenamePreviewItem]) -> None:
    """Catch duplicate destinations, including case or Unicode normalization differences."""
    targets: dict[str, list[MassRenamePreviewItem]] = defaultdict(list)
    for item in items:
        if item.actionable and item.target_path:
            targets[path_key(Path(item.target_path))].append(item)
    for key, rows in targets.items():
        for parent in Path(key).parents:
            if str(parent) in targets:
                for overlap in [*rows, *targets[str(parent)]]:
                    overlap.status, overlap.actionable = "conflict", False
                    overlap.reason = "Another selected folder overlaps this destination."
        if len(rows) > 1:
            for item in rows:
                item.status, item.actionable = "conflict", False
                item.reason = "Another selected item resolves to the same target name."


async def fresh_targets(
    db: AsyncSession, target: str, paths: list[str]
) -> dict[str, MassRenamePreviewItem]:
    from pullbox.utilities.preview_builders import build_mass_rename_preview

    preview = await build_mass_rename_preview(
        MassRenamePreviewRequest(target=target, scope="manual", file_paths=paths), session=db
    )
    return {row.file_path: row for row in preview.items if row.actionable}
