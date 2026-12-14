"""Redis cache for track lookups.

One key per normalised query holds the useful fields (artwork, album, ISRC)
plus per-stage lookup state. Fields are merged, never replaced, so a racing
artwork lookup and a full lookup cannot erase each other's work. The merge is
committed atomically against the version read from Redis.

Stage outcomes:

* ``found``     - the stage produced something;
* ``none``      - every provider required for that stage answered and found
                  nothing, so a negative result may be recorded;
* ``transient`` - a provider timed out, errored, was rate-limited or the budget
                  ran out; the stage stays eligible after ``retry_at``.

A legacy entry (written before this module existed) has no state. Its content
is interpreted conservatively: artwork or an ISRC in the entry means that stage
was done; anything else is unknown, so the next lookup still runs. Legacy empty
entries are unknown rather than negative.
"""
import json
import logging
import uuid

from django.conf import settings

logger = logging.getLogger(__name__)

ARTWORK = "artwork"
ISRC = "isrc"
STAGES = (ARTWORK, ISRC)

OUTCOME_FOUND = "found"
OUTCOME_NONE = "none"
OUTCOME_TRANSIENT = "transient"

STATE_KEY = "_state"
META_KEY = "_meta"
REVISION_KEY = "_revision"
COMPARE_AND_SET = """
local current = redis.call('GET', KEYS[1]) or ''
if current ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""


def _setting(name, default=None):
    return getattr(settings, name, default)


def positive_ttl():
    return int(_setting("TRACK_INFO_EXPIRE_SECONDS", 7 * 24 * 3600))


def negative_ttl():
    return int(_setting("NOT_FOUND_INFO_EXPIRE_SECONDS", 24 * 3600))


def transient_retry_seconds():
    return int(_setting("MUSIC_API_TRANSIENT_RETRY_SECONDS", 60))


class StageState:
    __slots__ = ("outcome", "at", "retry_at", "provider")

    def __init__(self, outcome="", at=0.0, retry_at=0.0, provider=""):
        self.outcome = outcome
        self.at = at
        self.retry_at = retry_at
        self.provider = provider

    @property
    def done(self):
        return self.outcome in (OUTCOME_FOUND, OUTCOME_NONE)

    def to_dict(self):
        return {
            "outcome": self.outcome,
            "at": self.at,
            "retry_at": self.retry_at,
            "provider": self.provider,
        }

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict):
            return cls()
        return cls(
            outcome=value.get("outcome") or "",
            at=float(value.get("at") or 0.0),
            retry_at=float(value.get("retry_at") or 0.0),
            provider=value.get("provider") or "",
        )


class Entry:
    def __init__(self, fields=None, state=None, meta=None, version=None):
        self.fields = dict(fields or {})
        self.state = dict(state or {})
        self.meta = dict(meta or {})
        self.version = version

    def stage(self, name):
        value = self.state.get(name)
        if value is None:
            value = StageState()
            self.state[name] = value
        return value

    def has_isrc(self):
        return bool(self.fields.get("isrc"))

    def has_artwork(self):
        return all(
            self.fields.get(key)
            for key in ("small_image", "medium_image", "large_image")
        )

    def artwork_provider(self):
        return self.stage(ARTWORK).provider

    def usable(self):
        return bool(
            self.fields.get("isrc")
            or self.fields.get("small_image")
            or self.fields.get("album")
        )

    def to_dict(self):
        payload = dict(self.fields)
        payload[STATE_KEY] = {
            name: state.to_dict() for name, state in self.state.items()
        }
        if self.meta:
            payload[META_KEY] = dict(self.meta)
        return payload


def _legacy_state(fields):
    """Interpret an entry written before stage state existed."""
    state = {}
    if fields.get("small_image") or fields.get("medium_image") or fields.get(
        "large_image"
    ):
        state[ARTWORK] = StageState(outcome=OUTCOME_FOUND)
    if fields.get("isrc"):
        state[ISRC] = StageState(outcome=OUTCOME_FOUND)
    return state


def load(redis_client, key):
    try:
        raw = redis_client.get(key)
    except Exception as exc:  # noqa: BLE001 - cache is optional
        logger.warning("music cache: read failed for %s: %s", key, exc)
        return Entry()
    return _decode_entry(key, raw)


def _decode_entry(key, raw):
    if not raw:
        return Entry(version="")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("music cache: unreadable entry for %s", key)
        return Entry(version=raw)
    if not isinstance(data, dict):
        return Entry(version=raw)

    data.pop(REVISION_KEY, None)
    state = data.pop(STATE_KEY, None)
    meta = data.pop(META_KEY, None)
    if isinstance(state, dict):
        parsed = {
            name: StageState.from_dict(value) for name, value in state.items()
        }
    else:
        parsed = _legacy_state(data)
    entry = Entry(
        fields=data,
        state=parsed,
        meta=meta if isinstance(meta, dict) else {},
        version=raw,
    )
    return entry


def _merge_fields(current, updates):
    merged = dict(current)
    for name, value in updates.items():
        if value is None or value == "" or value == []:
            continue
        merged[name] = value
    return merged


def update(redis_client, key, fields=None, stages=None, meta=None, ttl=None,
           clear=(), expected_version=None):
    """Merge a lookup result only if the cache snapshot is still current."""
    for _ in range(3):
        try:
            raw = redis_client.get(key) or ""
            if expected_version is not None and raw != expected_version:
                return None

            entry = _decode_entry(key, raw)
            entry.fields = _merge_fields(entry.fields, fields or {})
            for name in clear:
                entry.fields.pop(name, None)
            entry.meta.update(meta or {})
            entry.state.update(stages or {})

            expiry = ttl
            if expiry is None:
                expiry = positive_ttl() if entry.usable() else negative_ttl()
                if any(
                    state.outcome == OUTCOME_TRANSIENT
                    for state in entry.state.values()
                ):
                    expiry = max(expiry, transient_retry_seconds())

            payload = entry.to_dict()
            payload[REVISION_KEY] = uuid.uuid4().hex
            encoded = json.dumps(payload)
            if redis_client.eval(COMPARE_AND_SET, 1, key, raw, encoded, expiry):
                entry.version = encoded
                return entry
        except Exception as exc:  # noqa: BLE001 - cache is optional
            logger.warning("music cache: write failed for %s: %s", key, exc)
            return None
    return None
