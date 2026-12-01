"""RS-020: a candidate Spotify id is fetched by id before spending a Search call."""
import db
import quota
from resolve import Resolver

URI = "spotify:track:abc123"


def item(name, artist, uri=URI):
    return {"uri": uri, "name": name, "artists": [{"name": artist}]}


def make(conn, fetched, limit=10):
    searches = []

    def search(sp, artist, title, budget):
        searches.append((artist, title))
        return item(title, artist, "spotify:track:fromsearch")

    r = Resolver(conn, None, quota.SearchBudget(conn), search, progress_every=None)
    r.allow_fallback = False
    r.spotify_track = fetched
    r.direct_checks_left = limit
    return r, searches


def candidate(conn):
    db.save_match(conn, "Muse", "Be With You", URI, "Be With You", ["Muse"], source="relisten")


def test_a_matching_candidate_is_verified_without_search(conn):
    candidate(conn)
    r, searches = make(conn, lambda sp, uri: item("Be With You", "Muse"))
    assert r.resolve("Muse", "Be With You") == (URI, "direct")
    assert searches == []
    assert db.get_cached_match(conn, "Muse", "Be With You") == (True, URI)
    assert r.direct_confirmed == 1 and r.new_lookups == 1


def test_a_candidate_that_does_not_match_goes_to_search(conn):
    candidate(conn)
    r, searches = make(conn, lambda sp, uri: item("Something Else Entirely", "Other Band"))
    uri, how = r.resolve("Muse", "Be With You")
    assert how == "spotify" and searches == [("Muse", "Be With You")]
    assert r.direct_checks == 1 and r.direct_confirmed == 0


def test_a_failing_lookup_falls_back_to_search(conn):
    candidate(conn)

    def boom(sp, uri):
        raise RuntimeError("404")
    r, searches = make(conn, boom)
    assert r.resolve("Muse", "Be With You")[1] == "spotify"
    assert searches


def test_a_quota_refusal_stops_direct_checks_for_the_run(conn):
    candidate(conn)

    def blocked(sp, uri):
        raise quota.QuotaBlocked(60)
    r, _ = make(conn, blocked)
    r.resolve("Muse", "Be With You")
    assert r.direct_checks_left == 0


def test_without_an_allowance_nothing_is_fetched(conn):
    candidate(conn)
    r, searches = make(conn, lambda sp, uri: (_ for _ in ()).throw(AssertionError("fetched")), limit=0)
    assert r.resolve("Muse", "Be With You")[1] == "spotify"
