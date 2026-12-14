"""Provider adapters for the music lookup.

Every adapter:

* makes ONE attempt (no retry loops, no sleeps between attempts),
* sets an explicit connect and read timeout, capped by the request budget,
* catches its own transport and payload errors, and
* returns an :class:`Outcome` with only its own data.

The adapters never share a response object, so a failure in one provider cannot
be mistaken for an answer from another.
"""
import logging
import re
import time
from dataclasses import dataclass, field

import jwt
import requests
from django.conf import settings

from . import limiter, matching

logger = logging.getLogger(__name__)

# MusicBrainz search syntax, from musicbrainzngs.musicbrainz.LUCENE_SPECIAL.
LUCENE_SPECIAL = r'([+\-&|!(){}\[\]\^"~*?:\\\/])'

MUSICBRAINZ_URL = "https://musicbrainz.org/ws/2/recording"
LASTFM_URL = "https://ws.audioscrobbler.com/2.0/"
IFPI_SEARCH_PAGE = "https://isrcsearch.ifpi.org/#!/search"
IFPI_SEARCH_API = "https://isrcsearch.ifpi.org/api/v1/search"
APPLE_SEARCH_URL = "https://api.music.apple.com/v1/catalog/{storefront}/search"

# Left in the budget for reading the answer, merging the cache and writing the
# response, so the last outbound call cannot consume the whole budget.
RESPONSE_RESERVE_SECONDS = 0.15
CONNECT_TIMEOUT_SECONDS = 1.0


@dataclass
class Outcome:
    provider: str
    ok: bool = False
    status: int = None
    error: str = ""
    elapsed_ms: int = 0
    fields: dict = field(default_factory=dict)
    candidates: list = field(default_factory=list)
    # Not attempted: out of budget, no credentials, or a shared cooldown.
    skipped: bool = False


def _finish(outcome, started):
    outcome.elapsed_ms = int((time.monotonic() - started) * 1000)
    level = logging.INFO if outcome.ok else logging.WARNING
    logger.log(
        level,
        "music provider=%s outcome=%s status=%s elapsed_ms=%d error=%s",
        outcome.provider,
        "ok" if outcome.ok else ("skipped" if outcome.skipped else "error"),
        outcome.status,
        outcome.elapsed_ms,
        outcome.error,
    )
    return outcome


def _setting(name, default=None):
    return getattr(settings, name, default)


def _timeout(deadline, default_seconds):
    """(connect, read) timeout for one call, or None when out of budget.

    ``requests`` applies the connect and read timeouts separately, so a tuple
    of ``(left, left)`` could spend twice the remaining budget. The two phases
    are budgeted together: their sum never exceeds what is left.
    """
    left = deadline.cap(default_seconds, reserve=RESPONSE_RESERVE_SECONDS)
    if left <= 0:
        return None
    connect = min(CONNECT_TIMEOUT_SECONDS, left / 2.0)
    read = left - connect
    if read <= 0:
        return None
    return (connect, read)


def _describe(exc):
    return "%s: %s" % (type(exc).__name__, exc)


def _http_status(exc):
    status = getattr(exc, "http_status", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    return status


def _join_credit(credits):
    return "".join(
        (credit.get("name") or "") + (credit.get("joinphrase") or "")
        for credit in credits or []
    )


# Spotify ---------------------------------------------------------------------


def spotify_lookup(query, deadline, limit=5):
    out = Outcome("spotify")
    started = time.monotonic()
    token_timeout = _timeout(
        deadline, _setting("MUSIC_API_SPOTIFY_TOKEN_TIMEOUT_SECONDS", 2.0)
    )
    if token_timeout is None:
        out.skipped = True
        out.error = "budget"
        return _finish(out, started)

    # Imported lazily so a broken/absent spotipy install cannot stop the
    # service from serving the other providers.
    from spotipy import Spotify
    from spotipy.cache_handler import CacheFileHandler
    from spotipy.oauth2 import SpotifyClientCredentials

    try:
        credentials = SpotifyClientCredentials(
            _setting("SPOTIFY_CLIENT_ID"),
            _setting("SPOTIFY_CLIENT_SECRET"),
            cache_handler=CacheFileHandler(cache_path="/tmp/spotify_token"),
            # The token POST is a separate request and needs its own timeout:
            # without it spotipy sends timeout=None and can block forever.
            requests_timeout=token_timeout,
        )
        # Fetch the token first, then size the search by what is left of the
        # budget. A cached token costs nothing here.
        token = credentials.get_access_token(as_dict=False)
        search_timeout = _timeout(
            deadline, _setting("MUSIC_API_SPOTIFY_TIMEOUT_SECONDS", 2.0)
        )
        if search_timeout is None:
            out.skipped = True
            out.error = "budget"
            return _finish(out, started)
        spotify = Spotify(
            auth=token,
            requests_timeout=search_timeout,
            # One attempt: the caller has a 1.5 s budget and cannot use a retry.
            retries=0,
            status_retries=0,
        )
        results = spotify.search(q=query, limit=limit, type="track")
    except Exception as exc:  # noqa: BLE001 - provider boundary
        out.status = _http_status(exc)
        out.error = _describe(exc)
        return _finish(out, started)

    out.ok = True
    items = ((results or {}).get("tracks") or {}).get("items") or []
    for position, track in enumerate(items):
        album = track.get("album") or {}
        images = album.get("images") or []
        isrc = (track.get("external_ids") or {}).get("isrc")
        candidate = {
            "provider": "spotify",
            "isrcs": [isrc] if isrc else [],
            "artist": _join_credit(
                [{"name": artist.get("name")} for artist in track.get("artists") or []]
            ),
            "title": track.get("name") or "",
            "album": album.get("name") or "",
            "duration_ms": track.get("duration_ms"),
            "score": None,
            "recording_id": track.get("id"),
        }
        out.candidates.append(candidate)
        if position == 0:
            # Same fields, same order, as the original implementation.
            out.fields["source"] = "spotify"
            if isrc:
                out.fields["isrc"] = isrc
            if len(images) >= 3:
                out.fields["small_image"] = images[-1]["url"]
                out.fields["medium_image"] = images[-2]["url"]
                out.fields["large_image"] = images[-3]["url"]
            if album.get("name"):
                out.fields["album"] = album["name"]
    return _finish(out, started)


# Apple -----------------------------------------------------------------------


def _apple_token():
    now = int(time.time())
    token = jwt.encode(
        {
            "iss": _setting("APPLE_TEAM_ID"),
            "iat": now,
            "exp": now + 12 * 3600,
        },
        _setting("APPLE_SECRET_KEY"),
        algorithm="ES256",
        headers={"alg": "ES256", "kid": _setting("APPLE_KEY_ID")},
    )
    if isinstance(token, bytes):  # PyJWT 1.x
        token = token.decode()
    return token


def apple_lookup(artist, title, deadline, limit=5):
    out = Outcome("apple")
    started = time.monotonic()
    if not (artist and title):
        # Apple is only asked for an artist/title pair; a free-form query is
        # not something its catalogue search answers reliably.
        out.skipped = True
        out.error = "no artist/title"
        return _finish(out, started)
    timeout = _timeout(deadline, _setting("MUSIC_API_APPLE_TIMEOUT_SECONDS", 5.0))
    if timeout is None:
        out.skipped = True
        out.error = "budget"
        return _finish(out, started)
    try:
        token = _apple_token()
        response = requests.get(
            APPLE_SEARCH_URL.format(
                storefront=_setting("MUSIC_API_APPLE_STOREFRONT", "us")
            ),
            params={
                "term": "%s - %s" % (artist, title),
                "types": "songs",
                "limit": limit,
            },
            headers={"Authorization": "Bearer %s" % token},
            timeout=timeout,
        )
        out.status = response.status_code
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 - provider boundary
        out.status = out.status or _http_status(exc)
        out.error = _describe(exc)
        return _finish(out, started)

    out.ok = True
    songs = (((payload or {}).get("results") or {}).get("songs") or {}).get("data") or []
    chosen = None
    for song in songs:
        attributes = song.get("attributes") or {}
        isrc = attributes.get("isrc")
        found_artist = attributes.get("artistName") or ""
        out.candidates.append(
            {
                "provider": "apple",
                "isrcs": [isrc] if isrc else [],
                "artist": found_artist,
                "title": attributes.get("name") or "",
                "album": attributes.get("albumName") or "",
                "duration_ms": attributes.get("durationInMillis"),
                "score": None,
                "recording_id": song.get("id"),
            }
        )
        # Apple's catalogue search happily returns a different artist's song;
        # only a close artist match may contribute fields.
        if chosen is None and (
            matching.similar(found_artist, artist) > matching.MATCH_RATIO
        ):
            chosen = attributes
    if chosen is not None:
        artwork = chosen.get("artwork") or {}
        if chosen.get("albumName"):
            out.fields["album"] = chosen["albumName"]
        if chosen.get("isrc"):
            out.fields["isrc"] = chosen["isrc"]
        if artwork.get("url"):
            out.fields["small_image"] = artwork["url"].format(w=150, h=150)
            out.fields["medium_image"] = artwork["url"].format(w=500, h=500)
            out.fields["large_image"] = artwork["url"].format(w=1200, h=1200)
    return _finish(out, started)


# Last.fm ---------------------------------------------------------------------


def lastfm_lookup(artist, title, deadline):
    out = Outcome("lastfm")
    started = time.monotonic()
    timeout = _timeout(deadline, _setting("MUSIC_API_LASTFM_TIMEOUT_SECONDS", 2.0))
    if timeout is None:
        out.skipped = True
        out.error = "budget"
        return _finish(out, started)
    try:
        response = requests.get(
            LASTFM_URL,
            params={
                "artist": artist,
                "track": title,
                "method": "track.getInfo",
                "api_key": _setting("LASTFM_API_KEY"),
                "format": "json",
            },
            timeout=timeout,
        )
        out.status = response.status_code
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 - provider boundary
        out.status = out.status or _http_status(exc)
        out.error = _describe(exc)
        return _finish(out, started)

    out.ok = True
    track = (payload or {}).get("track") or {}
    if track.get("mbid"):
        out.fields["track_mbid"] = track["mbid"]
    album = track.get("album") or {}
    if album.get("title"):
        out.fields["album"] = album["title"]
    images = album.get("image") or []
    if len(images) > 2:
        urls = [image.get("#text") or "" for image in images]
        if all(urls[-3:]):
            out.fields["small_image"] = urls[-3]
            out.fields["medium_image"] = urls[-2]
            out.fields["large_image"] = urls[-1]
            out.fields["source"] = "lastfm"
    return _finish(out, started)


# SoundExchange / IFPI --------------------------------------------------------


def ifpi_lookup(artist, title, deadline):
    out = Outcome("ifpi")
    started = time.monotonic()
    timeout = _timeout(deadline, _setting("MUSIC_API_IFPI_TIMEOUT_SECONDS", 2.0))
    if timeout is None:
        out.skipped = True
        out.error = "budget"
        return _finish(out, started)

    session = requests.session()
    try:
        page = session.get(IFPI_SEARCH_PAGE, timeout=timeout)
        out.status = page.status_code
        page.raise_for_status()
        token = session.cookies.get("csrftoken")
        if not token:
            out.error = "no csrftoken cookie"
            return _finish(out, started)
        # Recompute the budget: the GET above may have used most of it.
        timeout = _timeout(deadline, _setting("MUSIC_API_IFPI_TIMEOUT_SECONDS", 2.0))
        if timeout is None:
            out.skipped = True
            out.error = "budget"
            return _finish(out, started)
        response = session.post(
            IFPI_SEARCH_API,
            json={
                "number": 1,
                "searchFields": {"artistName": artist, "trackTitle": title},
                "showReleases": 0,
                "start": 0,
            },
            headers={"x-csrftoken": token, "referer": "https://isrcsearch.ifpi.org/"},
            timeout=timeout,
        )
        out.status = response.status_code
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 - provider boundary
        out.status = out.status or _http_status(exc)
        out.error = _describe(exc)
        return _finish(out, started)

    out.ok = True
    for document in (payload or {}).get("displayDocs") or []:
        isrc = document.get("isrcCode")
        if not isrc:
            continue
        out.candidates.append(
            {
                "provider": "ifpi",
                "isrcs": [isrc],
                "artist": document.get("artistName") or "",
                "title": document.get("trackTitle") or "",
                "album": "",
                "duration_ms": None,
                "score": None,
                "recording_id": None,
            }
        )
    if out.candidates:
        out.fields["isrc"] = out.candidates[0]["isrcs"][0]
    return _finish(out, started)


# MusicBrainz -----------------------------------------------------------------


def lucene_escape(value):
    return re.sub(LUCENE_SPECIAL, r"\\\1", value or "")


def musicbrainz_query(artist, title, query):
    """The same query the musicbrainzngs strict search built.

    With artist and title the values are escaped and quoted; a free-form `q` is
    passed through because it is already Lucene syntax (`recording: ...`).
    """
    if artist and title:
        return 'artist:"%s" AND recording:"%s"' % (
            lucene_escape(artist),
            lucene_escape(title),
        )
    return query


def _musicbrainz_user_agent():
    agent = _setting("MUSICBRAINZ_AGENT", "streaming-center-music-api")
    url = _setting("MUSICBRAINZ_AGENT_URL")
    if url:
        return "%s/0.1 (%s)" % (agent, url)
    return "%s/0.1" % agent


def musicbrainz_lookup(artist, title, query, deadline, redis_client):
    out = Outcome("musicbrainz")
    started = time.monotonic()
    if deadline.expired():
        # Do not take the shared gate for a call that cannot start.
        out.skipped = True
        out.error = "budget"
        return _finish(out, started)
    if not limiter.acquire(redis_client, deadline):
        out.skipped = True
        out.error = "cooldown or rate limit"
        return _finish(out, started)
    timeout = _timeout(deadline, _setting("MUSIC_API_MUSICBRAINZ_TIMEOUT_SECONDS", 2.0))
    if timeout is None:
        out.skipped = True
        out.error = "budget"
        return _finish(out, started)
    try:
        response = requests.get(
            MUSICBRAINZ_URL,
            params={
                "query": musicbrainz_query(artist, title, query),
                "fmt": "json",
                "limit": 5,
            },
            headers={"User-Agent": _musicbrainz_user_agent()},
            timeout=timeout,
        )
        out.status = response.status_code
        if response.status_code in (429, 503):
            limiter.penalize(redis_client, response.headers.get("Retry-After"))
            out.error = "http_%d" % response.status_code
            return _finish(out, started)
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 - provider boundary
        out.status = out.status or _http_status(exc)
        out.error = _describe(exc)
        return _finish(out, started)

    out.ok = True
    for recording in (payload or {}).get("recordings") or []:
        releases = recording.get("releases") or []
        out.candidates.append(
            {
                "provider": "musicbrainz",
                "isrcs": list(recording.get("isrcs") or []),
                "artist": _join_credit(recording.get("artist-credit")),
                "title": recording.get("title") or "",
                "album": (releases[0].get("title") or "") if releases else "",
                "duration_ms": recording.get("length"),
                "score": recording.get("score"),
                "recording_id": recording.get("id"),
                "disambiguation": recording.get("disambiguation") or "",
                "video": bool(recording.get("video")),
            }
        )
    for candidate in out.candidates:
        score = int(candidate.get("score") or 0)
        if score > 90 and candidate["isrcs"]:
            out.fields["isrc"] = candidate["isrcs"][0]
            break
    return _finish(out, started)
