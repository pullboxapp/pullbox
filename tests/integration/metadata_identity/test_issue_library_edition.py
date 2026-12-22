"""Edition facts are library metadata, not file identity."""

from uuid import uuid4

import pytest
from sqlalchemy import select, update

from pullbox.models import Base
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import save_issue_library
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_comicinfo_text_editor import documents
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed


def custom(value):
    return {"source": "custom", "value": value, "protect": True}


@pytest.mark.parametrize(
    "origin,label",
    [("gcd_local", "GCD Local"), ("gcd_api_v2", "GCD API"), ("metron_api", "Metron")],
)
async def test_edition_choices_are_signed_and_never_auto_applied(
    identity_probe_db, monkeypatch, origin, label
):
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.providers.metadata import gcd_api_normalization, metron_normalization
    from pullbox.schemas.metadata_sources import MetadataFetch, ProviderIssueRead, SourceStatus
    from pullbox.services import issue_editor_sources
    from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
    from tests.integration.metadata_identity.test_issue_refresh import (
        IssueAdapter,
        reader,
        seed_gcd_link,
    )
    from tests.unit.test_metadata_discovery import runtime

    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    source = MetadataSource(origin)
    if origin == "metron_api":
        profile = metron_normalization.issue_detail(
            {
                "id": 100,
                "series": {"id": 42},
                "number": "1",
                "price": "2.99",
                "price_currency": "USD",
                "upc": "75960605963804111",
                "variants": [],
            }
        )
    else:
        profile = gcd_api_normalization.issue_detail(
            {
                "id": 9000,
                "series": {"id": 2999},
                "number": "1",
                "price": "2.99 USD",
                "barcode": "75960605963804111",
                "variant_name": "Direct Edition",
                "variant_of": None,
            }
        )
        profile = profile.model_copy(update={"source": source})
    profile = ProviderIssueRead.model_validate_json(profile.model_dump_json())
    adapter = IssueAdapter(profile)

    async def refresh():
        async with factory() as session:
            await refresh_issue_from_sources(
                session,
                issue_id,
                gcd_api_enabled=True,
                registry=reader(adapter, gcd_api_enabled=True),
            )
            await session.commit()
        return await read(factory, issue_id)

    original = await refresh()
    assert not original.values["upc"] and not original.values["prices"]
    assert not original.values["variant_name"]

    async def runtimes(*args, **kwargs):
        return [runtime(source, revision=1)]

    async def detail(self, requested, external_id):
        assert requested == source and external_id == profile.external_id
        return MetadataFetch(status=SourceStatus.OK, data=profile)

    monkeypatch.setattr(issue_editor_sources, "load_source_runtime", runtimes)
    monkeypatch.setattr(issue_editor_sources.MetadataSourceRegistry, "issue", detail)
    async with factory() as session:
        comparison = await issue_editor_sources.compare_issue_sources(
            session, issue_id, remote=origin != "gcd_local", gcd_api_enabled=True
        )
        await session.commit()
    row = comparison.sources[0]
    if origin != "gcd_local":
        async with factory() as session:
            reopened = await issue_editor_sources.compare_issue_sources(
                session, issue_id, remote=False, gcd_api_enabled=True
            )
        assert reopened.sources[0].values == row.values
        assert reopened.sources[0].field_labels == row.field_labels
        row = reopened.sources[0]
    assert row.values["prices"] == "2.99 USD"
    assert row.values["upc"] == "75960605963804111"
    assert row.values["gtin"] == "759606059638"
    assert "distributor_sku" not in row.values
    assert "edition_format" not in row.values
    if origin.startswith("gcd"):
        assert row.values["variant_name"] == "Direct Edition"
        assert "variant_name" not in row.field_labels
        assert row.field_labels["upc"] == f"{label} (Direct Edition)"
        assert row.field_labels["prices"] == f"{label} (Direct Edition)"
    selected = {
        key: {
            "source": "custom",
            "value": row.values[key],
            "protect": False,
            "selection": {"source": origin, "proof": row.proofs[key]},
        }
        for key in ("prices", "upc", "gtin", "variant_name")
        if key in row.values
    }
    with pytest.raises(ValueError, match="selected source"):
        async with factory.begin() as session:
            await save_issue_library(
                session,
                issue_id,
                review(original, prices={**selected["prices"], "value": "3.99 USD"}),
            )
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue_id,
            review(original, edition_format=custom("Trade paperback"), **selected),
        )
    reopened = await refresh()
    assert reopened.values["edition_format"] == "Trade paperback"
    assert reopened.source_labels["edition_format"] == "Custom"
    assert "edition_format" in reopened.protected_fields
    for key in selected:
        assert reopened.source_labels[key] == label and reopened.values[key] == row.values[key]
    async with factory.begin() as session:
        manual = await save_issue_library(
            session, issue_id, review(reopened, prices=custom("3.99 USD"))
        )
    assert manual.source_labels["prices"] == "Custom"
    if origin.startswith("gcd"):
        assert manual.source_labels["variant_name"] == label


@pytest.mark.parametrize("legacy", ["Silk finish with spot varnish", "Case Bound"])
async def test_historical_cover_detail_survives_editor_changes(
    identity_probe_db, monkeypatch, legacy
):
    from pullbox.services import issue_metadata_editor
    from pullbox.services.issue_library_editor import read_issue_library

    _, factory, _ = identity_probe_db
    _, iid, _ = await seed(factory)
    original = await read(factory, iid)
    # The former free-text editor accepted any printable label.
    with monkeypatch.context() as patch:
        patch.setattr(issue_metadata_editor, "custom_issue_value", lambda field, value: value)
        async with factory.begin() as db:
            await save_issue_library(db, iid, review(original, cover_type=custom(legacy)))
    async with factory.begin() as db:
        form = await read_issue_library(db, iid)
        if legacy == "Case Bound":
            assert form.values["construction"] == "case_bound" and not form.values["cover_type"]
            assert (
                "construction" in form.protected_fields
                and "cover_type" not in form.protected_fields
            )
            saved = await save_issue_library(db, iid, review(form, cover_type=custom("Foil")))
            assert (
                saved.values["construction"] == "case_bound"
                and saved.values["cover_type"] == "Foil"
            )
            assert "construction" in saved.protected_fields
        else:
            assert form.publication_options["cover_type"][legacy] == legacy
            saved = await save_issue_library(db, iid, review(form, printing=custom("First")))
            assert saved.values["cover_type"] == legacy and "cover_type" in saved.protected_fields


async def test_edition_labels_without_codes_preserve_sibling_editions_and_detect_drift(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    _, issue_id, _ = await seed(factory)
    edition = Base.metadata.tables["issue_editions"]
    original = await read(factory, issue_id)
    async with factory.begin() as session:
        await session.execute(
            edition.insert().values(issue_id=issue_id, edition_key="other", printing="Fourth")
        )
        await save_issue_library(
            session,
            issue_id,
            review(
                original,
                variant_name=custom("Cover B"),
                cover_type=custom("Foil"),
                printing=custom("002"),
            ),
        )
    saved = await read(factory, issue_id)
    assert saved.values["printing"] == "002" and saved.values["cover_type"] == "Foil"
    assert saved.values["variant_name"] == "Cover B"
    assert {"printing", "variant_name", "cover_type"} <= set(saved.protected_fields)
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue_id,
            review(
                saved,
                variant_name=dict(source="clear", protect=True),
                printing=dict(source="reset", protect=False),
            ),
        )
    reopened = await read(factory, issue_id)
    assert not reopened.values["variant_name"] and "variant_name" in reopened.protected_fields
    assert reopened.values["printing"] == "002" and "printing" not in reopened.protected_fields
    assert reopened.values["cover_type"] == "Foil"
    async with factory.begin() as session:
        assert (
            await session.execute(
                select(edition.c.edition_key, edition.c.printing)
                .where(edition.c.issue_id == issue_id)
                .order_by(edition.c.edition_key)
            )
        ).all() == [("library", "002"), ("other", "Fourth")]
        await session.execute(
            update(edition)
            .where(edition.c.issue_id == issue_id, edition.c.edition_key == "library")
            .values(printing="Third")
        )
    with pytest.raises(ValueError, match="Edition records"):
        async with factory.begin() as session:
            await save_issue_library(session, issue_id, review(reopened, printing=custom("First")))


async def test_edition_format_is_independent_of_classification_and_sibling_printings(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    _, issue_id, _ = await seed(factory)
    edition = Base.metadata.tables["issue_editions"]
    issue = Base.metadata.tables["issues"].c
    classification = select(issue.issue_type).where(issue.id == issue_id)
    before = await read(factory, issue_id)
    assert not before.values["edition_format"]
    async with factory.begin() as session:
        original_type = await session.scalar(classification)
        await save_issue_library(
            session, issue_id, review(before, edition_format=custom("Oversized hardcover"))
        )
        await session.execute(
            edition.insert().values(
                issue_id=issue_id, edition_key="other", edition_format="Digital"
            )
        )
    saved = await read(factory, issue_id)
    assert saved.values["edition_format"] == "Oversized hardcover"
    assert saved.source_labels["edition_format"] == "Custom"
    assert "edition_format" in saved.protected_fields
    assert {k: v for k, v in saved.values.items() if k != "edition_format"} == {
        k: v for k, v in before.values.items() if k != "edition_format"
    }
    async with factory.begin() as session:
        assert await session.scalar(classification) == original_type
        await save_issue_library(
            session, issue_id, review(saved, edition_format={"source": "clear", "protect": True})
        )
    cleared = await read(factory, issue_id)
    assert not cleared.values["edition_format"] and "edition_format" in cleared.protected_fields
    async with factory() as session:
        assert (
            await session.execute(
                select(edition.c.edition_key, edition.c.edition_format)
                .where(edition.c.issue_id == issue_id)
                .order_by(edition.c.edition_key)
            )
        ).all() == [("library", None), ("other", "Digital")]


async def test_distributor_sku_does_not_replace_the_retail_barcode(identity_probe_db):
    _, factory, _ = identity_probe_db
    _, issue_id, _ = await seed(factory)
    before = await read(factory, issue_id)
    literal = "001a-B/2026.12-Variant"
    codes = Base.metadata.tables["issue_edition_identifiers"].c
    editions = Base.metadata.tables["issue_editions"].c
    async with factory.begin() as session:
        await save_issue_library(
            session,
            issue_id,
            review(before, upc=custom("036000291452 00111"), distributor_sku=custom(literal)),
        )
    stored = await read(factory, issue_id)
    assert stored.values["distributor_sku"] == literal
    assert stored.source_labels["distributor_sku"] == "Custom"
    assert "distributor_sku" in stored.protected_fields
    async with factory.begin() as session:
        edition = await session.scalar(select(editions.id).where(editions.issue_id == issue_id))
        identifiers = (
            select(codes.id, codes.scheme, codes.literal, codes.normalized, codes.supplement)
            .where(codes.issue_edition_id == edition)
            .order_by(codes.scheme)
        )
        sku, upc = (await session.execute(identifiers)).all()
        assert sku[1:] == ("sku", literal, literal, None)
        assert upc[1:] == ("upc", "036000291452 00111", "036000291452", "00111")
        await save_issue_library(
            session, issue_id, review(stored, distributor_sku=dict(source="clear", protect=True))
        )
    async with factory() as session:
        assert (await session.execute(identifiers)).one() == upc
    cleared = await read(factory, issue_id)
    assert not cleared.values["distributor_sku"]
    assert "distributor_sku" in cleared.protected_fields


async def test_edition_without_a_file(identity_probe_db):
    _, factory, _ = identity_probe_db
    _, issue_id, _ = await seed(factory)
    before = await read(factory, issue_id)
    edits = dict(
        isbn=custom("0-306-40615-2"),
        upc=custom("036000291452 00111"),
        gtin=custom("0036000291452"),
        prices=custom("US 0.00 USD\nUS 1.50 USD\n2.10 CAD"),
    )
    draft = review(before, **edits)
    async with factory.begin() as session:
        await save_issue_library(session, issue_id, draft)
    stored = await read(factory, issue_id)
    for key, edit in edits.items():
        if key == "prices":
            assert stored.values[key] == "0.00 USD\n1.50 USD\n2.10 CAD"
        else:
            assert stored.values[key] == edit["value"]
        assert stored.source_labels[key] == "Custom" and key in stored.protected_fields
    editions = Base.metadata.tables["issue_editions"].c
    codes = Base.metadata.tables["issue_edition_identifiers"].c
    prices = Base.metadata.tables["issue_edition_prices"].c
    async with factory() as session:
        edition = await session.scalar(select(editions.id).where(editions.issue_id == issue_id))
        assert (
            await session.execute(
                select(codes.scheme, codes.literal, codes.normalized, codes.supplement)
                .where(codes.issue_edition_id == edition)
                .order_by(codes.scheme)
            )
        ).all() == [
            ("gtin", "0036000291452", "0036000291452", None),
            ("isbn", "0-306-40615-2", "9780306406157", None),
            ("upc", "036000291452 00111", "036000291452", "00111"),
        ]
        assert (
            await session.execute(
                select(prices.country, prices.amount, prices.currency)
                .where(prices.issue_edition_id == edition)
                .order_by(prices.position)
            )
        ).all() == [("US", "0.00", "USD"), ("US", "1.50", "USD"), ("CA", "2.10", "CAD")]
    with pytest.raises(ValueError, match="changed"):
        async with factory.begin() as session:
            await save_issue_library(session, issue_id, draft)
    async with factory.begin() as session:
        await save_issue_library(
            session, issue_id, review(stored, prices={"source": "clear", "protect": True})
        )
    async with factory() as session:
        assert not (await session.scalars(select(prices.id))).all()
        assert len((await session.scalars(select(codes.id))).all()) == 3
    after = await read(factory, issue_id)
    assert not after.values["prices"] and "prices" in after.protected_fields


async def test_invalid_edition_is_atomic_and_file_safe(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        original = await read(factory, issue_id)
        before = path.read_bytes()
        for edits in (
            dict(variant_name=custom("Cover A\nCover B")),
            dict(cover_type=custom("X" * 256)),
            dict(printing=custom("02\tCopy")),
            dict(edition_format=custom("Hardcover\nPaperback")),
            dict(edition_format=custom("A" * 256)),
            dict(distributor_sku=custom("ABC\n123")),
            dict(distributor_sku=custom("0" * 41)),
            dict(upc=custom("036000291452"), gtin=custom("042100005264")),
            dict(isbn=custom("0-306-40615-3")),
            dict(prices=custom("XYZ 1.50")),
            dict(prices=custom("US 1.20\nUS NaN")),
        ):
            with pytest.raises(ValueError):
                async with factory.begin() as session:
                    await save_issue_library(session, issue_id, review(original, **edits))
        assert (await read(factory, issue_id)).revision == original.revision
        request = review(original, prices=custom("3.99 EUR"))
        async with factory() as session:
            with pytest.raises(ValueError, match="country"):
                await prepare_file_metadata(session, issue_id, editor=request)
        assert path.read_bytes() == before


async def test_file_save_keeps_currency_in_library_and_reopens_cleanly(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        before = await read(factory, issue_id)
        request = review(
            before,
            prices=custom("USD 3.990\nCA 0 CAD"),
            variant_name=custom("Rare Cover"),
            cover_type=custom("Silver Foil"),
            printing=custom("Third print"),
            edition_format=custom("Oversized hardcover"),
            distributor_sku=custom("001a-A/13"),
            isbn=custom("0-306-40615-2"),
            upc=custom("036000291452 00111"),
            gtin=custom("036000291452"),
        )
        async with factory() as session:
            preview = (await prepare_file_metadata(session, issue_id, editor=request)).preview
        assert preview.ready
        await write_file_metadata(
            factory,
            issue_id,
            preview.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=request,
        )
        ci, mi = documents(path)
        for doc in (ci, mi):
            assert not {"Rare Cover", "Silver Foil", "Third print"}.intersection(doc.itertext())
            assert "001a-A/13" not in "".join(doc.itertext())
            assert "Oversized hardcover" not in "".join(doc.itertext())
        assert ci.findtext("GTIN") == "036000291452"
        assert (
            mi.findtext("GTIN/ISBN") == "0-306-40615-2"
            and mi.findtext("GTIN/UPC") == "036000291452 00111"
        )
        assert [(n.attrib, n.text) for n in mi.findall("Prices/Price")] == [
            ({"country": "US"}, "3.99"),
            ({"country": "CA"}, "0.00"),
        ]
        stored = await read(factory, issue_id)
        assert stored.values["variant_name"] == "Rare Cover"
        assert stored.values["cover_type"] == "Silver Foil"
        assert stored.values["printing"] == "Third print"
        assert stored.values["edition_format"] == "Oversized hardcover"
        assert stored.values["distributor_sku"] == "001a-A/13"
        assert stored.values["prices"] == "3.99 USD\n0.00 CAD"
        async with factory() as session:
            reopened = (
                await prepare_file_metadata(session, issue_id, editor=review(stored))
            ).preview
            assert reopened.ready and not reopened.conflicts
