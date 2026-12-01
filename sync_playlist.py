"""Rebuild a Spotify playlist from recently played tracks in the local database.

Only tracks not already resolved in track_match trigger a Spotify Search
API call, so repeated runs stay cheap.
"""
import argparse
import os
from datetime import datetime, timedelta

import time

import requests
import spotipy
from dotenv import load_dotenv
from spotipy.oauth2 import SpotifyOAuth

import db
import matching_queue as mq
import quota
from matching import best_candidate_variants
from resolve import Resolver
from retry import RateLimited, call_with_retry
from stations import STATIONS

SCOPE = "playlist-modify-public playlist-modify-private playlist-read-private user-library-read"
LOOKBACK_DAYS = 14
# GET /me/library/contains rejects more than 40 URIs per call with
# "400 Too many uris requested" (measured 2026-09-24: 40 ok, 41 fails).
LIKED_CHECK_BATCH = 40
SEARCH_RETRY_WAITS = (2, 5, 15)   # seconds before each retry of a Search call Spotify couldn't answer


def get_spotify_client() -> spotipy.Spotify:
    # retries=0/status_retries=0 (RS-005): stop spotipy's own urllib3-level
    # retry from sleeping out a 429's Retry-After *inside* the HTTP call,
    # invisibly, for minutes to hours.
    #
    # status_forcelist=[999] (RS-010): with retries=0, urllib3's adapter
    # still *intercepts* any status in its forcelist (default includes 429)
    # before handing control back — and because total=0 leaves no retries
    # to actually perform, it raises requests.exceptions.RetryError instead
    # of a normal HTTPError. spotipy's RetryError handler (unlike its
    # HTTPError handler) does NOT forward the response's real headers or
    # the body's "reason" field — so our own backoff/quota code was
    # silently getting a fake Retry-After of 1 and no QUOTA_EXCEEDED
    # signal, even during a real, multi-hour block. Passing a status code
    # Spotify never returns keeps urllib3 from intercepting 429 at all, so
    # it reaches spotipy's normal HTTPError path with the real data intact.
    # (status_forcelist=[] would NOT work here: spotipy does
    # `status_forcelist or self.default_retry_codes`, and an empty list is
    # falsy in Python, so it would silently fall back to the default.)
    return spotipy.Spotify(
        auth_manager=SpotifyOAuth(
            client_id=os.environ["SPOTIFY_CLIENT_ID"],
            client_secret=os.environ["SPOTIFY_CLIENT_SECRET"],
            redirect_uri=os.environ["SPOTIFY_REDIRECT_URI"],
            scope=SCOPE,
            # Configurable so the token can live on a mounted volume in the
            # container (RS-SPOT-01); the default keeps the Mac setup as is.
            cache_path=os.environ.get("SPOTIFY_CACHE_PATH", ".cache"),
        ),
        retries=0,
        status_retries=0,
        status_forcelist=[999],
    )


def _call_with_retry(fn, *args, **kwargs):
    def attempt():
        try:
            return fn(*args, **kwargs)
        except spotipy.SpotifyException as e:
            if e.http_status == 429:
                retry_after = int(e.headers.get("Retry-After", 1))
                # QUOTA_EXCEEDED is a different, much longer-lived block than
                # an ordinary rate limit — retrying it just burns more of the
                # same exhausted budget (see LessonsLearned.md), so this
                # raises straight out instead of going through retry.py's
                # backoff loop (which only knows how to retry RateLimited).
                if e.reason == "QUOTA_EXCEEDED":
                    raise quota.QuotaBlocked(retry_after)
                raise RateLimited(retry_after)
            if e.http_status >= 500:
                raise quota.SpotifyUnavailable(f"HTTP {e.http_status}") from e
            raise
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as e:
            raise quota.SpotifyUnavailable(f"{type(e).__name__}: {e}") from e
    return call_with_retry(attempt)


def find_track_match(sp: spotipy.Spotify, artist: str, title: str, budget: quota.SearchBudget) -> dict | None:
    """Returns the best-matching Spotify track item (uri/name/artists), or None.
    Callers that need the normalized (title, artist list) for db.save_match
    should use item["name"] / [a["name"] for a in item["artists"]] — that's
    Spotify's own structured data, not our search-query text.

    Raises quota.QuotaExhausted / quota.QuotaBlocked instead of making a
    Search call we shouldn't — see quota.py."""
    def do_search(query):
        # A 5xx/timeout is retried here, for Search only: retrying a playlist
        # write that Spotify may have half-applied could add a track twice.
        for wait in (*SEARCH_RETRY_WAITS, None):
            budget.check()
            try:
                results = _call_with_retry(sp.search, q=query, type="track", limit=5)
                break
            except quota.SpotifyUnavailable:
                budget.record_call()   # it may still count at Spotify's side
                if wait is None:
                    raise
                print(f"  Spotify didn't answer, retrying in {wait}s...", flush=True)
                time.sleep(wait)
        budget.record_call()
        return results["tracks"]["items"]

    # Structured query first. The scraped text is often garbled (artist and
    # title swapped, broken apostrophes, ...), so every reading of it is tried
    # on the results we already have (matching.text_variants — free). Only if
    # that finds nothing do we spend one more call on the plain query, whose
    # fuzzier matching also copes with a swapped pair.
    items = do_search(f"artist:{artist} track:{title}")
    best, _ = best_candidate_variants(items, artist, title)
    if best:
        return best
    plain = do_search(f"{artist} {title}")
    best, _ = best_candidate_variants(items + plain, artist, title)
    return best


def get_track(sp: spotipy.Spotify, uri: str) -> dict | None:
    """Spotify's own track item for an id (GET /v1/tracks/{id}, not Search;
    the batch variant is 403 in Development Mode, see SpotifyAPI.md)."""
    return _call_with_retry(sp.track, uri.split(":")[-1])


def filter_liked(sp: spotipy.Spotify, uris: list[str]) -> set[str]:
    """Return the subset of `uris` that are saved in the user's Liked Songs."""
    liked = set()
    track_ids = [uri.split(":")[-1] for uri in uris]
    for batch, id_batch in zip(_batched(uris, LIKED_CHECK_BATCH), _batched(track_ids, LIKED_CHECK_BATCH)):
        results = _call_with_retry(sp.current_user_saved_tracks_contains, id_batch)
        liked.update(uri for uri, is_saved in zip(batch, results) if is_saved)
    return liked


def get_or_create_playlist(sp: spotipy.Spotify, conn, station_slug: str, name: str) -> str:
    cached_id = db.get_playlist_id(conn, station_slug)
    if cached_id:
        return cached_id

    results = sp.current_user_playlists()
    while results:
        for playlist in results["items"]:
            if playlist["name"] == name:
                db.save_playlist_id(conn, station_slug, playlist["id"])
                return playlist["id"]
        results = sp.next(results) if results.get("next") else None
    # user_playlist_create() posts to the old /users/{id}/playlists endpoint,
    # which Spotify's Feb 2026 migration blocks for Development Mode apps
    # (always 403). current_user_playlist_create() uses /me/playlists instead.
    playlist = sp.current_user_playlist_create(name, public=True)
    # New playlists are meant to be public. Spotify doesn't always honour the
    # flag at creation, so if the response doesn't say public, switch it on.
    if playlist.get("public") is not True:
        sp.playlist_change_details(playlist["id"], public=True)
    db.save_playlist_id(conn, station_slug, playlist["id"])
    return playlist["id"]


def _batched(items: list, size: int = 100):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "station", nargs="?", choices=STATIONS.keys(),
        help="Station slug (defaults to STATION_SLUG in .env). Known: " + ", ".join(STATIONS),
    )
    args = parser.parse_args()

    load_dotenv()
    station_slug = args.station or os.environ["STATION_SLUG"]
    playlist_name = STATIONS.get(station_slug) or os.environ["PLAYLIST_NAME"]
    db_path = os.environ.get("DB_PATH", "data/radioscrobbler.db")

    conn = db.connect(db_path)
    # played_at is stored with minute precision (see LessonsLearned.md, RS-002);
    # round the cutoff the same way so the boundary comparison is apples-to-apples.
    since = (datetime.now() - timedelta(days=LOOKBACK_DAYS)).replace(second=0, microsecond=0)
    tracks = mq.sort_by_popularity(conn, db.recent_unique_tracks(conn, station_slug, since))
    print(f"{len(tracks)} unique tracks played on {station_slug} in the last {LOOKBACK_DAYS} days")

    sp = get_spotify_client()
    budget = quota.SearchBudget(conn)
    resolver = Resolver(conn, sp, budget, find_track_match, total=len(tracks))

    desired_uris = set()
    for artist, title in tracks:
        uri, _ = resolver.resolve(artist, title)
        if uri:
            desired_uris.add(uri)
    budget.finish()
    print(f"Matched {len(desired_uris)}/{len(tracks)} tracks ({resolver.new_lookups} new lookups: "
          f"{resolver.spotify_lookups} Spotify, {resolver.reccobeats_lookups} ReccoBeats)")
    if not resolver.spotify_available:
        print(f"Spotify Search unavailable for the rest of this run (limit={budget.limit}/24h, "
              f"blocked_until={budget.blocked_until}) — used ReccoBeats where possible; "
              f"unverified matches will retry Spotify next run.")

    known_uris = db.get_playlist_tracks(conn, station_slug)
    blocked_uris = db.get_blocklist(conn, station_slug)

    to_add = list(desired_uris - known_uris - blocked_uris)
    remove_candidates = list(known_uris - desired_uris)

    liked_uris = filter_liked(sp, remove_candidates) if remove_candidates else set()
    to_remove = [uri for uri in remove_candidates if uri not in liked_uris]
    kept_liked = len(remove_candidates) - len(to_remove)

    if not to_add and not to_remove:
        print("Playlist is already up to date, no Spotify writes needed.")
        return

    playlist_id = get_or_create_playlist(sp, conn, station_slug, playlist_name)

    for batch in _batched(to_remove):
        _call_with_retry(sp.playlist_remove_all_occurrences_of_items, playlist_id, batch)
    for batch in _batched(to_add):
        _call_with_retry(sp.playlist_add_items, playlist_id, batch)

    db.remove_playlist_tracks(conn, station_slug, to_remove)
    db.add_playlist_tracks(conn, station_slug, to_add)

    print(f"Playlist '{playlist_name}': added {len(to_add)}, removed {len(to_remove)} tracks "
          f"({len(desired_uris)} total, {kept_liked} kept because liked, "
          f"{len(desired_uris - known_uris) - len(to_add)} blocked from re-adding)")


if __name__ == "__main__":
    main()
