"""Inspect decoded links, controls and row order in server-rendered table responses."""

from html.parser import HTMLParser


class TableMarkup(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.controls: dict[str, dict[str, str]] = {}
        self.rows: list[dict[str, str]] = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: value for key, value in attrs if value is not None}
        if tag == "tr":
            self.rows.append(attributes)
        if key := attributes.get("data-testid") or attributes.get("id"):
            self.controls[key] = attributes
