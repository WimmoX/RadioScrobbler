"""Known stations: OnlineRadioBox station identifier -> Spotify playlist name.

Station identifiers are either a bare slug (assumes the 'nl' locale on
OnlineRadioBox) or 'locale/slug' for stations listed under another country.
"""

STATIONS = {
    "pingclass": "Penguin Classics",
    "kinkclassics": "KINK Classics",
    "kinkdistortion": "KINK Distortion",
    "zeilsteen": "Zeilsteen Radio",
    "slamnonst": "SLAM! Non Stop",
    "radio2": "NPO Radio 2",
    "npo3fm": "NPO 3FM",
    "be/studiobrussel": "Studio Brussel",
}

# Every station gets a "RadioScrobbler - <name>" top 90 playlist (last 90
# days, that station only), refreshed by full_sync.sh: a station added with
# add_station.py gets its playlist on the next run without further changes.
# The name is "<station name> Top 90" unless overridden here (the names the
# existing playlists were created with). Keep this BELOW STATIONS too.
TOP90_NAMES = {
    "pingclass": "Pinguin Classics Top 90",
    "zeilsteen": "Zeilsteen Top 90",
    "be/studiobrussel": "StuBru Top 90",
}


def top90_playlists() -> list[tuple[str, str]]:
    """(playlist name, station id) for every station's top 90 playlist."""
    return [("RadioScrobbler - " + TOP90_NAMES.get(sid, f"{name} Top 90"), sid) for sid, name in STATIONS.items()]


# Stations whose history is scraped from relisten.nl (see relisten.py) instead
# of OnlineRadioBox: station id -> relisten slug. Relisten keeps years of
# history and has NPO 3FM, which OnlineRadioBox has no data for. Keep this
# BELOW STATIONS: add_station.py appends to the STATIONS block by name, and
# remove_station.py drops every line keyed on the station id.
RELISTEN_SLUGS = {
    "radio2": "radio2",
    "kinkdistortion": "kink-distortion",
    "npo3fm": "3fm",
}


if __name__ == "__main__":
    # `python stations.py top90`: tab-separated lines for full_sync.sh
    import sys
    if sys.argv[1:] == ["top90"]:
        for name, sid in top90_playlists():
            print(f"{name}\t{sid}")
