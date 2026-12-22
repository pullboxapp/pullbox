"""Apply printing facts only after exact issue, parent and edition verification."""

from collections import Counter, defaultdict
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from pullbox.core.issue_barcodes import barcode_gtin, exact_cover_code, native_kind
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.publication import publication_choices
from pullbox.core.publication_stock import stock_choice
from pullbox.schemas.metadata_issue_prices import IssuePriceEntry, parse_cover_prices, with_markets
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import (
    CatalogCover,
    MetadataDomain,
    PrioritySource,
    ProviderIssueRead,
    SourcePolicyRead,
)
from pullbox.services.issue_upc_matching import EditionCode, edition_codes
from pullbox.services.metadata_assembly import FieldPriority, eligible, supplement

PRICE_REVIEW = "review:issue:prices"


@dataclass(frozen=True)
class EditionOffer:
    source: PrioritySource
    fields: dict[str, object]
    checked: datetime
    covers: tuple[CatalogCover, ...]
    alternate_upcs: tuple[str, ...] = ()
    unrecognized_cover: str | None = None

    @property
    def codes(self) -> set[EditionCode]:
        return edition_codes(self.fields.get("isbn"), self.fields.get("upc"))

    @property
    def namespace(self) -> IdentityNamespace:
        return IdentityNamespace.LOCG if self.source == "locg" else self.source.identity_namespace

    def ambiguous(self) -> bool:
        if any(("upc", code) in self.codes for code in self.alternate_upcs):
            return True
        return any(self.codes & edition_codes(c.barcode, c.barcode) for c in self.covers)

    def confirmed_for(self, values: MetadataValues, confirmed: set[EditionCode]) -> bool:
        return bool(self.codes & confirmed) and _compatible(values, self)


def provider_offers(
    rows: Sequence[ProviderIssueRead], now: datetime, *, reviewed_gcd: bool
) -> list[EditionOffer]:
    offers = []
    for row in rows:
        edition = row.edition_choices
        if not edition or (reviewed_gcd and row.identity_namespace is IdentityNamespace.GCD):
            # An operator can accept a different GCD printing as an identity only.
            continue
        if row.catalog_upc and row.catalog_upc != exact_cover_code(edition.upc):
            continue
        fields: dict[str, object] = {}
        for key in ("isbn", "upc", "gtin"):
            value = getattr(edition, key)
            if barcode_gtin(key, value):
                fields[key] = value
        if edition.label and row.identity_namespace is IdentityNamespace.GCD:
            fields["variant_name"] = edition.label
        if edition.prices:
            with suppress(ValueError):
                fields["prices"] = parse_cover_prices(edition.prices)
        offers.append(
            EditionOffer(row.source, fields, now, row.alternate_covers, row.alternate_upcs)
        )
    return offers


def _compatible(values: MetadataValues, offer: EditionOffer) -> bool:
    binding, cover = offer.fields.get("edition_format"), offer.fields.get("cover_type")
    if binding or cover:
        facts = publication_choices(
            binding=binding if isinstance(binding, str) else None,
            construction=cover if isinstance(cover, str) else None,
        )
        if any(getattr(values, key) not in (None, choice) for key, choice in facts.items()):
            return False
    gtin = barcode_gtin("gtin", values.gtin or offer.fields.get("gtin"))
    if gtin and (kind := native_kind(gtin)):
        retail = barcode_gtin(kind, getattr(values, kind) or offer.fields.get(kind))
        if retail and gtin.zfill(14) != retail.zfill(14):
            return False
    for field in ("isbn", "upc", "gtin"):
        existing = getattr(values, field)
        incoming = offer.fields.get(field)
        if existing and incoming:
            if barcode_gtin(field, existing) != barcode_gtin(field, incoming):
                return False
            if field == "upc" and exact_cover_code(existing) != exact_cover_code(incoming):
                return False
    for field in ("variant_name", "cover_type", "edition_format", "distributor_sku"):
        old, new = getattr(values, field), offer.fields.get(field)
        if field == "cover_type" and not new:
            new = offer.unrecognized_cover
        if old and new and old != new:
            if field == "cover_type" and isinstance(new, str):
                label = stock_choice(field, old)
                if label and label == stock_choice(field, new):
                    continue
            return False
    return True


def confirmed_edition_codes(
    saved: MetadataValues, offers: Sequence[EditionOffer]
) -> set[EditionCode]:
    """Printing evidence is independent of whether any saved field would change."""
    selected = edition_codes(saved.isbn, saved.upc)
    if not selected and (saved.printing or saved.variant_name or saved.distributor_sku):
        return set()
    witnesses: dict[EditionCode, set[IdentityNamespace]] = defaultdict(set)
    for offer in offers:
        if offer.ambiguous():
            return set()
        for code in offer.codes:
            witnesses[code].add(offer.namespace)
    # Two transports for the same catalog are not independent witnesses.
    if not selected and len({scheme for scheme, _ in witnesses}) != len(witnesses):
        return set()
    return selected or {code for code, sources in witnesses.items() if len(sources) >= 2}


def _price_source(
    saved: tuple[IssuePriceEntry, ...], offers: list[EditionOffer]
) -> tuple[EditionOffer | None, tuple[IssuePriceEntry, ...]]:
    # One field has one origin. Only accept a complete, corroborated price list;
    # never attribute another source's rows to the priority winner.
    markets: dict[tuple[str | None, str | None], Counter[Decimal]] = {}
    candidates = []
    for offer in [None, *offers]:
        raw = offer.fields.get("prices") if offer else saved
        if not isinstance(raw, tuple) or not raw:
            continue
        rows = with_markets(raw, saved)
        amounts: dict[tuple[str | None, str | None], Counter[Decimal]] = defaultdict(Counter)
        for price in rows:
            amounts[price.currency, price.country][Decimal(price.amount)] += 1
        for key, values in amounts.items():
            if markets.setdefault(key, values) != values:
                raise ValueError("Conflicting cover prices")
        candidates.append((offer, rows, len(amounts)))
    for candidate, prices, count in candidates:
        if count == len(markets):
            return candidate, prices
    raise ValueError("No complete cover price list")


def apply_verified_editions(
    snapshot: MetadataSnapshot, offers: list[EditionOffer], policies: Sequence[SourcePolicyRead]
) -> MetadataSnapshot:
    confirmed = confirmed_edition_codes(snapshot.values, offers)
    if not confirmed:
        return snapshot
    priority = FieldPriority(policies)
    priced = []
    for offer in sorted(offers, key=lambda o: priority.rank(o.source, MetadataDomain.CORE)):
        if offer.confirmed_for(snapshot.values, confirmed):
            if offer.fields.get("prices") and eligible(
                snapshot, "prices", policies, source=offer.source
            ):
                priced.append(offer)
            snapshot = supplement(
                snapshot,
                {k: v for k, v in offer.fields.items() if k != "prices"},
                offer.checked,
                policies,
                source=offer.source,
            )
    if priced:
        try:
            winner, rows = _price_source(snapshot.values.prices or (), priced)
        except ValueError:
            return snapshot.model_copy(
                update={"diagnostics": tuple(sorted({*snapshot.diagnostics, PRICE_REVIEW}))}
            )
        if winner:
            snapshot = supplement(
                snapshot, {"prices": rows}, winner.checked, policies, source=winner.source
            )
    return snapshot
