"""Build/update a Spotify playlist from the top-played tracks in a specific
day/daypart window — e.g. "vrijdagavond" or a "weekend energy" combo.

Deliberately prints only a short summary to stdout, not the full per-track
list: this is meant to be run standalone (or by an LLM-driven workflow)
without the whole track dump needing to pass through it. Full detail goes
to a log file under logs/ instead.

--top N means N tracks *with a Spotify id*: a track that can't be added because
it has none is skipped and the next one down the ranking takes its place, so
the playlist really gets N tracks (scanning at most N x LOOKAHEAD candidates).

Only the last --days days count (default 90, like the daily report; 0 = all
history). relisten.nl stations have years of history, so without a window
their "top" would be an all-time list.

Every run puts the playlist in ranking order (most played first) by replacing
its contents in one call. Before that it reads the real playlist: a track of
ours you removed in Spotify goes on this playlist's blocklist and never comes
back; tracks you added yourself stay, at the bottom. Nothing on the Spotify
playlist "RadioScrobbler - Blocked" (BLOCKED_PLAYLIST) ever goes in. Liked tracks get no
special treatment (since 2026-12-02): out of the top, out of the playlist.

Examples:
    # vrijdagavond top 30
    python build_playlist.py "RadioScrobbler - Vrijdagavond" --daynr 5 --daypart 3

    # weekend energy: vrijdagavond + heel zaterdag
    python build_playlist.py "Weekend Energy" --daynr 5 --daypart 3 --daynr 6
"""
import argparse
import os
import re
from datetime import datetime, timedelta

from dotenv import load_dotenv

import db
import quota
from resolve import Resolver
from stations import STATIONS
from resync_playlist import get_playlist_tracks
from sync_playlist import _batched, _call_with_retry, find_track_match, get_or_create_playlist, get_spotify_client

LOG_DIR = "logs"
LOOKAHEAD = 5   # look at most this many times --top candidates for tracks that have an id
# More tracks than this missing from the real playlist at once looks like a
# read error or a cleared playlist, not hand-picked removals: don't blocklist.
MAX_MANUAL_REMOVALS = 20
# A playlist of your own in Spotify: whatever is on it never goes into any
# RadioScrobbler playlist. Read every run, never written to.
BLOCKED_PLAYLIST = "RadioScrobbler - Blocked"
BLOCKED_NAMES = {BLOCKED_PLAYLIST, "RS - Blocked"}   # the short name works too


def global_blocklist(sp):
    """(uris, {(artist key, title key)}) of the tracks on BLOCKED_PLAYLIST, so a
    blocked song is also recognised when the radio's spelling resolves to
    another release of it. None when the playlist can't be found or read."""
    try:
        results = sp.current_user_playlists()
        playlist_id = None
        while results and not playlist_id:
            playlist_id = next((p["id"] for p in results["items"] if p and p["name"] in BLOCKED_NAMES), None)
            results = sp.next(results) if results.get("next") and not playlist_id else None
        if not playlist_id:
            return None
        tracks = get_playlist_tracks(sp, playlist_id)
    except Exception as exc:                      # never let this stop the playlist update
        print(f"Let op: '{BLOCKED_PLAYLIST}' niet te lezen ({exc}); alleen de eigen blocklist gebruikt.")
        return None
    keys = {(db.artist_key(artists[0]), db.title_key(name)) for name, artists in tracks.values() if artists}
    return set(tracks), keys


def _text_blocked(artist, title, keys) -> bool:
    if not keys:
        return False
    a, t = db.artist_key(artist), db.title_key(title)
    return any(t == bt and ba and ba in a for ba, bt in keys)


DEFAULT_DAYS = 90


def top_tracks(conn, daynrs, dayparts, exclude_stations, limit, stations=(), since=None):
    """`stations` (include) limits to those stations; `exclude_stations` drops
    some from all. Prefer include for a station playlist: an exclude list
    silently lets in every station added later."""
    where, params = [], []
    if since:
        where.append("played_at >= ?")
        params.append(since.replace(microsecond=0).isoformat())
    if stations:
        where.append(f"station_slug IN ({','.join('?' * len(stations))})")
        params.extend(stations)
    if daynrs:
        where.append(f"daynr IN ({','.join('?' * len(daynrs))})")
        params.extend(daynrs)
    if dayparts:
        where.append(f"daypart IN ({','.join('?' * len(dayparts))})")
        params.extend(dayparts)
    for station in exclude_stations:
        where.append("station_slug != ?")
        params.append(station)
    where_clause = " AND ".join(where) if where else "1=1"

    query = f"""
        SELECT artist, title, COUNT(*) as plays, MAX(played_at) AS last FROM plays
        WHERE {where_clause}
        GROUP BY artist COLLATE NOCASE, title COLLATE NOCASE
        ORDER BY plays DESC, last DESC
        LIMIT ?
    """
    # Case variants (Studio Brussel writes in CAPITALS) count as one song; with
    # MAX(played_at) SQLite takes artist/title from the latest play, a real pair.
    return [r[:3] for r in conn.execute(query, [*params, limit]).fetchall()]


def pick_tracks(resolver, candidates, top, log_lines=None, blocked=frozenset(), blocked_keys=frozenset()):
    """Walk `candidates` (artist, title, plays), most played first, and keep the
    ones that resolve to a Spotify id until `top` distinct ones are found.
    Blocked uris (or songs matching blocked_keys by artist/title) are skipped,
    so the next one down takes their place.
    Returns (uris in ranking order, number of candidates looked at)."""
    notes = {"cached": " (cached)", "reccobeats": "  (via ReccoBeats)",
             "candidate": "  (ReccoBeats-kandidaat, nog niet door Spotify bevestigd)",
             "untried": "  (niet geprobeerd: Spotify niet beschikbaar)",
             "blocked": "  (op de blocklist, overgeslagen)"}
    uris, scanned = [], 0
    for artist, title, plays in candidates:
        if len(uris) >= top:
            break
        scanned += 1
        if _text_blocked(artist, title, blocked_keys):
            if log_lines is not None:
                log_lines.append(f"BLOK  {plays:3}x  {artist} - {title}  (op '{BLOCKED_PLAYLIST}')")
            continue
        uri, how = resolver.resolve(artist, title)
        if uri in blocked:
            how = "blocked"
        elif uri and uri not in uris:
            uris.append(uri)
        if log_lines is not None:
            log_lines.append(f"{'OK  ' if uri else 'MISS'}  {plays:3}x  {artist} - {title}" +
                             (f"  -> {uri}" if uri and how != "cached" else "") + notes.get(how, ""))
    return uris, scanned


def arrange(ordered, actual, known, blocked):
    """The playlist as it should be: the ranking (most played first), then the
    tracks someone added by hand in Spotify (in their order, unless blocked).
    Returns (final uris, hand-added uris)."""
    ranked = set(ordered)
    by_hand = [u for u in dict.fromkeys(actual) if u not in known and u not in ranked and u not in blocked]
    return list(ordered) + by_hand, by_hand


def _slugify(name: str) -> str:
    return "dp_" + re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("playlist_name")
    parser.add_argument("--daynr", type=int, action="append", default=[],
                         help="ma=1..zo=7, herhaalbaar (OR). Leeg = alle dagen.")
    parser.add_argument("--daypart", type=int, action="append", default=[],
                         help="0=nacht 1=ochtend 2=middag 3=avond, herhaalbaar (OR). Leeg = hele dag.")
    parser.add_argument("--station", action="append", default=[],
                         help="Alleen deze zender-ID, herhaalbaar (OR). Leeg = alle zenders.")
    parser.add_argument("--exclude-station", action="append", default=[],
                         help="Zender-ID uitsluiten, herhaalbaar (voor een mix van 'alles behalve')")
    parser.add_argument("--top", type=int, default=30)
    parser.add_argument("--days", type=int, default=DEFAULT_DAYS,
                         help=f"Alleen plays van de laatste N dagen (default {DEFAULT_DAYS}; 0 = alles)")
    parser.add_argument("--playlist-key", default=None,
                         help="Lokale sleutel om deze playlist te tracken (default: afgeleid van de naam)")
    args = parser.parse_args()
    unknown = [st for st in args.station + args.exclude_station if st not in STATIONS]
    if unknown:   # a typo would otherwise silently give an empty or too-wide playlist
        parser.error(f"onbekende zender(s): {', '.join(unknown)} (bekend: {', '.join(STATIONS)})")

    load_dotenv()
    db_path = os.environ.get("DB_PATH", "data/radioscrobbler.db")
    conn = db.connect(db_path)
    playlist_key = args.playlist_key or _slugify(args.playlist_name)

    candidates = top_tracks(conn, args.daynr, args.daypart, args.exclude_station, args.top * LOOKAHEAD,
                            stations=args.station,
                            since=datetime.now() - timedelta(days=args.days) if args.days else None)

    sp = get_spotify_client()
    budget = quota.SearchBudget(conn)
    resolver = Resolver(conn, sp, budget, find_track_match, total=len(candidates))
    log_lines = [f"Kandidaten: {len(candidates)} (daynr={args.daynr or 'alle'}, "
                 f"daypart={args.daypart or 'alle'}, station={args.station or 'alle'}, "
                 f"exclude={args.exclude_station}, dagen={args.days or 'alle'}), "
                 f"gezocht naar {args.top} nummers met een Spotify-id"]

    playlist_id = get_or_create_playlist(sp, conn, playlist_key, args.playlist_name)
    actual = list(get_playlist_tracks(sp, playlist_id))          # real order on Spotify
    known_uris = db.get_playlist_tracks(conn, playlist_key)      # what we put there
    removed_by_hand = known_uris - set(actual)
    if len(removed_by_hand) > MAX_MANUAL_REMOVALS:
        print(f"Let op: {len(removed_by_hand)} van onze nummers ontbreken op Spotify; dat lijkt geen handwerk, "
              f"dus niets op de blocklist gezet.")
    elif removed_by_hand:
        db.add_to_blocklist(conn, playlist_key, list(removed_by_hand))
        log_lines.append(f"Zelf verwijderd in Spotify, nu op de blocklist: {len(removed_by_hand)}")
    blocked_uris = db.get_blocklist(conn, playlist_key)
    blocked_keys = set()
    shared = global_blocklist(sp)
    if shared is None:
        print(f"Let op: playlist '{BLOCKED_PLAYLIST}' niet gevonden; alleen de eigen blocklist gebruikt.")
    else:
        blocked_uris |= shared[0]
        blocked_keys = shared[1]
        log_lines.append(f"'{BLOCKED_PLAYLIST}': {len(shared[0])} nummers geblokkeerd")

    ordered_uris, scanned = pick_tracks(resolver, candidates, args.top, log_lines, blocked_uris, blocked_keys)
    desired_uris = set(ordered_uris)
    budget.finish()
    if not resolver.spotify_available:
        log_lines.append(f"Spotify Search unavailable for the rest of this run "
                          f"(limit={budget.limit}/24h, blocked_until={budget.blocked_until}); "
                          f"{resolver.reccobeats_lookups} tracks looked up via ReccoBeats instead")

    final, added_by_hand = arrange(ordered_uris, actual, known_uris, blocked_uris)
    to_add = [u for u in ordered_uris if u not in set(actual)]
    to_remove = [u for u in dict.fromkeys(actual) if u not in set(final)]
    reordered = final != actual
    if reordered:
        batches = list(_batched(final))
        _call_with_retry(sp.playlist_replace_items, playlist_id, batches[0] if batches else [])
        for batch in batches[1:]:
            _call_with_retry(sp.playlist_add_items, playlist_id, batch)
    db.remove_playlist_tracks(conn, playlist_key, [u for u in known_uris if u not in desired_uris])
    db.add_playlist_tracks(conn, playlist_key, [u for u in ordered_uris if u not in known_uris])

    os.makedirs(LOG_DIR, exist_ok=True)
    log_path = os.path.join(LOG_DIR, f"{playlist_key}_{datetime.now():%Y%m%d_%H%M%S}.log")
    with open(log_path, "w") as f:
        f.write("\n".join(log_lines) + "\n")

    print(f"Gewenst: {args.top}, gevonden: {len(desired_uris)} (na {scanned} nummers bekeken; {resolver.new_lookups} nieuwe lookups: "
          f"{resolver.spotify_lookups} Spotify, {resolver.reccobeats_lookups} ReccoBeats)")
    if not resolver.spotify_available:
        print(f"Spotify Search unavailable this run — used ReccoBeats where possible; "
              f"unverified matches will retry Spotify next run.")
    print(f"Playlist '{args.playlist_name}': +{len(to_add)} -{len(to_remove)} (nu {len(final)} totaal)"
          + ("" if reordered else ", volgorde klopte al"))
    if added_by_hand or removed_by_hand:
        print(f"Zelf toegevoegd (blijft onderaan): {len(added_by_hand)}; zelf verwijderd: {len(removed_by_hand)}")
    print(f"Link: https://open.spotify.com/playlist/{playlist_id}")
    print(f"Details per nummer: {log_path}")


if __name__ == "__main__":
    main()
