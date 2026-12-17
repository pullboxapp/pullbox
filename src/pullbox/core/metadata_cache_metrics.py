"""Process counters: no credentials, search strings or provider responses."""

from collections import Counter

requests: Counter[str] = Counter()
hits: Counter[str] = Counter()
