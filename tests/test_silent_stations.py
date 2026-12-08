from datetime import datetime

from report import silent_stations, silent_text

NOW = datetime(2026, 12, 7, 10, 7)


def station(last):
    return {"last": last}


def test_station_without_plays_in_24h_is_silent():
    per = {"pingclass": station("2026-12-04T15:09:00"), "kinkclassics": station("2026-12-07T09:58:00")}
    assert silent_stations(per, NOW) == [("pingclass", "2026-12-04T15:09:00")]


def test_station_never_played_is_silent():
    assert silent_stations({"pingclass": station(None)}, NOW) == [("pingclass", None)]


def test_just_inside_window_is_not_silent():
    assert silent_stations({"pingclass": station("2026-12-06T10:08:00")}, NOW) == []


def test_text_says_days_and_last_play():
    text = silent_text("pingclass", "2026-12-04T15:09:00", NOW)
    assert "2,8 dagen" in text and "2026-12-04 15:09" in text
