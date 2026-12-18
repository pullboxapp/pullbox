from pullbox.core.metadata_identity import MetadataSource
from pullbox.providers.base import IssueMetadata
from pullbox.providers.metadata import comicvine_normalization, metron_normalization


def test_metron_listings_do_not_promote_a_variant_price_or_image():
    image = "https://static.metron.cloud/media/variant/b.jpg"
    detail = metron_normalization.issue(
        {
            "id": 11,
            "series": {"id": 42},
            "number": "1",
            "variants": [
                {"name": "Cover B", "price": "5.99", "sku": "ABC", "upc": "1234", "image": image},
                {"name": "Cover C", "image": image + "?secret=do-not-store"},
                {"image": "https://example.org/other"},
                None,
            ],
        }
    )
    first, second = detail.alternate_covers
    assert first.external_id is None and first.image_url == image
    assert (first.price, first.sku, first.barcode) == ("5.99", "ABC", "1234")
    assert second.image_url is None and detail.image_url is None
    assert "ABC" not in detail.model_dump_json()


def test_associated_artwork_is_not_claimed_as_an_edition():
    image = "https://comicvine.gamespot.com/a.jpg"
    item = IssueMetadata(
        "23",
        "12",
        1,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        issue_number_text="1",
        associated_images=[
            ("Example", image),
            ("Invalid", image + "?private"),
            ("Untrusted", "https://example.org/other"),
        ],
    )
    row = comicvine_normalization.issue(MetadataSource.COMICVINE_API, item)
    (art,) = row.alternate_covers
    assert art.category == "artwork" and art.image_url == image
    assert art.external_id is None
