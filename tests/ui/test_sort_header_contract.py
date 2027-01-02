"""Rendered contract for shared link, HTMX and local sort controls."""

from __future__ import annotations

import json
from functools import partial
from urllib.parse import parse_qs, urlsplit

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.ui.library_presenters import library_href
from pullbox.ui.routes import templates
from pullbox.ui.table_sorting import SortColumn

COLUMNS = (
    SortColumn("name", "Name", first="asc", binding="name"),
    SortColumn("size", "Size", kind="bytes", align="right", first="desc", binding="size"),
    SortColumn("quality", "Quality"),
)
FOLDER = "/Comics/Éditions & Stories #1"


def test_sort_button_uses_the_same_transition_and_marker_as_a_link() -> None:
    template = templates.env.from_string("""
        {% from "components/sort_header.html" import sort_header %}
        <tr>{{ sort_header(column, "-size", href,
                           target="#results", control_id="files-size") }}</tr>
    """)
    row = fromstring(template.render(column=COLUMNS[1], href=partial(library_href, FOLDER)))
    [th] = row.findall("th")
    assert th.get("scope") == "col" and th.get("aria-sort") == "descending"
    [button] = list(th)
    assert button.tag == "button" and button.get("type") == "button"
    assert button.get("id") == "files-size"
    assert button.get("aria-label") == "Size, sort ascending"
    assert button.get("hx-get") == library_href(FOLDER, "size")
    assert button.get("hx-target") == "#results"
    assert button.get("hx-sync") == "#results:replace"
    assert button.get("hx-push-url") == "true"
    assert button.get("hx-swap") == "outerHTML"
    assert [child.tag for child in button] == ["span", "svg"]
    assert button[0].text == "Size"


TABLE = """
{% from "components/sort_header.html" import sort_header %}
<table aria-label="{{ label }}">
  <thead><tr>
    {% for column in columns %}
      {% set hook = prefix ~ "-sort-" ~ column.key if prefix else none %}
      {{ sort_header(column, applied, href, test_id=hook) }}
    {% endfor %}
  </tr></thead>
</table>
"""


@pytest.mark.parametrize(
    ("applied", "order", "next_field", "action"),
    [
        ("-size", "descending", "size", "Size, sort ascending"),
        ("size", "ascending", "-size", "Size, sort descending"),
        ("name", None, "-size", "Size, sort descending"),
        (None, None, "-size", "Size, sort descending"),
    ],
)
def test_sort_header_applied_state_and_next_action(
    applied: str | None, order: str | None, next_field: str, action: str
) -> None:
    table = fromstring(
        templates.env.from_string(TABLE).render(
            columns=COLUMNS, applied=applied, href=partial(library_href, FOLDER), label="Files"
        )
    )
    name, size, fixed = table.findall("./thead/tr/th")
    assert size.get("aria-sort") == order
    assert name.get("aria-sort") == ("ascending" if applied == "name" else None)
    assert len(table.findall(".//*[@aria-sort]")) == int(applied is not None)
    assert all(th.get("scope") == "col" for th in (name, size, fixed))
    assert "".join(fixed.itertext()).strip() == "Quality"
    assert fixed.find(".//a") is fixed.find(".//button") is fixed.find(".//svg") is None

    [link] = size.findall("a")
    assert link.get("aria-label") == action
    url = urlsplit(link.attrib["href"])
    assert url.path == "/library"
    assert parse_qs(url.query) == {"path": [FOLDER], "sort": [next_field]}
    assert link.findtext("span") == "Size"
    for heading in (name, size):
        assert [child.tag for child in heading.find("a")] == ["span", "svg"]
        [marker] = heading.findall("a/svg")
        assert marker.get("aria-hidden") == "true"
        assert marker.get("focusable") == "false"


def test_two_instances_preserve_their_own_order_folder_and_control_hooks() -> None:
    template = templates.env.from_string(TABLE)

    def render(label: str, applied: str, prefix: str) -> str:
        return template.render(
            columns=COLUMNS,
            label=label,
            applied=applied,
            href=partial(library_href, label),
            prefix=prefix,
        )

    first = render("A & B", "-size", "library-browser")
    second = render("C", "size", "preview")
    tables = fromstring(f"<main>{first}{second}</main>")
    assert first == render("A & B", "-size", "library-browser")
    ids = [element.get("id") for element in tables.findall(".//*[@id]")]
    assert len(ids) == len(set(ids))
    for table, order, target, prefix in (
        (tables[0], "descending", "size", "library-browser"),
        (tables[1], "ascending", "-size", "preview"),
    ):
        [active] = table.findall(".//th[@aria-sort]")
        assert active.get("aria-sort") == order
        [link] = active.findall("a")
        query = parse_qs(urlsplit(link.attrib["href"]).query)
        assert query == {"path": [table.get("aria-label")], "sort": [target]}
        assert link.get("data-testid") == f"{prefix}-sort-size"


def test_local_headers_project_the_same_applied_and_next_states_without_navigation() -> None:
    template = templates.env.from_string(TABLE)
    local = fromstring(template.render(columns=COLUMNS, applied=None, href=None, label="Matches"))
    assert not local.findall(".//*[@aria-sort]")
    assert not local.findall(".//a")
    assert not local.findall(".//th[3]/button")
    buttons = local.findall(".//button")
    assert [button.get("data-local-sort") for button in buttons] == ["name", "size"]
    for index, button in enumerate(buttons):
        assert button.get("type") == "button"
        assert [child.tag for child in button] == ["span", "svg"]
        assert not any(key.startswith("hx-") for key in button.attrib)
        states = json.loads(button.attrib["data-sort-states"])
        key = COLUMNS[index].key
        assert set(states) == {"", key, "-" + key}
        for applied, state in states.items():
            server = fromstring(
                template.render(
                    columns=COLUMNS,
                    applied=applied or None,
                    href=partial(library_href, FOLDER),
                    label="Library",
                )
            )
            th = server.findall(".//th")[index]
            [link] = th.findall("a")
            assert state == {
                "order": th.get("aria-sort"),
                "next": parse_qs(urlsplit(link.attrib["href"]).query)["sort"][0],
                "label": link.get("aria-label"),
                "path": link.find("svg/path").get("d"),
            }
