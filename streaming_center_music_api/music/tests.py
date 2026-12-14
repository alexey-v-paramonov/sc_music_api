import json
import time

import pytest
from rest_framework.test import APIRequestFactory

from streaming_center_music_api.music import cache, limiter, providers
from streaming_center_music_api.music import views
from streaming_center_music_api.music.budget import Deadline


class FakeRedis:
    """Enough of redis-py for the cache, the counters and the limiter."""

    def __init__(self):
        self.values = {}
        self.expires = {}
        self.fail = False

    def _check(self):
        if self.fail:
            raise ConnectionError("redis is down")

    def _expired(self, key):
        expires = self.expires.get(key)
        if expires is not None and expires <= time.monotonic():
            self.values.pop(key, None)
            self.expires.pop(key, None)
            return True
        return False

    def get(self, key):
        self._check()
        if self._expired(key):
            return None
        return self.values.get(key)

    def set(self, key, value, ex=None, px=None, nx=False):
        self._check()
        if self._expired(key):
            pass
        if nx and key in self.values:
            return None
        self.values[key] = value
        if ex is not None:
            self.expires[key] = time.monotonic() + ex
        elif px is not None:
            self.expires[key] = time.monotonic() + px / 1000.0
        else:
            self.expires.pop(key, None)
        return True

    def exists(self, key):
        self._check()
        if self._expired(key):
            return 0
        return 1 if key in self.values else 0

    def delete(self, key):
        self._check()
        self.values.pop(key, None)
        self.expires.pop(key, None)
        return 1

    def incr(self, key, amount=1):
        self._check()
        value = int(self.values.get(key) or 0) + amount
        self.values[key] = value
        return value

    def pipeline(self):
        self._check()
        return FakePipeline(self)

    def eval(self, script, numkeys, key, expected, value, ttl):
        assert script == cache.COMPARE_AND_SET and numkeys == 1
        if (self.get(key) or "") != expected:
            return 0
        self.set(key, value, ex=ttl)
        return 1


class FakePipeline:
    def __init__(self, redis_client):
        self.redis_client = redis_client
        self.operations = []

    def incr(self, key, amount=1):
        self.operations.append((key, amount))
        return self

    def execute(self):
        return [
            self.redis_client.incr(key, amount)
            for key, amount in self.operations
        ]


def get_music(factory, params):
    request = factory.get("/api/music/", params)
    return views.MusicAPI.as_view()(request)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Fail loudly instead of silently reaching a provider from a test."""

    def refuse(*args, **kwargs):
        raise AssertionError("test made a real HTTP request: %r" % (args[:1],))

    monkeypatch.setattr(providers.requests, "get", refuse)


@pytest.fixture(autouse=True)
def music_settings(settings):
    settings.MUSIC_API_ARTWORK_BUDGET_SECONDS = 1.5
    settings.MUSIC_API_FULL_BUDGET_SECONDS = 5.0
    settings.MUSIC_API_INDEXER_BUDGET_SECONDS = 27.0
    settings.MUSIC_API_TRANSIENT_RETRY_SECONDS = 60
    settings.MUSIC_API_APPLE_ARTWORK_REFRESH_SECONDS = 24 * 3600
    settings.MUSIC_API_MUSICBRAINZ_COOLDOWN_SECONDS = 60
    settings.TRACK_INFO_EXPIRE_SECONDS = 3600
    settings.NOT_FOUND_INFO_EXPIRE_SECONDS = 600
    settings.ARTIST_BLACKLIST = []


@pytest.fixture
def redis_client():
    return FakeRedis()


@pytest.fixture
def factory(monkeypatch, redis_client):
    monkeypatch.setattr(views, "redis_client", lambda deadline: redis_client)
    return APIRequestFactory()


def artwork_outcome(**overrides):
    fields = {
        "source": "spotify",
        "small_image": "s.jpg",
        "medium_image": "m.jpg",
        "large_image": "l.jpg",
        "album": "Album",
    }
    fields.update(overrides)
    return providers.Outcome(provider="spotify", ok=True, fields=fields)


def empty_outcome(provider, ok=True, error=""):
    return providers.Outcome(provider=provider, ok=ok, error=error)


def silent_provider(monkeypatch, name, outcome):
    calls = []

    def fake(*args, **kwargs):
        calls.append((args, kwargs))
        return outcome

    monkeypatch.setattr(providers, "%s_lookup" % name, fake)
    return calls


class TestArtworkMode:
    def test_artwork_mode_skips_ifpi_and_musicbrainz(self, factory, monkeypatch):
        spotify = silent_provider(monkeypatch, "spotify", artwork_outcome())
        apple = silent_provider(monkeypatch, "apple", empty_outcome("apple"))
        lastfm = silent_provider(monkeypatch, "lastfm", empty_outcome("lastfm"))
        ifpi = silent_provider(monkeypatch, "ifpi", empty_outcome("ifpi"))
        mb = silent_provider(monkeypatch, "musicbrainz", empty_outcome("musicbrainz"))

        response = get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"})

        assert response.status_code == 200
        assert response.data["large_image"] == "l.jpg"
        assert len(spotify) == 1
        assert ifpi == []
        assert mb == []
        # Artwork is complete after Spotify, so Apple and Last.fm are not needed.
        assert apple == []
        assert lastfm == []

    def test_artwork_hit_is_served_from_cache(self, factory, redis_client, monkeypatch):
        entry = cache.Entry(
            fields={
                "source": "spotify",
                "small_image": "s.jpg",
                "medium_image": "m.jpg",
                "large_image": "l.jpg",
            },
            state={cache.ARTWORK: cache.StageState(outcome=cache.OUTCOME_FOUND)},
        )
        redis_client.set("kensingtonstreets", json.dumps(entry.to_dict()))
        spotify = silent_provider(monkeypatch, "spotify", artwork_outcome())

        response = get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"})

        assert response.status_code == 200
        assert response.data["cached"] is True
        assert spotify == []

    def test_cached_artwork_leaves_isrc_eligible(self, factory, redis_client, monkeypatch):
        entry = cache.Entry(
            fields={
                "small_image": "s.jpg",
                "medium_image": "m.jpg",
                "large_image": "l.jpg",
            },
            state={cache.ARTWORK: cache.StageState(outcome=cache.OUTCOME_FOUND)},
        )
        redis_client.set("kensingtonstreets", json.dumps(entry.to_dict()))
        silent_provider(monkeypatch, "spotify", empty_outcome("spotify"))
        silent_provider(monkeypatch, "apple", empty_outcome("apple"))
        silent_provider(monkeypatch, "ifpi", empty_outcome("ifpi"))
        mb = silent_provider(monkeypatch, "musicbrainz", empty_outcome("musicbrainz"))

        response = get_music(factory, {"a": "Kensington", "t": "Streets"})

        assert response.status_code == 200
        assert len(mb) == 1

    def test_isrc_only_entry_leaves_artwork_eligible(self, factory, redis_client, monkeypatch):
        entry = cache.Entry(
            fields={"isrc": "NLUB41400023"},
            state={cache.ISRC: cache.StageState(outcome=cache.OUTCOME_FOUND)},
        )
        redis_client.set("kensingtonstreets", json.dumps(entry.to_dict()))
        spotify = silent_provider(monkeypatch, "spotify", artwork_outcome())

        response = get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"})

        assert response.status_code == 200
        assert len(spotify) == 1
        assert response.data["small_image"] == "s.jpg"

    def test_apple_artwork_is_served_from_cache(self, factory, redis_client, monkeypatch):
        entry = cache.Entry(
            fields={
                "source": "apple",
                "small_image": "s.jpg",
                "medium_image": "m.jpg",
                "large_image": "l.jpg",
            },
            state={
                cache.ARTWORK: cache.StageState(
                    outcome=cache.OUTCOME_FOUND, at=time.time(), provider="apple"
                )
            },
        )
        redis_client.set("kensingtonstreets", json.dumps(entry.to_dict()))
        spotify = silent_provider(monkeypatch, "spotify", artwork_outcome())

        response = get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"})

        assert response.data["cached"] is True
        assert spotify == []

    def test_stale_apple_artwork_refreshes_only_apple(
        self, factory, redis_client, monkeypatch, settings
    ):
        settings.MUSIC_API_APPLE_ARTWORK_REFRESH_SECONDS = 3600
        entry = cache.Entry(
            fields={
                "source": "apple",
                "small_image": "s.jpg",
                "medium_image": "m.jpg",
                "large_image": "l.jpg",
            },
            state={
                cache.ARTWORK: cache.StageState(
                    outcome=cache.OUTCOME_FOUND,
                    at=time.time() - 7200,
                    provider="apple",
                )
            },
        )
        redis_client.set("kensingtonstreets", json.dumps(entry.to_dict()))
        spotify = silent_provider(monkeypatch, "spotify", artwork_outcome())
        apple = silent_provider(
            monkeypatch,
            "apple",
            providers.Outcome(
                provider="apple",
                ok=True,
                fields={
                    "small_image": "s2.jpg",
                    "medium_image": "m2.jpg",
                    "large_image": "l2.jpg",
                },
            ),
        )

        response = get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"})

        assert spotify == []
        assert len(apple) == 1
        assert response.data["large_image"] == "l2.jpg"

    def test_missing_album_does_not_delay_complete_artwork(
        self, factory, redis_client, monkeypatch
    ):
        spotify = silent_provider(
            monkeypatch,
            "spotify",
            providers.Outcome(
                provider="spotify",
                ok=True,
                fields={
                    "source": "spotify",
                    "small_image": "s.jpg",
                    "medium_image": "m.jpg",
                    "large_image": "l.jpg",
                },
            ),
        )
        apple = silent_provider(
            monkeypatch,
            "apple",
            providers.Outcome(
                provider="apple", ok=True, fields={"album": "An Album"}
            ),
        )
        silent_provider(monkeypatch, "lastfm", empty_outcome("lastfm"))

        response = get_music(
            factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"}
        )

        assert len(spotify) == 1
        assert apple == []
        assert "album" not in response.data
        entry = cache.load(redis_client, "kensingtonstreets")
        assert entry.stage(cache.ARTWORK).outcome == cache.OUTCOME_FOUND

    def test_apple_artist_mismatch_is_not_used(self, factory, monkeypatch):
        silent_provider(monkeypatch, "spotify", empty_outcome("spotify"))
        silent_provider(monkeypatch, "lastfm", empty_outcome("lastfm"))

        class Response:
            status_code = 200
            headers = {}

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "results": {
                        "songs": {
                            "data": [
                                {
                                    "id": "1",
                                    "attributes": {
                                        "artistName": "Another Band",
                                        "name": "Streets",
                                        "albumName": "Wrong",
                                        "isrc": "WRONG1234567",
                                        "artwork": {"url": "https://x/{w}x{h}.jpg"},
                                    },
                                }
                            ]
                        }
                    }
                }

        monkeypatch.setattr(
            providers, "_apple_token", lambda: "token"
        )
        monkeypatch.setattr(
            providers.requests, "get", lambda *args, **kwargs: Response()
        )

        response = get_music(
            factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"}
        )

        assert "small_image" not in response.data
        assert "album" not in response.data

    def test_apple_matching_artist_is_used(self, factory, monkeypatch):
        silent_provider(monkeypatch, "spotify", empty_outcome("spotify"))

        class Response:
            status_code = 200
            headers = {}

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "results": {
                        "songs": {
                            "data": [
                                {
                                    "id": "1",
                                    "attributes": {
                                        "artistName": "Kensington",
                                        "name": "Streets",
                                        "albumName": "Time to Waste",
                                        "isrc": "NLB931400123",
                                        "artwork": {
                                            "url": "https://x/{w}x{h}.jpg"
                                        },
                                    },
                                }
                            ]
                        }
                    }
                }

        monkeypatch.setattr(providers, "_apple_token", lambda: "token")
        monkeypatch.setattr(
            providers.requests, "get", lambda *args, **kwargs: Response()
        )

        response = get_music(
            factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"}
        )

        assert response.data["large_image"] == "https://x/1200x1200.jpg"
        assert "album" not in response.data
        assert "isrc" not in response.data

    def test_unknown_mode_is_rejected(self, factory):
        response = get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "fast"})
        assert response.status_code == 400


class TestFailureHandling:
    def test_clean_miss_is_cached_and_not_retried(self, factory, monkeypatch):
        for name in ("spotify", "apple", "lastfm", "ifpi", "musicbrainz"):
            silent_provider(monkeypatch, name, empty_outcome(name))

        first = get_music(factory, {"a": "Nobody", "t": "Nothing", "mode": "artwork"})
        assert first.status_code == 200
        assert "small_image" not in first.data

        spotify = silent_provider(monkeypatch, "spotify", artwork_outcome())
        second = get_music(factory, {"a": "Nobody", "t": "Nothing", "mode": "artwork"})
        assert second.data["cached"] is True
        assert spotify == []

    def test_transient_failure_is_retried_after_the_interval(self, factory, monkeypatch):
        silent_provider(
            monkeypatch,
            "spotify",
            providers.Outcome(provider="spotify", ok=False, error="timeout"),
        )
        silent_provider(
            monkeypatch,
            "apple",
            providers.Outcome(provider="apple", ok=False, error="timeout"),
        )
        silent_provider(monkeypatch, "lastfm", empty_outcome("lastfm"))

        first = get_music(factory, {"a": "Slow", "t": "Track", "mode": "artwork"})
        assert first.status_code == 200

        spotify = silent_provider(monkeypatch, "spotify", artwork_outcome())
        second = get_music(factory, {"a": "Slow", "t": "Track", "mode": "artwork"})
        # Still inside the transient window: no new provider call.
        assert second.data["cached"] is True
        assert spotify == []

    def test_transient_failure_becomes_eligible(self, factory, monkeypatch, settings):
        settings.MUSIC_API_TRANSIENT_RETRY_SECONDS = 0
        silent_provider(
            monkeypatch,
            "spotify",
            providers.Outcome(provider="spotify", ok=False, error="timeout"),
        )
        silent_provider(monkeypatch, "apple", empty_outcome("apple"))
        silent_provider(monkeypatch, "lastfm", empty_outcome("lastfm"))
        get_music(factory, {"a": "Slow", "t": "Track", "mode": "artwork"})

        spotify = silent_provider(monkeypatch, "spotify", artwork_outcome())
        second = get_music(factory, {"a": "Slow", "t": "Track", "mode": "artwork"})
        assert len(spotify) == 1
        assert second.data["small_image"] == "s.jpg"

    def test_budget_cutoff_returns_partial_result(
        self, factory, redis_client, monkeypatch
    ):
        # Spotify has no artwork, and the remaining budget is already spent.
        def spend_budget(*args, **kwargs):
            deadline = args[1]
            deadline.expires = time.monotonic() - 1
            return empty_outcome("spotify")

        monkeypatch.setattr(providers, "spotify_lookup", spend_budget)
        apple = silent_provider(monkeypatch, "apple", artwork_outcome())
        silent_provider(monkeypatch, "lastfm", empty_outcome("lastfm"))

        response = get_music(factory, {"a": "Slow", "t": "Track", "mode": "artwork"})

        assert response.status_code == 200
        assert apple == []
        # No cache write is attempted once the budget is spent, so the next
        # request simply tries again instead of reading a partial entry.
        assert "slowtrack" not in redis_client.values

    def test_redis_failure_still_returns_the_answer(self, factory, redis_client, monkeypatch):
        redis_client.fail = True
        silent_provider(monkeypatch, "spotify", artwork_outcome())

        response = get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"})

        assert response.status_code == 200
        assert response.data["large_image"] == "l.jpg"

    def test_legacy_empty_entry_is_unknown(self, factory, redis_client, monkeypatch):
        redis_client.set("kensingtonstreets", "{}")
        spotify = silent_provider(monkeypatch, "spotify", artwork_outcome())

        response = get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"})

        assert len(spotify) == 1
        assert response.data["small_image"] == "s.jpg"

    def test_legacy_positive_entry_is_served(self, factory, redis_client, monkeypatch):
        redis_client.set(
            "kensingtonstreets",
            json.dumps(
                {
                    "source": "spotify",
                    "small_image": "s.jpg",
                    "medium_image": "m.jpg",
                    "large_image": "l.jpg",
                }
            ),
        )
        spotify = silent_provider(monkeypatch, "spotify", artwork_outcome())

        response = get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"})

        assert spotify == []
        assert response.data["cached"] is True

    def test_merged_writes_keep_artwork_and_isrc(self, factory, redis_client, monkeypatch):
        silent_provider(monkeypatch, "spotify", artwork_outcome())
        get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"})

        silent_provider(
            monkeypatch,
            "spotify",
            providers.Outcome(provider="spotify", ok=True, fields={"isrc": "NLUB41400023"}),
        )
        silent_provider(monkeypatch, "apple", empty_outcome("apple"))
        silent_provider(monkeypatch, "ifpi", empty_outcome("ifpi"))
        silent_provider(monkeypatch, "musicbrainz", empty_outcome("musicbrainz"))
        get_music(factory, {"a": "Kensington", "t": "Streets"})

        entry = cache.load(redis_client, "kensingtonstreets")
        assert entry.fields["isrc"] == "NLUB41400023"
        assert entry.fields["small_image"] == "s.jpg"


class TestCounters:
    def test_skipped_provider_is_counted_separately(
        self, factory, redis_client, monkeypatch
    ):
        silent_provider(
            monkeypatch,
            "spotify",
            providers.Outcome(provider="spotify", skipped=True, error="budget"),
        )
        silent_provider(monkeypatch, "apple", empty_outcome("apple"))
        silent_provider(monkeypatch, "lastfm", empty_outcome("lastfm"))

        get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"})

        assert redis_client.values.get("stats_spotify_skipped") == 1
        assert "stats_spotify_requests" not in redis_client.values
        assert "stats_spotify_errors" not in redis_client.values


class TestBudgetAndForcedSearch:
    def test_timeout_bounds_connect_and_read_together(self):
        deadline = Deadline(1.35)

        connect, read = providers._timeout(deadline, 5.0)

        left = 1.35 - providers.RESPONSE_RESERVE_SECONDS
        assert connect + read <= left + 1e-9
        assert connect <= providers.CONNECT_TIMEOUT_SECONDS

    def test_expired_budget_skips_the_cache_and_the_counters(
        self, factory, redis_client, monkeypatch
    ):
        def spend_and_answer(*args, **kwargs):
            args[1].expires = time.monotonic() - 1
            return artwork_outcome()

        monkeypatch.setattr(providers, "spotify_lookup", spend_and_answer)

        response = get_music(
            factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"}
        )

        assert response.status_code == 200
        assert response.data["large_image"] == "l.jpg"
        # No cache write and no per-provider counters: the answer was due.
        assert "kensingtonstreets" not in redis_client.values
        assert "stats_total_requests" not in redis_client.values
        assert "stats_spotify_requests" not in redis_client.values

    def test_forced_search_returns_only_its_own_result(
        self, factory, redis_client, monkeypatch
    ):
        entry = cache.Entry(
            fields={
                "source": "spotify",
                "isrc": "NLUB41400023",
                "small_image": "s.jpg",
                "medium_image": "m.jpg",
                "large_image": "l.jpg",
                "album": "Old Album",
            },
            state={
                cache.ARTWORK: cache.StageState(outcome=cache.OUTCOME_FOUND),
                cache.ISRC: cache.StageState(outcome=cache.OUTCOME_FOUND),
            },
        )
        redis_client.set("kensingtonstreets", json.dumps(entry.to_dict()))
        for name in ("spotify", "apple", "lastfm", "ifpi", "musicbrainz"):
            silent_provider(monkeypatch, name, empty_outcome(name))

        response = get_music(
            factory,
            {"a": "Kensington", "t": "Streets", "f": "1"},
        )

        assert response.data["cached"] is False
        assert "small_image" not in response.data
        assert "isrc" not in response.data
        # A clean forced miss clears the stale fields from the cache too.
        saved = cache.load(redis_client, "kensingtonstreets")
        assert "small_image" not in saved.fields
        assert "isrc" not in saved.fields

    def test_a_forced_artwork_result_is_not_cleared_without_an_album(
        self, factory, redis_client, monkeypatch
    ):
        redis_client.set(
            "kensingtonstreets",
            json.dumps(
                cache.Entry(
                    fields={
                        "small_image": "old-s.jpg",
                        "medium_image": "old-m.jpg",
                        "large_image": "old-l.jpg",
                    },
                    state={
                        cache.ARTWORK: cache.StageState(
                            outcome=cache.OUTCOME_TRANSIENT, retry_at=0
                        )
                    },
                ).to_dict()
            ),
        )
        silent_provider(
            monkeypatch,
            "spotify",
            providers.Outcome(
                provider="spotify",
                ok=True,
                fields={
                    "source": "spotify",
                    "small_image": "s.jpg",
                    "medium_image": "m.jpg",
                    "large_image": "l.jpg",
                },
            ),
        )
        silent_provider(monkeypatch, "apple", empty_outcome("apple"))
        silent_provider(monkeypatch, "lastfm", empty_outcome("lastfm"))

        response = get_music(
            factory,
            {"a": "Kensington", "t": "Streets", "mode": "artwork", "f": "1"},
        )

        # Artwork mode can complete with images alone.
        assert response.data["small_image"] == "s.jpg"
        saved = cache.load(redis_client, "kensingtonstreets")
        assert saved.fields["small_image"] == "s.jpg"
        assert saved.fields["large_image"] == "l.jpg"

    def test_forced_miss_preserves_a_concurrent_refresh(
        self, factory, redis_client, monkeypatch
    ):
        key = "kensingtonstreets"
        redis_client.set(key, json.dumps({"isrc": "USABC1234567"}))

        def finish_after_refresh(*args):
            cache.update(
                redis_client,
                key,
                fields={"isrc": "GBUM72605035"},
                stages={cache.ISRC: cache.StageState(outcome=cache.OUTCOME_FOUND)},
            )
            return empty_outcome("spotify")

        monkeypatch.setattr(providers, "spotify_lookup", finish_after_refresh)
        for name in ("apple", "lastfm", "ifpi", "musicbrainz"):
            silent_provider(monkeypatch, name, empty_outcome(name))

        response = get_music(factory, {"a": "Kensington", "t": "Streets", "f": "1"})

        assert "isrc" not in response.data
        saved = cache.load(redis_client, key)
        assert saved.fields["isrc"] == "GBUM72605035"
        assert saved.stage(cache.ISRC).outcome == cache.OUTCOME_FOUND

    def test_a_normal_lookup_writes_only_its_own_fields(
        self, factory, redis_client, monkeypatch
    ):
        entry = cache.Entry(
            fields={
                "isrc": "NLUB41400023",
                "small_image": "s.jpg",
                "medium_image": "m.jpg",
                "large_image": "l.jpg",
            },
            state={
                cache.ARTWORK: cache.StageState(
                    outcome=cache.OUTCOME_TRANSIENT, retry_at=0
                ),
                cache.ISRC: cache.StageState(outcome=cache.OUTCOME_FOUND),
            },
        )
        redis_client.set("kensingtonstreets", json.dumps(entry.to_dict()))
        captured = {}
        real_update = cache.update

        def capture(client, key, fields=None, **kwargs):
            captured["fields"] = fields
            return real_update(client, key, fields=fields, **kwargs)

        monkeypatch.setattr(cache, "update", capture)
        silent_provider(monkeypatch, "spotify", artwork_outcome(album="New Album"))

        get_music(factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"})

        # Artwork does not write extended fields or copy fields from cache.
        assert "album" not in captured["fields"]
        assert "isrc" not in captured["fields"]
        assert "small_image" not in captured["fields"]

    def test_a_failing_counter_pipeline_does_not_break_the_answer(
        self, factory, monkeypatch
    ):
        client = FakeRedis()

        def broken_pipeline():
            raise ConnectionError("redis is slow")

        monkeypatch.setattr(client, "pipeline", broken_pipeline)
        monkeypatch.setattr(views, "redis_client", lambda deadline: client)
        silent_provider(monkeypatch, "spotify", artwork_outcome())

        response = get_music(
            factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"}
        )

        assert response.status_code == 200
        assert response.data["large_image"] == "l.jpg"

    def test_cache_commit_and_counters_stop_when_redis_spends_the_budget(
        self, factory, monkeypatch
    ):
        commands = []

        def slow_redis(client, command, *args, **kwargs):
            commands.append(command)
            if len(commands) == 2:
                # The read preceding the atomic cache commit was slow.
                client.deadline.expires = time.monotonic() + 0.06
            return None

        def unexpected_pipeline(*args, **kwargs):
            pytest.fail("the counter pipeline started without enough budget")

        monkeypatch.setattr(views, "redis_client", views.BudgetedRedis)
        monkeypatch.setattr(views.redis.Redis, "execute_command", slow_redis)
        monkeypatch.setattr(views.BudgetedRedis, "pipeline", unexpected_pipeline)
        silent_provider(monkeypatch, "spotify", artwork_outcome())

        response = get_music(
            factory, {"a": "Kensington", "t": "Streets", "mode": "artwork"}
        )

        assert response.data["large_image"] == "l.jpg"
        assert commands == ["GET", "GET"]


class TestIndexerMode:
    def test_indexer_retries_a_transient_provider_within_its_own_budget(
        self, factory, redis_client, monkeypatch
    ):
        calls = []

        def spotify(query, deadline):
            calls.append("spotify")
            assert deadline.seconds == 27.0
            if calls.count("spotify") == 1:
                return empty_outcome("spotify", ok=False, error="ReadTimeout: slow")
            result = artwork_outcome(isrc="NLUB41400023")
            result.candidates = [
                {"artist": "Kensington", "title": "Streets", "isrc": "NLUB41400023"}
            ]
            return result

        def musicbrainz(*args):
            calls.append("musicbrainz")
            return empty_outcome("musicbrainz")

        monkeypatch.setattr(providers, "spotify_lookup", spotify)
        monkeypatch.setattr(providers, "musicbrainz_lookup", musicbrainz)
        for name in ("apple", "lastfm", "ifpi"):
            silent_provider(monkeypatch, name, empty_outcome(name))

        params = {"a": "Kensington", "t": "Streets", "mode": "indexer"}
        response = get_music(factory, params)
        cached = get_music(factory, params)

        assert calls == ["spotify", "musicbrainz", "spotify"]
        assert response.data["isrc"] == "NLUB41400023"
        assert response.data["album"] == "Album"
        assert response.data["large_image"] == "l.jpg"
        assert cached.data["cached"] is True
        assert redis_client.get("kensingtonstreets") is None

    def test_indexer_does_not_retry_musicbrainz_cooldown(self, factory, monkeypatch):
        for name in ("spotify", "apple", "lastfm", "ifpi"):
            silent_provider(monkeypatch, name, empty_outcome(name))
        mb = silent_provider(
            monkeypatch, "musicbrainz", providers.Outcome("musicbrainz", status=503)
        )

        response = get_music(
            factory, {"a": "Kensington", "t": "Streets", "mode": "indexer"}
        )

        assert "isrc" not in response.data
        assert len(mb) == 1

    def test_indexer_ignores_conflicting_codes_on_a_recording(self, factory, monkeypatch):
        for name in ("spotify", "apple", "lastfm", "ifpi"):
            silent_provider(monkeypatch, name, empty_outcome(name))
        silent_provider(
            monkeypatch,
            "musicbrainz",
            providers.Outcome(
                "musicbrainz",
                ok=True,
                fields={"isrc": "NLUB41400023"},
                candidates=[
                    {"artist": "Kensington", "title": "Streets",
                     "isrcs": ["NLUB41400023", "GBUM72605035"]}
                ],
            ),
        )

        response = get_music(
            factory, {"a": "Kensington", "t": "Streets", "mode": "indexer"}
        )

        assert "isrc" not in response.data


class TestMusicBrainzAdapter:
    def test_lucene_escape(self):
        assert providers.lucene_escape('AC/DC: "Live"') == 'AC\\/DC\\: \\"Live\\"'

    def test_query_is_escaped_and_quoted(self):
        query = providers.musicbrainz_query("AC/DC", "Back in Black", "")
        assert query == 'artist:"AC\\/DC" AND recording:"Back in Black"'

    def test_free_form_query_is_passed_through(self):
        assert providers.musicbrainz_query("", "", "recording: something") == (
            "recording: something"
        )

    def test_json_mapping(self, monkeypatch):
        class Response:
            status_code = 200
            headers = {}

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "recordings": [
                        {
                            "id": "rec-1",
                            "score": 100,
                            "title": "Feel My Love",
                            "length": 231000,
                            "artist-credit": [
                                {"name": "Take That", "joinphrase": ""}
                            ],
                            "releases": [{"title": "Feel My Love"}],
                            "isrcs": ["GBUM72605035"],
                        }
                    ]
                }

        monkeypatch.setattr(providers.requests, "get", lambda *a, **k: Response())
        redis_client = FakeRedis()
        outcome = providers.musicbrainz_lookup(
            "Take That", "Feel My Love", "", Deadline(2.0), redis_client
        )

        assert outcome.ok is True
        assert outcome.fields["isrc"] == "GBUM72605035"
        assert outcome.candidates[0]["artist"] == "Take That"
        assert outcome.candidates[0]["album"] == "Feel My Love"

    def test_503_sets_a_cooldown_and_skips_later_calls(self, monkeypatch):
        class Response:
            status_code = 503
            headers = {"Retry-After": "30"}

        calls = []

        def fake_get(*args, **kwargs):
            calls.append(args)
            return Response()

        monkeypatch.setattr(providers.requests, "get", fake_get)
        redis_client = FakeRedis()

        first = providers.musicbrainz_lookup(
            "Take That", "Feel My Love", "", Deadline(2.0), redis_client
        )
        second = providers.musicbrainz_lookup(
            "Take That", "Feel My Love", "", Deadline(2.0), redis_client
        )

        assert first.ok is False
        assert second.skipped is True
        assert len(calls) == 1
        assert redis_client.exists(limiter.COOLDOWN_KEY) == 1

    def test_503_without_retry_after_uses_the_configured_cooldown(self, monkeypatch):
        class Response:
            status_code = 503
            headers = {}

        monkeypatch.setattr(
            providers.requests, "get", lambda *args, **kwargs: Response()
        )
        redis_client = FakeRedis()

        outcome = providers.musicbrainz_lookup(
            "Take That", "Feel My Love", "", Deadline(2.0), redis_client
        )

        assert outcome.ok is False
        assert redis_client.exists(limiter.COOLDOWN_KEY) == 1

    def test_timeout_is_a_transient_error_without_a_cooldown(self, monkeypatch):
        def boom(*args, **kwargs):
            raise TimeoutError("read timed out")

        monkeypatch.setattr(providers.requests, "get", boom)
        redis_client = FakeRedis()

        outcome = providers.musicbrainz_lookup(
            "Take That", "Feel My Love", "", Deadline(2.0), redis_client
        )

        assert outcome.ok is False
        assert "TimeoutError" in outcome.error
        assert redis_client.exists(limiter.COOLDOWN_KEY) == 0

    def test_rate_limit_allows_one_start_per_second(self):
        redis_client = FakeRedis()
        deadline = Deadline(0.2)
        assert limiter.acquire(redis_client, deadline) is True
        assert limiter.acquire(redis_client, deadline) is False

    def test_redis_outage_skips_musicbrainz(self):
        redis_client = FakeRedis()
        redis_client.fail = True

        assert limiter.acquire(redis_client, Deadline(1.0)) is False

    def test_penalty_holds_the_gate_for_the_cooldown(self):
        redis_client = FakeRedis()

        limiter.penalize(redis_client, "30")

        assert redis_client.exists(limiter.COOLDOWN_KEY) == 1
        assert redis_client.exists(limiter.GATE_KEY) == 1
        assert limiter.acquire(redis_client, Deadline(1.0)) is False

    def test_cooldown_appearing_while_waiting_is_honoured(self):
        class CooldownDuringWaitRedis(FakeRedis):
            def __init__(self):
                super().__init__()
                self.cooldown_checks = 0

            def exists(self, key):
                if key == limiter.COOLDOWN_KEY:
                    self.cooldown_checks += 1
                    if self.cooldown_checks >= 2:
                        self.values[key] = "1"
                        self.expires[key] = time.monotonic() + 60
                return super().exists(key)

            def set(self, key, value, ex=None, px=None, nx=False):
                if key == limiter.GATE_KEY and nx:
                    return None
                return super().set(key, value, ex=ex, px=px, nx=nx)

        redis_client = CooldownDuringWaitRedis()

        assert limiter.acquire(redis_client, Deadline(0.2)) is False


class TestSpotifyAdapter:
    def payload(self, isrc=None):
        return {
            "tracks": {
                "items": [
                    {
                        "id": "track-1",
                        "name": "Streets",
                        "duration_ms": 210000,
                        "external_ids": {"isrc": isrc} if isrc else {},
                        "artists": [{"name": "Kensington"}],
                        "album": {
                            "name": "Time to Waste",
                            "images": [
                                {"url": "l.jpg"},
                                {"url": "m.jpg"},
                                {"url": "s.jpg"},
                            ],
                        },
                    }
                ]
            }
        }

    def fake_spotipy(self, monkeypatch, results):
        calls = {}

        class Credentials:
            def __init__(self, client_id, client_secret, cache_handler=None,
                         requests_timeout=None):
                calls["token_timeout"] = requests_timeout

            def get_access_token(self, as_dict=True):
                assert as_dict is False
                calls["token"] = True
                return "token"

        class Spotify:
            def __init__(self, auth=None,
                         requests_timeout=None, retries=None,
                         status_retries=None):
                assert auth == "token"
                calls["search_timeout"] = requests_timeout
                calls["retries"] = retries
                calls["status_retries"] = status_retries

            def search(self, q=None, limit=None, type=None):
                calls["query"] = q
                calls["limit"] = limit
                return results

        import spotipy
        from spotipy import oauth2

        monkeypatch.setattr(spotipy, "Spotify", Spotify)
        monkeypatch.setattr(oauth2, "SpotifyClientCredentials", Credentials)
        return calls

    def test_artwork_hit_without_isrc(self, monkeypatch):
        calls = self.fake_spotipy(monkeypatch, self.payload())

        outcome = providers.spotify_lookup(
            "artist:Kensington track:Streets", Deadline(1.5)
        )

        assert outcome.ok is True
        assert outcome.fields["source"] == "spotify"
        assert outcome.fields["large_image"] == "l.jpg"
        assert outcome.fields["medium_image"] == "m.jpg"
        assert outcome.fields["small_image"] == "s.jpg"
        assert outcome.fields["album"] == "Time to Waste"
        assert "isrc" not in outcome.fields
        assert calls["retries"] == 0
        assert calls["status_retries"] == 0
        for name in ("token_timeout", "search_timeout"):
            connect, read = calls[name]
            assert connect > 0 and read > 0
            assert connect + read <= 1.35

    def test_isrc_is_kept_when_spotify_has_one(self, monkeypatch):
        self.fake_spotipy(monkeypatch, self.payload(isrc="NLB931400123"))

        outcome = providers.spotify_lookup(
            "artist:Kensington track:Streets", Deadline(1.5)
        )

        assert outcome.fields["isrc"] == "NLB931400123"
        assert outcome.candidates[0]["isrcs"] == ["NLB931400123"]

    def test_no_budget_skips_without_calling_spotify(self, monkeypatch):
        calls = self.fake_spotipy(monkeypatch, self.payload())

        outcome = providers.spotify_lookup(
            "artist:Kensington track:Streets", Deadline(0)
        )

        assert outcome.skipped is True
        assert "token" not in calls

    def test_provider_error_is_caught(self, monkeypatch):
        self.fake_spotipy(monkeypatch, self.payload())

        def boom(*args, **kwargs):
            raise TimeoutError("slow")

        monkeypatch.setattr(providers, "_timeout", lambda *a, **k: (0.5, 0.5))
        monkeypatch.setattr(
            "spotipy.oauth2.SpotifyClientCredentials.get_access_token", boom
        )

        outcome = providers.spotify_lookup(
            "artist:Kensington track:Streets", Deadline(1.5)
        )

        assert outcome.ok is False
        assert "TimeoutError" in outcome.error


class TestRouting:
    def test_public_endpoint_is_routed(self):
        from django.urls import resolve

        assert resolve("/api/music/").func.view_class is views.MusicAPI

    def test_internal_backfill_endpoint_is_removed(self):
        from django.urls import Resolver404, resolve

        with pytest.raises(Resolver404):
            resolve("/api/internal/isrc/")
