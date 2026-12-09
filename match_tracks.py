"""Match played tracks to Spotify — and nothing else. Unlike sync_playlist.py,
this never creates or changes a playlist; it only fills the local match
tables (track_match / track_services), so playlists can be designed
separately afterwards (e.g. build_playlist.py).

Tracks are handled most-played first (matching_queue.py: popularity = number
of plays, all history). Two steps (since 2026-10-05):
  1. ReccoBeats (free, ~2 s per lookup) for every new track — no id at all
     yet — so as many tracks as possible get a candidate id without touching
     Spotify's budget;
  2. one Spotify queue, most played first, with the scarce Search budget
     (quota.py): candidates to verify (from ReccoBeats or Relisten) and the
     new tracks ReccoBeats could not find, which only Spotify can.
Before, Spotify went to new tracks first (80% of the budget), so a track
played once got Spotify before a candidate played twenty times.
A track played once and not seen for 90 days no longer gets Spotify calls.
  3. with what Search budget is left: tracks Spotify said "no match" for but
     the radio keeps playing (>= 10 plays in 90 days) are searched again,
     at most once a month each, for as long as the budget lasts (matching_queue.
     nomatch_retries). A hit replaces the "no match", also for the track's
     other spellings.
Prints a progress line every 200 tracks.

Examples:
    python match_tracks.py                       # all stations, all history
    python match_tracks.py zeilsteen slamnonst   # just these stations
    python match_tracks.py --days 30 --limit 300 # last 30 days, at most 300 lookups
    python match_tracks.py --explain 20          # show what would go first, and why; matches nothing
"""
import argparse
import os
import time
from datetime import datetime

from dotenv import load_dotenv

import db
import matching_queue as mq
import quota
from resolve import Resolver
from stations import STATIONS
from sync_playlist import find_track_match, get_spotify_client, get_track

# Seconds this run may wait in total for yesterday's Search calls to leave
# the rolling 24h window (see quota.SearchBudget.max_wait_seconds). The daily
# run spends its budget in ~8 minutes, so 20 minutes is plenty.
MAX_BUDGET_WAIT = 20 * 60



def _run(resolver, items, conn, limit, needs_spotify):
    """Resolve `items` in order and share each outcome with the track's other
    spellings. Stops early when the phase needs Spotify and it stops being
    available (returns True: carry on with the next phase) or when the overall
    lookup limit is reached (returns False: stop everything)."""
    for item in items:
        if limit is not None and resolver.new_lookups >= limit:
            return False
        _, how = resolver.resolve(item.artist, item.title)
        if len(item.variants) > 1 and how != "cached":
            db.copy_match(conn, item.artist, item.title, item.variants)
        if needs_spotify and not resolver.spotify_available:
            break
    return True


def _retry_nomatches(resolver, conn, stations, args):
    """Step 3: re-search old "no match" answers (see module docstring)."""
    retries = mq.nomatch_retries(conn, queue=mq.build_queue(conn, stations, args.days))
    due = len(retries)
    if args.retry_limit is not None:
        retries = retries[:args.retry_limit]
    resolver.start_phase(f"3. no-matches searched again ({due} due, as many as the Search budget allows)", len(retries))
    found, asked = [], 0
    for r in retries:
        if args.limit is not None and resolver.new_lookups >= args.limit:
            break
        uri, how = resolver.resolve(r.item.artist, r.item.title, force=True)
        if how == "spotify":
            asked += 1
            if uri:
                found.append(f"{r.item.artist} - {r.item.title}")
                db.share_new_match(conn, r.item.artist, r.item.title, r.item.variants)
        if not resolver.spotify_available:
            break
    print(f"Searched {asked} no-match(es) again, {len(found)} now found"
          + (": " + "; ".join(found[:10]) + (" ..." if len(found) > 10 else "") if found else ""), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stations", nargs="*", metavar="station",
                        help="Station slug(s); default: all. Known: " + ", ".join(STATIONS))
    parser.add_argument("--days", type=int, default=None,
                        help="Only tracks played in the last N days (default: all history)")
    parser.add_argument("--limit", type=int, default=None,
                        help="Stop after this many new lookups (Spotify + ReccoBeats), default: no limit")
    parser.add_argument("--retry-limit", type=int, default=None,
                        help="Step 3: re-search at most this many old no-matches (default: as many as the budget allows, 0 = off)")
    parser.add_argument("--explain", type=int, metavar="N", default=None,
                        help="Only print the first N tracks of each step and why, then exit")
    args = parser.parse_args()
    unknown = [st for st in args.stations if st not in STATIONS]
    if unknown:
        parser.error(f"unknown station(s): {', '.join(unknown)} (known: {', '.join(STATIONS)})")

    load_dotenv()
    db_path = os.environ.get("DB_PATH", "data/radioscrobbler.db")
    conn = db.connect(db_path)

    stations = args.stations or list(STATIONS)
    adopted = db.adopt_sibling_matches(conn)   # free: "no match" -> another spelling's match
    if adopted:
        print(f"{len(adopted)} no-match(es) took over the Spotify match of another spelling: " +
              "; ".join(f"{a} - {t}" for a, t, _ in adopted[:10]) + (" ..." if len(adopted) > 10 else ""))
    queue = mq.build_queue(conn, stations, args.days)
    now = datetime.now()
    new = [i for i in queue if i.state == mq.NEW]
    fresh_new = [i for i in new if not i.expired(now)]
    verify = [i for i in queue if i.state == mq.VERIFY and not i.expired(now)]
    expired = sum(1 for i in queue if i.state != mq.DONE and i.expired(now))
    print(f"{len(queue)} tracks ({', '.join(stations)}; "
          f"{'last ' + str(args.days) + ' days' if args.days else 'all history'}): "
          f"{len(fresh_new)} new, {len(verify)} to verify, "
          f"{sum(1 for i in queue if i.state == mq.DONE)} settled by Spotify; "
          f"{expired} one-off tracks older than 90 days skipped for Spotify", flush=True)

    if args.explain is not None:
        spotify_queue = [i for i in queue if i.state in (mq.NEW, mq.VERIFY) and not i.expired(now)]
        for name, items in (("new (ReccoBeats first)", new), ("Spotify queue", spotify_queue)):
            print(f"-- first {args.explain} of '{name}':")
            for item in items[:args.explain]:
                print(f"  {item.reason()}: {item.artist} - {item.title}"
                      + (f"  (+{len(item.variants) - 1} other spelling(s))" if len(item.variants) > 1 else ""))
        retries = mq.nomatch_retries(conn, now, queue=queue)
        print(f"-- no-matches due for another search: {len(retries)} (first {args.explain}):")
        for r in retries[:args.explain]:
            print(f"  {r.recent_plays} plays in {mq.RETRY_WINDOW_DAYS} days, last tried {r.last_tried:%Y-%m-%d}: "
                  f"{r.item.artist} - {r.item.title}")
        return

    # Tracks Spotify settled under one spelling: give the other spellings the same answer (no API calls).
    shared = mq.propagate(conn, queue)
    if shared:
        print(f"{shared} other spellings updated from a settled sibling", flush=True)

    sp = get_spotify_client()
    budget = quota.SearchBudget(conn)
    budget.max_wait_seconds = MAX_BUDGET_WAIT
    # Direct checks (RS-020): candidates with a Spotify id are fetched by id
    # instead of searched, within a budget that finds its own ceiling.
    track_budget = quota.ApiBudget(conn, "get_track")
    direct_allowance = 0
    resolver = Resolver(conn, sp, budget, find_track_match, total=0)
    started = time.monotonic()

    # 1. ReccoBeats for every track without any id (Spotify's budget is not touched)
    resolver.spotify_available = False
    resolver.allow_fallback = True
    resolver.start_phase("1. new tracks via ReccoBeats", len(new))
    keep_going = _run(resolver, new, conn, args.limit, needs_spotify=False)

    # 2. one Spotify queue, most played first: candidates to verify plus what
    #    ReccoBeats could not find. Re-read: step 1 turned many NEW into VERIFY.
    if keep_going and not budget.blocked and budget.wait_for_room():
        now = datetime.now()
        spotify_queue = [i for i in mq.build_queue(conn, stations, args.days)
                         if i.state in (mq.NEW, mq.VERIFY) and not i.expired(now)]
        resolver.spotify_available = True
        resolver.allow_fallback = False
        budget.set_bucket("queue", None)
        resolver.spotify_track = get_track
        direct_allowance = track_budget.allowance()
        resolver.direct_checks_left = direct_allowance
        resolver.start_phase("2. Spotify queue (verify + not found by ReccoBeats)", len(spotify_queue))
        keep_going = _run(resolver, spotify_queue, conn, args.limit, needs_spotify=True)

        # 3. budget left: search again for no-matches the radio keeps playing
        if keep_going and resolver.spotify_available and args.retry_limit != 0:
            _retry_nomatches(resolver, conn, stations, args)
    budget.finish()

    if direct_allowance or resolver.direct_blocked:
        print("Get Track budget: " + track_budget.finish(
            used_all=resolver.direct_checks >= direct_allowance, blocked=resolver.direct_blocked))
    if budget.waited_seconds:
        print(f"Waited {int(budget.waited_seconds)}s in total for the Spotify budget to free up.")
    elapsed = int(time.monotonic() - started)
    print(f"Done in {elapsed // 60}m{elapsed % 60:02d}s: {resolver.new_lookups} new lookups "
          f"({resolver.spotify_lookups} Spotify, {resolver.reccobeats_lookups} ReccoBeats, "
          f"{resolver.direct_confirmed} direct)")
    if resolver.direct_checks:
        print(f"Direct checks: {resolver.direct_checks} candidate ids fetched, {resolver.direct_confirmed} confirmed "
              f"without Search, {resolver.direct_checks - resolver.direct_confirmed} left to Search")
    if resolver.spotify_errors or resolver.reccobeats_errors:
        print(f"Not answered (nothing recorded, next run asks again): {resolver.spotify_errors} Spotify, "
              f"{resolver.reccobeats_errors} ReccoBeats")
    if budget.blocked or budget.exhausted():
        print(f"Spotify Search budget used up for now (limit={budget.limit}/24h, "
              f"blocked_until={budget.blocked_until}).")
    pruned = db.prune_orphan_candidates(conn)
    if pruned:
        print(f"Removed {pruned} leftover candidate track(s) no spelling uses any more.")
    verified, unverified = conn.execute(
        "SELECT COALESCE(SUM(verified), 0), COALESCE(SUM(1 - verified), 0) "
        "FROM track_services WHERE service = 'spotify'").fetchone()
    print(f"Overall: {verified} confirmed by Spotify, {unverified} candidates awaiting Spotify.")


if __name__ == "__main__":
    main()
