# Music lookup service

`GET /api/music/` supports `q` or separate `a` and `t` parameters. Use `f=1`
to refresh a lookup.

| Mode | Caller | Server budget | Track fields |
|---|---|---:|---|
| `artwork` | RadioPoint and panel history | 1.5 s | Image URLs |
| `indexer` | AutoDJ `content_indexer` | 27 s | Image URLs, album, ISRC, and available source metadata |
| `full` or omitted | Compatibility for older clients, including deployed indexers | 5 s | Existing extended response |

Deploy the API before the updated `content_indexer`. The updated indexer
explicitly selects its mode and gives the HTTP lookup 30 seconds.

## Artwork

Spotify runs first, followed by Apple and Last.fm when artwork is incomplete
and the time budget allows. A complete image set ends the search even if the
album and ISRC are absent. The artwork response contains image URLs and the
usual query and cache fields. RadioPoint and the panel use a two-second client
timeout and fall back to the DJ avatar when needed.

## Indexer

When online cover search is enabled, `content_indexer` looks up missing library
metadata and downloads artwork when needed. It preserves any existing ISRC or
album. The server can use IFPI and MusicBrainz for ISRC gaps. For structured
artist/title queries, it checks candidate artist, title, version markers and
ISRC format, and accepts a provider's result only if its matching candidates
identify one ISRC.

The indexer mode tries eligible providers once before retrying. It can retry
each transient failure once after a short pause, while there is time and a
field that the provider can supply is still missing. Rate limits and permanent
errors end that provider's attempt. MusicBrainz uses a shared Redis gate at one
start per second. A 429 or 503 starts a cooldown, honoring `Retry-After` when
present. The API skips MusicBrainz if Redis is unavailable.

The indexer has a separate cache namespace so a short lookup cannot mark its
work complete. Cache writes merge fields atomically. A forced search can
invalidate a clean miss only while the cache revision it started from is
unchanged. Transient failures remain eligible after the configured retry
interval.

## Timing and monitoring

Provider connect and read timeouts share the remaining request budget. Redis
uses short socket timeouts and skips cache and counter operations when time
is low. The HTTP client's 30-second cutoff covers the lookup request. Artwork
downloads are separate operations.

`manage.py stats` shows totals by lookup mode, usable artwork, and provider
hits, errors, and skips. Provider counters use the existing names, including
`soundexchange` for IFPI. Counters are best effort near the response deadline.
