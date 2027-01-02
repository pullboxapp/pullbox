"""Freeze the known header owners. Domain ordering and unrelated controls are out of scope."""

from html.parser import HTMLParser
from pathlib import Path

import pytest
from jinja2 import nodes

from pullbox.ui.routes import templates

ROOT = Path("src/pullbox/ui/templates")
SHARED = "components/sort_header.html"
MIGRATED = {
    "pages/library.html",
    "partials/download_history_results.html",
    "pages/issue_search.html",
}
LEGACY = {
    "partials/blocklist_results_body.html": "sort_header",
    "partials/health_component_status.html": "sort_header",
    "partials/import_conflict_cards.html": "sort_header",
    "partials/import_history_results.html": "sort_header",
    "partials/intervention_history_results.html": "sort_header",
    "partials/pp_history_results.html": "sort_header",
    "partials/pull_list_results_body.html": "sort_header",
    "partials/search_history_results_body.html": "sort_header",
    "partials/series_issues.html": "sort_header",
    "partials/utilities_history_results.html": "history_sort_header",
    "partials/whats_new_release_tables.html": "sort_header",
}
INLINE = {"partials/security_api_access.html"}


class _HeadingClicks(HTMLParser):
    """Recognize the existing Alpine table action only inside a column header."""

    in_header = False
    sorts = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "th":
            self.in_header = True
        if self.in_header and any(
            key in {"@click", "x-on:click"} and (value or "").lstrip().startswith("sortBy(")
            for key, value in attrs
        ):
            self.sorts = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "th":
            self.in_header = False


def _check_owner(path: str, source: str) -> None:
    tree = templates.env.parse(source, name=path)
    names = {"sort_header", "history_sort_header"}
    owners = [macro.name for macro in tree.find_all(nodes.Macro) if macro.name in names]
    expected = "sort_header" if path == SHARED else LEGACY.get(path)
    assert owners == ([expected] if expected else []), f"{path}: unexpected header owner {owners}"

    imports: list[str] = []
    for statement in tree.find_all(nodes.FromImport):
        for item in statement.names:
            original, alias = item if isinstance(item, tuple) else (item, item)
            if original in names or alias in names:
                assert isinstance(statement.template, nodes.Const), path
                assert (statement.template.value, original) == (SHARED, "sort_header"), path
                imports.append(alias)
    # Only inspect namespace imports when a header macro is actually called.
    calls = {
        call.node.name for call in tree.find_all(nodes.Call) if isinstance(call.node, nodes.Name)
    }
    qualified = {
        (ref.node.name, ref.attr)
        for call in tree.find_all(nodes.Call)
        if isinstance(ref := call.node, nodes.Getattr)
        and ref.attr in names
        and isinstance(ref.node, nodes.Name)
    }
    for namespace in tree.find_all(nodes.Import):
        for alias, attr in qualified:
            if namespace.target == alias:
                assert isinstance(namespace.template, nodes.Const), path
                assert (namespace.template.value, attr) == (SHARED, "sort_header"), path
                imports.append(f"{alias}.{attr}")
                calls.add(f"{alias}.{attr}")
    if path in MIGRATED:
        assert len(imports) == 1, f"{path}: import the shared header exactly once"
        assert imports[0] in calls, f"{path}: unused shared header"

    clicks = _HeadingClicks()
    clicks.feed("".join(part.data for part in tree.find_all(nodes.TemplateData)))
    assert clicks.sorts == (path in INLINE), f"{path}: unexpected inline sort owner"


def test_application_sort_header_ownership() -> None:
    paths = {file.relative_to(ROOT).as_posix(): file for file in ROOT.rglob("*.html")}
    known = {*MIGRATED, *LEGACY, *INLINE, SHARED}
    assert known <= paths.keys()
    for name, file in paths.items():
        source = file.read_text(encoding="utf-8")
        if name in known or "sort_header" in source or "sortBy(" in source:
            _check_owner(name, source)


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("pages/new.html", "{% macro sort_header(field) %}<th>{{ field }}</th>{% endmacro %}"),
        ("pages/new.html", "{% from 'pages/library.html' import sort_header as old %}"),
        ("pages/new.html", "<th><button @click=\"sortBy('size')\">Size</button></th>"),
        (
            "pages/library.html",
            "{% from 'components/sort_header.html' import sort_header %}"
            "{{ sort_header(column, sort, href) }}<th @click=\"sortBy('name')\">Name</th>",
        ),
        ("pages/new.html", "{% import 'pages/library.html' as old %}{{ old.sort_header('name') }}"),
        ("pages/library.html", "{% from 'components/sort_header.html' import sort_header %}"),
        (
            "pages/library.html",
            "{% from 'components/sort_header.html' import sort_header %}" * 2
            + "{{ sort_header(column, sort, href) }}",
        ),
    ],
)
def test_new_private_headers_and_retired_imports_fail(path: str, source: str) -> None:
    with pytest.raises(AssertionError, match=path):
        _check_owner(path, source)


def test_shared_alias_legacy_owner_and_unrelated_collections_are_allowed() -> None:
    _check_owner(
        "partials/download_history_results.html",
        "{% import 'components/sort_header.html' as table %}"
        "{{ table.sort_header(column, sort, href) }}",
    )
    _check_owner(
        "pages/library.html",
        """
        {% from 'components/sort_header.html' import sort_header as heading %}
        {{ heading(column, sort, href) }}
        <button @click="sortBy('albums')">Reorder covers</button>
        {# {% macro sort_header(field) %}{% endmacro %} #}
        {# <th @click="sortBy('name')">Retired</th> #}
    """,
    )
    _check_owner(
        "partials/pp_history_results.html",
        "{% macro sort_header(field) %}<th>{{ field }}</th>{% endmacro %}",
    )
