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


def test_api_budget_starts_at_the_seed_and_climbs_by_step(conn):
    b = quota.ApiBudget(conn)
    assert b.limit == quota.ApiBudget.SEED and b.allowance() == quota.ApiBudget.SEED
    b.finish(used_all=True, blocked=False)
    assert quota.ApiBudget(conn).limit == quota.ApiBudget.SEED + quota.ApiBudget.STEP


def test_api_budget_does_not_climb_when_the_allowance_was_not_used_up(conn):
    quota.ApiBudget(conn).finish(used_all=False, blocked=False)
    assert quota.ApiBudget(conn).limit == quota.ApiBudget.SEED


def test_a_block_freezes_the_limit_just_below_the_ceiling(conn):
    for _ in range(50):
        db.log_api_call(conn, "get_track")
    b = quota.ApiBudget(conn)
    b.finish(used_all=True, blocked=True)
    after = quota.ApiBudget(conn)
    assert (after.limit, after.frozen) == (50 - quota.ApiBudget.MARGIN, True)
    after.finish(used_all=True, blocked=False)          # frozen: no more climbing
    assert quota.ApiBudget(conn).limit == 50 - quota.ApiBudget.MARGIN


def test_allowance_subtracts_recent_calls(conn):
    for _ in range(40):
        db.log_api_call(conn, "get_track")
    assert quota.ApiBudget(conn).allowance() == quota.ApiBudget.SEED - 40


def test_a_quota_refusal_marks_the_resolver_blocked(conn):
    candidate(conn)

    def blocked(sp, uri):
        raise quota.QuotaBlocked(60)
    r, _ = make(conn, blocked)
    r.resolve("Muse", "Be With You")
    assert r.direct_blocked
