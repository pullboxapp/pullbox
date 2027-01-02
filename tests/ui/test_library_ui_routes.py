"""Route-contract tests for the standardized library shell."""

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from tests.ui.table_markup import TableMarkup

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytest_plugins = ["conftest_security"]

os.environ.setdefault("PULLBOX_SECRET_KEY", "test-secret-key-for-library-ui")


@pytest.mark.asyncio
class TestLibraryRouteContracts:
    """Verify the library page renders stable shell regions."""

    async def test_library_renders_standardized_shell(
        self,
        authenticated_client,
    ) -> None:  # type: ignore[no-untyped-def]
        response = await authenticated_client.get("/library")

        assert response.status_code == 200
        assert 'data-testid="library-page"' in response.text
        assert (
            'data-testid="library-mission-control"' in response.text
            or 'data-testid="library-empty-state"' in response.text
        )
        assert 'data-testid="library-footer-strip"' in response.text

    async def test_library_renders_browser_breadcrumb_contract(
        self,
        authenticated_client,
    ) -> None:  # type: ignore[no-untyped-def]
        response = await authenticated_client.get("/library")

        assert response.status_code == 200
        if 'data-testid="library-empty-state"' not in response.text:
            assert 'data-testid="library-browser-breadcrumbs"' in response.text
            assert 'data-testid="library-browser-up"' in response.text
            assert 'data-testid="library-browser-sort-name"' in response.text
            assert 'data-testid="library-browser-sort-size"' in response.text

    async def test_library_size_links_preserve_folder_and_sort_within_groups(
        self, authenticated_client, sec_db, tmp_path
    ) -> None:  # type: ignore[no-untyped-def]
        root = tmp_path.resolve()
        folder = root / "Books & Comics + 東京 #1"
        library = LibraryRoot(name="Comics", path=str(root))
        async with sec_db() as session:
            for relative, size in (
                ("Archive/one.cbz", 2),
                ("Volumes/two.cbz", 12),
                ("A.cbz", 0),
                ("B.cbz", 20),
                ("C.cbz", 3),
            ):
                path = folder / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(bytes(size))
                session.add(
                    LibraryFile(
                        library_root=library,
                        file_name=path.name,
                        file_path=str(path),
                        file_size=size,
                        file_format=FileFormat.CBZ,
                        file_modified_at=datetime(2026, 1, 1, tzinfo=UTC),
                    )
                )
            await session.commit()

        response = await authenticated_client.get("/library", params={"path": str(folder)})
        for applied, names in (
            ("name", ["Archive", "Volumes", "A.cbz", "B.cbz", "C.cbz"]),
            ("-size", ["Volumes", "Archive", "B.cbz", "C.cbz", "A.cbz"]),
            ("size", ["Archive", "Volumes", "A.cbz", "C.cbz", "B.cbz"]),
        ):
            assert response.status_code == 200
            browser = TableMarkup(response.text)
            paths = [row["data-entry-path"] for row in browser.rows if "data-entry-path" in row]
            assert paths == [str(folder / name) for name in names]
            up = urlsplit(browser.controls["library-browser-up"]["href"])
            assert up.path == "/library"
            assert parse_qs(up.query) == {"path": [str(root)], "sort": [applied]}

            for key, intent in (
                ("type", "type"),
                ("name", "-name" if applied == "name" else "name"),
                ("items", "-items"),
                ("modified", "-modified"),
            ):
                control = browser.controls[f"library-browser-sort-{key}"]
                link = urlsplit(control["href"])
                assert link.path == "/library"
                assert parse_qs(link.query) == {"path": [str(folder)], "sort": [intent]}
                action = "descending" if intent.startswith("-") else "ascending"
                assert control["aria-label"] == f"{key.title()}, sort {action}"
            assert (
                browser.controls["library-browser-table"]["aria-label"]
                == "Library files and folders"
            )
            size_link = urlsplit(browser.controls["library-browser-sort-size"]["href"])
            assert size_link.path == "/library"
            assert parse_qs(size_link.query) == {
                "path": [str(folder)],
                "sort": ["size" if applied == "-size" else "-size"],
            }
            if applied != "size":
                response = await authenticated_client.get(
                    size_link.geturl(), headers={"HX-Request": "true", "HX-Boosted": "true"}
                )

        for raw, canonical in (("--size", "-size"), ("-updated_at", "name")):
            direct = await authenticated_client.get(
                "/library", params={"path": str(folder), "sort": raw}
            )
            assert direct.status_code == 200
            browser = TableMarkup(direct.text)
            up = urlsplit(browser.controls["library-browser-up"]["href"])
            assert parse_qs(up.query) == {"path": [str(root)], "sort": [canonical]}
            action = "ascending" if canonical == "-size" else "descending"
            size = browser.controls["library-browser-sort-size"]
            assert size["aria-label"] == f"Size, sort {action}"

    async def test_library_renders_context_menu_and_modal_contracts(
        self,
        authenticated_client,
    ) -> None:  # type: ignore[no-untyped-def]
        response = await authenticated_client.get("/library")

        assert response.status_code == 200
        if 'data-testid="library-empty-state"' not in response.text:
            assert "libraryBrowserPage({" in response.text
            assert 'data-testid="library-context-menu"' in response.text
            assert 'data-testid="library-context-action-properties"' in response.text
            assert 'data-testid="library-context-action-delete"' in response.text
            assert 'data-testid="library-properties-modal"' in response.text
            assert 'data-testid="library-rename-modal"' in response.text
            assert 'data-testid="library-rename-stale-modal"' in response.text
            assert 'data-testid="library-auto-rename-modal"' in response.text
            assert 'data-testid="library-convert-modal"' in response.text
            assert 'data-testid="library-delete-file-modal"' in response.text
            assert 'data-testid="library-delete-folder-modal"' in response.text
            assert 'data-testid="library-delete-series-modal"' in response.text
            assert 'data-testid="library-rename-form"' in response.text
            assert 'data-testid="library-rename-preview-path"' in response.text
            assert 'data-testid="library-rename-action-note"' in response.text
            assert 'data-testid="library-rename-summary-row"' in response.text
            assert 'data-testid="library-rename-name-header"' in response.text
            assert 'data-testid="library-rename-name-panel"' in response.text
            assert 'data-testid="library-rename-path-header"' in response.text
            assert 'data-testid="library-rename-path-panel"' in response.text
            assert 'data-testid="library-rename-stale-reason"' in response.text
            assert 'data-testid="library-rename-stale-note"' not in response.text
            assert 'data-testid="library-rename-stale-warning-row"' in response.text
            assert 'data-testid="library-rename-stale-repair-header"' in response.text
            assert 'data-testid="library-rename-stale-repair-grid"' in response.text
            assert 'data-testid="library-auto-rename-action-note"' in response.text
            assert 'data-testid="library-auto-rename-summary-row"' in response.text
            assert 'data-testid="library-auto-rename-preview-header"' in response.text
            assert 'data-testid="library-auto-rename-preview-grid"' in response.text
            assert 'data-testid="library-convert-action-note"' in response.text
            assert 'data-testid="library-convert-summary-row"' in response.text
            assert 'data-testid="library-convert-preview-header"' in response.text
            assert 'data-testid="library-convert-preview-grid"' in response.text
            assert 'data-testid="library-convert-rows"' not in response.text
            assert 'data-testid="library-delete-file-summary"' in response.text
            assert 'data-testid="library-delete-file-warning-row"' in response.text
            assert 'data-testid="library-delete-file-impact-header"' in response.text
            assert 'data-testid="library-delete-file-impact-grid"' in response.text
            assert 'data-testid="library-delete-folder-summary"' in response.text
            assert 'data-testid="library-delete-folder-warning-row"' in response.text
            assert 'data-testid="library-delete-folder-impact-header"' in response.text
            assert 'data-testid="library-delete-folder-impact-grid"' in response.text
            assert 'data-testid="library-delete-series-summary"' in response.text
            assert 'data-testid="library-delete-series-warning-row"' in response.text
            assert 'data-testid="library-delete-series-impact-header"' in response.text
            assert 'data-testid="library-delete-series-impact-grid"' in response.text
            assert (
                "This action removes the selected file from the library path immediately."
                not in response.text
            )
            assert (
                "This action removes the selected folder from the library path immediately."
                not in response.text
            )
            assert (
                "Review the filesystem and tracking changes before deleting this file."
                not in response.text
            )
            assert (
                "Review the filesystem and tracking changes before deleting this folder."
                not in response.text
            )
            assert "Current Name" not in response.text
            assert "Preview Name" not in response.text
            assert "Queue Rename" not in response.text
            assert "Queue Convert" not in response.text
            assert "queues this convert in Utilities" not in response.text
