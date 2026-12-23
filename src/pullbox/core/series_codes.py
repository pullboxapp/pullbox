"""Code fields that share editor, refresh and series.json equivalence rules."""

from pullbox.core.countries import country_code
from pullbox.core.languages import language_code

SERIES_CODES = {"language": language_code, "country": country_code}
