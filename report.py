"""Daily report mail after full_sync.sh: what the stations played in the last
24 hours, their top tracks and artists over 90 (artists also 14) days, what changed in the
playlists, how the matching queue moved over the last 7 days.

Two subcommands, both called by full_sync.sh:

    report.py snapshot              before the playlists are rebuilt: remembers
                                    which tracks every playlist holds, so the
                                    report can name what was added and removed
    report.py send LOG FAILURES     builds the report from the database and the
                                    run log, saves it as logs/report_<ts>.html
                                    and mails it (when SMTP_PASSWORD is set)

Mail settings (env): SMTP_PASSWORD (required to send), SMTP_HOST
(smtp.fastmail.com), SMTP_PORT (587, STARTTLS), SMTP_USER, REPORT_FROM,
REPORT_TO. Without SMTP_PASSWORD only the HTML file is written.
"""
import html
import json
import os
import re
import smtplib
import sqlite3
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid

import db
import quota
from stations import RELISTEN_SLUGS, STATIONS

LOG_DIR = os.environ.get("LOG_DIR", "logs")
SNAPSHOT = os.path.join(LOG_DIR, ".playlist_snapshot.json")
MONTHS = "jan feb mrt apr mei jun jul aug sep okt nov dec".split()
DAYS = "ma di wo do vr za zo".split()

# Colours (inline styles only: mail clients drop <style> blocks unevenly)
INK, MUTED, LINE, SOFT = "#1f2933", "#6b7785", "#e3e7ec", "#f5f7fa"
GOOD, BAD, WARN, ACCENT = "#1a7f4b", "#b42318", "#b54708", "#3b5bdb"


def connect():
    # Read-only on purpose: the report must never change the database.
    path = os.environ.get("DB_PATH", "data/radioscrobbler.db")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def playlist_contents(conn) -> dict[str, list[int]]:
    rows = conn.execute("SELECT station_slug, track_id FROM playlist_tracks").fetchall()
    out = defaultdict(list)
    for key, track_id in rows:
        out[key].append(track_id)
    return out


def snapshot():
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(SNAPSHOT, "w") as f:
        json.dump({"taken_at": datetime.now().isoformat(), "playlists": playlist_contents(connect())}, f)


# --- the run log -----------------------------------------------------------

def parse_log(text: str) -> dict:
    info = {"scrapes": {}, "playlists": [], "warnings": [], "failed": []}
    m = re.search(r"full_sync started (\S+ \S+)", text)
    info["started"] = datetime.fromisoformat(m.group(1)) if m else None
    for m in re.finditer(r"^(\S+) via (\w+): (\d+) plays fetched, (\d+) new", text, re.M):
        info["scrapes"][m.group(1)] = {"source": m.group(2), "fetched": int(m.group(3)), "new": int(m.group(4))}
    for m in re.finditer(r"^!!! failed: (.+)$", text, re.M):
        info["failed"].append(m.group(1))
    for m in re.finditer(r"^~~~ fallback used: (\S+) via (\w+)", text, re.M):
        info["warnings"].append(f"{m.group(1)}: relisten.nl bleef falen; plays via {m.group(2)} opgehaald "
                                f"(terugval, geen data kwijt).")
    patterns = {
        "queue": r"(\d+) tracks \(.*?\): (\d+) new, (\d+) to verify, (\d+) settled by Spotify; (\d+) one-off",
        "lookups": r"Done in (\S+): (\d+) new lookups \((\d+) Spotify, (\d+) ReccoBeats",
        "direct": r"Direct checks: (\d+) candidate ids fetched, (\d+) confirmed without Search",
        "overall": r"Overall: (\d+) confirmed by Spotify, (\d+) candidates awaiting Spotify",
        "relisten": r"^(\d+) relisten songs to resolve",
        "relisten_done": r"(\d+) candidate matches stored, (\d+) without a Spotify link",
    }
    for key, pat in patterns.items():
        m = re.search(pat, text, re.M)
        info[key] = [int(g) if g.isdigit() else g for g in m.groups()] if m else None
    for m in re.finditer(r"^Playlist '(.+?)': \+(\d+) -(\d+) \(nu (\d+) totaal\)[^\n]*\n(?:Zelf[^\n]*\n)?Link: (\S+)", text, re.M):
        info["playlists"].append({"name": m.group(1), "added": int(m.group(2)), "removed": int(m.group(3)),
                                  "total": int(m.group(4)), "link": m.group(5)})
    for pat, msg in [
        (r"ReccoBeats keeps failing", "ReccoBeats gaf het halverwege op; die nummers komen volgende run terug."),
        (r"returned (5\d\d)", "Spotify gaf tussendoor een serverfout (5xx); automatisch opnieuw geprobeerd."),
        (r"Turnstile Unavailable", "Spotify gaf 'Turnstile Unavailable'; automatisch opnieuw geprobeerd."),
        (r"Not answered .*?: (\d+) Spotify, (\d+) ReccoBeats", None),
    ]:
        m = re.search(pat, text)
        if not m:
            continue
        if msg is None:
            if int(m.group(1)) or int(m.group(2)):
                info["warnings"].append(f"Onbeantwoord gebleven: {m.group(1)} Spotify, {m.group(2)} ReccoBeats "
                                        f"(niets opgeslagen, volgende run opnieuw).")
        else:
            info["warnings"].append(msg)
    info["playlist_args"] = {}
    for m in re.finditer(r"^=== \S+ \S+ build_playlist\.py (.+)$", text, re.M):
        name, args = playlist_args(m.group(1))
        info["playlist_args"][name] = args
    m = re.search(r"full_sync finished (\S+ \S+)", text)
    info["finished"] = datetime.fromisoformat(m.group(1)) if m else datetime.now()
    return info


def playlist_args(cmdline: str) -> tuple[str, dict]:
    """Splits a logged 'build_playlist.py <name> --opt val …' into the name and
    the filters that rank its tracks (unquoted in the log: options start at ' --')."""
    name, *opts = cmdline.split(" --")
    args = {"station": [], "exclude-station": [], "daynr": [], "daypart": [], "days": 90}
    for opt in opts:
        key, _, val = opt.strip().partition(" ")
        if key in ("station", "exclude-station"):
            args[key].append(val.strip())
        elif key in ("daynr", "daypart"):
            args[key].append(int(val))
        elif key == "days":
            args["days"] = int(val)
    return name.strip(), args


# --- the database ----------------------------------------------------------

def track_names(conn, track_ids) -> dict[int, str]:
    if not track_ids:
        return {}
    ids = list(track_ids)
    q = f"""SELECT t.id, t.title, GROUP_CONCAT(a.name, ', ')
            FROM tracks t LEFT JOIN track_artists ta ON ta.track_id = t.id
            LEFT JOIN artists a ON a.id = ta.artist_id
            WHERE t.id IN ({','.join('?' * len(ids))}) GROUP BY t.id"""
    return {tid: f"{artists or '?'} – {title}" for tid, title, artists in conn.execute(q, ids)}


TOP_DAYS = 90
ARTIST_RECENT_DAYS = 14


def busiest_artists(conn, since: str, limit: int = 5) -> list:
    """(artist, plays, distinct tracks, [(title, plays)]) for the busiest artists
    since `since`, all stations, spelling case ignored."""
    out = []
    for artist, cnt, titles in conn.execute(
            "SELECT MAX(artist), COUNT(*) n, COUNT(DISTINCT lower(title)) FROM plays WHERE played_at >= ? "
            "GROUP BY artist COLLATE NOCASE ORDER BY n DESC LIMIT ?", (since, limit)).fetchall():
        songs = conn.execute(
            "SELECT MAX(title), COUNT(*) n FROM plays WHERE artist = ? COLLATE NOCASE AND played_at >= ? "
            "GROUP BY title COLLATE NOCASE ORDER BY n DESC, title", (artist, since)).fetchall()
        out.append((artist, cnt, titles, songs))
    return out


def gather(conn, since: str) -> dict:
    d = {}
    since90 = db.window_start(TOP_DAYS).isoformat()   # same edge as the playlists
    d["per_station"] = {}
    for slug in STATIONS:
        plays, unique = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT artist || '|' || title) FROM plays "
            "WHERE station_slug = ? AND played_at >= ?", (slug, since)).fetchone()
        top = conn.execute(
            "SELECT MAX(artist), MAX(title), COUNT(*) n FROM plays WHERE station_slug = ? AND played_at >= ? "
            "GROUP BY artist COLLATE NOCASE, title COLLATE NOCASE ORDER BY n DESC, MAX(played_at) DESC LIMIT 10",
            (slug, since90)).fetchall()
        # First time ever on this station: the newest additions to its rotation.
        fresh = conn.execute(
            "SELECT artist, title, COUNT(*) FROM plays WHERE station_slug = ? GROUP BY artist, title "
            "HAVING MIN(played_at) >= ? ORDER BY COUNT(*) DESC, artist LIMIT 200", (slug, since)).fetchall()
        first, last, total = conn.execute(
            "SELECT MIN(played_at), MAX(played_at), COUNT(*) FROM plays WHERE station_slug = ?", (slug,)).fetchone()
        d["per_station"][slug] = {"plays": plays, "unique": unique, "top": top, "fresh": fresh,
                                  "first": first, "last": last, "total": total}
    # Grouped case-insensitively (Studio Brussel shouts in CAPITALS); MAX() then
    # picks the mixed-case spelling, since capitals sort first.
    d["top_all"] = conn.execute(
        "SELECT MAX(artist), MAX(title), COUNT(*) n, COUNT(DISTINCT station_slug) s FROM plays WHERE played_at >= ? "
        "GROUP BY artist COLLATE NOCASE, title COLLATE NOCASE ORDER BY n DESC LIMIT 10", (since90,)).fetchall()
    d["crossover"] = conn.execute(
        "SELECT MAX(artist), MAX(title), GROUP_CONCAT(DISTINCT station_slug), COUNT(DISTINCT station_slug) s "
        "FROM plays WHERE played_at >= ? GROUP BY artist COLLATE NOCASE, title COLLATE NOCASE HAVING s >= 3 "
        "ORDER BY s DESC, COUNT(*) DESC LIMIT 10", (since90,)).fetchall()
    since14 = (datetime.now() - timedelta(days=ARTIST_RECENT_DAYS)).replace(second=0, microsecond=0).isoformat()
    d["artists"] = busiest_artists(conn, since90)
    d["artists_recent"] = busiest_artists(conn, since14)
    d["hours"] = dict(conn.execute(
        "SELECT hr, COUNT(*) FROM plays WHERE played_at >= ? GROUP BY hr", (since,)).fetchall())
    week_ago = (datetime.now() - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
    d["days"] = conn.execute(
        "SELECT substr(played_at, 1, 10) day, COUNT(*) FROM plays WHERE played_at >= ? "
        "GROUP BY day ORDER BY day", (week_ago.isoformat(),)).fetchall()
    d["totals"] = {
        "plays": conn.execute("SELECT COUNT(*) FROM plays").fetchone()[0],
        "texts": conn.execute("SELECT COUNT(*) FROM (SELECT 1 FROM plays GROUP BY artist, title)").fetchone()[0],
        "spotify_verified": conn.execute(
            "SELECT COUNT(*) FROM track_services WHERE service = 'spotify' AND verified = 1").fetchone()[0],
        "spotify_candidates": conn.execute(
            "SELECT COUNT(*) FROM track_services WHERE service = 'spotify' AND verified = 0").fetchone()[0],
        "audio_features": conn.execute("SELECT COUNT(*) FROM audio_features").fetchone()[0],
        "blocked": conn.execute("SELECT COUNT(*) FROM blocklist").fetchone()[0],
    }
    calls_24h = conn.execute(
        "SELECT COUNT(*) FROM search_calls WHERE called_at >= ?",
        ((datetime.now() - timedelta(hours=24)).isoformat(),)).fetchone()[0]
    blocked_until = conn.execute("SELECT blocked_until FROM search_quota_state WHERE id = 1").fetchone()
    blocked_until = blocked_until[0] if blocked_until else None
    d["budget"] = {"used": calls_24h, "limit": quota.CALL_LIMIT,
                   "blocked_until": blocked_until if blocked_until and blocked_until > datetime.now().isoformat()
                   else None}
    try:
        d["get_track_24h"] = conn.execute(
            "SELECT COUNT(*) FROM api_calls WHERE endpoint = 'get_track' AND called_at >= ?",
            ((datetime.now() - timedelta(hours=24)).isoformat(),)).fetchone()[0]
    except sqlite3.OperationalError:          # database from before the api_calls table
        d["get_track_24h"] = 0
    try:
        d["get_track_quota"] = conn.execute(
            "SELECT call_limit, frozen FROM api_quota_state WHERE endpoint = 'get_track'").fetchone()
    except sqlite3.OperationalError:
        d["get_track_quota"] = None
    counts = queue_counts(conn)
    d["queue_now"], d["parked"] = counts if counts else (None, None)
    # Inflow: tracks heard for the very first time (any station, any spelling
    # case), per day over the last week. Each of those joins the Spotify queue.
    week = (datetime.now() - timedelta(days=7)).isoformat()
    d["inflow_per_day"] = conn.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM plays GROUP BY lower(artist), lower(title) "
        "HAVING MIN(played_at) >= ?)", (week,)).fetchone()[0] / 7
    d["playlist_count"] = conn.execute("SELECT COUNT(*) FROM playlists").fetchone()[0]
    d["playlist_ids"] = dict(conn.execute("SELECT station_slug, playlist_id FROM playlists").fetchall())
    return d


def queue_counts(conn) -> tuple[int, int] | None:
    """(open, parked) right now, after this run. Open: new + to verify, not
    expired; the same count match_tracks.py prints at its start. Parked: not
    settled either, but played once, too long ago (ONE_OFF_EXPIRY); they rejoin
    the queue when the radio plays them again."""
    try:
        import matching_queue as mq
        now = datetime.now()
        todo = [i for i in mq.build_queue(conn) if i.state in (mq.NEW, mq.VERIFY)]
        parked = sum(1 for i in todo if i.expired(now))
        return len(todo) - parked, parked
    except Exception as exc:                       # the report must never fail on this
        print(f"(queue size failed: {exc})")
        return None


def queue_size(conn) -> int | None:
    counts = queue_counts(conn)
    return counts[0] if counts else None


QUEUE_RE = r"(\d+) tracks \(.*?\): (\d+) new, (\d+) to verify"


def queue_history(days: int = 7) -> list[tuple[datetime, int]]:
    """(run start, Spotify queue at that start) for the last `days` days, read
    from the full_sync logs: the last run of each day."""
    per_day = {}
    cutoff = (datetime.now() - timedelta(days=days)).strftime("%Y%m%d")
    for name in sorted(os.listdir(LOG_DIR)):
        m = re.fullmatch(r"full_sync_(\d{8})_(\d{6})\.log", name)
        if not m or m.group(1) <= cutoff:
            continue
        try:
            with open(os.path.join(LOG_DIR, name), errors="replace") as f:
                q = re.search(QUEUE_RE, f.read())
        except OSError:
            continue
        if q:
            per_day[m.group(1)] = (datetime.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S"),
                                   int(q.group(2)) + int(q.group(3)))
    return [per_day[k] for k in sorted(per_day)]


def playlist_diffs(conn, playlists: list[dict], args: dict | None = None) -> None:
    """Adds 'plus'/'minus' track names to each playlist dict, from the snapshot."""
    try:
        with open(SNAPSHOT) as f:
            before = {k: set(v) for k, v in json.load(f)["playlists"].items()}
    except (OSError, ValueError, KeyError):
        before = None
    now = playlist_contents(conn)
    for p in playlists:
        # Same key build_playlist.py derives from the name (its _slugify).
        key = "dp_" + re.sub(r"[^a-z0-9]+", "_", p["name"].lower()).strip("_")
        if before is None or key not in before:
            p["plus"], p["minus"] = None, None
            continue
        after = set(now.get(key, []))
        changed = (after - before[key]) | (before[key] - after)
        names = track_names(conn, changed)
        plays = track_plays(conn, changed, (args or {}).get(p["name"]))

        def lines(ids):  # most played first, like the playlist ranks them
            rows = sorted(((plays.get(t, 0), names.get(t, f"#{t}")) for t in ids), key=lambda r: (-r[0], r[1]))
            return [f"({c}) {nm}" for c, nm in rows]
        p["plus"], p["minus"] = lines(after - before[key]), lines(before[key] - after)


def track_plays(conn, track_ids, args: dict | None) -> dict[int, int]:
    """Plays per track in the window the playlist ranks on, counted the way
    build_playlist.top_tracks does (case variants together; a track reached by
    several spellings gets its best-counted one)."""
    if not track_ids:
        return {}
    args = args or {"station": [], "exclude-station": [], "daynr": [], "daypart": [], "days": 90}
    where, params = [], []
    if args["days"]:
        where.append("played_at >= ?")
        params.append(db.window_start(args["days"]).isoformat())
    for col, key in (("station_slug", "station"), ("daynr", "daynr"), ("daypart", "daypart")):
        if args[key]:
            where.append(f"{col} IN ({','.join('?' * len(args[key]))})")
            params.extend(args[key])
    for st in args["exclude-station"]:
        where.append("station_slug != ?")
        params.append(st)
    ids = list(track_ids)
    rows = conn.execute(f"""
        SELECT tm.track_id, MAX(g.n) FROM (
            SELECT artist, title, COUNT(*) AS n FROM plays WHERE {" AND ".join(where) or "1=1"}
            GROUP BY artist COLLATE NOCASE, title COLLATE NOCASE) g
        JOIN track_match tm ON tm.service = 'spotify'
             AND tm.artist_text = g.artist COLLATE NOCASE AND tm.title_text = g.title COLLATE NOCASE
        WHERE tm.track_id IN ({",".join("?" * len(ids))})
        GROUP BY tm.track_id""", [*params, *ids]).fetchall()
    return dict(rows)


# --- rendering -------------------------------------------------------------

def nl_date(dt: datetime) -> str:
    return f"{DAYS[dt.weekday()]} {dt.day} {MONTHS[dt.month - 1]}"


def n(x) -> str:
    return f"{x:,}".replace(",", ".")


def e(s) -> str:
    return html.escape(str(s))


def duration(a, b) -> str:
    if not a or not b:
        return "?"
    s = int((b - a).total_seconds())
    return f"{s // 60}m{s % 60:02d}s"


def bar(value, maximum, width=120, colour=ACCENT) -> str:
    w = max(2, round(width * value / maximum)) if maximum else 2
    return (f'<span style="display:inline-block;width:{w}px;height:8px;background:{colour};'
            f'border-radius:4px;vertical-align:middle"></span>')


def section(title: str, body: str, subtitle: str = "") -> str:
    sub = f'<div style="color:{MUTED};font-size:13px;margin-top:2px">{subtitle}</div>' if subtitle else ""
    return (f'<tr><td style="padding:22px 24px 4px"><div style="font-size:17px;font-weight:600;color:{INK}">'
            f'{title}</div>{sub}</td></tr><tr><td style="padding:8px 24px 4px">{body}</td></tr>')


def tile(label: str, value: str, note: str = "", colour=INK) -> str:
    return (f'<td style="padding:12px;background:{SOFT};border-radius:10px;width:25%;vertical-align:top">'
            f'<div style="font-size:12px;color:{MUTED}">{label}</div>'
            f'<div style="font-size:22px;font-weight:700;color:{colour};margin-top:2px">{value}</div>'
            f'<div style="font-size:12px;color:{MUTED};margin-top:2px">{note}</div></td>')


def queue_eta(queue_now, per_run, inflow, now) -> dict | None:
    """When the Spotify queue is empty at this pace: what one daily run settles
    (Search answers + direct confirmations) minus what newly aired tracks add."""
    if queue_now is None or not per_run:
        return None
    if queue_now == 0:
        return {"short": "leeg 🎉", "long": "De wachtrij is leeg: alleen nieuwe nummers komen er nog bij."}
    net = per_run - inflow
    pace = (f"Tempo: ±{n(per_run)} weggewerkt per run, ±{n(round(inflow))} nieuwe nummers per dag erbij "
            f"(gemiddelde laatste week), netto −{n(round(net))} per dag.") if net > 0 else ""
    if net <= 0:
        return {"short": "groeit", "long": f"De wachtrij groeit: ±{n(round(inflow))} nieuwe nummers per dag, "
                                           f"±{n(per_run)} weggewerkt per run."}
    days = -(-queue_now // round(net))
    done = now + timedelta(days=days)
    return {"short": f"leeg over ≈ {days} dag{'en' if days != 1 else ''}",
            "long": f"Verwachting: de wachtrij is over <b>≈ {days} dag{'en' if days != 1 else ''}</b> weggewerkt, "
                    f"rond {nl_date(done)}. {pace} Daarna blijft er per dag alleen de nieuwe aanwas over. "
                    f"Ruwe schatting: de directe check werkt alleen zolang er kandidaat-id's liggen, dus het "
                    f"laatste stuk gaat wat trager."}


SILENT_HOURS = 24


def silent_stations(per_station: dict, now: datetime, hours: int = SILENT_HOURS) -> list[tuple[str, str | None]]:
    """Stations whose newest stored play is older than `hours` (or that have none).

    A scrape that loads fine but finds nothing new does not fail, so this is
    the only sign that a source (e.g. OnlineRadioBox) stopped logging a station.
    """
    edge = (now - timedelta(hours=hours)).isoformat()
    return [(slug, s["last"]) for slug, s in per_station.items() if not s["last"] or s["last"] < edge]


def silent_text(slug: str, last: str | None, now: datetime) -> str:
    if not last:
        return f"{STATIONS[slug]}: nog nooit een play opgeslagen"
    hours = (now - datetime.fromisoformat(last)).total_seconds() / 3600
    since = f"{hours:.0f} uur" if hours < 48 else f"{hours / 24:.1f} dagen".replace(".", ",")
    return f"{STATIONS[slug]}: al {since} niets nieuws (laatste play {last[:16].replace('T', ' ')})"


def render(info: dict, d: dict, failures: int) -> tuple[str, str, str]:
    now = info["finished"]
    ok = failures == 0
    new_plays = sum(s["new"] for s in info["scrapes"].values())
    plus = sum(p["added"] for p in info["playlists"])
    minus = sum(p["removed"] for p in info["playlists"])
    silent = silent_stations(d["per_station"], now)
    subject = (f"📻 RadioScrobbler {nl_date(now)}: {'✅' if ok else f'⚠️ {failures} fout'} · "
               + (f"🔇 {len(silent)} zender{'s' if len(silent) > 1 else ''} stil · " if silent else "")
               + f"{n(new_plays)} nieuwe plays · playlists +{plus}/−{minus}")

    queue = info["queue"]
    in_queue = (queue[1] + queue[2]) if queue else None
    budget = d["budget"]
    per_day = (info["lookups"][2] + (info["direct"][1] if info["direct"] else 0)) if info["lookups"] else None
    eta = queue_eta(d.get("queue_now"), per_day, d.get("inflow_per_day", 0), now)

    rows = []
    # Header
    status_colour = GOOD if ok else BAD
    status_text = "Alles gelukt" if ok else f"{failures} stap(pen) mislukt"
    rows.append(
        f'<tr><td style="padding:26px 24px 6px;background:{INK};color:#fff;border-radius:14px 14px 0 0">'
        f'<div style="font-size:13px;opacity:.75">📻 RadioScrobbler · dagrapport</div>'
        f'<div style="font-size:24px;font-weight:700;margin-top:4px">{e(nl_date(now))} {now.year}</div>'
        f'<div style="margin-top:10px;margin-bottom:14px"><span style="background:{status_colour};color:#fff;'
        f'padding:4px 10px;border-radius:20px;font-size:13px;font-weight:600">{"✅" if ok else "⚠️"} '
        f'{status_text}</span> <span style="font-size:13px;opacity:.75">&nbsp;run '
        f'{info["started"]:%H:%M}–{now:%H:%M} ({duration(info["started"], now)})</span></div></td></tr>'
        if info["started"] else "")

    if info["failed"]:
        items = "".join(f"<li><code>{e(f)}</code></li>" for f in info["failed"])
        rows.append(section("⚠️ Mislukte stappen", f'<ul style="margin:0;padding-left:18px;color:{BAD}">{items}</ul>',
                            "Details staan in het log op de NAS."))

    if silent:
        items = "".join(f"<li>{e(silent_text(slug, last, now))}</li>" for slug, last in silent)
        rows.append(section("🔇 Stille zenders", f'<ul style="margin:0;padding-left:18px;color:{WARN}">{items}</ul>',
                            f"Geen enkele nieuwe play in de laatste {SILENT_HOURS} uur. De scrape faalt dan niet, "
                            "maar de bron logt de zender niet (meer): kijk op de zenderpagina van de bron."))

    # Tiles
    budget_note = (f"geblokkeerd tot {budget['blocked_until'][:16]}" if budget["blocked_until"]
                   else f"van {budget['limit']} per 24 uur")
    rows.append(
        '<tr><td style="padding:18px 18px 0"><table role="presentation" width="100%" cellspacing="6" '
        'cellpadding="0"><tr>'
        + tile("Nieuwe plays", n(new_plays), f"{len(info['scrapes'])} zenders")
        + tile("Playlists", f"+{plus} / −{minus}", f"{len(info['playlists'])} bijgewerkt")
        + tile("Wachtrij Spotify", n(d["queue_now"]) if d.get("queue_now") is not None
               else (n(in_queue) if in_queue is not None else "?"),
               eta["short"] if eta else "")
        + tile("Spotify-zoekacties", n(budget["used"]), budget_note,
               WARN if budget["used"] >= budget["limit"] else INK)
        + "</tr></table></td></tr>")

    # Playlists
    pl_rows = []
    for p in info["playlists"]:
        name = p["name"].removeprefix("RadioScrobbler - ")
        change = (f'<span style="color:{GOOD}">+{p["added"]}</span> '
                  f'<span style="color:{BAD}">−{p["removed"]}</span>') if p["added"] or p["removed"] \
            else f'<span style="color:{MUTED}">ongewijzigd</span>'
        detail = ""
        if p.get("plus") or p.get("minus"):
            detail = '<div style="font-size:12px;margin-top:4px;line-height:1.55">' + "".join(
                f'<div style="color:{GOOD}">＋ {e(t)}</div>' for t in p["plus"]) + "".join(
                f'<div style="color:{MUTED}">− {e(t)}</div>' for t in p["minus"]) + "</div>"
        pl_rows.append(
            f'<tr><td style="padding:9px 0;border-bottom:1px solid {LINE};vertical-align:top">'
            f'<a href="{e(p["link"])}" style="color:{ACCENT};text-decoration:none;font-weight:600">{e(name)}</a>'
            f'{detail}</td><td style="padding:9px 0;border-bottom:1px solid {LINE};text-align:right;'
            f'vertical-align:top;white-space:nowrap;font-size:14px">{change}<div style="font-size:12px;'
            f'color:{MUTED}">{p["total"]} nummers</div></td></tr>')
    if pl_rows:
        rows.append(section("🎧 Playlists", f'<table role="presentation" width="100%" cellspacing="0" '
                            f'cellpadding="0" style="font-size:14px">{"".join(pl_rows)}</table>',
                            "Wat erbij kwam en wat eraf ging. Gelikete nummers blijven altijd staan."))

    # Stations
    max_plays = max((s["plays"] for s in d["per_station"].values()), default=0)
    st_rows = []
    for slug, s in d["per_station"].items():
        scrape = info["scrapes"].get(slug, {})
        source = "relisten.nl" if slug in RELISTEN_SLUGS else "OnlineRadioBox"
        top = "".join(
            f'<div style="font-size:12px;color:{INK};line-height:1.6"><span style="color:{MUTED};'
            f'display:inline-block;width:38px">{cnt}×</span>{e(a)} – {e(t)}</div>' for a, t, cnt in s["top"])
        if top:
            top = (f'<div style="font-size:11px;color:{MUTED};text-transform:uppercase;letter-spacing:.04em;'
                   f'margin:2px 0 2px">Top 10 · {TOP_DAYS} dagen</div>' + top)
        fresh = s["fresh"]
        fresh_html = ""
        if fresh:
            shown = ", ".join(f"{e(a)} – {e(t)}" for a, t, _ in fresh[:3])
            more = f" en nog {len(fresh) - 3}" if len(fresh) > 3 else ""
            fresh_html = (f'<div style="font-size:12px;color:{MUTED};margin-top:4px">✨ {len(fresh)} voor het eerst '
                          f'op deze zender: {shown}{more}</div>')
        silent_html = "".join(
            f'<div style="font-size:12px;color:{WARN};margin:0 0 6px">🔇 {e(silent_text(sl, last, now))}</div>'
            for sl, last in silent if sl == slug)
        st_rows.append(
            f'<tr><td style="padding:12px 0;border-bottom:1px solid {LINE}">'
            f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0"><tr>'
            f'<td style="font-weight:600;font-size:15px;color:{INK}">{e(STATIONS[slug])}</td>'
            f'<td style="text-align:right;font-size:13px;color:{MUTED};white-space:nowrap">'
            f'{bar(s["plays"], max_plays)} &nbsp;{n(s["plays"])} plays · {n(s["unique"])} nummers (24 u)</td></tr></table>'
            f'<div style="font-size:12px;color:{MUTED};margin:2px 0 6px">{source} · '
            f'{n(scrape.get("new", 0))} nieuw opgehaald · historie sinds {e((s["first"] or "?")[:10])} '
            f'({n(s["total"])} plays)</div>{silent_html}{top}{fresh_html}</td></tr>')
    rows.append(section("📡 Per zender", f'<table role="presentation" width="100%" '
                        f'cellspacing="0" cellpadding="0">{"".join(st_rows)}</table>',
                        f"Plays en nieuwe nummers: afgelopen 24 uur. Top 10: afgelopen {TOP_DAYS} dagen."))

    # Across stations
    top_all = "".join(
        f'<tr><td style="padding:4px 0;font-size:13px;color:{MUTED};width:24px">{i}.</td>'
        f'<td style="padding:4px 0;font-size:13px">{e(a)} – {e(t)}</td>'
        f'<td style="padding:4px 0;font-size:13px;color:{MUTED};text-align:right;white-space:nowrap">'
        f'{cnt}× · {s} zender{"s" if s > 1 else ""}</td></tr>'
        for i, (a, t, cnt, s) in enumerate(d["top_all"], 1))
    cross = ""
    if d["crossover"]:
        cross = (f'<div style="font-size:14px;font-weight:600;margin:16px 0 4px;color:{INK}">🔀 Op 3+ zenders '
                 f'tegelijk</div>' + "".join(
                     f'<div style="font-size:13px;line-height:1.6">{e(a)} – {e(t)} <span style="color:{MUTED}">'
                     f'({", ".join(e(STATIONS.get(x, x)) for x in stations.split(","))})</span></div>'
                     for a, t, stations, _ in d["crossover"]))
    artists = ""
    for heading, key in ((f"Drukste artiesten – {TOP_DAYS} dagen", "artists"),
                         (f"Drukste artiesten – afgelopen {ARTIST_RECENT_DAYS} dagen", "artists_recent")):
        if not d.get(key):
            continue
        artists += (f'<div style="font-size:14px;font-weight:600;margin:16px 0 4px;color:{INK}">🎤 '
                    f'{heading}</div>' + "".join(
                       f'<div style="font-size:13px;line-height:1.6">{e(a)} <span style="color:{MUTED}">'
                       f'{cnt}× met {titles} nummer{"s" if titles > 1 else ""}</span>'
                       f'<div style="font-size:12px;color:{MUTED};line-height:1.5;margin:0 0 6px 12px">'
                       + ", ".join(f"{e(t)} {c}×" for t, c in songs[:10])
                       + (f" en nog {len(songs) - 10}" if len(songs) > 10 else "") + '</div></div>'
                       for a, cnt, titles, songs in d[key]))
    rows.append(section("🏆 Over alle zenders", f'<table role="presentation" width="100%" cellspacing="0" '
                        f'cellpadding="0">{top_all}</table>{cross}{artists}',
                        f"Afgelopen {TOP_DAYS} dagen; de drukste artiesten ook over {ARTIST_RECENT_DAYS} dagen."))

    # Rhythm: plays per hour and per day
    hours = d["hours"]
    hmax = max(hours.values(), default=0)
    order = [(now.hour + 1 + i) % 24 for i in range(24)]   # oldest hour first, ending at the run
    hour_cells = "".join(
        f'<td style="vertical-align:bottom;text-align:center;padding:0 1px">'
        f'<div style="height:{max(2, round(48 * hours.get(h, 0) / hmax)) if hmax else 2}px;'
        f'background:{ACCENT if 6 <= h < 24 else MUTED};border-radius:2px 2px 0 0"></div></td>'
        for h in order)
    hour_labels = "".join(
        f'<td style="font-size:10px;color:{MUTED};text-align:center">{h if h % 6 == 0 else ""}</td>'
        for h in order)
    dmax = max((c for _, c in d["days"]), default=0)
    day_rows = "".join(
        f'<tr><td style="font-size:12px;color:{MUTED};padding:2px 8px 2px 0;white-space:nowrap">'
        f'{nl_date(datetime.fromisoformat(day))}</td><td style="padding:2px 0">{bar(c, dmax, 260)}</td>'
        f'<td style="font-size:12px;color:{MUTED};text-align:right;padding-left:8px">{n(c)}</td></tr>'
        for day, c in d["days"])
    rows.append(section(
        "📈 Ritme",
        f'<div style="font-size:12px;color:{MUTED};margin-bottom:4px">Plays per uur, afgelopen 24 uur (alle zenders)'
        f'</div><table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="height:52px">'
        f'<tr>{hour_cells}</tr><tr>{hour_labels}</tr></table>'
        f'<div style="font-size:12px;color:{MUTED};margin:14px 0 4px">Plays per dag in de database</div>'
        f'<table role="presentation" cellspacing="0" cellpadding="0">{day_rows}</table>'
        f'<div style="font-size:11px;color:{MUTED};margin-top:4px">Vandaag is nog niet compleet.</div>'))

    # Matching
    t = d["totals"]
    m_lines = []
    if queue:
        m_lines.append(f"Spotify-wachtrij: <b>{n(queue[1])}</b> nieuw + <b>{n(queue[2])}</b> nog te bevestigen "
                       f"= <b>{n(in_queue)}</b>. {n(queue[4])} eenmalige nummers ouder dan 90 dagen slaan we over.")
    if info["lookups"]:
        lk = info["lookups"]
        m_lines.append(f"Deze run: {n(lk[1])} nieuwe lookups ({n(lk[2])} Spotify, {n(lk[3])} ReccoBeats) in {lk[0]}.")
    if info["direct"]:
        dc = info["direct"]
        m_lines.append(f"Directe check: {n(dc[0])} kandidaat-id's opgevraagd, <b>{n(dc[1])}</b> bevestigd zonder "
                       f"zoekactie, de rest ging naar Search.")
    if info["relisten"]:
        done = info["relisten_done"]
        m_lines.append(f"relisten.nl: {info['relisten'][0]} nieuwe liedjes"
                       + (f", {done[0]} met Spotify-link, {done[1]} zonder." if done else "."))
    if info["overall"]:
        m_lines.append(f"Totaal bevestigd door Spotify: <b>{n(info['overall'][0])}</b>; "
                       f"kandidaten die nog op Spotify wachten: {n(info['overall'][1])}.")
    m_lines.append(f"Spotify-zoekbudget: {n(budget['used'])} van {budget['limit']} gebruikt in de laatste 24 uur"
                   + (f", <b>geblokkeerd tot {e(budget['blocked_until'][:16])}</b>." if budget["blocked_until"]
                      else "."))
    if d["get_track_24h"]:
        q = d.get("get_track_quota")
        lim = (f" · limiet {n(q[0])} per 23 uur" + (" (vast: plafond gevonden)" if q[1] else ", +20 per dag")
               if q else "")
        m_lines.append(f"Get Track (directe check, apart bijgehouden): {n(d['get_track_24h'])} calls in de laatste "
                       f"24 uur{lim}.")
    hist = [(f"{nl_date(t)} {t:%H:%M}", v) for t, v in d.get("queue_history", [])]
    if d.get("queue_now") is not None:
        hist.append(("nu, na deze run", d["queue_now"]))
    q_html = ""
    if hist:
        qmax = max(v for _, v in hist)
        q_rows, prev = [], None
        for label, v in hist:
            delta = ""
            if prev is not None:
                dv = v - prev
                colour = GOOD if dv < 0 else (BAD if dv > 0 else MUTED)
                delta = f'<span style="color:{colour}">{"−" if dv < 0 else "+"}{n(abs(dv))}</span>'
            q_rows.append(
                f'<tr><td style="font-size:12px;color:{MUTED};padding:2px 8px 2px 0;white-space:nowrap">{label}</td>'
                f'<td style="padding:2px 0">{bar(v, qmax, 200, WARN)}</td>'
                f'<td style="font-size:12px;text-align:right;padding-left:8px;white-space:nowrap">{n(v)}</td>'
                f'<td style="font-size:12px;text-align:right;padding-left:10px;white-space:nowrap">{delta}</td></tr>')
            prev = v
        q_html = (f'<div style="font-size:12px;color:{MUTED};margin:12px 0 4px">Spotify-wachtrij, afgelopen 7 dagen '
                  f'(bij de start van elke run)</div><table role="presentation" cellspacing="0" cellpadding="0">'
                  f'{"".join(q_rows)}</table>')
        if eta:
            q_html += (f'<div style="font-size:13px;line-height:1.6;margin-top:10px;padding:8px 12px;'
                       f'background:{SOFT};border-radius:8px">⏳ {eta["long"]}</div>')
    rows.append(section("🔎 Matching", "".join(
        f'<div style="font-size:13px;line-height:1.6;margin-bottom:4px">{x}</div>' for x in m_lines) + q_html))

    if info["warnings"]:
        rows.append(section("🩹 Hobbels onderweg", "".join(
            f'<div style="font-size:13px;line-height:1.6;color:{WARN}">• {e(w)}</div>' for w in info["warnings"]),
            "Niets om je zorgen over te maken zolang er geen mislukte stappen zijn."))

    # Database
    db_size = os.path.getsize(os.environ.get("DB_PATH", "data/radioscrobbler.db"))
    first = min((s["first"] for s in d["per_station"].values() if s["first"]), default=None)
    groups = [
        ("📻 Wat de zenders speelden", [
            ("Plays", n(t["plays"]), f"sinds {first[:10]}" if first else ""),
            ("Verschillende nummers", n(t["texts"]), "zoals de zenders ze spellen"),
            ("Zenders", str(len(d["per_station"])), ""),
        ]),
        ("🟢 Spotify", [
            ("Matches bevestigd", n(t["spotify_verified"]), ""),
            ("Wachtrij", n(d["queue_now"]) if d.get("queue_now") is not None else "?", "nieuw + te bevestigen"),
            ("Geparkeerd", n(d["parked"]) if d.get("parked") is not None else "?",
             "1× gedraaid, >90 dagen geleden; terug als de radio ze weer draait"),
        ]),
        ("🎛️ Overig", [
            ("Audioprofielen", n(t["audio_features"]), "ReccoBeats"),
            ("Playlists", str(d.get("playlist_count", "?")), "bijgehouden"),
            ("Blocklist", n(t["blocked"]), "zelf verwijderde nummers"),
            ("Bestandsgrootte", f"{db_size / 1e6:.0f} MB", ""),
        ]),
    ]
    db_rows = []
    for title, items in groups:
        db_rows.append(f'<tr><td colspan="3" style="padding:10px 0 3px;font-size:12px;font-weight:600;'
                       f'color:{INK};border-bottom:1px solid {LINE}">{title}</td></tr>')
        db_rows += [f'<tr><td style="padding:3px 0 3px 12px;font-size:13px;color:{MUTED}">{k}</td>'
                    f'<td style="padding:3px 10px;font-size:13px;font-weight:600;text-align:right;'
                    f'white-space:nowrap">{v}</td><td style="padding:3px 0;font-size:12px;color:{MUTED}">{note}</td>'
                    f'</tr>' for k, v, note in items]
    rows.append(section("🗄️ Database", f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0">'
                        f'{"".join(db_rows)}</table>'))

    rows.append(
        f'<tr><td style="padding:22px 24px 26px;font-size:11px;color:{MUTED};border-top:1px solid {LINE}">'
        f'Verstuurd door de radioscrobbler-container op de NAS, na de dagelijkse run. Log: '
        f'<code>{e(info.get("log", ""))}</code></td></tr>')

    body = (f'<!doctype html><html><body style="margin:0;padding:0;background:#eef1f5">'
            f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#eef1f5">'
            f'<tr><td align="center" style="padding:20px 10px">'
            f'<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:640px;'
            f'background:#fff;border-radius:14px;font-family:-apple-system,BlinkMacSystemFont,\'Segoe UI\','
            f'Roboto,Helvetica,Arial,sans-serif;color:{INK}">{"".join(rows)}</table></td></tr></table>'
            f'</body></html>')
    return subject, body, render_text(info, d, failures, subject)


def render_text(info, d, failures, subject) -> str:
    out = [subject, ""]
    if info["failed"]:
        out += ["MISLUKT:"] + [f"  {f}" for f in info["failed"]] + [""]
    silent = silent_stations(d["per_station"], info["finished"])
    if silent:
        out += ["STILLE ZENDERS:"] + [f"  {silent_text(sl, last, info['finished'])}" for sl, last in silent] + [""]
    out.append("PLAYLISTS")
    for p in info["playlists"]:
        out.append(f"  {p['name']}: +{p['added']} -{p['removed']} ({p['total']})  {p['link']}")
        for x in p.get("plus") or []:
            out.append(f"      + {x}")
        for x in p.get("minus") or []:
            out.append(f"      - {x}")
    out += ["", f"PER ZENDER (24 uur; top {TOP_DAYS} dagen)"]
    for slug, s in d["per_station"].items():
        out.append(f"  {STATIONS[slug]}: {s['plays']} plays, {s['unique']} nummers, "
                   f"{len(s['fresh'])} voor het eerst")
        out += [f"      {c}x {a} - {t}" for a, t, c in s["top"][:3]]
    for days, key in ((TOP_DAYS, "artists"), (ARTIST_RECENT_DAYS, "artists_recent")):
        out += ["", f"DRUKSTE ARTIESTEN ({days} dagen)"]
        for a, cnt, titles, songs in d.get(key, []):
            out.append(f"  {a}: {cnt}x, {titles} nummers")
            out.append("      " + ", ".join(f"{t} {c}x" for t, c in songs[:10]))
    if info["queue"]:
        q = info["queue"]
        out += ["", f"WACHTRIJ: {q[1]} nieuw + {q[2]} te bevestigen; budget {d['budget']['used']}/"
                    f"{d['budget']['limit']}"]
    for t, v in d.get("queue_history", []):
        out.append(f"  {t:%Y-%m-%d %H:%M}  {v}")
    if d.get("queue_now") is not None:
        out.append(f"  nu               {d['queue_now']}")
    per_run = (info["lookups"][2] + (info["direct"][1] if info["direct"] else 0)) if info["lookups"] else None
    eta = queue_eta(d.get("queue_now"), per_run, d.get("inflow_per_day", 0), info["finished"])
    if eta:
        out.append("  " + re.sub(r"<[^>]+>", "", eta["long"]))
    out += [""] + [f"! {w}" for w in info["warnings"]]
    return "\n".join(out)


def send(log_path: str, failures: int):
    with open(log_path, errors="replace") as f:
        info = parse_log(f.read())
    info["log"] = log_path
    conn = connect()
    since = (datetime.now() - timedelta(hours=24)).replace(second=0, microsecond=0).isoformat()
    d = gather(conn, since)
    d["queue_history"] = queue_history()
    playlist_diffs(conn, info["playlists"], info.get("playlist_args"))
    subject, body, text = render(info, d, failures)

    out = os.path.join(LOG_DIR, f"report_{datetime.now():%Y%m%d_%H%M%S}.html")
    with open(out, "w") as f:
        f.write(body)
    print(f"Report written to {out}")

    password = os.environ.get("SMTP_PASSWORD")
    if not password:
        print("No SMTP_PASSWORD set, not mailing.")
        return
    user = os.environ.get("SMTP_USER", "wlvg@thegates.cc")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("RadioScrobbler", os.environ.get("REPORT_FROM", "radioscrobbler@thegates.cc")))
    msg["To"] = os.environ.get("REPORT_TO", user)
    msg["Message-ID"] = make_msgid(domain="radioscrobbler.local")
    msg.set_content(text)
    msg.add_alternative(body, subtype="html")
    with smtplib.SMTP(os.environ.get("SMTP_HOST", "smtp.fastmail.com"),
                      int(os.environ.get("SMTP_PORT", "587")), timeout=30) as s:
        s.starttls()
        s.login(user, password)
        s.send_message(msg)
    print(f"Report mailed to {msg['To']}")


def main():
    if len(sys.argv) >= 2 and sys.argv[1] == "snapshot":
        snapshot()
    elif len(sys.argv) == 4 and sys.argv[1] == "send":
        send(sys.argv[2], int(sys.argv[3]))
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
