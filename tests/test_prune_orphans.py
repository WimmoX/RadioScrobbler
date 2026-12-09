import db


def _count(conn, sql, *args):
    return conn.execute(sql, args).fetchone()[0]


def test_candidate_replaced_by_spotify_match_is_removed(conn):
    db.save_match(conn, "Madonna", "Holiday", "spotify:track:cand", "Holiday - Live", ["Madonna"], source="reccobeats")
    db.save_match(conn, "Madonna", "Holiday", "spotify:track:real", "Holiday", ["Madonna"])   # Search repoints
    assert db.prune_orphan_candidates(conn) == 1
    assert _count(conn, "SELECT COUNT(*) FROM track_services WHERE external_id = 'spotify:track:cand'") == 0
    assert _count(conn, "SELECT COUNT(*) FROM track_services WHERE external_id = 'spotify:track:real'") == 1
    assert _count(conn, "SELECT COUNT(*) FROM tracks") == 1


def test_candidate_still_used_by_a_spelling_stays(conn):
    db.save_match(conn, "Madonna", "Holiday", "spotify:track:cand", "Holiday", ["Madonna"], source="reccobeats")
    assert db.prune_orphan_candidates(conn) == 0


def test_orphan_in_a_playlist_stays(conn):
    db.save_match(conn, "Madonna", "Holiday", "spotify:track:cand", "Holiday", ["Madonna"], source="reccobeats")
    db.add_playlist_tracks(conn, "pingclass", ["spotify:track:cand"])
    db.save_match(conn, "Madonna", "Holiday", None)                                           # now "no match"
    assert db.prune_orphan_candidates(conn) == 0


def test_verified_track_without_spelling_stays(conn):
    db.save_match(conn, "Madonna", "Holiday", "spotify:track:real", "Holiday", ["Madonna"])
    db.save_match(conn, "Madonna", "Holiday", None)
    assert db.prune_orphan_candidates(conn) == 0
