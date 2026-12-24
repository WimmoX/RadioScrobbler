from datetime import datetime, timedelta

import db
from conftest import play
from report import playlist_args, track_plays


def test_playlist_args_from_log_line():
    name, args = playlist_args("RadioScrobbler - Vrijdagavond --daynr 5 --daypart 3 --top 90 "
                               "--station pingclass --station radio2")
    assert name == "RadioScrobbler - Vrijdagavond"
    assert args["daynr"] == [5] and args["daypart"] == [3]
    assert args["station"] == ["pingclass", "radio2"] and args["days"] == 90


def test_track_plays_counts_station_plays_in_window(conn):
    recent = (datetime.now() - timedelta(days=2)).strftime("%Y-%m-%d %H:%M")
    later = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d %H:%M")
    old = (datetime.now() - timedelta(days=200)).strftime("%Y-%m-%d %H:%M")
    plays = [play("Therapy?", "Diane", recent), play("THERAPY?", "DIANE", later), play("Therapy?", "Diane", old)]
    db.save_plays(conn, "pingclass", plays)
    db.save_plays(conn, "radio2", [play("Therapy?", "Diane", recent)])
    db.save_match(conn, "Therapy?", "Diane", "spotify:track:x", "Diane", ["Therapy?"])
    tid = conn.execute("SELECT track_id FROM track_match").fetchone()[0]
    _, args = playlist_args("X --station pingclass")
    assert track_plays(conn, {tid}, args) == {tid: 2}
