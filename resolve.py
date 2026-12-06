"""Resolve a played (artist, title) to a Spotify URI — the one place that
decides *which source gets asked, and what may be cached about the answer*.
Shared by sync_playlist.py and build_playlist.py.

Order: the local cache first, then Spotify's own Search while its budget
lasts (quota.py), then ReccoBeats once it doesn't (no quota of its own
observed so far — only its ~2s per lookup slows us down).

What may be cached (LessonsLearned.md, RS-013): a "no match" is a claim
about one source, and is only recorded for the source that actually looked.
  - Spotify looked and found nothing -> track_match(service='spotify', NULL)
  - ReccoBeats looked and found nothing -> track_match(service='reccobeats', NULL)
    (only stops ReccoBeats from asking again; Spotify may still try later)
  - Spotify was never asked -> nothing recorded for Spotify
A ReccoBeats hit is stored as an *unverified* Spotify match (see
track_services.verified) and is retried on Spotify in a later run.

Direct check (match_tracks.py only, RS-020): a track that already has an
unverified Spotify id (from relisten.nl or ReccoBeats) is first fetched by
that id (GET /v1/tracks/{id}) instead of searched. If Spotify's own title and
artist for it match the radio text, that counts as verified and no Search
call is spent; if not, the normal Search runs as before.
"""
import time

import db
import quota
import reccobeats
from matching import best_candidate_variants

PROGRESS_EVERY = 200
MAX_FAILURES_IN_A_ROW = 3


class Resolver:
    def __init__(self, conn, sp, budget, spotify_search, total: int | None = None,
                 progress_every: int | None = PROGRESS_EVERY):
        """`spotify_search(sp, artist, title, budget)` is sync_playlist.find_track_match;
        passed in rather than imported, because sync_playlist imports this module.
        Prints a progress line every `progress_every` tracks handled (cached or not),
        so a long run visibly does something; `total` only adds the "/N"."""
        self.total = total
        self.processed = 0
        self.spotify_search = spotify_search
        self.conn = conn
        self.sp = sp
        self.budget = budget
        self.progress_every = progress_every
        self.spotify_available = True
        self.allow_fallback = True   # False: Spotify only, never ReccoBeats (see match_tracks.py phases)
        self.spotify_lookups = 0
        self.reccobeats_lookups = 0
        self.reccobeats_errors = 0
        self.spotify_errors = 0
        self._spotify_failures_in_a_row = 0
        self._reccobeats_failures_in_a_row = 0
        self.started = time.monotonic()
        # Direct check: `spotify_track(sp, uri)` returns Spotify's track item
        # for a candidate id. Off (0) unless a caller sets a per-run allowance.
        self.spotify_track = None
        self.direct_checks_left = 0
        self.direct_checks = 0
        self.direct_confirmed = 0
        self.direct_blocked = False

    @property
    def new_lookups(self) -> int:
        return self.spotify_lookups + self.reccobeats_lookups + self.direct_confirmed

    def resolve(self, artist: str, title: str, force: bool = False) -> tuple[str | None, str]:
        """`force`: ask Spotify even if it already answered (re-searching an
        old "no match", match_tracks.py step 3); the new answer replaces the old."""
        result = self._resolve(artist, title, force)
        self.processed += 1
        self._progress()
        return result

    def _resolve(self, artist: str, title: str, force: bool = False) -> tuple[str | None, str]:
        """Returns (uri or None, how) where how is one of:
        'cached'    already resolved (uri None = confirmed no match)
        'spotify'   looked up on Spotify just now (uri None = Spotify has no match)
        'reccobeats' found via ReccoBeats just now (unverified)
        'candidate' Spotify unavailable; keeping the earlier ReccoBeats candidate
        'untried'   Spotify unavailable and ReccoBeats has nothing: nothing recorded
                    for Spotify, so a later run can still ask it"""
        is_cached, uri = db.get_cached_match(self.conn, artist, title)
        if is_cached and not force:
            return uri, "cached"

        if uri and self.spotify_available and self.spotify_track and self.direct_checks_left > 0:
            confirmed = self._direct_check(artist, title, uri)
            if confirmed:
                return confirmed, "direct"

        if self.spotify_available:
            try:
                match = self.spotify_search(self.sp, artist, title, self.budget)
            except quota.QuotaExhausted:
                self.spotify_available = False
            except quota.QuotaBlocked as e:
                self.budget.record_block(e.retry_after_seconds)
                self.spotify_available = False
            except quota.SpotifyUnavailable:
                # Not a miss: record nothing for Spotify (a later run asks
                # again) and fall through to the candidate/ReccoBeats path. Spotify
                # being down for several tracks in a row means an outage, not
                # a bad query, so stop asking it for the rest of this run.
                self.spotify_errors += 1
                self._spotify_failures_in_a_row += 1
                if self._spotify_failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
                    print("  Spotify keeps failing; continuing without it for this run", flush=True)
                    self.spotify_available = False
            else:
                self._spotify_failures_in_a_row = 0
                db.save_match(
                    self.conn, artist, title, match["uri"] if match else None,
                    match["name"] if match else None,
                    [a["name"] for a in match["artists"]] if match else None,
                )
                self.spotify_lookups += 1
                return (match["uri"] if match else None), "spotify"

        if uri:
            return uri, "candidate"
        if not self.allow_fallback:
            return None, "untried"
        if db.get_cached_match(self.conn, artist, title, service="reccobeats")[0]:
            return None, "untried"

        try:
            match = reccobeats.search_track(artist, title)
        except reccobeats.SearchFailed:
            self.reccobeats_errors += 1        # ReccoBeats didn't answer: not a miss, record nothing
            self._reccobeats_failures_in_a_row += 1
            if self._reccobeats_failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
                print("  ReccoBeats keeps failing; continuing without it for this run", flush=True)
                self.allow_fallback = False
            return None, "untried"
        self._reccobeats_failures_in_a_row = 0
        self.reccobeats_lookups += 1
        if match is None:
            db.save_match(self.conn, artist, title, None, service="reccobeats")
            return None, "untried"
        db.save_match(
            self.conn, artist, title, match["uri"], match["name"],
            [a["name"] for a in match["artists"]],
            source="reccobeats", reccobeats_id=match["reccobeats_id"], isrc=match.get("isrc"),
        )
        return match["uri"], "reccobeats"

    def _direct_check(self, artist: str, title: str, uri: str) -> str | None:
        """Fetch the candidate by id; its (Spotify-given) uri, stored as verified,
        if it matches the radio text, else None."""
        self.direct_checks_left -= 1
        self.direct_checks += 1
        db.log_api_call(self.conn, "get_track")   # also when it fails: it may count at Spotify's side
        try:
            item = self.spotify_track(self.sp, uri)
        except (quota.QuotaBlocked, quota.QuotaExhausted):
            # Unknown whether this endpoint shares Search's quota; stop direct
            # checks for this run and let Search find out for itself.
            print("  Spotify refused the direct track lookup (quota); no more direct checks this run",
                  flush=True)
            self.direct_checks_left = 0
            self.direct_blocked = True
            return None
        except Exception as e:                     # 404 for a dead id, 5xx, timeout: just search
            print(f"  direct check failed for {artist} - {title}: {type(e).__name__}", flush=True)
            return None
        if not item or not best_candidate_variants([item], artist, title)[0]:
            return None
        db.save_match(self.conn, artist, title, item["uri"], item["name"], [a["name"] for a in item["artists"]])
        self.direct_confirmed += 1
        return item["uri"]

    def start_phase(self, name: str, total: int) -> None:
        """Begin a new batch of tracks: progress lines count from zero again."""
        self.total = total
        self.processed = 0
        print(f"{name}: {total} tracks", flush=True)

    def _progress(self) -> None:
        if self.progress_every and self.processed % self.progress_every == 0:
            elapsed = int(time.monotonic() - self.started)
            of = f"/{self.total}" if self.total else ""
            print(f"  ...{self.processed}{of} tracks handled ({self.spotify_lookups} Spotify, "
                  f"{self.reccobeats_lookups} ReccoBeats lookups, {self.direct_confirmed} direct), {elapsed // 60}m{elapsed % 60:02d}s",
                  flush=True)
