from pullbox.providers.metadata.locg_series_profile import parse_series
from pullbox.services.locg_series_editor import choices


def page(key, name, slug, years, description, rows):
    overview = "".join(
        f'<div class="row"><div>{label}</div><div>{value}</div></div>' for label, value in rows
    )
    return f"""
        <link rel="canonical" href="https://leagueofcomicgeeks.com/comics/series/{key}/{slug}">
        <div class="page-details">
        <div class="header-intro"><a href="/comics/image">Image Comics</a> &middot; {years}</div>
        <h1>{name}</h1></div>
        <div id="series-summary-copy"><p>{description}</p></div>
        <p>Do not use this issue description</p>
        <div id="overview-tab">{overview}</div>
    """.encode()


def test_overview_language_uses_the_same_registry_as_other_series():
    for text, code in (("Bengali", "bn"), ("eng", "en"), ("fr-CA", "fr"), ("en/es", None)):
        raw = page(206998, "Of the Earth", "of-the-earth", "2026", "Home.", [("Language", text)])
        hit = parse_series(raw, 206998, "of-the-earth")
        assert hit and hit.overview and hit.overview.language == code


def test_limited_series_profile_is_not_issue_or_status_data():
    raw = page(
        206998,
        "Of the Earth",
        "of-the-earth",
        "2026",
        "A return.</p><p>Home.",
        [
            ("Type", "Comic Books"),
            ("Format", "Limited Series"),
            ("Language", "English"),
            ("Genres", "Horror"),
            ("Themes", "Monsters"),
            ("Comic Age", "Pixel Age (2020 - Present)"),
        ],
    )
    hit = parse_series(raw, 206998, "of-the-earth")
    assert hit and choices(hit) == {
        "title": "Of the Earth",
        "publisher": "Image Comics",
        "year_start": "2026",
        "description": "A return.\n\nHome.",
        "language": "en",
        "archive_format": "Limited Series",
        "publishing_format": "limited_series",
        "genres": "Horror",
        "keywords": "Monsters\nPixel Age",
    }
    assert not parse_series(raw, 205125, "of-the-earth")
    assert not parse_series(raw, 206998, "wrong-slug")


def test_regular_series_excludes_placeholder_and_deduplicates_age():
    raw = page(
        205125,
        "Red Roots",
        "red-roots",
        "2026 - Present",
        "Red Roots is a comic book series by Image Comics.",
        [
            ("Format", "Regular Series"),
            ("Genres", "Crime, Mystery"),
            ("Language", "English"),
            ("Themes", "Pixel Age, Crime"),
            ("Comic Age", "Pixel Age (2020 - Present)"),
        ],
    )
    hit = parse_series(raw, 205125, "red-roots")
    assert hit and choices(hit) == {
        "title": "Red Roots",
        "publisher": "Image Comics",
        "year_start": "2026",
        "genres": "Crime\nMystery",
        "keywords": "Pixel Age\nCrime",
        "language": "en",
    }


def test_explicit_end_year_and_ambiguous_values():
    raw = page(
        12,
        "A Book",
        "a-book",
        "2022 - 2025",
        "A Book is a comic book series about life.",
        [
            ("Language", "English, French"),
            ("Genres", "Crime"),
            ("Genres", "Mystery"),
            ("Price", "$5.00"),
            ("Pages", "32, 48"),
        ],
    )
    hit = parse_series(raw, 12, "a-book")
    assert hit and choices(hit) == {
        "title": "A Book",
        "publisher": "Image Comics",
        "year_start": "2022",
        "year_end": "2025",
        "description": "A Book is a comic book series about life.",
    }
