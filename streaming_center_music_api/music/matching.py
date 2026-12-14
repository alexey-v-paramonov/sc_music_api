"""Text and ISRC matching shared by the lookup orchestration and the adapters.

The rules are deliberately conservative: a match must be a clear artist and
title match, an album may not contradict the query, a length may not differ by
more than a few seconds, and the recording-version markers (live, remix, ...)
must be the same on both sides. A candidate that names a version the query does
not, and a query that names a version the candidate does not, are both treated
as a different recording: without evidence for the version on both sides the
ISRC cannot be written automatically.
"""
import re
import unicodedata
from difflib import SequenceMatcher

MATCH_RATIO = 0.8
ALBUM_CONFLICT_RATIO = 0.6
DURATION_TOLERANCE_MS = 10000

# ISRC: country (2 letters), registrant (3 alphanumerics), year and serial
# (7 digits). The same shape stats/royalties/dataset.py validates.
ISRC_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}[0-9]{7}$")

# Words that mark a different recording of the same song. Compared as sets:
# a marker on one side only is a conflict.
VERSION_MARKERS = frozenset(
    (
        "live",
        "remix",
        "instrumental",
        "karaoke",
        "acoustic",
        "demo",
        "edit",
        "extended",
        "acapella",
        "rehearsal",
        "unplugged",
    )
)


def normalize(text):
    """Lower-case, unaccented, punctuation-free text.

    Letters and digits of any script are kept: "Кино" must compare equal to
    itself, and lookup callers send non-Latin artist and title values.
    """
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(char for char in text if not unicodedata.combining(char))
    text = text.casefold()
    text = "".join(char if char.isalnum() else " " for char in text)
    return " ".join(text.split())


def similar(left, right):
    left, right = normalize(left), normalize(right)
    if not left or not right:
        return 0.0
    return SequenceMatcher(None, left, right).ratio()


def markers(*values):
    """The version markers named by these values (any script)."""
    words = set()
    for value in values:
        words.update(re.findall(r"[^\W\d_]+", (value or "").casefold()))
    return words & VERSION_MARKERS


def version_conflict(candidate, title, album):
    """True when the candidate is a different version of the queried song."""
    query = markers(title, album)
    found = markers(
        candidate.get("title"),
        candidate.get("album"),
        candidate.get("disambiguation"),
    )
    return query != found


def normalize_isrc(value):
    return re.sub(r"[^A-Za-z0-9]", "", value or "").upper()


def isrc_codes(candidate):
    """Every distinct, well-formed ISRC this candidate names, in order.

    A MusicBrainz recording can carry several ISRCs (one per release); they are
    all collected so that the uniqueness check sees them.
    """
    codes = list(candidate.get("isrcs") or [])
    if candidate.get("isrc"):
        codes.append(candidate["isrc"])
    found = []
    for code in codes:
        code = normalize_isrc(code)
        if ISRC_RE.match(code) and code not in found:
            found.append(code)
    return found


def acceptable(candidate, artist, title, album, duration_ms):
    """Whether a candidate is safe to use as the answer for this query."""
    if not isrc_codes(candidate):
        return False
    if candidate.get("video"):
        return False
    score = candidate.get("score")
    if score is not None and int(score) < 80:
        return False
    if similar(candidate.get("artist"), artist) < MATCH_RATIO:
        return False
    if similar(candidate.get("title"), title) < MATCH_RATIO:
        return False
    if (
        album
        and candidate.get("album")
        and similar(candidate["album"], album) < ALBUM_CONFLICT_RATIO
    ):
        return False
    candidate_duration = candidate.get("duration_ms")
    if (
        duration_ms
        and candidate_duration
        and abs(int(duration_ms) - int(candidate_duration)) > DURATION_TOLERANCE_MS
    ):
        return False
    if version_conflict(candidate, title, album):
        return False
    return True
