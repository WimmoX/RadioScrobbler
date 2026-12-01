import pytest

import db
import quota


def budget(conn, limit=100):
    b = quota.SearchBudget(conn)
    b.limit = limit
    return b


def log(conn, n, bucket):
    for _ in range(n):
        db.log_search_call(conn, bucket)


def test_a_capped_bucket_stops_at_its_share_without_touching_the_real_limit(conn):
    b = budget(conn)
    b.set_bucket("new", 0.8)
    log(conn, 80, "new")
    with pytest.raises(quota.BucketExhausted):
        b.check()
    b.finish()
    assert b.limit == 100                       # a bucket cap says nothing about Spotify's real ceiling


def test_the_limit_is_fixed_and_does_not_rise_after_using_it_up(conn):
    b = quota.SearchBudget(conn)
    assert b.limit == quota.CALL_LIMIT == 675
    b.set_bucket("verify", None)
    log(conn, quota.CALL_LIMIT, "new")
    with pytest.raises(quota.QuotaExhausted) as excinfo:
        b.check()
    assert not isinstance(excinfo.value, quota.BucketExhausted)
    b.finish()
    assert quota.SearchBudget(conn).limit == quota.CALL_LIMIT


def test_what_the_capped_bucket_left_unused_flows_to_the_uncapped_one(conn):
    b = budget(conn)
    log(conn, 10, "new")                        # the 80% bucket only used 10 of its 80
    b.set_bucket("verify", None)
    log(conn, 89, "verify")
    b.check()                                   # 99 of 100 used: still allowed
    b.record_call()
    with pytest.raises(quota.QuotaExhausted):
        b.check()


def test_calls_are_tagged_with_their_bucket(conn):
    b = budget(conn)
    b.set_bucket("new", 0.8)
    b.record_call()
    b.set_bucket("verify", None)
    b.record_call()
    b.record_call()
    assert db.search_calls_in_last_24h(conn, "new") == 1
    assert db.search_calls_in_last_24h(conn, "verify") == 2
    assert db.search_calls_in_last_24h(conn) == 3


def test_a_real_block_stops_searching_but_does_not_change_the_limit(conn):
    b = quota.SearchBudget(conn)
    log(conn, 10, "new")
    b.record_block(3600)
    assert b.limit == quota.CALL_LIMIT and b.blocked
    with pytest.raises(quota.QuotaBlocked):
        quota.SearchBudget(conn).check()        # the block survives into the next run


def _age_calls(conn, minutes_left):
    """Make every logged call expire `minutes_left` minutes from now."""
    from datetime import datetime, timedelta
    at = (datetime.now() - timedelta(hours=24) + timedelta(minutes=minutes_left)).isoformat()
    conn.execute("UPDATE search_calls SET called_at = ?", (at,))


def test_without_a_wait_allowance_a_full_budget_raises_at_once(conn):
    b = budget(conn, limit=5)
    log(conn, 5, "queue")
    slept = []
    b._sleep = slept.append
    with pytest.raises(quota.QuotaExhausted):
        b.check()
    assert slept == []


def test_waits_for_yesterdays_calls_to_expire_when_allowed(conn):
    b = budget(conn, limit=5)
    log(conn, 5, "queue")
    _age_calls(conn, 2)                         # they leave the window in 2 minutes
    b.max_wait_seconds = 600

    def fake_sleep(seconds):                    # time passes: the calls expire
        conn.execute("DELETE FROM search_calls")
    b._sleep = fake_sleep
    b.check()                                   # no exception: it waited
    assert 100 < b.waited_seconds < 130


def test_does_not_wait_longer_than_allowed(conn):
    b = budget(conn, limit=5)
    log(conn, 5, "queue")
    _age_calls(conn, 30)                        # 30 minutes away
    b.max_wait_seconds = 600                    # only 10 allowed
    b._sleep = lambda s: pytest.fail("should not sleep")
    with pytest.raises(quota.QuotaExhausted):
        b.check()
