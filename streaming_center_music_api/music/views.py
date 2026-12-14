import hashlib
import json
import logging
import string

import redis
from django.conf import settings
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from . import cache, lookup
from .budget import Deadline

logger = logging.getLogger(__name__)

REDIS_SOCKET_TIMEOUT = 0.05
REDIS_OPERATION_BUDGET = 2 * REDIS_SOCKET_TIMEOUT + 0.05


class BudgetedRedis(redis.Redis):
    """Start a Redis operation only if its socket timeouts fit the budget."""

    def __init__(self, deadline):
        super().__init__(
            host="localhost",
            port=6379,
            db=0,
            decode_responses=True,
            socket_timeout=REDIS_SOCKET_TIMEOUT,
            socket_connect_timeout=REDIS_SOCKET_TIMEOUT,
            retry_on_timeout=False,
        )
        self.deadline = deadline

    def execute_command(self, *args, **kwargs):
        if self.deadline.remaining() <= REDIS_OPERATION_BUDGET:
            raise TimeoutError("lookup budget exhausted for Redis")
        return super().execute_command(*args, **kwargs)


def redis_client(deadline):
    return BudgetedRedis(deadline)


def _budget(mode):
    if mode == lookup.MODE_ARTWORK:
        seconds = getattr(settings, "MUSIC_API_ARTWORK_BUDGET_SECONDS", 1.5)
    elif mode == lookup.MODE_INDEXER:
        seconds = getattr(settings, "MUSIC_API_INDEXER_BUDGET_SECONDS", 27.0)
    else:
        seconds = getattr(settings, "MUSIC_API_FULL_BUDGET_SECONDS", 5.0)
    return Deadline(seconds)


def _normalize_key(value):
    return (
        value.translate(str.maketrans("", "", string.punctuation))
        .replace(" ", "")
        .lower()
    )


def _counter_name(provider):
    """Keep the counter names the existing dashboards already read."""
    if provider == "ifpi":
        return "soundexchange"
    return provider


def _stage_counters(stages):
    """Counter names for the provider calls one request made.

    A skipped provider (budget, cooldown, no credentials) did not make a call,
    so it is counted separately instead of inflating ``requests``/``errors``.
    """
    names = []
    for outcome in stages:
        name = _counter_name(outcome.provider)
        if outcome.skipped:
            names.append("stats_%s_skipped" % name)
            continue
        names.append("stats_%s_requests" % name)
        if outcome.fields:
            names.append("stats_%s_found" % name)
        if not outcome.ok:
            names.append("stats_%s_errors" % name)
    return names


def _record_counters(client, names, deadline):
    """Batch best-effort counters while there is time for Redis."""
    if deadline.remaining() <= REDIS_OPERATION_BUDGET:
        return
    try:
        pipe = client.pipeline()
        for name in names:
            pipe.incr(name)
        if deadline.remaining() > REDIS_OPERATION_BUDGET:
            pipe.execute()
    except Exception as exc:  # noqa: BLE001 - counters must never break a lookup
        logger.warning("music stats: batch increment failed: %s", exc)


class MusicAPI(APIView):

    authentication_classes = ()
    permission_classes = ()

    def get(self, request):
        q = request.query_params.get("q", "").strip()
        title = request.query_params.get("t", "").strip()
        artist = request.query_params.get("a", "").strip()
        force_search = request.query_params.get("f", "").strip() == "1"
        mode = request.query_params.get("mode", "").strip() or lookup.MODE_FULL

        if mode not in lookup.MODES:
            return Response(
                {"detail": "unknown mode %r" % mode},
                status=status.HTTP_400_BAD_REQUEST,
            )

        do_q = q and len(q) > 5
        if do_q and q.find(" - ") > 0:
            artist, title = (q.split(" - ")[0], " - ".join(q.split(" - ")[1:]))

        do_title_artist = bool(title and artist)

        if not (do_q or do_title_artist):
            return Response(status=status.HTTP_400_BAD_REQUEST)

        if do_title_artist and artist.lower().strip() in getattr(
            settings, "ARTIST_BLACKLIST", []
        ):
            return Response(status=status.HTTP_400_BAD_REQUEST)

        if mode == lookup.MODE_INDEXER:
            metadata = (artist.casefold(), title.casefold()) if do_title_artist else (q.casefold(),)
            digest = hashlib.sha256(json.dumps(metadata).encode()).hexdigest()
            key = "music:indexer:" + digest
        else:
            key = _normalize_key(q if do_q else "%s - %s" % (artist, title))
        deadline = _budget(mode)
        client = redis_client(deadline)

        try:
            result = lookup.run(
                client,
                key,
                q=q,
                artist=artist,
                title=title,
                mode=mode,
                force=force_search,
                deadline=deadline,
            )
        except Exception:  # noqa: BLE001 - never fail a lookup on cache trouble
            logger.exception("music lookup failed; answering without the cache")
            result = lookup.LookupResult(entry=cache.Entry(), cached=False)

        payload = lookup.response_payload(
            result.entry, q, artist, title, key, result.cached, mode
        )
        artwork = all(payload.get(name) for name in lookup.IMAGE_KEYS)

        names = ["stats_total_requests"]
        if result.cached:
            names.append("stats_cached_responses")
        names.extend(_stage_counters(result.stages))
        counter = {
            lookup.MODE_ARTWORK: "stats_artwork_mode_requests",
            lookup.MODE_FULL: "stats_full_requests",
            lookup.MODE_INDEXER: "stats_indexer_requests",
        }
        names.append(counter[mode])
        if artwork:
            names.append("stats_artwork_usable")
        # The answer is already built; do not spend its last milliseconds on
        # best-effort counters.
        _record_counters(client, names, deadline)
        logger.info(
            "music lookup mode=%s cached=%s artwork=%s album=%s isrc=%s elapsed_ms=%d key=%s",
            mode,
            result.cached,
            artwork,
            bool(payload.get("album")),
            bool(payload.get("isrc")),
            deadline.elapsed_ms(),
            key,
        )
        return Response(payload)
