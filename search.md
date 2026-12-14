# Music API: search chain, timeouts and retries

Working notes from reading `streaming_center_music_api/music/views.py` and the two
callers, plus measurements against the live service on 2026-12-14. No code was
changed.

## Endpoint

`GET /api/music/`

| Parameter | Meaning |
| --- | --- |
| `q` | full "Artist - Title" string; split on the first `" - "` |
| `a`, `t` | artist and title separately |
| `f=1` | bypass the Redis cache (`force_search`) |
| `format` | ignored by the handler; the callers send it anyway |

Cache key: the query (or `"artist - title"`) with punctuation removed, spaces
removed and lower-cased. Values are written to Redis only at the very end of the
handler (`views.py:246-253`), so a request that is killed before that caches
nothing.

## The chain

Each stage runs only if the previous ones left a gap. The conditions are not all
about artwork — some are about the ISRC.

| # | Provider | Condition (file:line) | Contributes |
| --- | --- | --- | --- |
| 1 | Spotify | always (`views.py:94`) | images, album, ISRC, `source=spotify` |
| 2 | Apple | `not is_clipart_complete(...) or not isrc or (not album and do_title_artist)` (`:118`) | images only if artwork was incomplete; ISRC; album |
| 3 | LastFM | `not is_clipart_complete(...) and do_title_artist` (`:148`) | images, album, `track_mbid`; never an ISRC |
| 4 | SoundExchange / IFPI | `do_title_artist and not isrc` (`:183`) | ISRC |
| 5 | MusicBrainz | `not isrc and hasattr(settings, "MUSICBRAINZ_AGENT")` (`:220`) | ISRC (only when `ext:score > 90`) |

Consequences:

- A Spotify hit **with** three images but **without** an ISRC still runs Apple,
  SoundExchange and MusicBrainz. The artwork was complete at ~0.5 s; the response
  is held for the ISRC work.
- An Apple hit sets `source=apple` and is **not served from the cache**
  (`views.py:75`: `if data.get('source') != 'apple'`), so the whole chain,
  MusicBrainz included, runs again on every request for that track. The commit
  that added the check (`f89ec8b`) gives no reason; the likely intent is expiring
  Apple artwork URLs, but refreshing only the Apple stage would be enough.
- An ISRC-only result is a success by design (`is_successful_search`,
  `views.py:26`) and is cached with `TRACK_INFO_EXPIRE_SECONDS`. Correct per the
  operator: a track with no covers anywhere still deserves its ISRC.

## Timeouts and retries per provider

Versions are pinned in `requirements/base.txt`: `spotipy==2.19.0`,
`musicbrainzngs==0.7.1`, `apple-music-python==1.0.6`.

| Provider | Per-call timeout | Retries | Worst case |
| --- | --- | --- | --- |
| Spotify search | 2 s (`views.py:91`, `requests_timeout=2`) | none; spotipy raises | 2 s |
| Spotify token | **none** — `SpotifyClientCredentials` at `views.py:85` is built without `requests_timeout`, so spotipy posts with `timeout=None` | none | unbounded |
| Apple | 5 s (`views.py:123`) | 10, on 429/5xx **and on any exception including timeouts**, sleeping 2,3,…,11 s (`applemusicpy/client.py:110-141`) | ~115 s (50 s of timeouts + 65 s of sleeps) |
| LastFM | 2 s (`views.py:157`) | none | 2 s |
| SoundExchange / IFPI | 2 s GET (`:187`), 2 s POST (`:204`) | none | 4 s |
| MusicBrainz | **none** — `musicbrainzngs` calls `opener.open(req)` with no timeout | 8, sleeping 2,4,6,8,10,12,14 s = 56 s, then `NetworkError` | 57 s + 8 unbounded socket waits |

`_safe_read(opener, req, body=None, max_retries=8, retry_delay_delta=2.0)` in
`musicbrainzngs/musicbrainz.py:481`. `search_recordings()` does not expose
`max_retries` or a timeout. `set_rate_limit()` only controls the client-side
1 request/second pacing, not the 503 retries.

Total worst case: about **3 minutes** for a request whose callers wait 2 s and
5 s.

## Callers and their budgets

| Caller | URL | Timeout | Uses |
| --- | --- | --- | --- |
| RadioPoint cover art | `?q=…&format=json`, UA `SCIndexer/1.0 (autodj history)` (`src/CoverArt.cpp:652`) | 2 s end to end, 1.5 s connect (`src/CoverArt.hh:17,20`) | images only (`src/CoverArt.cpp:700-712`) |
| Panel history | `?q=…&format=json`, UA `SCIndexer/1.0 (history)` (`radiotochka/backend/main/serializers.py:108`) | 5 s | images and `album`; ignores `isrc` |

Neither caller sends `f=1`, so both read the cache. Neither reads the ISRC that
the slow stages exist to find; the royalty code uses the `isrc` column on
`AllMusic`, which this endpoint never writes.

A slow response is therefore always wasted work for the caller: the handler
builds the response only after the last stage, so an image found at 0.5 s is
delivered at 60 s and discarded.

## Measurements, 2026-12-14

1. 09:29 UTC — `/` returned `403`, while `/api/`, `/api/music/` and
   `/api/music/?a=Kensington&t=Streets` returned nginx `502 Bad Gateway` in
   0.45 s, with and without a `User-Agent`.
2. ~10:35 UTC — all paths answer `200`. A `User-Agent` matrix (no UA,
   `SCIndexer/1.0 (autodj history)`, `SCIndexer/1.0 (history)`, `Mozilla/5.0`,
   `curl/8.0`, `AutoDJ/1.0`) returned `200` in 0.44-0.59 s for every value.
   The operator's explanation is a user-agent check; the measurement does not
   reproduce it, so either the check is narrower than "any UA" or the 502 window
   had a different cause. Recorded as stated, not confirmed.
3. `Take That - Feel my love` took 56.8 s earlier in the day and returned
   nothing; the same query is now a cache hit in 0.4 s with `source=spotify` and
   `isrc=GBUM72605035`. The 56.8 s matches the MusicBrainz sleep schedule
   (2+4+…+14 s) exactly, which indicates the loop ran because Spotify had
   produced no ISRC at that moment; the Spotify result was cached only when the
   handler finally returned.
4. The same query with `f=1` now answers in 0.7 s, because Spotify returns the
   ISRC and stage 5 is skipped. The 56 s is conditional on an ISRC gap, not on
   the track.

## Defects and risks

1. **No chain deadline.** Nothing bounds the total handler time; only individual
   calls are bounded, and two of them are not bounded at all. The 2 s and 5 s
   callers cannot benefit from anything after their deadline.
2. **MusicBrainz has no HTTP timeout** and retries a 503 eight times. Retrying a
   503 is also counterproductive: it is MusicBrainz's signal that the client is
   over its 1 request/second limit.
3. **Apple retries every exception, including timeouts**, ten times, so
   `requests_timeout=5` can become ~115 s.
4. **The Spotify token request has no timeout** (`timeout=None`). A stalled
   token endpoint blocks the worker indefinitely; the `/tmp/spotify_token` file
   hides this until the token expires.
5. **Apple-sourced results are never cached**, so those tracks pay the full chain
   on every request.
6. **Failures are cached as facts.** `views.py:253` stores `{}` for
   `NOT_FOUND_INFO_EXPIRE_SECONDS`, so one transient 503 means "no artwork" for
   that whole TTL.
7. **Provider exceptions are swallowed** by bare `except`, so a timeout is
   indistinguishable from "not found" in the response. Only the Redis counters
   (`stats_*_requests/found/errors`) separate them.
8. `TRACK_INFO_EXPIRE_SECONDS`, `NOT_FOUND_INFO_EXPIRE_SECONDS`,
   `MUSICBRAINZ_AGENT` and `MUSICBRAINZ_AGENT_URL` are not defined anywhere in
   `config/settings/*.py`; they come from a deployment-side settings module, so
   their values cannot be read from this repository.

## Agreed changes

1. `SpotifyClientCredentials(..., requests_timeout=2)`.
2. MusicBrainz search with a 2 s timeout. The library offers no parameter, so
   either call the web service directly
   (`requests.get("https://musicbrainz.org/ws/2/recording", params=…, headers={"User-Agent": …}, timeout=2)`)
   or force `musicbrainzngs.musicbrainz._safe_read` to
   `max_retries=1, retry_delay_delta=0`.
3. Keep the ISRC-only success rule as it is.

## Further options, not yet agreed

1. **Chain deadline** — record `monotonic() + 1.5` at entry and skip the
   remaining stages when it has passed. Bounds the response regardless of what
   the libraries do.
2. **Run the ISRC stages only when asked** (`?i=1`), or when the caller has no
   other way to identify the track. Nothing consumes `isrc` today.
3. **`AppleMusic(..., max_retries=1)`.**
4. **Cache Apple results** (or refresh only the Apple stage) instead of
   bypassing the cache entirely.
5. **Short TTL for empty results** (60-300 s) so one 503 does not hide a cover
   for days.
6. Move ISRC/album enrichment to a background task, so the artwork path always
   answers from what is available now.
