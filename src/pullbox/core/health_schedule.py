"""One cadence policy for provider probes, separate from local Health reviews."""

from collections.abc import Mapping

DEFAULT_KEY = "health_metadata_interval_hours"
PROVIDERS = {
    "comicvine_api": ("comicvine", "Comic Vine API"),
    "metron_api": ("metron", "Metron"),
    "gcd_api_v2": ("gcd_api", "GCD API"),
    "locg": ("locg", "LOCG metadata"),
    "locg_artwork": ("locg_artwork", "LOCG artwork"),
}
LIVE_TASKS = {f"run_{name}_health_check": key for key, (name, _) in PROVIDERS.items()}
INTERVAL_KEYS = {key: f"health_{name}_interval_hours" for key, (name, _) in PROVIDERS.items()}
SCHEDULE_KEYS = (DEFAULT_KEY, *INTERVAL_KEYS.values())


def hours_by_task(values: Mapping[str, str], *, comicvine: int = 8) -> dict[str, int]:
    def hours(key: str, default: int) -> int:
        try:
            value = int(values.get(key, ""))
        except ValueError:
            return default
        return value if 1 <= value <= 168 else default

    shared = hours(DEFAULT_KEY, 8)
    return {
        task: hours(
            INTERVAL_KEYS[key], comicvine if key == "comicvine_api" and comicvine != 8 else shared
        )
        for task, key in LIVE_TASKS.items()
    }
