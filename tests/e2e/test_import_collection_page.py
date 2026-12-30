"""Focused browser coverage for the Import workspace collection tab."""

from __future__ import annotations

import json
import re
import time
from typing import TYPE_CHECKING

import pytest

from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.pages.import_page import ImportPage

if TYPE_CHECKING:
    from playwright.sync_api import Page, Route

pytestmark = pytest.mark.e2e


class TestImportCollectionTab:
    """Behavior-first E2E checks for the Import workspace collection tab."""

    def test_source_destination_dropdowns_follow_shared_contract(
        self,
        authed_page: Page,
        seeded_server: str,
    ) -> None:
        from playwright.sync_api import expect

        page = ImportPage(authed_page, seeded_server)
        page.goto(tab="collection")
        page.show_collection_source_step()
        page.source_filesystem_card.click()

        advanced_options = authed_page.get_by_test_id("import-advanced-options")
        advanced_options.locator("summary").first.click()
        destination_section = authed_page.get_by_test_id("import-advanced-file-management")
        authed_page.evaluate(
            """() => {
                const root = document.querySelector("[data-testid='import-collection-source']");
                const data = window.Alpine.$data(root);
                const selectedRootId = Number(data.targetLibraryRootId);
                data.libraryRoots = data.libraryRoots.filter(
                    item => Number(item.id) === selectedRootId
                );
            }"""
        )
        expect(destination_section).to_be_hidden()

        authed_page.evaluate(
            """() => {
                const root = document.querySelector("[data-testid='import-collection-source']");
                const data = window.Alpine.$data(root);
                data.libraryRoots = data.libraryRoots.concat([{
                    id: 987654,
                    name: "Overflow Library",
                    path: "/tmp/pullbox-e2e-overflow",
                    enabled: true,
                    allow_referenced_registrations: true,
                    allow_managed_writes: true,
                    available: true,
                    readable: true,
                    writable: true,
                    is_default_managed_destination: false,
                }]);
            }"""
        )
        expect(destination_section).to_be_visible()
        expect(destination_section).to_contain_text("Where new files go")
        destination_section.locator("summary").click()

        managed_root = page.dropdown("import-managed-library-root")
        expect(managed_root).to_be_visible()
        expect(managed_root).to_have_attribute("data-dropdown-select-contract", "v1")
        expect(managed_root.locator("select")).to_have_count(0)
        managed_root.locator("[data-dropdown-select-trigger]").click()
        panel = authed_page.locator("[data-dropdown-select-panel]:visible").first
        expect(panel).to_contain_text("Overflow Library")
        panel.locator("[data-dropdown-option][data-value]:not([data-value=''])").first.click()
        expect(managed_root.locator("[data-dropdown-select-input]")).not_to_have_value("")

        page.file_handling_in_place.click()
        in_place_root = page.dropdown("import-in-place-library-root")
        expect(in_place_root).to_be_visible()
        expect(in_place_root.locator("[data-dropdown-select-trigger-label]")).to_have_text(
            "No preferred destination"
        )

    def test_folder_in_place_resolution_registers_source_as_reference_root(
        self,
        authed_page: Page,
        seeded_server: str,
    ) -> None:
        from playwright.sync_api import expect

        source_path = "/imports/pullbox-real-world-import-lab/profiles/folder/source/comics"
        root_created = False
        preview_requests: list[dict[str, object]] = []
        create_requests: list[dict[str, object]] = []

        def fulfill_layout_preview(route: Route) -> None:
            response = {
                "effective_spec": {
                    "schema_version": 1,
                    "mode": "auto",
                    "preset": None,
                    "series_path_template": None,
                    "issue_filename_template": None,
                    "selected_cluster_id": None,
                    "fallback_to_auto": True,
                },
                "classification": "series_folders",
                "clusters": [],
                "directories_considered": 3,
                "files_considered": 12,
                "files_fitting": 12,
                "files_ambiguous": 0,
                "files_outside_root": 0,
                "archive_probes": 0,
                "can_keep_in_place": root_created,
                "can_apply_future_policy": False,
                "partial": False,
                "warnings": [] if root_created else ["source_outside_library_root"],
            }
            route.fulfill(json=response)

        def fulfill_root_preview(route: Route) -> None:
            preview_requests.append(route.request.post_data_json)
            route.fulfill(
                json={
                    "can_create": True,
                    "blocking_reasons": [],
                    "warnings": [],
                    "normalized_path": source_path,
                }
            )

        def fulfill_roots(route: Route) -> None:
            nonlocal root_created
            if route.request.method == "POST":
                create_requests.append(route.request.post_data_json)
                root_created = True
                route.fulfill(status=201, json={"id": 91, **route.request.post_data_json})
                return
            roots = [
                {
                    "id": 1,
                    "name": "Comics Directory",
                    "path": "/comics",
                    "enabled": True,
                    "allow_referenced_registrations": True,
                    "allow_managed_writes": True,
                    "available": True,
                    "readable": True,
                    "writable": True,
                    "is_default_managed_destination": True,
                }
            ]
            if root_created:
                roots.append(
                    {
                        "id": 91,
                        "name": "Existing files - comics",
                        "path": source_path,
                        "enabled": True,
                        "allow_referenced_registrations": True,
                        "allow_managed_writes": False,
                        "available": True,
                        "readable": True,
                        "writable": True,
                        "is_default_managed_destination": False,
                    }
                )
            route.fulfill(json=roots)

        authed_page.route("**/api/v1/import/layout-preview", fulfill_layout_preview)
        authed_page.route("**/api/v1/config/library-roots/preview", fulfill_root_preview)
        authed_page.route("**/api/v1/config/library-roots", fulfill_roots)

        page = ImportPage(authed_page, seeded_server)
        page.goto(tab="collection")
        page.show_collection_source_step()
        page.source_filesystem_card.click()
        page.source_path_input.fill(source_path)
        page.file_handling_in_place.click()

        advanced = authed_page.get_by_test_id("import-advanced-options")
        expect(advanced.get_by_test_id("import-advanced-options-attention-count")).to_have_text("1")
        advanced.locator("summary").first.click()
        issue = advanced.locator("article").filter(
            has_text="Register this folder for existing files"
        )
        expect(issue).to_contain_text(source_path)
        issue.get_by_role("button", name="Resolve").click()

        expect(advanced.get_by_test_id("import-advanced-options-attention-count")).to_be_hidden()
        expect(page.file_handling_in_place).to_have_attribute("aria-pressed", "true")
        expect(page.start_scan_button).to_be_enabled()
        assert preview_requests == [
            {
                "name": f"Existing files - comics - {source_path}",
                "path": source_path,
                "allow_referenced_registrations": True,
                "allow_managed_writes": False,
                "is_default_managed_destination": False,
            }
        ]
        assert create_requests == preview_requests

    def test_advanced_attention_distinguishes_repairs_skips_and_manual_fixes(
        self,
        authed_page: Page,
        seeded_server: str,
    ) -> None:
        from playwright.sync_api import expect

        preview = self._identity_mylar_path_response(3)
        preview.update(
            can_confirm=False,
            can_continue_with_unresolved=True,
            requires_unresolved_acknowledgement=True,
            unresolved_fingerprint="b" * 64,
            attention_fingerprint="c" * 64,
            attention_items=[
                {
                    "key": "d" * 64,
                    "code": "missing",
                    "blocks_import": False,
                    "reason": "One stored Mylar location is missing.",
                    "suggested_action": "Skip this stale reference for this import.",
                    "root_path": "/mnt/comics/missing",
                    "action": {
                        "kind": "acknowledge_unavailable",
                        "fingerprint": "e" * 64,
                        "root_path": "/mnt/comics/missing",
                    },
                    "details": {
                        "title": "Review missing Mylar locations",
                        "series_count": 1,
                        "location_count": 1,
                        "known_paths": ["/mnt/comics/missing"],
                        "steps": ["Check whether /mnt/comics/missing was renamed."],
                    },
                },
                {
                    "key": "f" * 64,
                    "code": "invalid",
                    "blocks_import": True,
                    "reason": "One stored Mylar path is unsafe.",
                    "suggested_action": "Correct the stored path, then recheck it.",
                    "root_path": "/mnt/comics/unsafe",
                    "action": None,
                    "details": {
                        "title": "Correct unsafe Mylar paths",
                        "series_count": 1,
                        "location_count": 1,
                        "known_paths": ["/mnt/comics/unsafe"],
                        "steps": ["Correct /mnt/comics/unsafe in Mylar."],
                    },
                },
                {
                    "key": "a" * 64,
                    "code": "ineffective_mapping",
                    "blocks_import": False,
                    "reason": "One manual mapping no longer changes any paths.",
                    "suggested_action": "Remove the unused mapping.",
                    "root_path": "/mnt/comics",
                    "action": {
                        "kind": "remove_ineffective_mapping",
                        "fingerprint": "9" * 64,
                        "stored_prefix": "/old/comics",
                        "pullbox_prefix": "/mnt/comics",
                    },
                    "details": {
                        "title": "Remove an unused mapping",
                        "series_count": 0,
                        "location_count": 0,
                        "known_paths": ["/old/comics", "/mnt/comics"],
                        "steps": ["Remove the mapping and recheck the import setup."],
                    },
                },
            ],
            mappings=[
                {
                    "stored_prefix": "/old/comics",
                    "pullbox_prefix": "/mnt/comics",
                }
            ],
        )
        analysis_count = 0

        def analyze(route: Route) -> None:
            nonlocal analysis_count
            analysis_count += 1
            response = json.loads(json.dumps(preview))
            if route.request.post_data_json.get("auto_detect") is False:
                response["mappings"] = []
                response["attention_items"] = [
                    item
                    for item in response["attention_items"]
                    if item["code"] != "ineffective_mapping"
                ]
            route.fulfill(json=response)

        authed_page.route("**/api/v1/import/mylar-path-preview", analyze)
        page = ImportPage(authed_page, seeded_server)
        page.goto(tab="collection")
        page.show_collection_source_step()
        page.source_mylar3_card.click()
        page.source_path_input.fill("/imports/mylar.db")

        advanced = authed_page.get_by_test_id("import-advanced-options")
        expect(advanced.get_by_test_id("import-advanced-options-attention-count")).to_have_text("3")
        advanced.locator("summary").first.click()
        expect(advanced.get_by_role("button", name="Recheck import setup")).to_be_visible()
        expect(authed_page.get_by_test_id("import-mylar-path-analyze")).to_have_count(0)
        missing = advanced.locator("article").filter(has_text="One stored Mylar location")
        unsafe = advanced.locator("article").filter(has_text="One stored Mylar path is unsafe")
        repair = advanced.locator("article").filter(has_text="One manual mapping")
        skip = missing.get_by_role("button", name="Skip for this import")
        missing_details = missing.get_by_role("button", name="Details")
        details = unsafe.get_by_role("button", name="Details")
        resolve = repair.get_by_role("button", name="Resolve")
        expect(skip).to_be_visible()
        expect(skip).to_have_class(re.compile(r"\bbtn-ghost\b"))
        expect(missing_details).to_be_visible()
        expect(missing.get_by_role("button", name="Resolve")).to_have_count(0)
        expect(resolve).to_be_visible()
        expect(resolve).to_have_class(re.compile(r"\bbtn-primary\b"))
        expect(details).to_be_visible()
        expect(details).to_have_class(re.compile(r"\bbtn-ghost\b"))

        unsafe.get_by_role("button", name="Details").click()
        modal = authed_page.get_by_test_id("import-attention-details-modal")
        expect(modal).to_be_visible()
        expect(modal).to_contain_text("Correct unsafe Mylar paths")
        expect(modal).to_contain_text("/mnt/comics/unsafe")
        expect(modal).to_contain_text("Blocks import")
        modal.get_by_role("button", name="OK", exact=True).click()
        expect(modal).to_be_hidden()

        resolve.click()
        expect(repair).to_be_hidden()
        expect(advanced.get_by_test_id("import-advanced-options-attention-count")).to_have_text("2")

        skip.click()
        expect(missing).to_be_hidden()
        expect(advanced.get_by_test_id("import-advanced-options-attention-count")).to_have_text("1")
        assert analysis_count >= 2

        authed_page.reload()
        page = ImportPage(authed_page, seeded_server)
        page.show_collection_source_step()
        page.source_mylar3_card.click()
        page.source_path_input.fill("/imports/mylar.db")
        advanced = authed_page.get_by_test_id("import-advanced-options")
        expect(advanced.get_by_test_id("import-advanced-options-attention-count")).to_have_text("2")
        advanced.locator("summary").first.click()
        expect(
            advanced.locator("article").filter(has_text="One stored Mylar location")
        ).to_be_hidden()
        expect(authed_page.get_by_test_id("import-mylar-path-exceptions")).to_have_count(0)

        preview["attention_fingerprint"] = "8" * 64
        advanced.get_by_role("button", name="Recheck import setup").click()
        expect(advanced.get_by_test_id("import-advanced-options-attention-count")).to_have_text("3")
        expect(
            advanced.locator("article").filter(has_text="One stored Mylar location")
        ).to_be_visible()

    def test_mylar_preflight_refreshes_without_flashing_existing_controls(
        self,
        authed_page: Page,
        seeded_server: str,
    ) -> None:
        from playwright.sync_api import expect

        preview = self._identity_mylar_path_response(3)
        preview.update(
            can_confirm=False,
            can_continue_with_unresolved=True,
            attention_fingerprint="c" * 64,
            attention_items=[
                {
                    "key": "missing",
                    "code": "missing",
                    "blocks_import": False,
                    "reason": "One stored Mylar location is missing.",
                    "suggested_action": "Skip this stale reference for this import.",
                    "root_path": "/mnt/comics/missing",
                    "action": {
                        "kind": "acknowledge_unavailable",
                        "fingerprint": "e" * 64,
                    },
                    "details": {"title": "Missing", "steps": []},
                },
                {
                    "key": "unsafe",
                    "code": "invalid",
                    "blocks_import": True,
                    "reason": "One stored Mylar path is unsafe.",
                    "suggested_action": "Correct the stored path, then recheck it.",
                    "root_path": "/mnt/comics/unsafe",
                    "action": None,
                    "details": {"title": "Unsafe", "steps": []},
                },
                {
                    "key": "mapping",
                    "code": "ineffective_mapping",
                    "blocks_import": False,
                    "reason": "One manual mapping no longer changes any paths.",
                    "suggested_action": "Remove the unused mapping.",
                    "root_path": "/mnt/comics",
                    "action": {
                        "kind": "remove_ineffective_mapping",
                        "fingerprint": "9" * 64,
                        "stored_prefix": "/old/comics",
                        "pullbox_prefix": "/mnt/comics",
                    },
                    "details": {"title": "Mapping", "steps": []},
                },
            ],
            mappings=[
                {
                    "stored_prefix": "/old/comics",
                    "pullbox_prefix": "/mnt/comics",
                }
            ],
        )
        requests: list[dict[str, object]] = []

        def analyze(route: Route) -> None:
            requests.append(route.request.post_data_json)
            route.fulfill(json=preview)

        authed_page.route("**/api/v1/import/mylar-path-preview", analyze)
        page = ImportPage(authed_page, seeded_server)
        page.goto(tab="collection")
        page.show_collection_source_step()
        page.source_mylar3_card.click()
        page.source_path_input.fill("/imports/mylar.db")

        advanced = authed_page.get_by_test_id("import-advanced-options")
        expect(advanced.get_by_test_id("import-advanced-options-attention-count")).to_have_text("3")
        advanced.locator("summary").first.click()
        page.mylar_path_section.locator("summary").click()
        expect(advanced.get_by_role("button", name="Restore automatic proposals")).to_be_visible()

        authed_page.evaluate(
            """() => {
                const root = document.querySelector("[data-testid='import-advanced-options']");
                const stableRegions = [
                    root.querySelector("[data-testid='import-advanced-options-attention-list']"),
                    root.querySelector("[data-testid='import-mylar-path-section']"),
                ];
                const controls = stableRegions.flatMap(region =>
                    Array.from(region.querySelectorAll("button, input, summary, [role='button']"))
                ).filter(control => control.getClientRects().length > 0);
                const required = [
                    "[data-testid='import-setup-recheck']",
                    "[data-testid='import-attention-details']",
                    "[data-testid='import-attention-skip']",
                    "[data-testid='import-attention-resolve']",
                ];
                if (
                    required.some(selector => !root.querySelector(selector)) ||
                    !controls.some(
                        control => control.textContent.trim() === "Restore automatic proposals"
                    )
                ) {
                    throw new Error("Expected every Mylar preflight control before observing refreshes.");
                }
                controls.forEach((control, index) => {
                    control.dataset.noFlashControl = String(index);
                });
                window.__importStableControls = controls;
                window.__importControlMutations = [];
                window.__importControlObserver = new MutationObserver(records => {
                    const selectors = controls.map(
                        (_control, index) => `[data-no-flash-control="${index}"]`
                    );
                    const touchesControl = node => {
                        if (!node || node.nodeType !== Node.ELEMENT_NODE) return false;
                        return selectors.some(selector =>
                            node.matches(selector) ||
                            node.closest(selector) ||
                            node.querySelector(selector)
                        );
                    };
                    records.forEach(record => {
                        const nodes = [record.target, ...record.addedNodes, ...record.removedNodes];
                        if (nodes.some(touchesControl)) {
                            window.__importControlMutations.push({
                                type: record.type,
                                attribute: record.attributeName || "",
                            });
                        }
                    });
                });
                window.__importControlObserver.observe(root, {
                    subtree: true,
                    childList: true,
                    characterData: true,
                    attributes: true,
                    attributeFilter: ["class", "disabled", "hidden", "style"],
                });
            }"""
        )

        page.file_handling_in_place.click()
        authed_page.wait_for_timeout(750)
        page.file_handling_managed.click()
        authed_page.wait_for_timeout(750)
        advanced.get_by_role("button", name="Recheck import setup").click()
        expect(advanced.get_by_role("button", name="Recheck import setup")).to_be_visible()
        advanced.get_by_role("button", name="Restore automatic proposals").click()
        expect(advanced.get_by_role("button", name="Restore automatic proposals")).to_be_visible()
        assert len(requests) >= 5
        assert requests[-1]["auto_detect"] is True
        assert requests[-1]["mappings"] == []

        stability = authed_page.evaluate(
            """() => {
                window.__importControlObserver.disconnect();
                return {
                    mutations: window.__importControlMutations,
                    sameNodes: window.__importStableControls.every(
                        (control, index) =>
                            control.isConnected &&
                            document.querySelector(`[data-no-flash-control="${index}"]`) === control
                    ),
                };
            }"""
        )
        assert stability == {"mutations": [], "sameNodes": True}

    @staticmethod
    def _identity_mylar_path_response(locations: int = 1) -> dict[str, object]:
        return {
            "source_type": "mylar3",
            "resolution": {
                "locations": locations,
                "identity_resolved": locations,
                "mapped_existing": 0,
                "mapped_missing": 0,
                "unmapped": 0,
                "outside_root": 0,
                "unreadable": 0,
                "ambiguous": 0,
                "invalid": 0,
            },
            "identity_groups": [],
            "mappings": [],
            "path_map": {},
            "requires_confirmation": False,
            "can_confirm": True,
            "partial": False,
            "warnings": [],
        }

    @staticmethod
    def _active_review_job_id(page) -> int | None:  # type: ignore[no-untyped-def]
        return page.evaluate(
            """async () => {
                for (let id = 1; id <= 20; id += 1) {
                    const response = await fetch(`/api/v1/import/${id}`);
                    if (!response.ok) {
                        continue;
                    }

                    const job = await response.json();
                    if (job.status === "review") {
                        return job.id;
                    }
                }

                return null;
            }"""
        )

    @staticmethod
    def _active_matching_job_id(page) -> int | None:  # type: ignore[no-untyped-def]
        return page.evaluate(
            """async () => {
                for (let id = 1; id <= 20; id += 1) {
                    const response = await fetch(`/api/v1/import/${id}`);
                    if (!response.ok) {
                        continue;
                    }

                    const job = await response.json();
                    if (job.status === "matching") {
                        return job.id;
                    }
                }

                return null;
            }"""
        )

    @staticmethod
    def _active_completed_job_id(page) -> int | None:  # type: ignore[no-untyped-def]
        return page.evaluate(
            """async () => {
                for (let id = 1; id <= 20; id += 1) {
                    const response = await fetch(`/api/v1/import/${id}`);
                    if (!response.ok) {
                        continue;
                    }

                    const job = await response.json();
                    if (job.status === "completed") {
                        return job.id;
                    }
                }

                return null;
            }"""
        )

    def _goto_review_step(
        self,
        import_page: ImportPage,
        page,
        base_url: str,
    ) -> int:  # type: ignore[no-untyped-def]
        if page.url == "about:blank":
            page.goto(f"{base_url}/import?tab=history", wait_until="domcontentloaded")
        review_job_id = self._active_review_job_id(page)
        assert review_job_id is not None
        page.goto(
            f"{base_url}/import?tab=collection&resume_job_id={review_job_id}&resume_step=3",
            wait_until="domcontentloaded",
        )
        import_page.workspace_root.wait_for(state="visible", timeout=5000)
        import_page.review_panel.wait_for(state="visible", timeout=5000)
        import_page.review_matched_tab.click()
        page.wait_for_function(
            "document.querySelector('[name=review_status_filter]').value === 'ready'"
        )
        return review_job_id

    def test_import_collection_renders_stable_shell_without_implicit_resume(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        import_page.show_collection_source_step()

        assert import_page.workspace_root.is_visible()
        assert import_page.collection_panel.is_visible()
        assert import_page.header.is_visible()
        assert import_page.tabs.is_visible()
        assert import_page.stepper.is_visible()
        assert import_page.body.is_visible()
        assert import_page.source_panel.is_visible()
        assert import_page.review_panel.count() == 0
        assert import_page.modal_host.count() == 1

    def test_import_collection_review_tabs_keep_shell_stable(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        page_errors: list[str] = []
        authed_page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        import_page = ImportPage(authed_page, seeded_server)
        self._goto_review_step(import_page, authed_page, seeded_server)

        import_page.review_matched_details_button.click()
        import_page.review_matched_diagnostics.wait_for(state="visible", timeout=5000)

        assert import_page.workspace_root.is_visible()
        assert import_page.collection_panel.is_visible()
        assert authed_page.locator("[data-testid='import-header']").count() == 1
        assert authed_page.locator("[data-testid='import-collection-stepper']").count() == 1
        assert authed_page.locator("[data-testid='import-collection-body']").count() == 1
        assert import_page.review_matched_diagnostics.is_visible()

        import_page.click_review_control(import_page.conflicts_tab, timeout=5000)
        import_page.conflicts_panel.wait_for(state="visible", timeout=5000)

        assert authed_page.locator("[data-testid='import-header']").count() == 1
        assert authed_page.locator("[data-testid='import-collection-stepper']").count() == 1
        assert authed_page.locator("[data-testid='import-collection-body']").count() == 1
        assert import_page.conflicts_panel.is_visible()
        assert page_errors == []

    def test_import_collection_series_and_matched_tabs_swap_review_shell(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        self._goto_review_step(import_page, authed_page, seeded_server)

        if import_page.review_matched_tab.count() == 0:
            pytest.skip("Matched tab is unavailable in the seeded review state.")

        assert (
            authed_page.locator("input[name='review_status_filter']").first.input_value() == "ready"
        )

        import_page.click_review_control(import_page.review_matched_tab)
        authed_page.wait_for_function(
            """() => {
                const input = document.querySelector("#import-step-review-shell input[name='review_status_filter']");
                return !!input && input.value === "ready";
            }""",
            timeout=5000,
        )

        import_page.click_review_control(import_page.review_series_tab)
        authed_page.wait_for_function(
            """() => {
                const input = document.querySelector("#import-step-review-shell input[name='review_status_filter']");
                return !!input && input.value === "decide";
            }""",
            timeout=5000,
        )

    def test_import_collection_review_detail_expansion_survives_shell_refresh(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        self._goto_review_step(import_page, authed_page, seeded_server)

        toggle = import_page.review_matched_details_button

        toggle.click()
        assert toggle.get_attribute("aria-expanded") == "true"
        authed_page.locator("[data-import-review-detail-row]").first.wait_for(
            state="visible",
            timeout=5000,
        )

        authed_page.evaluate(
            """async () => {
                const reviewRoot = document.querySelector("[data-testid='import-collection-review']");
                const data = window.Alpine && window.Alpine.$data
                    ? window.Alpine.$data(reviewRoot)
                    : reviewRoot.__x.$data;
                await data.refreshSeriesReview();
            }"""
        )

        refreshed_toggle = import_page.review_matched_details_button
        assert refreshed_toggle.get_attribute("aria-expanded") == "true"
        authed_page.locator("[data-import-review-detail-row]").first.wait_for(
            state="visible",
            timeout=5000,
        )

    def test_import_collection_review_series_details_expand_without_page_errors(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        from playwright.sync_api import expect

        page_errors: list[str] = []
        authed_page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        import_page = ImportPage(authed_page, seeded_server)
        self._goto_review_step(import_page, authed_page, seeded_server)

        import_page.review_matched_details_button.click()
        import_page.review_matched_diagnostics.wait_for(state="visible", timeout=5000)

        diagnostics_text = import_page.review_matched_diagnostics.text_content() or ""
        assert "Importable files" in diagnostics_text
        target = import_page.review_matched_diagnostics.get_by_test_id("import-review-file-target")
        expect(target).to_have_text("Issue 1 · CV 50001")
        expect(target).to_have_attribute("href", "https://comicvine.gamespot.com/issue/4000-50001/")
        assert page_errors == []

    def test_import_collection_conflict_review_uses_shared_table_without_staged_save(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        self._goto_review_step(import_page, authed_page, seeded_server)

        def assert_conflicts_panel_populated() -> None:
            content = (import_page.conflicts_panel.text_content() or "").strip()
            assert content
            has_table = (
                import_page.conflicts_table.count() > 0 and import_page.conflicts_table.is_visible()
            )
            has_empty_state = "No conflicts to resolve." in content
            assert has_table or has_empty_state

        import_page.click_review_control(import_page.conflicts_tab)
        import_page.conflicts_panel.wait_for(state="visible", timeout=5000)
        assert_conflicts_panel_populated()

        assert import_page.save_conflict_choices_button.count() == 0
        assert import_page.reset_conflict_choices_button.count() == 0

        import_page.click_review_control(import_page.review_series_tab)
        import_page.review_panel.wait_for(state="visible", timeout=5000)

        import_page.click_review_control(import_page.conflicts_tab)
        import_page.conflicts_panel.wait_for(state="visible", timeout=5000)
        assert_conflicts_panel_populated()

    def test_import_collection_review_ignores_stale_saved_selection_storage(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        review_job_id = self._active_review_job_id(authed_page)
        assert review_job_id is not None

        import_page.navigate(f"/import?tab=collection&resume_job_id={review_job_id}&resume_step=3")
        import_page.review_panel.wait_for(state="visible", timeout=5000)

        saved_summary = (import_page.review_selection_summary.text_content() or "").strip()
        authed_page.evaluate(
            """([jobId]) => {
                sessionStorage.setItem(
                    `pb-import-review-selection:${jobId}`,
                    JSON.stringify({ reviewToken: "stale-review", ids: [180] }),
                );
            }""",
            [review_job_id],
        )

        authed_page.reload()
        import_page.review_panel.wait_for(state="visible", timeout=5000)

        assert (import_page.review_selection_summary.text_content() or "").strip() == saved_summary

    def test_import_collection_cv_search_modal_opens_without_page_errors(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        page_errors: list[str] = []
        authed_page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        review_job_id = self._active_review_job_id(authed_page)
        if review_job_id is None:
            pytest.skip("No active review job is available in the seeded state.")
        import_page.navigate(f"/import?tab=collection&resume_job_id={review_job_id}&resume_step=3")
        import_page.review_panel.wait_for(state="visible", timeout=5000)

        import_page.review_matched_details_button.click()
        import_page.search_cv_button.click()
        import_page.wait_for_htmx()
        import_page.cv_search_modal.wait_for(state="visible", timeout=5000)
        import_page.cv_search_input.wait_for(state="visible", timeout=5000)

        assert import_page.cv_search_input.input_value().strip()

        import_page.cv_search_submit.click()
        import_page.wait_for_htmx()
        import_page.cv_search_modal.wait_for(state="visible", timeout=5000)

        assert page_errors == []

    def test_import_collection_cv_search_modal_shows_loading_state_on_repeat_search(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        review_job_id = self._active_review_job_id(authed_page)
        if review_job_id is None:
            pytest.skip("No active review job is available in the seeded state.")
        import_page.navigate(f"/import?tab=collection&resume_job_id={review_job_id}&resume_step=3")
        import_page.review_panel.wait_for(state="visible", timeout=5000)

        import_page.review_matched_details_button.click()
        import_page.search_cv_button.click()
        import_page.wait_for_htmx()
        import_page.cv_search_modal.wait_for(state="visible", timeout=5000)
        import_page.cv_search_input.wait_for(state="visible", timeout=5000)

        route_pattern = re.compile(r".*/import/\d+/series/\d+/cv-search\?q=.*")

        def delayed_route(route) -> None:  # type: ignore[no-untyped-def]
            time.sleep(0.25)
            route.continue_()

        authed_page.route(route_pattern, delayed_route)
        try:
            import_page.cv_search_input.fill("Batman")
            import_page.cv_search_submit.click()
            authed_page.locator(
                "[data-testid='import-collection-cv-search-loading-modal']"
            ).wait_for(state="visible", timeout=5000)
            import_page.cv_search_modal.wait_for(state="visible", timeout=5000)
        finally:
            authed_page.unroute(route_pattern, delayed_route)

    def test_import_collection_cv_override_keeps_origin_view_after_modal_action(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """async () => {
                const originalFetch = window.fetch;
                const originalShowToast = window.showToast;
                try {
                    const modal = window.importCvSearchModalData({
                        jobId: 42,
                        seriesId: 7,
                        query: "Persephone",
                    });
                    const events = [];
                    const reviewData = {
                        currentView: "no_match",
                        refreshSeriesReview: function () {
                            events.push("refresh");
                            return Promise.resolve();
                        },
                        openReviewView: function (view) {
                            events.push("open:" + String(view || ""));
                            return Promise.resolve();
                        },
                        refreshReviewSummary: function () {
                            events.push("summary");
                        },
                    };
                    let toast = null;

                    modal.reviewPanelData = function () {
                        return reviewData;
                    };
                    window.fetch = async function () {
                        return {
                            ok: true,
                            json: async function () {
                                return {
                                    id: 99,
                                    status: "matched",
                                    files_conflict: 0,
                                };
                            },
                        };
                    };
                    window.showToast = function (detail) {
                        toast = detail;
                    };

                    modal.selectResult(130322);
                    await new Promise((resolve, reject) => {
                        let attempts = 0;
                        function check() {
                            if (events.length > 0 || toast) {
                                resolve();
                                return;
                            }
                            attempts += 1;
                            if (attempts > 50) {
                                reject(new Error("Timed out waiting for override refresh."));
                                return;
                            }
                            window.setTimeout(check, 10);
                        }
                        check();
                    });

                    return {
                        currentView: reviewData.currentView,
                        events: events,
                        toastMessage: toast && toast.message ? toast.message : "",
                    };
                } finally {
                    window.fetch = originalFetch;
                    window.showToast = originalShowToast;
                }
            }"""
        )

        assert state["currentView"] == "no_match"
        assert state["events"] == ["refresh", "summary"]
        assert "still on your current page" in state["toastMessage"]

    def test_import_collection_cv_override_opens_needs_issue_when_files_remain_unmatched(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """async () => {
                const originalFetch = window.fetch;
                const originalShowToast = window.showToast;
                try {
                    const modal = window.importCvSearchModalData({
                        jobId: 42,
                        seriesId: 7,
                        query: "King Dracula",
                    });
                    const events = [];
                    const reviewData = {
                        currentView: "series",
                        refreshSeriesReview: function () {
                            events.push("refresh");
                            return Promise.resolve();
                        },
                        openReviewView: function (view) {
                            events.push("open:" + String(view || ""));
                            this.currentView = view;
                            return Promise.resolve();
                        },
                        refreshReviewSummary: function () {
                            events.push("summary");
                        },
                    };
                    let toast = null;

                    modal.reviewPanelData = function () {
                        return reviewData;
                    };
                    window.fetch = async function () {
                        return {
                            ok: true,
                            json: async function () {
                                return {
                                    id: 99,
                                    status: "no_match",
                                    cv_id: 160000,
                                    files_no_match: 1,
                                    files_conflict: 0,
                                };
                            },
                        };
                    };
                    window.showToast = function (detail) {
                        toast = detail;
                    };

                    modal.selectResult(160000);
                    await new Promise((resolve, reject) => {
                        let attempts = 0;
                        function check() {
                            if (events.length > 0 || toast) {
                                resolve();
                                return;
                            }
                            attempts += 1;
                            if (attempts > 50) {
                                reject(new Error("Timed out waiting for override refresh."));
                                return;
                            }
                            window.setTimeout(check, 10);
                        }
                        check();
                    });

                    return {
                        currentView: reviewData.currentView,
                        events: events,
                        toastMessage: toast && toast.message ? toast.message : "",
                    };
                } finally {
                    window.fetch = originalFetch;
                    window.showToast = originalShowToast;
                }
            }"""
        )

        assert state["currentView"] == "needs_issue"
        assert state["events"] == ["open:needs_issue", "summary"]
        assert "Needs Issue Match" in state["toastMessage"]

    def test_import_collection_cv_override_pending_rematch_keeps_refreshing_review(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """async () => {
                const originalFetch = window.fetch;
                const originalShowToast = window.showToast;
                const originalSetTimeout = window.setTimeout;
                try {
                    const modal = window.importCvSearchModalData({
                        jobId: 42,
                        seriesId: 7,
                        query: "Slow Series",
                    });
                    const events = [];
                    const delays = [];
                    function shellFor(counts, rowBuckets) {
                        const shell = document.createElement("div");
                        shell.id = "import-step-review-shell";
                        shell.setAttribute("data-import-review-status-counts", JSON.stringify(counts || {}));
                        if (rowBuckets) {
                            const row = document.createElement("tbody");
                            row.setAttribute("data-import-review-series-row", "99");
                            row.setAttribute("data-import-review-row-buckets", rowBuckets);
                            shell.appendChild(row);
                        }
                        return shell;
                    }
                    const shellRefreshes = [
                        shellFor({ matched: 1 }, ""),
                        shellFor({ needs_issue: 1 }, "needs_issue"),
                    ];
                    const reviewData = {
                        currentView: "series",
                        refreshSeriesReview: function () {
                            events.push("refresh");
                            return Promise.resolve(shellRefreshes.shift() || shellFor({ needs_issue: 1 }, "needs_issue"));
                        },
                        openReviewView: function (view) {
                            events.push("open:" + String(view || ""));
                            this.currentView = view;
                            return Promise.resolve(shellFor({ needs_issue: 1 }, "needs_issue"));
                        },
                        refreshReviewSummary: function () {
                            events.push("summary");
                        },
                    };
                    let toast = null;

                    modal.reviewPanelData = function () {
                        return reviewData;
                    };
                    window.fetch = async function () {
                        return {
                            ok: true,
                            json: async function () {
                                return {
                                    id: 99,
                                    status: "matched",
                                    files_conflict: 0,
                                    diagnostics: { rematch_pending: true },
                                };
                            },
                        };
                    };
                    window.showToast = function (detail) {
                        toast = detail;
                    };
                    window.setTimeout = function (callback, delay) {
                        delays.push(delay);
                        if (delay <= 20) {
                            return originalSetTimeout(callback, delay);
                        }
                        return originalSetTimeout(callback, 0);
                    };

                    modal.selectResult(160000);
                    await new Promise((resolve, reject) => {
                        let attempts = 0;
                        function check() {
                            if (toast && events.includes("open:needs_issue")) {
                                resolve();
                                return;
                            }
                            attempts += 1;
                            if (attempts > 100) {
                                reject(new Error("Timed out waiting for pending needs-issue refresh."));
                                return;
                            }
                            originalSetTimeout(check, 10);
                        }
                        check();
                    });

                    return {
                        events: events,
                        delays: delays,
                        toastMessage: toast && toast.message ? toast.message : "",
                    };
                } finally {
                    window.fetch = originalFetch;
                    window.showToast = originalShowToast;
                    window.setTimeout = originalSetTimeout;
                }
            }"""
        )

        assert state["events"] == ["refresh", "summary", "refresh", "open:needs_issue"]
        assert state["delays"][0] == 500
        assert "rematching the files" in state["toastMessage"]

    def test_import_collection_series_details_conflict_action_no_longer_switches_views(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """() => {
                const originalShowToast = window.showToast;
                try {
                    const modal = window.importSeriesDetailsModalData({
                        jobId: 42,
                        seriesId: 7,
                    });
                    const events = [];
                    let toast = null;

                    window.addEventListener(
                        "import:open-conflicts",
                        function () {
                            events.push("open-conflicts");
                        },
                        { once: true },
                    );
                    window.showToast = function (detail) {
                        toast = detail;
                    };

                    modal.openConflicts();

                    return {
                        open: modal.open,
                        events: events,
                        toastMessage: toast && toast.message ? toast.message : "",
                    };
                } finally {
                    window.showToast = originalShowToast;
                }
            }"""
        )

        assert state["open"] is False
        assert state["events"] == []
        assert "Use the Conflicts tab" in state["toastMessage"]

    def test_import_collection_results_retry_returns_to_execute_flow(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        page_errors: list[str] = []
        authed_page.on("pageerror", lambda exc: page_errors.append(str(exc)))

        import_page = ImportPage(authed_page, seeded_server)
        self._goto_review_step(import_page, authed_page, seeded_server)

        completed_job_id = authed_page.evaluate(
            """async () => {
                for (let id = 1; id <= 10; id += 1) {
                    const response = await fetch(`/api/v1/import/${id}`);
                    if (!response.ok) {
                        continue;
                    }

                    const job = await response.json();
                    if (job.status === "completed") {
                        return job.id;
                    }
                }

                return null;
            }"""
        )

        assert completed_job_id is not None

        authed_page.evaluate(
            """(jobId) => {
                window.dispatchEvent(new CustomEvent("wizard:advance", {
                    detail: { step: 5, jobId, jobStatus: "completed" },
                }));
            }""",
            completed_job_id,
        )
        import_page.wait_for_htmx()
        import_page.results_panel.wait_for(state="visible", timeout=5000)

        assert import_page.retry_failed_button.count() == 0
        import_page.review_follow_up_button.click()
        import_page.wait_for_htmx()
        assert import_page.retry_failed_button.is_visible()

        original_job = authed_page.request.get(
            f"{seeded_server}/api/v1/import/{completed_job_id}"
        ).json()
        authed_page.route(
            f"**/api/v1/import/{completed_job_id}/retry-failed",
            lambda route: route.fulfill(
                status=202,
                content_type="application/json",
                body=json.dumps({"job_id": completed_job_id, "retrying_count": 1}),
            ),
        )
        with authed_page.expect_response(
            f"**/api/v1/import/{completed_job_id}/retry-failed"
        ) as retry_response:
            import_page.retry_failed_button.click()
        assert retry_response.value.status == 202
        assert retry_response.value.request.method == "POST"
        import_page.progress_panel.wait_for(state="visible", timeout=5000)

        assert page_errors == []

        # This UI transition must not consume the completed session fixture
        # used by the separate finish/results tests.
        current_job = authed_page.request.get(
            f"{seeded_server}/api/v1/import/{completed_job_id}"
        ).json()
        for key in ("status", "series_failed", "series_imported"):
            assert current_job[key] == original_job[key]

    def test_import_collection_completed_import_requires_explicit_finish_to_show_results(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="history")
        completed_job_id = authed_page.evaluate(
            """async () => {
                for (let id = 1; id <= 20; id += 1) {
                    const response = await fetch(`/api/v1/import/${id}`);
                    if (!response.ok) {
                        continue;
                    }

                    const job = await response.json();
                    if (job.status === "completed") {
                        return job.id;
                    }
                }

                return null;
            }""",
        )

        assert completed_job_id is not None

        authed_page.goto(
            f"{seeded_server}/import?tab=collection&resume_job_id={completed_job_id}&resume_step=4",
            wait_until="domcontentloaded",
        )
        import_page.workspace_root.wait_for(state="visible", timeout=5000)
        import_page.progress_panel.wait_for(state="visible", timeout=5000)

        assert import_page.progress_continue_results_button.is_visible()
        assert import_page.results_panel.count() == 0 or not import_page.results_panel.is_visible()

        import_page.progress_continue_results_button.click()
        import_page.wait_for_htmx(timeout=10000)
        import_page.results_panel.wait_for(state="visible", timeout=5000)

        assert authed_page.locator("[data-testid='page-dock-pagination']").count() == 0
        assert authed_page.locator("[data-testid='import-review-pagination']").count() == 0
        assert authed_page.locator("[data-testid='import-conflicts-pagination']").count() == 0
        assert authed_page.locator("[data-testid='import-collection-footer-dock']").count() == 1

    def test_import_collection_results_places_actions_and_notes_above_detail_cards(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="history")
        completed_job_id = authed_page.evaluate(
            """async () => {
                for (let id = 1; id <= 20; id += 1) {
                    const response = await fetch(`/api/v1/import/${id}`);
                    if (!response.ok) {
                        continue;
                    }

                    const job = await response.json();
                    if (job.status === "completed") {
                        return job.id;
                    }
                }

                return null;
            }""",
        )

        assert completed_job_id is not None

        authed_page.goto(
            f"{seeded_server}/import?tab=collection&resume_job_id={completed_job_id}&resume_step=4",
            wait_until="domcontentloaded",
        )
        import_page.workspace_root.wait_for(state="visible", timeout=5000)
        import_page.progress_panel.wait_for(state="visible", timeout=5000)
        import_page.progress_continue_results_button.click()
        import_page.wait_for_htmx(timeout=10000)
        import_page.results_panel.wait_for(state="visible", timeout=5000)

        state = authed_page.evaluate(
            """() => {
                const results = document.querySelector("[data-testid='import-collection-results']");
                const children = Array.from(results.children).filter((el) => el.nodeType === Node.ELEMENT_NODE);
                const detailCardIndices = children
                    .map((el, index) => (
                        el.classList.contains("section-card") &&
                        el.dataset.testid !== "import-results-follow-up-action"
                    ) ? index : -1)
                    .filter((index) => index >= 0);
                return {
                    followUpIndex: children.findIndex((el) => el.dataset.testid === "import-results-follow-up-action"),
                    actionIndex: children.findIndex((el) => el.dataset.testid === "import-results-action-bar"),
                    notesIndex: children.findIndex((el) => el.dataset.testid === "import-results-follow-up-notes"),
                    detailCardIndices,
                    leftActions: Array.from(
                        results.querySelectorAll("[data-testid='import-results-action-bar-left'] > *"),
                    ).map((el) => (el.textContent || "").trim()),
                    rightActions: Array.from(
                        results.querySelectorAll("[data-testid='import-results-action-bar-right'] > *"),
                    ).map((el) => (el.textContent || "").trim()),
                    hasImportAnother: (results.textContent || "").includes("Import another collection"),
                    hasResultsSubcopy: !!Array.from(results.querySelectorAll(".section-card .section-body p"))
                        .find((el) => (el.textContent || "").includes("added ·") && (el.textContent || "").includes("failed ·")),
                    hasSourcePill: !!Array.from(results.querySelectorAll(".section-card .section-body *"))
                        .find((el) => (el.textContent || "").includes("Source") && (el.textContent || "").includes("/")),
                    hasOpenConflictsLabel: (results.textContent || "").includes("Open Conflicts"),
                    hasResolvedConflictsCopy: (results.textContent || "").includes("Conflicting file decisions resolved before completion."),
                    hasUnresolvedConflictsCopy: (results.textContent || "").includes("No unresolved file conflicts remained after review."),
                };
            }"""
        )

        assert state["followUpIndex"] == 0
        assert state["actionIndex"] == 1
        if state["notesIndex"] >= 0:
            assert state["notesIndex"] == 2
            assert state["detailCardIndices"][0] > state["notesIndex"]
        else:
            assert state["detailCardIndices"][0] > state["actionIndex"]
        # The seeded job has results and logs, but no recorded rollback actions.
        assert state["leftActions"][0] == "View import history"
        assert authed_page.get_by_test_id("import-results-rollback-action").count() == 0
        assert state["rightActions"] == ["Archive results", "View series library"]
        assert state["hasImportAnother"] is False
        assert state["hasResultsSubcopy"] is False
        assert state["hasSourcePill"] is False
        assert state["hasOpenConflictsLabel"] is True
        assert state["hasResolvedConflictsCopy"] is False
        assert state["hasUnresolvedConflictsCopy"] is True

    def test_import_collection_review_back_renders_completed_scan_state(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="history")
        review_job_id = self._active_review_job_id(authed_page)

        assert review_job_id is not None

        authed_page.goto(
            f"{seeded_server}/import?tab=collection&resume_job_id={review_job_id}&resume_step=3",
            wait_until="domcontentloaded",
        )
        import_page.workspace_root.wait_for(state="visible", timeout=5000)
        import_page.review_panel.wait_for(state="visible", timeout=5000)

        import_page.review_back_button.click()
        import_page.progress_panel.wait_for(state="visible", timeout=5000)

        assert import_page.progress_title.text_content() == "Scan complete"
        assert import_page.progress_phase_label.text_content() == "Complete"
        assert "Preparing to scan" not in (import_page.progress_summary.text_content() or "")
        assert import_page.progress_continue_button.is_visible()
        assert import_page.progress_log_download.is_visible()
        assert authed_page.locator("[data-testid='page-dock-pagination']").count() == 0
        assert authed_page.locator("[data-testid='import-review-pagination']").count() == 0
        assert authed_page.locator("[data-testid='import-conflicts-pagination']").count() == 0
        assert authed_page.locator("[data-testid='import-collection-footer-dock']").count() == 1

    def test_import_collection_completed_scan_cancel_discards_review_job(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        review_job_id = self._goto_review_step(import_page, authed_page, seeded_server)

        import_page.review_back_button.click()
        import_page.progress_panel.wait_for(state="visible", timeout=5000)

        requests: list[tuple[str, str]] = []

        def intercept_cancel(route) -> None:  # type: ignore[no-untyped-def]
            request = route.request
            requests.append((request.method, request.url))
            if request.method == "DELETE":
                route.fulfill(status=204, body="")
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=f'{{"id": {review_job_id}, "status": "cancelling"}}',
            )

        authed_page.route(f"**/api/v1/import/{review_job_id}*", intercept_cancel)
        authed_page.evaluate("() => { window.pbConfirm = async () => true; }")
        import_page.progress_cancel_button.click()
        authed_page.wait_for_url("**/import", timeout=5000)

        assert requests == [("DELETE", f"{seeded_server}/api/v1/import/{review_job_id}")]

    @pytest.mark.parametrize("terminal_response", ["cancelled", "missing"])
    def test_import_collection_active_cancel_waits_for_terminal_state_before_reset(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
        terminal_response: str,
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="history")
        matching_job_id = self._active_matching_job_id(authed_page)

        assert matching_job_id is not None

        state = {"cancel_requested": False, "terminal": False}
        cancel_requests: list[str] = []

        def progress_snapshot(*, terminal: bool) -> dict[str, object]:
            status = "cancelled" if terminal else "matching"
            return {
                "job_id": matching_job_id,
                "status": status,
                "mode": "scan",
                "phase": "done" if terminal else "matching",
                "progress": 100 if terminal else 64,
                "message": (
                    "Import cancelled by user."
                    if terminal
                    else "Finishing the current safe step before cancelling."
                ),
                "control_state": {
                    "can_pause": not state["cancel_requested"],
                    "can_resume": False,
                    "can_cancel": not state["cancel_requested"],
                    "requested_action": "cancel" if state["cancel_requested"] else "none",
                },
            }

        def fulfill_progress_state(route) -> None:  # type: ignore[no-untyped-def]
            if state["terminal"] and terminal_response == "missing":
                route.fulfill(
                    status=404,
                    content_type="application/json",
                    body='{"detail":"Import job not found"}',
                )
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(progress_snapshot(terminal=state["terminal"])),
            )

        def fulfill_cancel_request(route) -> None:  # type: ignore[no-untyped-def]
            cancel_requests.append(route.request.url)
            state["cancel_requested"] = True
            snapshot = progress_snapshot(terminal=False)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "id": matching_job_id,
                        "status": "matching",
                        "progress_snapshot": snapshot,
                    }
                ),
            )

        authed_page.route("**/api/v1/import/*/stream", lambda route: route.abort())
        authed_page.route(
            f"**/import/{matching_job_id}/progress-state",
            fulfill_progress_state,
        )
        authed_page.route(
            f"**/api/v1/import/{matching_job_id}/cancel",
            fulfill_cancel_request,
        )
        authed_page.goto(
            f"{seeded_server}/import?tab=collection&resume_job_id={matching_job_id}&resume_step=2",
            wait_until="domcontentloaded",
        )
        import_page.progress_panel.wait_for(state="visible", timeout=5000)
        import_page.progress_cancel_run_button.wait_for(state="visible", timeout=5000)
        authed_page.evaluate("() => { window.pbConfirm = async () => true; }")

        import_page.progress_cancel_run_button.click()
        authed_page.wait_for_function(
            """() => {
                const button = document.querySelector("[data-testid='import-progress-cancel-run']");
                return !!button && button.disabled && button.textContent.includes("Cancelling");
            }""",
            timeout=5000,
        )

        assert "resume_job_id" in authed_page.url
        assert len(cancel_requests) == 1

        authed_page.evaluate(
            """() => {
                document.querySelector("[data-testid='import-progress-cancel-run']").click();
            }"""
        )
        authed_page.wait_for_timeout(200)
        assert len(cancel_requests) == 1

        state["terminal"] = True
        authed_page.wait_for_url(re.compile(r"/import\?tab=collection$"), timeout=5000)

    def test_import_collection_progress_offers_log_download_without_loading_entries(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        review_job_id = self._goto_review_step(import_page, authed_page, seeded_server)

        import_page.review_back_button.click()
        import_page.progress_panel.wait_for(state="visible", timeout=5000)

        download = import_page.progress_log_download
        download.wait_for(state="visible", timeout=5000)
        assert download.text_content() and "Download full log" in download.text_content()
        assert download.get_attribute("href") == (f"/api/v1/import/{review_job_id}/logs/download")
        assert authed_page.locator("[data-testid='import-progress-recent-log']").count() == 0

    def test_import_collection_active_progress_hydrates_without_stream(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="history")
        matching_job_id = self._active_matching_job_id(authed_page)

        assert matching_job_id is not None

        authed_page.route("**/api/v1/import/*/stream", lambda route: route.abort())
        authed_page.goto(
            f"{seeded_server}/import?tab=collection&resume_job_id={matching_job_id}&resume_step=2",
            wait_until="domcontentloaded",
        )
        import_page.workspace_root.wait_for(state="visible", timeout=5000)
        import_page.progress_panel.wait_for(state="visible", timeout=5000)
        authed_page.wait_for_timeout(3500)

        assert import_page.progress_title.text_content() == "Scan in progress"
        assert "Preparing to scan" not in (import_page.progress_summary.text_content() or "")
        assert import_page.progress_phase_label.text_content() == "Matching series..."
        assert "ComicVine" not in import_page.progress_panel.inner_text()
        assert (import_page.progress_phase_detail.text_content() or "").strip() != ""
        assert import_page.progress_eta.is_visible()
        assert import_page.progress_log_download.is_visible()

    def test_import_collection_progress_navigation_does_not_pause_or_resume_runs(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="history")
        matching_job_id = self._active_matching_job_id(authed_page)
        completed_job_id = self._active_completed_job_id(authed_page)

        assert matching_job_id is not None
        assert completed_job_id is not None

        control_requests: list[tuple[str, str]] = []

        def record_control_request(route) -> None:  # type: ignore[no-untyped-def]
            request = route.request
            control_requests.append((request.method, request.url))
            route.fulfill(
                status=409,
                content_type="application/json",
                body='{"detail":"Unexpected import control request during navigation"}',
            )

        step4_snapshot = {
            "job_id": completed_job_id,
            "status": "importing",
            "mode": "import",
            "phase": "importing",
            "progress": 42,
            "message": "Importing files...",
            "control_state": {
                "can_pause": True,
                "can_resume": False,
                "can_cancel": True,
                "requested_action": "none",
            },
        }
        step4_snapshot_json = json.dumps(step4_snapshot)

        def fulfill_step4_progress_partial(route) -> None:  # type: ignore[no-untyped-def]
            route.fulfill(
                status=200,
                content_type="text/html",
                body=f"""
                <div
                  x-data='importProgressData({completed_job_id}, 5, "filesystem", {step4_snapshot_json}, "import")'
                  x-init="init()"
                  data-testid="import-collection-progress"
                >
                  <h2 data-testid="import-progress-title" x-text="titleText()">Import in progress</h2>
                </div>
                """,
            )

        def fulfill_step4_progress_state(route) -> None:  # type: ignore[no-untyped-def]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=step4_snapshot_json,
            )

        authed_page.route("**/api/v1/import/*/pause", record_control_request)
        authed_page.route("**/api/v1/import/*/resume", record_control_request)
        authed_page.route("**/api/v1/import/*/stream", lambda route: route.abort())
        authed_page.route(
            f"**/import/{completed_job_id}/progress-partial?*mode=import*",
            fulfill_step4_progress_partial,
        )
        authed_page.route(
            f"**/import/{completed_job_id}/progress-state",
            fulfill_step4_progress_state,
        )

        authed_page.goto(
            f"{seeded_server}/import?tab=collection&resume_job_id={matching_job_id}&resume_step=2",
            wait_until="domcontentloaded",
        )
        import_page.workspace_root.wait_for(state="visible", timeout=5000)
        import_page.progress_panel.wait_for(state="visible", timeout=5000)

        authed_page.locator("[data-testid='sidebar-link-series']").click()
        authed_page.locator("[data-testid='series-page']").wait_for(state="visible", timeout=5000)
        authed_page.wait_for_timeout(500)

        authed_page.goto(
            f"{seeded_server}/import?tab=collection&resume_job_id={completed_job_id}&resume_step=4",
            wait_until="domcontentloaded",
        )
        import_page.workspace_root.wait_for(state="visible", timeout=5000)
        import_page.progress_panel.wait_for(state="visible", timeout=5000)

        authed_page.locator("[data-testid='sidebar-link-series']").click()
        authed_page.locator("[data-testid='series-page']").wait_for(state="visible", timeout=5000)
        authed_page.wait_for_timeout(500)

        assert control_requests == []

    def test_import_collection_plain_route_restores_active_job_context(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="history")

        expected_resume = authed_page.evaluate(
            """() => {
                const link = document.querySelector("[data-testid='import-tab-collection']");
                if (!link) {
                    return null;
                }
                const href = link.getAttribute("href") || "";
                const url = new URL(href, window.location.origin);
                return {
                    href,
                    resumeJobId: url.searchParams.get("resume_job_id"),
                    resumeStep: url.searchParams.get("resume_step"),
                };
            }"""
        )

        assert expected_resume is not None
        assert expected_resume["resumeJobId"] is not None
        assert expected_resume["resumeStep"] is not None

        authed_page.goto(f"{seeded_server}/import?tab=collection", wait_until="domcontentloaded")
        import_page.workspace_root.wait_for(state="visible", timeout=5000)
        authed_page.wait_for_function(
            """({ jobId, step }) => {
                const url = new URL(window.location.href);
                return (
                    url.searchParams.get("resume_job_id") === String(jobId) &&
                    url.searchParams.get("resume_step") === String(step)
                );
            }""",
            arg={
                "jobId": expected_resume["resumeJobId"],
                "step": expected_resume["resumeStep"],
            },
            timeout=5000,
        )

        if expected_resume["resumeStep"] == "3":
            import_page.review_panel.wait_for(state="visible", timeout=5000)
        else:
            import_page.progress_panel.wait_for(state="visible", timeout=5000)

        assert f"resume_job_id={expected_resume['resumeJobId']}" in authed_page.url
        assert f"resume_step={expected_resume['resumeStep']}" in authed_page.url

    def test_import_collection_story_arc_placement_retry_has_truthful_busy_and_success_state(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """async () => {
                const originalFetch = window.fetch;
                try {
                    const controller = window.importProgressData(
                        42,
                        5,
                        "filesystem",
                        {
                            job_id: 42,
                            status: "stalled",
                            mode: "import",
                            phase: "story_arc_placements",
                            progress: 99,
                            message: "One or more story-arc placements failed.",
                            control_state: {
                                can_pause: false,
                                can_resume: false,
                                can_cancel: true,
                                can_retry_story_arc_placements: true,
                                requested_action: "none",
                            },
                        },
                        "import",
                    );
                    controller.hydrateFromSnapshot();
                    let pollStarts = 0;
                    let sseStarts = 0;
                    let request = null;
                    let finishFetch = null;
                    controller.startClock = function () {};
                    controller.startPolling = function () { pollStarts += 1; };
                    controller.connectSSE = function () { sseStarts += 1; };
                    window.fetch = function (url, options) {
                        request = { url, options };
                        return new Promise(function (resolve) {
                            finishFetch = function () {
                                resolve({
                                    ok: true,
                                    json: async function () {
                                        return { job_id: 42, retrying_count: 2 };
                                    },
                                });
                            };
                        });
                    };

                    const pending = controller.retryStoryArcPlacements();
                    await Promise.resolve();
                    const busy = {
                        retrying: controller.retryingStoryArcPlacements,
                        visible: controller.showRetryStoryArcPlacementsAction(),
                    };
                    finishFetch();
                    await pending;

                    return {
                        busy,
                        requestUrl: request.url,
                        requestMethod: request.options.method,
                        hasCsrf: Boolean(request.options.headers["X-CSRF-Token"]),
                        retrying: controller.retryingStoryArcPlacements,
                        visible: controller.showRetryStoryArcPlacementsAction(),
                        canRetry: controller.controlState.can_retry_story_arc_placements,
                        status: controller.jobStatus,
                        phase: controller.phase,
                        progress: controller.progress,
                        message: controller.message,
                        success: controller.storyArcPlacementRetrySuccess,
                        error: controller.storyArcPlacementRetryError,
                        pollStarts,
                        sseStarts,
                    };
                } finally {
                    window.fetch = originalFetch;
                }
            }"""
        )

        assert state == {
            "busy": {"retrying": True, "visible": True},
            "requestUrl": "/api/v1/import/42/story-arc-placements/retry",
            "requestMethod": "POST",
            "hasCsrf": True,
            "retrying": False,
            "visible": False,
            "canRetry": False,
            "status": "importing",
            "phase": "story_arc_placements",
            "progress": 99,
            "message": "Retrying 2 Story Arc placements...",
            "success": "Retry requested for 2 Story Arc placements.",
            "error": "",
            "pollStarts": 1,
            "sseStarts": 1,
        }

    def test_import_collection_story_arc_placement_retry_keeps_recovery_on_error(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """async () => {
                const originalFetch = window.fetch;
                try {
                    const controller = window.importProgressData(
                        42,
                        5,
                        "filesystem",
                        {
                            job_id: 42,
                            status: "stalled",
                            mode: "import",
                            phase: "story_arc_placements",
                            progress: 99,
                            control_state: {
                                can_pause: false,
                                can_resume: false,
                                can_cancel: true,
                                can_retry_story_arc_placements: true,
                                requested_action: "none",
                            },
                        },
                        "import",
                    );
                    controller.hydrateFromSnapshot();
                    let pollStarts = 0;
                    let sseStarts = 0;
                    controller.startPolling = function () { pollStarts += 1; };
                    controller.connectSSE = function () { sseStarts += 1; };
                    window.fetch = async function () {
                        return {
                            ok: false,
                            json: async function () {
                                return { detail: "Placement provenance changed; retry refused." };
                            },
                        };
                    };

                    await controller.retryStoryArcPlacements();

                    return {
                        retrying: controller.retryingStoryArcPlacements,
                        visible: controller.showRetryStoryArcPlacementsAction(),
                        canRetry: controller.controlState.can_retry_story_arc_placements,
                        status: controller.jobStatus,
                        error: controller.storyArcPlacementRetryError,
                        success: controller.storyArcPlacementRetrySuccess,
                        pollStarts,
                        sseStarts,
                    };
                } finally {
                    window.fetch = originalFetch;
                }
            }"""
        )

        assert state == {
            "retrying": False,
            "visible": True,
            "canRetry": True,
            "status": "stalled",
            "error": "Placement provenance changed; retry refused.",
            "success": "",
            "pollStarts": 0,
            "sseStarts": 0,
        }

    def test_import_collection_pause_swaps_to_resume_without_button_gap(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """async () => {
                const originalFetch = window.fetch;
                try {
                    const controller = window.importProgressData(
                        42,
                        5,
                        "filesystem",
                        {
                            job_id: 42,
                            status: "importing",
                            mode: "import",
                            phase: "importing",
                            progress: 64,
                            control_state: {
                                can_pause: true,
                                can_resume: false,
                                can_cancel: true,
                                requested_action: "none",
                            },
                        },
                        "import",
                    );
                    controller.controlState = {
                        can_pause: true,
                        can_resume: false,
                        can_cancel: true,
                        requested_action: "none",
                    };
                    controller.pollJobStatus = async function () {
                        return;
                    };
                    window.fetch = async function () {
                        return {
                            ok: true,
                            json: async function () {
                                return {
                                    id: 42,
                                    status: "paused",
                                    progress_snapshot: {
                                        status: "paused",
                                        mode: "import",
                                        phase: "importing",
                                        progress: 64,
                                        message: "Import is paused.",
                                        control_state: {
                                            can_pause: false,
                                            can_resume: true,
                                            can_cancel: true,
                                            requested_action: "none",
                                        },
                                    },
                                };
                            },
                        };
                    };

                    await controller.pauseRun();

                    return {
                        pauseVisible: controller.showPauseAction(),
                        resumeVisible: controller.showResumeAction(),
                        resumeDisabled: controller.isResumeActionDisabled(),
                        cancelVisible: controller.showCancelAction(),
                        optimisticPauseRequested: controller.optimisticPauseRequested,
                        pausing: controller.pausing,
                    };
                } finally {
                    window.fetch = originalFetch;
                }
            }"""
        )

        assert state == {
            "pauseVisible": False,
            "resumeVisible": True,
            "resumeDisabled": False,
            "cancelVisible": True,
            "optimisticPauseRequested": False,
            "pausing": False,
        }

    def test_import_collection_active_import_keeps_pause_visible_when_control_state_is_stale(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """() => {
                const controller = window.importProgressData(
                    42,
                    5,
                    "filesystem",
                    {
                        job_id: 42,
                        status: "importing",
                        mode: "import",
                        phase: "importing",
                        progress: 64,
                        control_state: {
                            can_pause: false,
                            can_resume: true,
                            can_cancel: false,
                            requested_action: "none",
                        },
                    },
                    "import",
                );
                controller.applyJobState({
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 64,
                    control_state: {
                        can_pause: false,
                        can_resume: true,
                        can_cancel: false,
                        requested_action: "none",
                    },
                });

                return {
                    pauseVisible: controller.showPauseAction(),
                    resumeVisible: controller.showResumeAction(),
                    cancelVisible: controller.showCancelAction(),
                    title: controller.titleText(),
                    summary: controller.summaryText(),
                };
            }"""
        )

        assert state == {
            "pauseVisible": True,
            "resumeVisible": False,
            "cancelVisible": True,
            "title": "Import in progress",
            "summary": "Watch the live counters and log output as Pullbox works through the selected series.",
        }

    def test_import_collection_scan_counters_prefer_live_series_stats_over_stale_summary(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """() => {
                const controller = window.importProgressData(
                    42,
                    3,
                    "filesystem",
                    {
                        job_id: 42,
                        status: "scanning",
                        mode: "scan",
                        phase: "scanning",
                        progress: 27,
                        series_found: 27,
                        series_duplicate: 4,
                        series_matched: 9,
                        series_no_match: 2,
                        scan_total_files: 42,
                        total_files_duplicate: 5,
                        total_files_conflict: 3,
                        review_summary: {
                            series_total: 3,
                            series_in_library: 1,
                            series_matched: 2,
                            files_duplicate: 1,
                            series_no_match: 0,
                            files_total: 12,
                            files_conflict: 1,
                        },
                    },
                    "scan",
                );

                controller.applyJobState({
                    status: "scanning",
                    mode: "scan",
                    phase: "scanning",
                    progress: 27,
                    series_found: 27,
                    series_duplicate: 4,
                    series_matched: 9,
                    series_no_match: 2,
                    scan_total_files: 42,
                    total_files_duplicate: 5,
                    total_files_conflict: 3,
                    review_summary: {
                        series_total: 3,
                        series_in_library: 1,
                        series_matched: 2,
                        files_duplicate: 1,
                        series_no_match: 0,
                        files_total: 12,
                        files_conflict: 1,
                    },
                });

                return {
                    seriesTotal: controller.reviewSummary.seriesTotal,
                    inLibrary: controller.reviewSummary.inLibrary,
                    matched: controller.reviewSummary.matched,
                    duplicateCopies: controller.reviewSummary.duplicateCopies,
                    noMatch: controller.reviewSummary.noMatch,
                    filesTotal: controller.reviewSummary.filesTotal,
                    conflicts: controller.reviewSummary.conflicts,
                };
            }"""
        )

        assert state == {
            "seriesTotal": 27,
            "inLibrary": 4,
            "matched": 9,
            "duplicateCopies": 5,
            "noMatch": 2,
            "filesTotal": 42,
            "conflicts": 3,
        }

    def test_scan_summary_does_not_count_missing_references_as_files(
        self, authed_page, seeded_server: str
    ) -> None:
        ImportPage(authed_page, seeded_server).goto(tab="collection")
        state = authed_page.evaluate("""() => {
            const controller = window.importProgressData(42, 2, 'mylar3', {}, 'scan');
            controller.applyJobState({
                status: 'scanning', mode: 'scan', scan_total_files: 7952,
                review_summary: {files_total: 7952, files_present: 7719,
                    files_missing_references: 233},
            });
            const scanning = {...controller.reviewSummary};
            controller.applyJobState({status: 'review', mode: 'scan', scan_total_files: 7952,
                review_summary: {files_total: 7952, files_present: 7719,
                    files_missing_references: 233}});
            return [scanning.filesPresent, scanning.missingReferences,
                controller.reviewSummary.filesPresent, controller.reviewSummary.missingReferences];
        }""")
        assert state == [7719, 233, 7719, 233]

    def test_import_collection_paused_import_resumes_even_if_control_state_is_stale(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """async () => {
                const originalFetch = window.fetch;
                try {
                    const controller = window.importProgressData(
                        42,
                        5,
                        "filesystem",
                        {
                            job_id: 42,
                            status: "paused",
                            mode: "import",
                            phase: "importing",
                            progress: 64,
                            message: "Import is paused.",
                            control_state: {
                                can_pause: false,
                                can_resume: false,
                                can_cancel: true,
                                requested_action: "none",
                            },
                        },
                        "import",
                    );
                    const calls = [];
                    window.fetch = async function (url) {
                        calls.push(String(url));
                        return {
                            ok: true,
                            json: async function () {
                                return {
                                    id: 42,
                                    status: "importing",
                                    progress_snapshot: {
                                        status: "importing",
                                        mode: "import",
                                        phase: "importing",
                                        progress: 64,
                                        message: "Import resume requested.",
                                        control_state: {
                                            can_pause: true,
                                            can_resume: false,
                                            can_cancel: true,
                                            requested_action: "none",
                                        },
                                    },
                                };
                            },
                        };
                    };
                    controller.pollJobStatus = async function () {
                        return;
                    };
                    controller.startPolling = function () {
                        calls.push("startPolling");
                    };
                    controller.startClock = function () {
                        calls.push("startClock");
                    };
                    controller.connectSSE = function () {
                        calls.push("connectSSE");
                    };

                    await controller.resumeRun();

                    return {
                        calls: calls,
                        status: controller.jobStatus,
                        title: controller.titleText(),
                        resumeVisible: controller.showResumeAction(),
                        pauseVisible: controller.showPauseAction(),
                    };
                } finally {
                    window.fetch = originalFetch;
                }
            }"""
        )

        assert state == {
            "calls": [
                "/api/v1/import/42/resume",
                "startClock",
                "startPolling",
                "connectSSE",
            ],
            "status": "importing",
            "title": "Import in progress",
            "resumeVisible": False,
            "pauseVisible": True,
        }

    def test_import_collection_shows_series_item_panel_between_file_checkpoints(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """() => {
                const controller = window.importProgressData(
                    42,
                    5,
                    "filesystem",
                    {
                        job_id: 42,
                        status: "importing",
                        mode: "import",
                        phase: "importing",
                        progress: 64,
                        control_state: {
                            can_pause: true,
                            can_resume: false,
                            can_cancel: true,
                            requested_action: "none",
                        },
                    },
                    "import",
                );

                controller.applyEphemeralFileProgress({
                    job_id: 42,
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 68,
                    progress_revision: 10,
                    ephemeral_progress: true,
                    current_file_name: "Persephone.2022.Hybrid.Comic.eBook-BitBook.pdf",
                    current_file_stage: "finalizing",
                    current_file_progress_current: 4,
                    current_file_progress_total: 4,
                    current_file_progress_pct: 100,
                    current_file_progress_unit: "steps",
                });

                controller.applyJobState({
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 72,
                    progress_revision: 11,
                    message: "Still fetching ComicVine metadata for 2000AD... Large series can take a few minutes.",
                    current_series_name: "2000AD",
                    current_series: "2000AD",
                    current_file_name: null,
                    current_file_stage: null,
                    current_file_progress_current: null,
                    current_file_progress_total: null,
                    current_file_progress_pct: null,
                    current_file_progress_unit: null,
                    current_item_kind: "series",
                    current_item_stage: "metadata_fetch_wait",
                    current_item_stage_label: "Fetching ComicVine metadata",
                    current_item_progress_pct: 36,
                    control_state: {
                        can_pause: true,
                        can_resume: false,
                        can_cancel: true,
                        requested_action: "none",
                    },
                });

                const fetching = {
                    currentSeriesName: controller.currentSeriesName,
                    currentItemName: controller.currentItemName(),
                    currentItemStage: controller.currentItemStageLabel(),
                    currentItemProgress: controller.currentItemProgress(),
                    progress: controller.progress,
                };

                controller.applyJobState({
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 74,
                    progress_revision: 12,
                    message: "Preparing series records for 2000AD...",
                    current_series_name: "2000AD",
                    current_series: "2000AD",
                    current_file_name: null,
                    current_item_kind: "series",
                    current_item_stage: "series_records",
                    current_item_stage_label: "Preparing series records",
                    current_item_progress_pct: 72,
                    control_state: {
                        can_pause: true,
                        can_resume: false,
                        can_cancel: true,
                        requested_action: "none",
                    },
                });

                const preparing = {
                    currentSeriesName: controller.currentSeriesName,
                    currentItemName: controller.currentItemName(),
                    currentItemStage: controller.currentItemStageLabel(),
                    currentItemProgress: controller.currentItemProgress(),
                    progress: controller.progress,
                };

                controller.applyJobState({
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 78,
                    progress_revision: 13,
                    message: "Fetching ComicVine metadata for King Dracula (review group 8/26)...",
                    current_series_name: "King Dracula",
                    current_series: "King Dracula",
                    current_file_name: null,
                    current_item_kind: "series",
                    current_item_stage: "metadata_fetch",
                    current_item_stage_label: "Fetching ComicVine metadata",
                    current_item_progress_pct: 8,
                    control_state: {
                        can_pause: true,
                        can_resume: false,
                        can_cancel: true,
                        requested_action: "none",
                    },
                });

                const nextSeries = {
                    currentSeriesName: controller.currentSeriesName,
                    currentItemName: controller.currentItemName(),
                    currentItemStage: controller.currentItemStageLabel(),
                    currentItemProgress: controller.currentItemProgress(),
                    currentItemVisible: controller.showCurrentItemProgress(),
                    progress: controller.progress,
                };

                return {
                    currentFileName: controller.currentFileName,
                    currentFileStage: controller.currentFileStage,
                    currentFileProgress: controller.currentFileProgress,
                    fetching,
                    preparing,
                    nextSeries,
                };
            }"""
        )

        assert state == {
            "currentFileName": "",
            "currentFileStage": "",
            "currentFileProgress": 0,
            "fetching": {
                "currentSeriesName": "2000AD",
                "currentItemName": "2000AD",
                "currentItemStage": "Fetching ComicVine metadata",
                "currentItemProgress": 36,
                "progress": 72,
            },
            "preparing": {
                "currentSeriesName": "2000AD",
                "currentItemName": "2000AD",
                "currentItemStage": "Preparing series records",
                "currentItemProgress": 72,
                "progress": 74,
            },
            "nextSeries": {
                "currentSeriesName": "King Dracula",
                "currentItemName": "King Dracula",
                "currentItemStage": "Fetching ComicVine metadata",
                "currentItemProgress": 8,
                "currentItemVisible": True,
                "progress": 78,
            },
        }

    def test_import_collection_progress_formats_elapsed_and_eta_labels(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """() => {
                const controller = window.importProgressData(
                    42,
                    5,
                    "filesystem",
                    {
                        job_id: 42,
                        status: "importing",
                        mode: "import",
                        phase: "importing",
                        progress: 50,
                        elapsed_seconds: 75,
                        estimated_seconds_remaining: 125,
                        control_state: {
                            can_pause: true,
                            can_resume: false,
                            can_cancel: true,
                            requested_action: "none",
                        },
                    },
                    "import",
                );

                controller.applyJobState(controller.initialSnapshot);

                return {
                    elapsedLabel: controller.elapsedLabel,
                    etaLabel: controller.etaLabel,
                };
            }"""
        )

        assert state == {
            "elapsedLabel": "Elapsed: 1m 15s",
            "etaLabel": "~2m 5s left",
        }

    def test_import_collection_briefly_holds_completed_fast_file_before_next_file(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """async () => {
                const controller = window.importProgressData(
                    42,
                    5,
                    "filesystem",
                    {
                        job_id: 42,
                        status: "importing",
                        mode: "import",
                        phase: "importing",
                        progress: 64,
                        control_state: {
                            can_pause: true,
                            can_resume: false,
                            can_cancel: true,
                            requested_action: "none",
                        },
                    },
                    "import",
                );

                controller.applyEphemeralFileProgress({
                    job_id: 42,
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 68,
                    progress_revision: 10,
                    ephemeral_progress: true,
                    current_file_name: "Dead Space Salvage.cbz",
                    current_file_stage: "finalizing",
                    current_file_progress_current: 4,
                    current_file_progress_total: 4,
                    current_file_progress_pct: 100,
                    current_file_progress_unit: "steps",
                });

                controller.applyEphemeralFileProgress({
                    job_id: 42,
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 69,
                    progress_revision: 11,
                    ephemeral_progress: true,
                    current_file_name: "Fearscape.Vol.01.cbz",
                    current_file_stage: "transferring",
                    current_file_progress_current: 1,
                    current_file_progress_total: 2,
                    current_file_progress_pct: 50,
                    current_file_progress_unit: "steps",
                });

                const immediate = {
                    currentFileName: controller.currentFileName,
                    currentFileStage: controller.currentFileStage,
                    currentFileProgress: controller.currentFileProgress,
                    progress: controller.progress,
                    barTransitionClass: controller.currentFileProgressBarTransitionClass(),
                };

                await new Promise((resolve) => window.setTimeout(resolve, 220));

                const delayed = {
                    currentFileName: controller.currentFileName,
                    currentFileStage: controller.currentFileStage,
                    currentFileProgress: controller.currentFileProgress,
                    progress: controller.progress,
                    barTransitionClass: controller.currentFileProgressBarTransitionClass(),
                };

                return { immediate, delayed };
            }"""
        )

        assert state == {
            "immediate": {
                "currentFileName": "Dead Space Salvage.cbz",
                "currentFileStage": "finalizing",
                "currentFileProgress": 100,
                "progress": 68,
                "barTransitionClass": "transition-none",
            },
            "delayed": {
                "currentFileName": "Fearscape.Vol.01.cbz",
                "currentFileStage": "transferring",
                "currentFileProgress": 50,
                "progress": 69,
                "barTransitionClass": "transition-none",
            },
        }

    def test_import_collection_briefly_holds_completed_file_before_series_event(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """async () => {
                const controller = window.importProgressData(
                    42,
                    5,
                    "filesystem",
                    {
                        job_id: 42,
                        status: "importing",
                        mode: "import",
                        phase: "importing",
                        progress: 64,
                        control_state: {
                            can_pause: true,
                            can_resume: false,
                            can_cancel: true,
                            requested_action: "none",
                        },
                    },
                    "import",
                );

                controller.applyEphemeralFileProgress({
                    job_id: 42,
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 68,
                    progress_revision: 10,
                    ephemeral_progress: true,
                    current_file_name: "Dead Space Salvage.cbz",
                    current_file_stage: "finalizing",
                    current_file_progress_current: 4,
                    current_file_progress_total: 4,
                    current_file_progress_pct: 100,
                    current_file_progress_unit: "steps",
                });

                controller.applyJobState({
                    job_id: 42,
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 70,
                    progress_revision: 11,
                    message: "Processed 1/4 review groups",
                    current_series_name: "Dead Space Salvage",
                    current_series: "Dead Space Salvage",
                    current_file_name: null,
                    current_file_stage: null,
                    current_file_progress_current: null,
                    current_file_progress_total: null,
                    current_file_progress_pct: null,
                    current_file_progress_unit: null,
                    current_item_kind: "series",
                    current_item_stage: "review_group_complete",
                    current_item_stage_label: "Review group complete",
                    current_item_progress_pct: 100,
                    control_state: {
                        can_pause: true,
                        can_resume: false,
                        can_cancel: true,
                        requested_action: "none",
                    },
                });

                const immediate = {
                    currentItemName: controller.currentItemName(),
                    currentItemStage: controller.currentItemStageLabel(),
                    currentItemProgress: controller.currentItemProgress(),
                    currentFileName: controller.currentFileName,
                    progress: controller.progress,
                };

                await new Promise((resolve) => window.setTimeout(resolve, 220));

                const delayed = {
                    currentItemName: controller.currentItemName(),
                    currentItemStage: controller.currentItemStageLabel(),
                    currentItemProgress: controller.currentItemProgress(),
                    currentFileName: controller.currentFileName,
                    progress: controller.progress,
                };

                return { immediate, delayed };
            }"""
        )

        assert state == {
            "immediate": {
                "currentItemName": "Dead Space Salvage.cbz",
                "currentItemStage": "Finalizing imported file",
                "currentItemProgress": 100,
                "currentFileName": "Dead Space Salvage.cbz",
                "progress": 68,
            },
            "delayed": {
                "currentItemName": "Dead Space Salvage",
                "currentItemStage": "Review group complete",
                "currentItemProgress": 100,
                "currentFileName": "",
                "progress": 70,
            },
        }

    def test_import_collection_ignores_stale_durable_file_snapshot_after_live_handoff(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """async () => {
                const controller = window.importProgressData(
                    42,
                    5,
                    "filesystem",
                    {
                        job_id: 42,
                        status: "importing",
                        mode: "import",
                        phase: "importing",
                        progress: 64,
                        progress_revision: 10,
                        current_file_name: "Dead Space Salvage.cbz",
                        current_file_stage: "finalizing",
                        current_file_progress_current: 4,
                        current_file_progress_total: 4,
                        current_file_progress_pct: 100,
                        current_file_progress_unit: "steps",
                        control_state: {
                            can_pause: true,
                            can_resume: false,
                            can_cancel: true,
                            requested_action: "none",
                        },
                    },
                    "import",
                );

                controller.hydrateFromSnapshot();

                controller.applyEphemeralFileProgress({
                    job_id: 42,
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 69,
                    progress_revision: 11,
                    ephemeral_progress: true,
                    current_file_name: "Fearscape.Vol.01.cbz",
                    current_file_stage: "transferring",
                    current_file_progress_current: 1,
                    current_file_progress_total: 2,
                    current_file_progress_pct: 50,
                    current_file_progress_unit: "steps",
                });

                await new Promise((resolve) => window.setTimeout(resolve, 220));

                controller.applyJobState({
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 70,
                    progress_revision: 10,
                    message: "Processing file 1/2 in review group 1/4",
                    current_file_name: "Dead Space Salvage.cbz",
                    current_file_stage: "finalizing",
                    current_file_progress_current: 4,
                    current_file_progress_total: 4,
                    current_file_progress_pct: 100,
                    current_file_progress_unit: "steps",
                    control_state: {
                        can_pause: true,
                        can_resume: false,
                        can_cancel: true,
                        requested_action: "none",
                    },
                });

                return {
                    currentFileName: controller.currentFileName,
                    currentFileStage: controller.currentFileStage,
                    currentFileProgress: controller.currentFileProgress,
                    progress: controller.progress,
                    barTransitionClass: controller.currentFileProgressBarTransitionClass(),
                };
            }"""
        )

        assert state == {
            "currentFileName": "Fearscape.Vol.01.cbz",
            "currentFileStage": "transferring",
            "currentFileProgress": 50,
            "progress": 69,
            "barTransitionClass": "transition-none",
        }

    def test_import_collection_animates_in_file_progress_updates_only(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")

        state = authed_page.evaluate(
            """() => {
                const controller = window.importProgressData(
                    42,
                    5,
                    "filesystem",
                    {
                        job_id: 42,
                        status: "importing",
                        mode: "import",
                        phase: "importing",
                        progress: 64,
                        control_state: {
                            can_pause: true,
                            can_resume: false,
                            can_cancel: true,
                            requested_action: "none",
                        },
                    },
                    "import",
                );

                controller.applyEphemeralFileProgress({
                    job_id: 42,
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 66,
                    progress_revision: 10,
                    ephemeral_progress: true,
                    current_file_name: "Persephone.2022.cbz",
                    current_file_stage: "transferring",
                    current_file_progress_current: 1,
                    current_file_progress_total: 4,
                    current_file_progress_pct: 25,
                    current_file_progress_unit: "steps",
                });

                const first = controller.currentFileProgressBarTransitionClass();

                controller.applyEphemeralFileProgress({
                    job_id: 42,
                    status: "importing",
                    mode: "import",
                    phase: "importing",
                    progress: 67,
                    progress_revision: 11,
                    ephemeral_progress: true,
                    current_file_name: "Persephone.2022.cbz",
                    current_file_stage: "transferring",
                    current_file_progress_current: 2,
                    current_file_progress_total: 4,
                    current_file_progress_pct: 50,
                    current_file_progress_unit: "steps",
                });

                return {
                    first,
                    second: controller.currentFileProgressBarTransitionClass(),
                    currentFileProgress: controller.currentFileProgress,
                };
            }"""
        )

        assert state == {
            "first": "transition-none",
            "second": "transition-all duration-300",
            "currentFileProgress": 50,
        }

    def test_import_history_resume_uses_explicit_step_four_for_paused_import(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="history")

        url = authed_page.evaluate(
            """() => {
                const page = window.importHistoryPage({});
                return page.buildResumeUrl(42, 4, "paused", "");
            }"""
        )

        assert url == "/import?tab=collection&resume_job_id=42&resume_step=4"

    def test_import_collection_phase_detail_prefers_live_message_over_stale_log(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="history")
        matching_job_id = self._active_matching_job_id(authed_page)

        assert matching_job_id is not None

        authed_page.route("**/api/v1/import/*/stream", lambda route: route.abort())
        authed_page.route(
            f"**/import/{matching_job_id}/progress-state",
            lambda route: route.fulfill(
                status=200,
                content_type="application/json",
                body="""
                {
                  "status": "matching",
                  "phase": "matching",
                  "progress": 61,
                  "message": "Matching 4/5...",
                  "current_series": "Saga",
                  "estimated_seconds_remaining": 41,
                  "recent_logs": [
                    {
                      "logged_at": "2024-02-02T12:03:00+00:00",
                      "level": "INFO",
                      "message": "Deduplication complete: 3 duplicates found"
                    }
                  ]
                }
                """,
            ),
        )

        authed_page.goto(
            f"{seeded_server}/import?tab=collection&resume_job_id={matching_job_id}&resume_step=2",
            wait_until="domcontentloaded",
        )
        import_page.workspace_root.wait_for(state="visible", timeout=5000)
        import_page.progress_panel.wait_for(state="visible", timeout=5000)
        authed_page.wait_for_timeout(1500)

        detail = import_page.progress_phase_detail.text_content() or ""
        assert "Matching 4/5..." in detail
        assert "duplicates found" not in detail

    def test_import_collection_prefers_stream_over_continuous_progress_polling(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="history")
        matching_job_id = self._active_matching_job_id(authed_page)

        assert matching_job_id is not None

        poll_count = 0

        def _count_progress_state(route) -> None:  # type: ignore[no-untyped-def]
            nonlocal poll_count
            poll_count += 1
            route.continue_()

        authed_page.route(f"**/import/{matching_job_id}/progress-state", _count_progress_state)
        authed_page.goto(
            f"{seeded_server}/import?tab=collection&resume_job_id={matching_job_id}&resume_step=2",
            wait_until="domcontentloaded",
        )
        import_page.workspace_root.wait_for(state="visible", timeout=5000)
        import_page.progress_panel.wait_for(state="visible", timeout=5000)
        authed_page.wait_for_timeout(3500)

        assert poll_count <= 2

    def test_import_collection_review_controls_keep_shell_stable(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        self._goto_review_step(import_page, authed_page, seeded_server)

        assert import_page.review_subtabs.is_visible()
        assert import_page.review_back_button.is_visible()

        import_page.review_matched_details_button.click()
        import_page.review_matched_diagnostics.wait_for(state="visible", timeout=5000)

        assert import_page.workspace_root.is_visible()
        assert import_page.review_matched_diagnostics.is_visible()

    def test_import_collection_review_tables_support_shared_sorting_contract(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        self._goto_review_step(import_page, authed_page, seeded_server)

        import_page.click_review_control(
            authed_page.get_by_role("button", name="Series", exact=True), timeout=5000
        )
        import_page.click_review_control(
            authed_page.get_by_role("button", name="Series", exact=True), timeout=5000
        )

        assert authed_page.locator("input[name=review_sort]").input_value() == "-found_series"
        assert import_page.review_panel.locator("[data-import-review-series-row]").count() > 0

    def test_import_collection_source_step_keeps_selection_state_and_opens_browser(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        import_page.show_collection_source_step()

        import_page.source_filesystem_card.click()
        assert import_page.source_filesystem_card.get_attribute("aria-pressed") == "true"
        assert import_page.source_mylar3_card.get_attribute("aria-pressed") == "false"

        import_page.source_browse_button.click()
        import_page.file_browser_modal.wait_for(state="visible", timeout=5000)
        assert import_page.file_browser_title.text_content() == "Browse Directories"

        authed_page.keyboard.press("Escape")
        import_page.file_browser_modal.wait_for(state="hidden", timeout=5000)

        import_page.source_mylar3_card.click()
        assert import_page.source_mylar3_card.get_attribute("aria-pressed") == "true"
        assert import_page.source_filesystem_card.get_attribute("aria-pressed") == "false"

        import_page.source_browse_button.click()
        import_page.file_browser_modal.wait_for(state="visible", timeout=5000)
        assert import_page.file_browser_title.text_content() == "Browse Files"

    def test_switching_collection_source_clears_the_previous_path(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        from playwright.sync_api import expect

        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        import_page.show_collection_source_step()

        import_page.source_filesystem_card.click()
        import_page.source_path_input.fill("/imports/comics")
        import_page.source_mylar3_card.click()
        expect(import_page.source_path_input).to_have_value("")

        import_page.source_path_input.fill("/imports/mylar.db")
        import_page.source_filesystem_card.click()
        expect(import_page.source_path_input).to_have_value("")

    def test_import_collection_source_step_previews_selected_layout(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        requests: list[dict[str, object]] = []

        def fulfill_preview(route) -> None:  # type: ignore[no-untyped-def]
            requests.append(route.request.post_data_json)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "effective_spec": {
                            "schema_version": 1,
                            "mode": "preset",
                            "preset": "publisher_series",
                            "series_path_template": None,
                            "issue_filename_template": None,
                            "selected_cluster_id": None,
                            "fallback_to_auto": True,
                        },
                        "classification": "publisher_series",
                        "clusters": [
                            {
                                "cluster_id": "publisher-series",
                                "classification": "publisher_series",
                                "file_count": 2,
                                "directory_count": 2,
                                "confidence": "high",
                                "proposed_series_path_template": "{Publisher}/{Series}",
                                "proposed_issue_filename_template": None,
                                "examples": [
                                    {
                                        "relative_path": "DC Comics/Batman (2011)/Issue 001.cbz",
                                        "publisher": "DC Comics",
                                        "series": "Batman",
                                        "year": 2011,
                                        "issue_number": "1",
                                        "issue_title": None,
                                        "evidence": ["source_layout"],
                                        "warnings": [],
                                    }
                                ],
                            }
                        ],
                        "directories_considered": 2,
                        "files_considered": 2,
                        "files_fitting": 2,
                        "files_ambiguous": 0,
                        "files_outside_root": 0,
                        "archive_probes": 0,
                        "can_keep_in_place": False,
                        "can_apply_future_policy": False,
                        "partial": False,
                        "warnings": [],
                    }
                ),
            )

        authed_page.route("**/api/v1/import/layout-preview", fulfill_preview)
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        import_page.show_collection_source_step()

        import_page.source_filesystem_card.click()
        import_page.source_path_input.fill("/imports")
        import_page.open_layout_options()
        import_page.source_layout_publisher_series.click()
        import_page.source_layout_analyze_button.click()
        import_page.source_layout_preview.wait_for(state="visible", timeout=5000)

        assert requests[-1] == {
            "source_path": "/imports",
            "source_type": "filesystem",
            "layout": {
                "schema_version": 1,
                "mode": "preset",
                "preset": "publisher_series",
                "fallback_to_auto": True,
            },
        }
        assert "Publisher Series" in (import_page.source_layout_preview.text_content() or "")
        assert "2 of 2 sampled files fit" in (
            import_page.source_layout_preview.text_content() or ""
        )
        assert "DC Comics/Batman (2011)/Issue 001.cbz" in (
            import_page.source_layout_preview.text_content() or ""
        )

        import_page.source_layout_fallback_checkbox.uncheck()
        import_page.source_layout_analyze_button.click()
        import_page.source_layout_preview.wait_for(state="visible", timeout=5000)
        assert requests[-1]["layout"] == {
            "schema_version": 1,
            "mode": "preset",
            "preset": "publisher_series",
            "fallback_to_auto": False,
        }

        import_page.source_layout_custom.click()
        import_page.source_layout_custom_fields.wait_for(state="visible", timeout=5000)

    def test_import_collection_submits_selected_layout_for_mylar_without_folder_preview(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        from playwright.sync_api import expect

        created_requests: list[dict[str, object]] = []
        layout_preview_requests: list[dict[str, object]] = []
        mylar_path_preview_requests: list[dict[str, object]] = []

        def fulfill_preview(route) -> None:  # type: ignore[no-untyped-def]
            layout_preview_requests.append(route.request.post_data_json)
            route.fulfill(status=500, content_type="application/json", body="{}")

        def fulfill_create(route) -> None:  # type: ignore[no-untyped-def]
            created_requests.append(route.request.post_data_json)
            route.fulfill(
                status=201,
                content_type="application/json",
                body=json.dumps({"id": 322, "status": "pending"}),
            )

        def fulfill_mylar_path_preview(route) -> None:  # type: ignore[no-untyped-def]
            mylar_path_preview_requests.append(route.request.post_data_json)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(self._identity_mylar_path_response(3)),
            )

        authed_page.route("**/api/v1/import/layout-preview", fulfill_preview)
        authed_page.route(
            "**/api/v1/import/mylar-path-preview",
            fulfill_mylar_path_preview,
        )
        authed_page.route("**/api/v1/import", fulfill_create)
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        import_page.show_collection_source_step()

        import_page.source_mylar3_card.click()
        import_page.source_path_input.fill("/imports/mylar.db")
        import_page.open_layout_options()
        import_page.source_layout_section.wait_for(state="visible", timeout=5000)
        import_page.source_layout_publisher_series.click()
        import_page.source_layout_fallback_checkbox.uncheck()
        expect(import_page.start_scan_button).to_be_enabled(timeout=5000)

        assert import_page.source_layout_analyze_button.is_hidden()
        assert import_page.start_scan_button.is_enabled()
        assert_no_axe_violations(
            authed_page,
            name="Mylar source layout controls",
            include=["[data-testid='import-layout-advanced']"],
        )
        import_page.start_scan_button.click()
        authed_page.wait_for_timeout(100)

        assert layout_preview_requests == []
        assert mylar_path_preview_requests
        assert created_requests
        assert created_requests[-1]["source_type"] == "mylar3"
        assert created_requests[-1]["source_layout"] == {
            "schema_version": 1,
            "mode": "preset",
            "preset": "publisher_series",
            "fallback_to_auto": False,
        }
        assert created_requests[-1]["mylar3_path_map"] == {}
        assert created_requests[-1]["mylar3_path_map_confirmed"] is True

    def test_mylar_in_place_allows_explicit_optional_future_root_without_folder_preview(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        from playwright.sync_api import expect

        created_requests: list[dict[str, object]] = []
        layout_preview_requests: list[dict[str, object]] = []

        def fulfill_preview(route) -> None:  # type: ignore[no-untyped-def]
            layout_preview_requests.append(route.request.post_data_json)
            route.fulfill(status=500, content_type="application/json", body="{}")

        def fulfill_create(route) -> None:  # type: ignore[no-untyped-def]
            created_requests.append(route.request.post_data_json)
            route.fulfill(
                status=201,
                content_type="application/json",
                body=json.dumps({"id": 323, "status": "pending"}),
            )

        def fulfill_mylar_path_preview(route) -> None:  # type: ignore[no-untyped-def]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(self._identity_mylar_path_response()),
            )

        authed_page.route("**/api/v1/import/layout-preview", fulfill_preview)
        authed_page.route(
            "**/api/v1/import/mylar-path-preview",
            fulfill_mylar_path_preview,
        )
        authed_page.route("**/api/v1/import", fulfill_create)
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        import_page.show_collection_source_step()
        import_page.source_mylar3_card.click()
        import_page.source_path_input.fill("/imports/mylar.db")
        import_page.file_handling_in_place.wait_for(state="visible", timeout=5000)
        import_page.file_handling_in_place.click()
        expect(import_page.start_scan_button).to_be_enabled(timeout=5000)

        import_page.open_file_management_options()
        root_selector = import_page.dropdown("import-in-place-library-root")
        root_selector.wait_for(state="visible", timeout=5000)
        root_selector.locator("[data-dropdown-select-trigger]").click()
        root_panel = authed_page.locator("[data-dropdown-select-panel]:visible").first
        root_value = root_panel.locator(
            "[data-dropdown-option][data-value]:not([data-value=''])"
        ).first.get_attribute("data-value")
        root_panel.locator("[data-dropdown-option][data-value='']").click()
        assert root_value
        assert import_page.dropdown_value("import-in-place-library-root") == ""
        assert import_page.start_scan_button.is_enabled()
        import_page.select_dropdown_option("import-in-place-library-root", root_value)
        assert import_page.start_scan_button.is_enabled()
        assert import_page.source_layout_analyze_button.is_hidden()
        assert "after path mapping" in (
            authed_page.get_by_test_id("import-mylar-in-place-review").text_content() or ""
        )
        assert_no_axe_violations(
            authed_page,
            name="Mylar in-place controls",
            include=["[data-testid='import-file-handling-section']"],
        )
        import_page.start_scan_button.click()
        authed_page.wait_for_timeout(100)

        assert layout_preview_requests == []
        assert created_requests
        assert created_requests[-1]["source_type"] == "mylar3"
        assert created_requests[-1]["file_handling_mode"] == "in_place"
        assert created_requests[-1]["target_library_root_id"] == int(root_value)
        assert created_requests[-1]["future_layout_requested"] is False
        assert created_requests[-1]["mylar3_path_map"] == {}
        assert created_requests[-1]["mylar3_path_map_confirmed"] is True

    def test_mylar_mapping_preview_submits_validated_frozen_map_without_extra_confirmation(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        created_requests: list[dict[str, object]] = []
        preview_requests: list[dict[str, object]] = []
        frozen_map = {
            "/books/current": "/comics/current",
            "/books/archive": "/comics/archive",
        }

        def fulfill_mylar_path_preview(route) -> None:  # type: ignore[no-untyped-def]
            preview_requests.append(route.request.post_data_json)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "source_type": "mylar3",
                        "resolution": {
                            "locations": 5,
                            "identity_resolved": 1,
                            "mapped_existing": 4,
                            "mapped_missing": 0,
                            "unmapped": 0,
                            "outside_root": 0,
                            "unreadable": 0,
                            "ambiguous": 0,
                            "invalid": 0,
                        },
                        "identity_groups": [],
                        "mappings": [
                            {
                                "stored_prefix": stored,
                                "pullbox_prefix": visible,
                                "library_root_id": index + 1,
                                "library_root_name": f"Library {index + 1}",
                                "provenance": "automatic",
                                "status": "ready",
                                "resolution": {
                                    "locations": 2,
                                    "identity_resolved": 0,
                                    "mapped_existing": 2,
                                    "mapped_missing": 0,
                                    "unmapped": 0,
                                    "outside_root": 0,
                                    "unreadable": 0,
                                    "ambiguous": 0,
                                    "invalid": 0,
                                },
                                "examples": [],
                                "warnings": [],
                                "blocking_reasons": [],
                            }
                            for index, (stored, visible) in enumerate(frozen_map.items())
                        ],
                        "path_map": frozen_map,
                        "requires_confirmation": True,
                        "can_confirm": True,
                        "partial": False,
                        "warnings": [],
                    }
                ),
            )

        def fulfill_create(route) -> None:  # type: ignore[no-untyped-def]
            created_requests.append(route.request.post_data_json)
            route.fulfill(
                status=201,
                content_type="application/json",
                body=json.dumps({"id": 324, "status": "pending"}),
            )

        authed_page.route(
            "**/api/v1/import/mylar-path-preview",
            fulfill_mylar_path_preview,
        )
        authed_page.route("**/api/v1/import", fulfill_create)
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        import_page.show_collection_source_step()
        import_page.source_mylar3_card.click()
        import_page.source_path_input.fill("/imports/mylar.db")

        import_page.open_mylar_path_options()
        import_page.mylar_path_mapping_rows.first.wait_for(state="visible", timeout=5000)
        assert import_page.mylar_path_mapping_rows.count() == 2
        assert import_page.start_scan_button.is_enabled()
        assert_no_axe_violations(
            authed_page,
            name="Mylar path mapping controls",
            include=["[data-testid='import-mylar-path-section']"],
        )

        first_visible_path = import_page.mylar_path_mapping_rows.first.get_by_label(
            "Path visible inside Pullbox"
        )
        first_visible_path.fill("/comics/edited")
        authed_page.wait_for_timeout(750)
        assert import_page.start_scan_button.is_enabled()
        import_page.start_scan_button.click()
        authed_page.wait_for_timeout(100)

        assert preview_requests
        assert created_requests[-1]["mylar3_path_map"] == frozen_map
        assert created_requests[-1]["mylar3_path_map_confirmed"] is True

    def test_import_collection_defers_story_arc_choices_from_collection_import(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        from playwright.sync_api import expect

        created_requests: list[dict[str, object]] = []

        def fulfill_arc_preview(route) -> None:  # type: ignore[no-untyped-def]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "source_type": "mylar3",
                        "evidence_detected": True,
                        "arcs_detected": 2,
                        "entries_detected": 3,
                        "resolution": {
                            "resolved": 0,
                            "pending": 2,
                            "missing": 1,
                            "ambiguous": 0,
                            "conflicts": 0,
                            "duplicates": 0,
                        },
                        "existing_arc_files_detected": True,
                        "existing_arc_folders_detected": True,
                        "pattern_summary": "Mylar Story Arc rows and saved ordering",
                        "settings": [
                            {"key": "STORYARCDIR", "value": True, "used_default": False},
                            {
                                "key": "STORYARC_LOCATION",
                                "value": "Configured",
                                "used_default": False,
                            },
                        ],
                        "examples": [
                            {
                                "story_arc": "Knightfall",
                                "series": "Batman",
                                "issue_number": "497",
                                "issue_title": "Broken Bat",
                                "reading_order": "1",
                                "status": "Downloaded",
                                "relative_path": None,
                            }
                        ],
                        "provider_calls_required": False,
                        "provider_call_summary": (
                            "No provider calls are needed for trusted Mylar data."
                        ),
                        "proposed_policy": {
                            "mode": "copy",
                            "destination_root_configured": True,
                            "folder_template": "{StoryArc}",
                            "file_template": (
                                "{ReadingOrder:03d} - {Series} {IssueNumber}{IssueTitleOptional}"
                            ),
                            "reading_order_prefix": True,
                            "synchronize": True,
                            "requires_confirmation": True,
                        },
                        "readlist_present": True,
                        "readlist_count": 4,
                        "readlist_import_state": "deferred_v1.5.0",
                        "archive_probes": 0,
                        "partial": False,
                        "warnings": [],
                    }
                ),
            )

        def fulfill_create(route) -> None:  # type: ignore[no-untyped-def]
            created_requests.append(route.request.post_data_json)
            route.fulfill(
                status=201,
                content_type="application/json",
                body=json.dumps({"id": 323, "status": "pending"}),
            )

        def fulfill_mylar_path_preview(route) -> None:  # type: ignore[no-untyped-def]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(self._identity_mylar_path_response()),
            )

        authed_page.route(
            "**/api/v1/import/mylar-path-preview",
            fulfill_mylar_path_preview,
        )
        authed_page.route("**/api/v1/import/story-arc-preview", fulfill_arc_preview)
        authed_page.route("**/api/v1/import", fulfill_create)
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        import_page.show_collection_source_step()

        import_page.source_mylar3_card.click()
        import_page.source_path_input.fill("/imports/mylar.db")
        expect(import_page.start_scan_button).to_be_enabled(timeout=5000)
        assert import_page.story_arc_section.count() == 0

        import_page.start_scan_button.click()
        authed_page.wait_for_timeout(100)

        assert created_requests
        assert created_requests[-1]["story_arc_import_requested"] is False
        assert created_requests[-1]["story_arc_materialization_requested"] is False

    def test_import_collection_submits_validated_in_place_mode(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        created_requests: list[dict[str, object]] = []

        def fulfill_preview(route) -> None:  # type: ignore[no-untyped-def]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "effective_spec": {
                            "schema_version": 1,
                            "mode": "auto",
                            "preset": None,
                            "series_path_template": None,
                            "issue_filename_template": None,
                            "selected_cluster_id": None,
                            "fallback_to_auto": True,
                        },
                        "classification": "series_folders",
                        "clusters": [],
                        "directories_considered": 1,
                        "files_considered": 1,
                        "files_fitting": 1,
                        "files_ambiguous": 0,
                        "files_outside_root": 0,
                        "archive_probes": 0,
                        "can_keep_in_place": True,
                        "can_apply_future_policy": False,
                        "partial": False,
                        "warnings": [],
                    }
                ),
            )

        def fulfill_create(route) -> None:  # type: ignore[no-untyped-def]
            created_requests.append(route.request.post_data_json)
            route.fulfill(
                status=201,
                content_type="application/json",
                body=json.dumps({"id": 321, "status": "pending"}),
            )

        authed_page.route("**/api/v1/import/layout-preview", fulfill_preview)
        authed_page.route("**/api/v1/import", fulfill_create)
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        import_page.show_collection_source_step()

        import_page.source_filesystem_card.click()
        import_page.source_path_input.fill("/comics/Existing Layout")
        import_page.file_handling_in_place.click()
        import_page.open_file_management_options()
        import_page.open_layout_options()
        import_page.source_layout_analyze_button.click()
        import_page.file_handling_in_place_ready.wait_for(state="visible", timeout=5000)

        assert import_page.start_scan_button.is_enabled()
        with authed_page.expect_response(
            lambda response: (
                response.url == f"{seeded_server}/api/v1/import"
                and response.request.method == "POST"
            ),
            timeout=5000,
        ) as submission:
            import_page.start_scan_button.click()
        assert submission.value.status == 201

        assert created_requests
        assert created_requests[-1]["file_handling_mode"] == "in_place"
        assert created_requests[-1]["source_path"] == "/comics/Existing Layout"

    def test_import_collection_defers_future_root_policy_from_collection_import(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        created_requests: list[dict[str, object]] = []
        policy_preview_requests: list[dict[str, object]] = []

        def fulfill_layout_preview(route) -> None:  # type: ignore[no-untyped-def]
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "effective_spec": {
                            "schema_version": 1,
                            "mode": "preset",
                            "preset": "publisher_series",
                            "series_path_template": None,
                            "issue_filename_template": None,
                            "selected_cluster_id": None,
                            "fallback_to_auto": True,
                        },
                        "classification": "normal_library",
                        "clusters": [
                            {
                                "cluster_id": "publisher-series",
                                "classification": "normal_library",
                                "file_count": 2,
                                "directory_count": 2,
                                "confidence": "high",
                                "proposed_series_path_template": "{Publisher}/{Series}",
                                "proposed_issue_filename_template": (
                                    "{Series} {IssueTitle} Issue {Issue:03d}"
                                ),
                                "examples": [
                                    {
                                        "relative_path": (
                                            "DC Comics/Batman/Issue 017 - The Brave and the Bold.cbz"
                                        ),
                                        "publisher": "DC Comics",
                                        "series": "Batman",
                                        "year": 2024,
                                        "issue_number": "17",
                                        "issue_title": "The Brave and the Bold",
                                        "evidence": ["selected_layout_match"],
                                        "warnings": [],
                                    }
                                ],
                            }
                        ],
                        "directories_considered": 2,
                        "files_considered": 2,
                        "files_fitting": 2,
                        "files_ambiguous": 0,
                        "files_outside_root": 0,
                        "archive_probes": 0,
                        "can_keep_in_place": False,
                        "can_apply_future_policy": True,
                        "partial": False,
                        "warnings": [],
                    }
                ),
            )

        def fulfill_policy_requests(route) -> None:  # type: ignore[no-untyped-def]
            if route.request.url.endswith("/preview"):
                policy_preview_requests.append(route.request.post_data_json)
                route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(
                        {
                            "current_scope": "global_default",
                            "current_series_paths": ["Batman (2024)"],
                            "proposed_series_paths": ["DC Comics/Batman"],
                            "current_file_names": ["Batman (2024) #017.cbz"],
                            "proposed_file_names": ["Batman The Brave and the Bold Issue 017.cbz"],
                        }
                    ),
                )
                return
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps(
                    {
                        "library_root_id": 1,
                        "library_root_name": "E2E Library",
                        "scope": "global_default",
                        "policy_id": None,
                        "revision": 0,
                        "effective_policy": {
                            "schema_version": 1,
                            "series_path_template": "{Series} ({Year})",
                            "series_folder_template": "{Series} ({Year})",
                            "comic_file_template": "{Series} ({Year}) #{Issue:03d}",
                            "annual_file_template": "{Series} ({Year}) Annual #{Issue:03d}",
                            "non_standard_file_template": (
                                "{Series} ({Year}) {Type} {Volume:02d} - {Title}"
                            ),
                            "single_non_standard_file_template": (
                                "{Series} ({Year}) {Type} - {Title}"
                            ),
                            "replace_illegal_characters": True,
                            "colon_replacement": "dash",
                            "source": "global_default",
                            "source_import_job_id": None,
                        },
                    }
                ),
            )

        def fulfill_create(route) -> None:  # type: ignore[no-untyped-def]
            created_requests.append(route.request.post_data_json)
            route.fulfill(
                status=201,
                content_type="application/json",
                body=json.dumps({"id": 654, "status": "pending"}),
            )

        authed_page.route("**/api/v1/import/layout-preview", fulfill_layout_preview)
        authed_page.route("**/api/v1/config/library-roots/**", fulfill_policy_requests)
        authed_page.route("**/api/v1/import", fulfill_create)
        import_page = ImportPage(authed_page, seeded_server)
        import_page.goto(tab="collection")
        import_page.show_collection_source_step()

        import_page.source_filesystem_card.click()
        import_page.source_path_input.fill("/imports")
        import_page.open_layout_options()
        import_page.source_layout_publisher_series.click()
        import_page.source_layout_analyze_button.click()
        import_page.source_layout_preview.wait_for(state="visible", timeout=5000)
        assert import_page.future_layout_toggle.count() == 0
        assert policy_preview_requests == []

        import_page.start_scan_button.click()
        authed_page.wait_for_timeout(100)

        assert created_requests
        payload = created_requests[-1]
        assert payload["future_layout_requested"] is False
        assert isinstance(payload["target_library_root_id"], int)
        assert payload["future_root_policy"] is None
