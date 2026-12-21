"""Publisher aliases are identity evidence, not generic suffix or prefix rules."""

import pytest

from pullbox.schemas.metadata_snapshot import MetadataValues
from tests.unit.test_metadata_assembly import CV, METRON, assemble, origin
from tests.unit.test_metadata_discovery import row


@pytest.mark.parametrize(
    ("label", "publisher", "imprint"),
    [
        ("Marvel", "Marvel Comics", None),
        ("Image", "Image Comics", None),
        ("DC Comics - Vertigo", "DC Comics", "Vertigo"),
        ("Marvel Comics - MAX", "Marvel Comics", "MAX"),
        ("BOOM! - Archaia", "BOOM! Studios", "Archaia"),
        ("Archaia", "Archaia", None),
        ("North - South Press", "North - South Press", None),
        ("Image Comics International", "Image Comics International", None),
    ],
)
def test_provider_labels_are_resolved_without_rewriting_evidence(label, publisher, imprint):
    source = row(CV).model_copy(update={"publisher": label})
    saved = assemble([source])
    assert (saved.values.publisher, saved.values.imprint) == (publisher, imprint)
    assert source.publisher == label
    if imprint:
        assert origin(saved, "imprint").source == CV


@pytest.mark.parametrize(("incoming", "expected"), [("DC Comics", "Vertigo"), ("Other", "")])
def test_locked_parent_accepts_only_a_scoped_imprint(incoming, expected):
    source = row(METRON).model_copy(
        update={"publisher": incoming, "publication_choices": {"imprint": "Vertigo Comics"}}
    )
    saved = assemble(
        [source],
        current=MetadataValues(publisher="DC"),
        overrides=frozenset({"publisher"}),
        fields=frozenset({"publisher", "imprint"}),
    )
    assert saved.values.publisher == "DC"
    assert (saved.values.imprint or "") == expected
    if expected:
        assert origin(saved, "imprint").source == METRON
    held = assemble(
        [source],
        current=MetadataValues(publisher="DC"),
        overrides=frozenset({"publisher", "imprint"}),
        fields=frozenset({"publisher", "imprint"}),
    )
    assert held.values.imprint is None
