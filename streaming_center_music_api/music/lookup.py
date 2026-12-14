"""Lookup orchestration: which provider runs, when, and what gets cached."""
import logging
import time
from dataclasses import dataclass, field, replace

from django.conf import settings

from . import cache, matching, providers

logger = logging.getLogger(__name__)

MODE_ARTWORK = "artwork"
MODE_FULL = "full"
MODE_INDEXER = "indexer"
MODES = (MODE_ARTWORK, MODE_FULL, MODE_INDEXER)
INDEXER_RETRY_DELAY = 0.25
INDEXER_RETRY_MIN_REMAINING = 1.0
ARTWORK_PROVIDERS = ("spotify", "apple", "lastfm")

# Leave time to send the response even when Redis is slow.
CACHE_WRITE_RESERVE_SECONDS = 0.15

IMAGE_KEYS = ("small_image", "medium_image", "large_image")
# The fields a stage owns. A forced request that ends in a clean miss for a
# stage clears these from the cache, because the providers confirmed there is
# nothing to serve; a transient miss leaves the old values alone.
STAGE_FIELDS = {
    cache.ARTWORK: IMAGE_KEYS,
    cache.ISRC: ("isrc",),
}
RESPONSE_FIELDS = (
    "source",
    "isrc",
    "small_image",
    "medium_image",
    "large_image",
    "album",
    "track_mbid",
)


def _setting(name, default=None):
    return getattr(settings, name, default)


def _now():
    return time.time()


def _clipart_complete(fields):
    return all(fields.get(key) for key in IMAGE_KEYS)


def _artwork_complete(fields, artist, title):
    """Artwork is done when the images are there and, for a title+artist
    query, the album too: the callers show the album next to the cover."""
    if not _clipart_complete(fields):
        return False
    if artist and title and not fields.get("album"):
        return False
    return True


def _apply(fields, origin, outcome, overwrite=False, artwork_only=False):
    """Merge one provider's fields, filling gaps only unless overwriting."""
    for name, value in outcome.fields.items():
        if artwork_only and name not in IMAGE_KEYS and name != "source":
            continue
        if value is None or value == "" or value == []:
            continue
        if name == "source":
            if not fields.get("source"):
                fields["source"] = value
            continue
        if overwrite or not fields.get(name):
            fields[name] = value
            origin[name] = outcome.provider


def _apple_artwork_stale(state, now):
    if state.provider != "apple" or not state.at:
        return False
    window = int(_setting("MUSIC_API_APPLE_ARTWORK_REFRESH_SECONDS", 24 * 3600))
    return (now - state.at) > window


def _artwork_plan(entry, now):
    """(run the artwork stage, refresh stale Apple artwork)."""
    state = entry.stage(cache.ARTWORK)
    if state.outcome == cache.OUTCOME_TRANSIENT:
        return (now >= state.retry_at), False
    if state.outcome == cache.OUTCOME_NONE:
        return False, False
    if state.outcome == cache.OUTCOME_FOUND:
        return False, _apple_artwork_stale(state, now)
    return True, False


def _isrc_needed(entry, now):
    state = entry.stage(cache.ISRC)
    if state.outcome == cache.OUTCOME_TRANSIENT:
        return now >= state.retry_at
    return not state.done


def _stage_state(fields, origin, attempts, field_name, now, complete=None):
    """Decide the stage outcome from the attempts that were made."""
    if complete is None:
        complete = bool(fields.get(field_name))
    if complete:
        return cache.StageState(
            outcome=cache.OUTCOME_FOUND,
            at=now,
            provider=origin.get(field_name, ""),
        )
    if attempts and all(attempt.ok for attempt in attempts):
        return cache.StageState(outcome=cache.OUTCOME_NONE, at=now)
    return cache.StageState(
        outcome=cache.OUTCOME_TRANSIENT,
        at=now,
        retry_at=now + cache.transient_retry_seconds(),
    )


def _retryable(outcome):
    if outcome.ok or outcome.skipped:
        return False
    if outcome.provider == "musicbrainz" and outcome.status == 503:
        return False
    if outcome.status in (500, 502, 503, 504):
        return True
    return outcome.error.startswith(("TimeoutError:", "ConnectTimeout:",
                                     "ReadTimeout:", "ConnectionError:"))


def _indexer_fields(outcome, artist, title):
    fields = dict(outcome.fields)
    if artist and title:
        codes = {
            code
            for candidate in outcome.candidates
            if matching.acceptable(candidate, artist, title, "", None)
            for code in matching.isrc_codes(candidate)
        }
    else:
        codes = set(matching.isrc_codes(fields))
    fields.pop("isrc", None)
    if len(codes) == 1:
        fields["isrc"] = codes.pop()
    return fields


def _spotify_query(q, artist, title):
    if artist and title:
        return "artist:%s track:%s" % (artist, title)
    return q


@dataclass
class LookupResult:
    entry: cache.Entry
    cached: bool = False
    stages: list = field(default_factory=list)


def run(redis_client, key, q, artist, title, mode, force, deadline):
    """Run the stages the caller's mode needs, within the budget.

    ``fields`` is the response view. On a normal request it starts as the
    cached entry; on ``f=1`` it starts empty, so a forced request can only
    answer with what it found itself. ``fresh`` holds just this request's
    results and is the only thing written to the cache, so a slow request
    cannot overwrite a concurrent refresh with its stale snapshot.
    """
    snapshot = cache.load(redis_client, key)
    entry = cache.Entry() if force else snapshot
    now = _now()

    run_artwork, refresh_apple = _artwork_plan(entry, now)
    artwork_only = mode == MODE_ARTWORK
    need_isrc = not artwork_only and _isrc_needed(entry, now)
    retry_stages = {}

    if not run_artwork and not refresh_apple and not need_isrc:
        return LookupResult(entry=entry, cached=not force)

    fields = {} if force else dict(entry.fields)
    fresh = {}
    origin = {}
    stages = []

    def run_stage(name, call, overwrite=False, retry=False):
        # Recompute the remaining budget before every outbound operation; a
        # stage that cannot start is recorded as skipped, which keeps the
        # lookup eligible instead of caching it as a clean miss.
        if deadline.expired():
            outcome = providers.Outcome(provider=name, skipped=True, error="budget")
        else:
            outcome = call()
        stages.append(outcome)
        if mode == MODE_INDEXER and not retry and _retryable(outcome):
            retry_stages[name] = call
        before = dict(fields)
        result = outcome
        if mode == MODE_INDEXER:
            result = replace(outcome, fields=_indexer_fields(outcome, artist, title))
        _apply(fields, origin, result, overwrite=overwrite, artwork_only=artwork_only)
        # Record only the fields this request actually contributed, using the
        # same gap-filling rules as the response view.
        for name, value in fields.items():
            if before.get(name) != value:
                fresh[name] = value
        return outcome

    if run_artwork or need_isrc:
        run_stage(
            "spotify",
            lambda: providers.spotify_lookup(
                _spotify_query(q, artist, title), deadline
            ),
        )

    apple_needed = bool(artist and title) and (
        refresh_apple
        or (run_artwork and not _clipart_complete(fields))
        or (need_isrc and not fields.get("isrc"))
        or (not artwork_only and not fields.get("album"))
    )
    if apple_needed:
        # A stale Apple entry is the one case where new artwork replaces old.
        run_stage(
            "apple",
            lambda: providers.apple_lookup(artist, title, deadline),
            overwrite=refresh_apple,
        )

    if run_artwork and not _clipart_complete(fields) and artist and title:
        run_stage(
            "lastfm", lambda: providers.lastfm_lookup(artist, title, deadline)
        )

    if need_isrc and not fields.get("isrc") and artist and title:
        run_stage(
            "ifpi", lambda: providers.ifpi_lookup(artist, title, deadline)
        )

    if need_isrc and not fields.get("isrc"):
        run_stage(
            "musicbrainz",
            lambda: providers.musicbrainz_lookup(
                artist, title, q, deadline, redis_client
            ),
        )

    # Give the other providers their first opportunity before retrying one.
    if retry_stages:
        for name, call in retry_stages.items():
            missing_artwork = run_artwork and not _artwork_complete(fields, artist, title)
            missing_isrc = need_isrc and not fields.get("isrc") and name != "lastfm"
            if not (missing_isrc or (missing_artwork and name in ARTWORK_PROVIDERS)):
                continue
            if deadline.remaining() <= INDEXER_RETRY_MIN_REMAINING:
                break
            time.sleep(INDEXER_RETRY_DELAY)
            run_stage(name, call, retry=True)

    latest = {outcome.provider: outcome for outcome in stages}
    now = _now()
    updates = {}
    if run_artwork or refresh_apple:
        artwork_attempts = [
            outcome
            for outcome in latest.values()
            if outcome.provider in ARTWORK_PROVIDERS
        ]
        if run_artwork:
            complete = (_clipart_complete(fields) if artwork_only
                        else _artwork_complete(fields, artist, title))
        else:
            # A refresh only counts when Apple actually supplied new artwork;
            # otherwise the stage is retried after the transient interval.
            complete = origin.get("small_image") == "apple"
        updates[cache.ARTWORK] = _stage_state(
            fields, origin, artwork_attempts, "small_image", now, complete=complete
        )
    if need_isrc:
        isrc_attempts = [
            outcome
            for outcome in latest.values()
            if outcome.provider != "lastfm"
        ]
        updates[cache.ISRC] = _stage_state(
            fields, origin, isrc_attempts, "isrc", now
        )

    # A forced clean miss is evidence that the stage has nothing to serve, so
    # clear the fields it owns. A transient miss keeps whatever is cached, and
    # a field this request just found is never removed (an artwork stage that
    # found images but no album still ends as a miss).
    clear = set()
    if force:
        for name, state in updates.items():
            if state.outcome == cache.OUTCOME_NONE:
                clear.update(STAGE_FIELDS.get(name, ()))
        clear.difference_update(fresh)

    merged = cache.Entry(
        fields=fields,
        state=dict(entry.state, **updates),
        meta=dict(entry.meta, q=q, a=artist, t=title),
    )
    # The response is due: do not spend the remaining time on a cache write.
    saved = None
    if (not force or snapshot.version is not None) and (
        deadline.remaining() > CACHE_WRITE_RESERVE_SECONDS
    ):
        saved = cache.update(
            redis_client,
            key,
            fields=fresh,
            stages=updates,
            meta={"q": q, "a": artist, "t": title},
            clear=clear,
            expected_version=snapshot.version if force else None,
        )
    # A forced request must answer with its own results, never the merged
    # entry that still contains the old cache.
    result_entry = merged if (force or saved is None) else saved
    return LookupResult(entry=result_entry, cached=False, stages=stages)


def response_payload(entry, q, artist, title, key, cached, mode):
    payload = {
        name: entry.fields[name]
        for name in (IMAGE_KEYS if mode == MODE_ARTWORK else RESPONSE_FIELDS)
        if entry.fields.get(name)
    }
    payload.update({"q": q, "a": artist, "t": title, "cached": cached, "key": key})
    return payload
