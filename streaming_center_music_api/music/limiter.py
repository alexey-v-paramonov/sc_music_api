"""Shared MusicBrainz rate limit and cooldown.

MusicBrainz throttles per application and per source IP and reports all of it
as HTTP 503. Every MusicBrainz call, from the public endpoint and from the
ISRC backfill, passes through this gate, so API workers sharing one outbound
address cannot exceed one start per second.

The gate is a Redis key with a one-second lifetime (SET NX PX), which makes it
atomic across processes. A 429 or 503 sets a second key that suppresses further
calls until it expires; Retry-After is honoured when the server sends it.
"""
import logging
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

from django.conf import settings

logger = logging.getLogger(__name__)

GATE_KEY = "music:mb:gate"
COOLDOWN_KEY = "music:mb:cooldown"
GATE_MS = 1000
DEFAULT_COOLDOWN_SECONDS = 60
MAX_COOLDOWN_SECONDS = 3600
POLL_SECONDS = 0.05


def _retry_after_seconds(value):
    if not value:
        return None
    try:
        seconds = int(str(value).strip())
    except (TypeError, ValueError):
        try:
            moment = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        seconds = int((moment - datetime.now(timezone.utc)).total_seconds())
    if seconds <= 0:
        return None
    return min(seconds, MAX_COOLDOWN_SECONDS)


def acquire(redis_client, deadline):
    """True when this caller may start one MusicBrainz request now.

    A cooldown is also held on the gate itself (see :func:`penalize`), so a
    caller waiting for the gate cannot slip a request in after another worker
    received a 503. The cooldown key is still checked on every attempt so an
    existing key is honoured too.
    """
    try:
        while True:
            if redis_client.exists(COOLDOWN_KEY):
                return False
            if redis_client.set(GATE_KEY, "1", nx=True, px=GATE_MS):
                return True
            # Another worker started a request less than a second ago (or the
            # gate is held for a cooldown). Wait only while the request still
            # has budget for the call itself.
            if deadline.remaining() <= POLL_SECONDS * 2:
                return False
            time.sleep(POLL_SECONDS)
    except Exception as exc:  # noqa: BLE001 - Redis is optional for callers
        # Without Redis the shared gate cannot be enforced. Skip this optional
        # provider rather than removing the rate limit during the outage.
        logger.warning("music limiter: gate unavailable, skipping: %s", exc)
        return False


def penalize(redis_client, retry_after=None):
    """Suppress MusicBrainz calls after a 429/503.

    The cooldown is written to both keys: ``COOLDOWN_KEY`` reports the state,
    and ``GATE_KEY`` is held for the same time so the check-and-acquire in
    :func:`acquire` is a single atomic ``SET NX`` for callers that are already
    waiting. Returns the number of seconds the cooldown was set for.
    """
    seconds = _retry_after_seconds(retry_after) or int(
        getattr(
            settings,
            "MUSIC_API_MUSICBRAINZ_COOLDOWN_SECONDS",
            DEFAULT_COOLDOWN_SECONDS,
        )
    )
    try:
        redis_client.set(COOLDOWN_KEY, "1", ex=seconds)
        redis_client.set(GATE_KEY, "1", px=seconds * 1000)
    except Exception as exc:  # noqa: BLE001 - Redis is optional for callers
        logger.warning("music limiter: could not set cooldown: %s", exc)
    logger.info("music limiter: MusicBrainz cooldown for %ss", seconds)
    return seconds
