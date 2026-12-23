"""Publication schedules printed in an issue's indicia, never inferred from a run."""

# Match the whole label only. A count per year does not establish a cadence,
# and terms such as "bimonthly" and "biweekly" have two different meanings.
_SCHEDULES = {
    "Daily": ("every day", "once a day"),
    "Twice a week": ("twice weekly", "twice per week", "semiweekly", "semi-weekly"),
    "Weekly": ("every week", "once a week", "once per week"),
    "Every two weeks": ("every 2 weeks", "every other week", "fortnightly"),
    "Twice a month": ("twice monthly", "twice per month", "semimonthly", "semi-monthly"),
    "Monthly": ("every month", "once a month", "once per month"),
    "Every other month": ("every two months", "every 2 months"),
    "Quarterly": ("every three months", "every 3 months", "once a quarter"),
    "Twice a year": ("twice yearly", "twice per year", "semiannual", "semi-annual"),
    "Annual": ("annually", "yearly", "once a year", "once per year", "every year"),
    "Irregular": ("irregularly",),
    "One-shot": ("one shot",),
}
FREQUENCY_OPTIONS = tuple(_SCHEDULES)
_ALIASES = {
    name.casefold(): schedule
    for schedule, aliases in _SCHEDULES.items()
    for name in (schedule, *aliases)
}


def normalize_frequency(text: str) -> str:
    """Preserve exceptions, ambiguous wording and non-English descriptions verbatim."""
    if len(text) > 255 or not text.isprintable():
        return text
    return _ALIASES.get(" ".join(text.casefold().split()), text)
