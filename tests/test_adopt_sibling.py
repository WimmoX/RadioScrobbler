import db


def _match(conn, artist, title, uri, sp_title, sp_artists):
    db.save_match(conn, artist, title, uri, sp_title, sp_artists)


def test_no_match_takes_over_another_spellings_match(conn):
    _match(conn, "HUGEL & ULTRA NATE", "Movin' to the sun", "spotify:track:h", "Movin' To The Sun", ["HUGEL"])
    db.save_match(conn, "Hugel Ft. Imael Angel & Ultra Nate", "Movin' To The Sun", None)
    fixed = db.adopt_sibling_matches(conn)
    assert len(fixed) == 1
    assert db.get_cached_match(conn, "Hugel Ft. Imael Angel & Ultra Nate", "Movin' To The Sun") == (True, "spotify:track:h")


def test_other_artist_with_same_title_is_left_alone(conn):
    _match(conn, "Adele", "Hello", "spotify:track:a", "Hello", ["Adele"])
    db.save_match(conn, "Lionel Richie", "Hello", None)
    assert db.adopt_sibling_matches(conn) == []
    assert db.get_cached_match(conn, "Lionel Richie", "Hello") == (True, None)


def test_a_sibling_matched_to_another_song_is_not_copied(conn):
    _match(conn, "The Buggles", "The Plastic Age", "spotify:track:v", "Video Killed The Radio Star", ["The Buggles"])
    db.save_match(conn, "Buggles", "The Plastic Age", None)
    assert db.adopt_sibling_matches(conn) == []
