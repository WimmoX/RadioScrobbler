"""Direct checks only (RS-020): fetch candidate Spotify ids by id, without any
Search call, highest-priority candidates first. Confirmed matches are stored
as verified; the rest is left for match_tracks.py's Search as usual.

Also the probe for "does GET /v1/tracks share Search's quota?": run it while
the Search budget of the last 24h is (nearly) used up. If Spotify answers
QUOTA_EXCEEDED, it stops at once and says after how many calls.

    python direct_check.py 150

Stays within quota.ApiBudget('get_track'); a block freezes its limit, but a
manual run never raises it (only match_tracks.py's daily run does).
"""
import argparse
import os
from datetime import datetime

from dotenv import load_dotenv

import db
import matching_queue as mq
import quota
from resolve import Resolver
from sync_playlist import find_track_match, get_spotify_client, get_track


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("count", type=int, help="How many candidates to fetch")
    args = parser.parse_args()

    load_dotenv()
    conn = db.connect(os.environ.get("DB_PATH", "data/radioscrobbler.db"))
    now = datetime.now()
    items = [i for i in mq.build_queue(conn) if i.state == mq.VERIFY and not i.expired(now)]
    print(f"{len(items)} candidates with a Spotify id; Search calls in the last 24h: "
          f"{db.search_calls_in_last_24h(conn)}, get_track: {db.api_calls_in_last_24h(conn, 'get_track')}")

    resolver = Resolver(conn, get_spotify_client(), quota.SearchBudget(conn), find_track_match, progress_every=None)
    resolver.spotify_track = get_track
    track_budget = quota.ApiBudget(conn, "get_track")
    resolver.direct_checks_left = min(args.count, track_budget.allowance())
    print(f"Get Track budget: limit {track_budget.limit}/{track_budget.WINDOW_HOURS}h, "
          f"{track_budget.allowance()} left; this run: {resolver.direct_checks_left}")
    for item in items:
        if resolver.direct_checks_left <= 0:
            break
        _, uri = db.get_cached_match(conn, item.artist, item.title)
        if not uri:
            continue
        if resolver._direct_check(item.artist, item.title, uri) and len(item.variants) > 1:
            db.copy_match(conn, item.artist, item.title, item.variants)
        if resolver.direct_checks % 25 == 0:
            print(f"  ...{resolver.direct_checks} fetched, {resolver.direct_confirmed} confirmed", flush=True)

    if resolver.direct_blocked:
        print("Get Track budget: " + track_budget.finish(used_all=False, blocked=True))
    print(f"Done: {resolver.direct_checks} fetched, {resolver.direct_confirmed} confirmed without Search, "
          f"{resolver.direct_checks - resolver.direct_confirmed} not matching or failed. "
          f"Search calls in the last 24h: {db.search_calls_in_last_24h(conn)}, "
          f"get_track: {db.api_calls_in_last_24h(conn, 'get_track')}")


if __name__ == "__main__":
    main()
