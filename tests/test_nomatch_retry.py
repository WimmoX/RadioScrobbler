"""Step 3 of match_tracks.py: old Spotify "no match" answers for tracks the
radio keeps playing are searched again (matching_queue.nomatch_retries,
Resolver.resolve(force=True), db.share_new_match)."""
from datetime import datetime, timedelta

import db
import matching_queue as mq
from conftest import play
from resolve import Resolver

NOW = datetime(2026, 12, 6, 10, 0)


def plays(conn, artist, title, n, start=NOW - timedelta(days=20)):
    db.save_plays(conn, "radio2", [play(artist, title, (start + timedelta(hours=i)).strftime("%Y-%m-%d %H:%M"))
                                   for i in range(n)])


def nomatch(conn, artist, title, when=NOW - timedelta(days=60)):
    db.save_match(conn, artist, title, None)
    conn.execute("UPDATE track_match SET matched_at = ? WHERE artist_text = ? AND title_text = ?",
                 (when.isoformat(), artist.lower(), title.lower()))
    conn.commit()


def due(conn):
    return [(r.item.artist, r.item.title) for r in mq.nomatch_retries(conn, NOW)]


def test_often_played_old_nomatch_is_due_most_played_first(conn):
    plays(conn, "Prince", "Purple Rain", 12)
    plays(conn, "Siouxsie", "Dear Prudence", 30)
    nomatch(conn, "Prince", "Purple Rain")
    nomatch(conn, "Siouxsie", "Dear Prudence")
    assert due(conn) == [("Siouxsie", "Dear Prudence"), ("Prince", "Purple Rain")]


def test_not_due_when_played_too_little_recently_or_asked_lately(conn):
    plays(conn, "Rare", "Song", 9)
    plays(conn, "Old", "Hit", 50, start=NOW - timedelta(days=200))   # only long ago
    plays(conn, "Fresh", "Miss", 20)
    for a, t in (("Rare", "Song"), ("Old", "Hit")):
        nomatch(conn, a, t)
    nomatch(conn, "Fresh", "Miss", when=NOW - timedelta(days=10))
    assert due(conn) == []


def test_not_due_when_found_or_another_spelling_is_verified(conn):
    plays(conn, "Found", "It", 20)
    db.save_match(conn, "Found", "It", "spotify:track:1", "It", ["Found"])
    plays(conn, "Earth, Wind & Fire", "Star", 10)
    plays(conn, "Earth Wind & Fire", "Star", 10, start=NOW - timedelta(days=40))  # other times: not deduplicated
    nomatch(conn, "Earth, Wind & Fire", "Star")
    db.save_match(conn, "Earth Wind & Fire", "Star", "spotify:track:2", "Star", ["Earth, Wind & Fire"])
    assert due(conn) == []


def test_plays_of_all_spellings_count_and_newest_attempt_decides(conn):
    plays(conn, "Hall & Oates", "Maneater", 6)
    plays(conn, "Hall and Oates", "Maneater", 6, start=NOW - timedelta(days=40))
    nomatch(conn, "Hall & Oates", "Maneater")
    nomatch(conn, "Hall and Oates", "Maneater")
    (r,) = mq.nomatch_retries(conn, NOW)
    assert r.recent_plays == 12
    nomatch(conn, "Hall and Oates", "Maneater", when=NOW - timedelta(days=5))
    assert due(conn) == []


class FakeBudget:
    blocked = False

    def check(self):
        pass

    def record_call(self):
        pass


def test_forced_resolve_replaces_nomatch_and_shares_it_with_other_spellings(conn):
    plays(conn, "Hall & Oates", "Maneater", 6)
    plays(conn, "Hall and Oates", "Maneater", 6, start=NOW - timedelta(days=40))
    nomatch(conn, "Hall & Oates", "Maneater")
    nomatch(conn, "Hall and Oates", "Maneater")
    hit = {"uri": "spotify:track:m", "name": "Maneater", "artists": [{"name": "Daryl Hall & John Oates"}]}
    resolver = Resolver(conn, None, FakeBudget(), lambda sp, a, t, b: hit, progress_every=None)

    assert resolver.resolve("Hall & Oates", "Maneater") == (None, "cached")          # normal: no new call
    assert resolver.resolve("Hall & Oates", "Maneater", force=True) == ("spotify:track:m", "spotify")
    db.share_new_match(conn, "Hall & Oates", "Maneater", [("Hall & Oates", "Maneater"), ("Hall and Oates", "Maneater")])
    assert db.get_cached_match(conn, "Hall and Oates", "Maneater") == (True, "spotify:track:m")
    assert due(conn) == []


def test_forced_miss_only_refreshes_when_it_was_asked(conn):
    plays(conn, "Miley", "Bass Persuades", 20)
    nomatch(conn, "Miley", "Bass Persuades")
    resolver = Resolver(conn, None, FakeBudget(), lambda sp, a, t, b: None, progress_every=None)
    assert resolver.resolve("Miley", "Bass Persuades", force=True) == (None, "spotify")
    assert due(conn) == []     # asked just now: next try in a month
