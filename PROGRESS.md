# RadioScrobbler — voortgang

## Doel
Spotify-playlists automatisch vullen met nummers die recent gedraaid zijn op
bepaalde internetradiozenders, zodat je altijd verse muziek hebt zonder
reclame.

**Scope:**
- **MVP**: playlist bijgewerkt met nummers van de afgelopen periode voor één
  zender (Pinguin Classics).
- **Level 1**: nummers die niet meer gedraaid worden, vallen er ook weer af.
- **Level 2** *(deels gebouwd)*: playlists per dagdeel (bv.
  weekdag-dag/avond, vrijdag-middag/avond, zaterdag-ochtend/avond,
  zondag-ochtend/middag/avond). Kan met `build_playlist.py --daynr/--daypart`;
  opgeslagen playlist-definities en instelbare dagdelen nog niet (RS-PLAY-01,
  RS-UI-16).
- **Einddoel** *(nog niet gebouwd)*: Docker-container met minimale UI om
  zender + muziekdienst te kiezen.

## Architectuur

### Databron: OnlineRadioBox, niet Pinguin Radio zelf
Pinguin Radio's eigen site (pinguinradio.com) is een Angular SPA zonder
server-rendered data — de tracklist wordt clientside opgehaald, waarschijnlijk
via een Supabase-backend, maar de query zit in een lazy-loaded JS-chunk die we
niet zonder browser konden vinden. In plaats daarvan gebruiken we
**OnlineRadioBox** (`onlineradiobox.com/nl/{slug}/playlist/{day}`), dat voor
duizenden zenders tijd + artiest + titel bijhoudt. Vereist een
`X-Requested-With: XMLHttpRequest`-header voor de per-dag AJAX-variant.

Bekende zenders (`stations.py`):
| Zender | Station-ID |
|---|---|
| Pinguin Classics | `pingclass` |
| KINK Classics | `kinkclassics` |
| KINK Distortion | `kinkdistortion` |
| Zeilsteen Radio | `zeilsteen` |
| SLAM! Non Stop | `slamnonst` |
| NPO Radio 2 | `radio2` |
| NPO 3FM | `npo3fm` (alleen via relisten.nl) |

OnlineRadioBox groepeert zenders per land in de URL (`/nl/...`, `/uk/...`,
etc.). Een station-ID is dus óf een kale slug (dan gaan we uit van `nl`), óf
`locale/slug` voor zenders onder een ander land — zie `_split_station()` in
`scraper.py`.

**Beperking**: OnlineRadioBox bewaart zelf maar **7 dagen** geschiedenis.
Voor een langer venster (bv. 2-3 weken) moet het scrape-script regelmatig
(handmatig of via cron) draaien — de lokale database stapelt dat vanzelf op.

### Lokale SQLite-database (`db.py`)
Losse database i.p.v. rechtstreeks tegen Spotify praten, om drie redenen:
1. Langere geschiedenis opbouwen dan de 7 dagen die OnlineRadioBox geeft.
2. Spotify Search-resultaten cachen, zodat we nooit twee keer naar hetzelfde
   nummer zoeken (zie "RS-001" hieronder).
3. Lokaal bijhouden wat er (naar ons weten) al in een Spotify-playlist staat,
   zodat we alleen het verschil (toevoegen/verwijderen) naar Spotify hoeven
   te sturen in plaats van steeds de hele boel te herbouwen.

Tabellen:
- `plays` — station_slug, artist, title, played_at (ruwe scrape-data, dedupliceert vanzelf op basis van PRIMARY KEY). Plus drie *generated columns*, puur afgeleid van `played_at` (nooit apart opgeslagen, dus nooit uit sync te raken): `daynr` (ma=1..zo=7), `hr` (uur 0-23), `daypart` (0=nacht/1=ochtend/2=middag/3=avond). Handig voor selecties als "zondagochtend" of "weekend-energy" (Level 2, dagdeel-playlists) zonder dat er ooit een backfill-script voor nodig was — zie RS-008.
- `artists` (id, naam) / `tracks` (id, titel, `isrc`) / `track_artists` (n-op-n koppeling — een nummer kan meerdere artiesten hebben) — genormaliseerde matching-laag, sinds 2026-09-19 (was: platte `spotify_matches`-tabel). Bevat de écht van Spotify afkomstige, gestructureerde artiestenlijst (niet onze eigen zoek-tekst), dus geen fragiele string-splitting meer nodig om erachter te komen welke artiesten bij een nummer horen. Een `track` is sinds 2026-09-20 muziekdienst-onafhankelijk (issue #2): het heeft een eigen id, en de verwijzing naar Spotify (of een andere dienst) staat in `track_services`. `isrc` is de internationale opnamecode — de enige sleutel die alle diensten delen; wordt nu alleen gevuld als ReccoBeats 'm meegeeft (0 van 1.227 tracks per 2026-09-20, want de bestaande matches zijn van vóór die koppeling).
- `track_services` (track_id, `service`, `external_id`, `verified`) — één rij per (track, dienst): `service='spotify'` met de volledige `spotify:track:...`-URI (dat is wat Spotify's API verwacht), `service='reccobeats'` met het ReccoBeats-id (geen luisterdienst, maar wel een plek met een eigen id voor de opname). `verified=1` = de dienst zélf heeft de match bevestigd; `verified=0` = alleen een kandidaat-id via de ReccoBeats-fallback (zie RS-011) — telt als niet-definitief-gecached totdat een latere run Spotify erbij haalt. Een tweede dienst toevoegen = rijen met een andere `service`, geen schemawijziging.
- `track_match` (artiest-tekst, titel-tekst, `service`) → track_id (of `NULL` = bewust "geen match gevonden bij die dienst", ook gecached) — de brug tussen `plays`' platte tekst en een genormaliseerd `track`. `plays` zelf blijft platte tekst (zie hierboven) en wordt dus nooit verplicht een match te hebben voordat een scrape kan landen. `service` zit in de sleutel zodat "Spotify vond niets" een andere dienst later niet blokkeert.
- `playlists` (station_slug, `service`) → playlist_id — voorkomt dat we elke run opnieuw playlists moeten opzoeken.
- `playlist_tracks` — wat we denken dat er (per zender) in de playlist staat; op `track_id`.
- `blocklist` — nummers die je zelf uit een playlist hebt verwijderd; worden nooit automatisch opnieuw toegevoegd; op `track_id`.
- `audio_features` — cache van ReccoBeats-kenmerken per `track_id` (energy, valence, danceability, tempo, etc.).

De functies in `db.py` nemen en geven nog steeds de id's van een dienst (Spotify-URI's, `service="spotify"` als default) en vertalen intern naar `track_id` — zo blijven `sync_playlist.py`, `build_playlist.py` enz. vrijwel ongewijzigd. Een onbekend id geeft een `KeyError`. Bewust nog **niet** opgelost: dezelfde opname op twee diensten aan één `track` koppelen (dat gaat via ISRC, en hoort bij het bouwen van de eerste tweede integratie — dit ticket bereidt alleen voor).

### Scripts
- **`quota.py`** (geen los script, een module) — `SearchBudget`: vast
  budget van 675 Spotify Search-calls per rollende 24u (`CALL_LIMIT`; 650 van
  2026-09-24 tot 2026-12-01; daarvoor zelf-calibrerend, zie RS-010 in `LessonsLearned.md`). Gebruikt door `sync_playlist.py`/`build_playlist.py`
  vóór elke nieuwe matching-poging.
- **`matching.py`** (module) — de tekst-matchlogica (`best_candidate()`,
  titel-/artiestvergelijking) losgetrokken uit `sync_playlist.py` zodat
  `reccobeats.py` 'm ook kan gebruiken zonder circulaire import (zie RS-011).
- **`reccobeats.py`** (module) — `search_track()`: gratis, ongeauthenticeerd
  fallback-zoekpad via ReccoBeats voor als Spotify's Search geblokkeerd is.
  Wordt automatisch ingezet door `sync_playlist.py`/`build_playlist.py`
  zodra `quota.QuotaBlocked`/`QuotaExhausted` optreedt — de rest van die run
  gaat dan verder op ReccoBeats i.p.v. te stoppen.
- **`match_reccobeats_backlog.py [--limit N]`** — proactief (dus niet als
  fallback, maar los ingepland) de matching-achterstand wegwerken via
  ReccoBeats, zonder het Spotify-budget aan te spreken (ReccoBeats heeft
  vooralsnog geen eigen quota getoond). Misses worden bewust niet als
  "definitief geen match" opgeslagen — Spotify mag het later nog proberen.
- **`match_tracks.py [station ...] [--days N] [--limit N] [--explain N]`** —
  matcht gespeelde nummers en **doet verder niets**: geen playlists aangemaakt
  of gewijzigd, alleen de lokale match-tabellen gevuld. Zonder argumenten: alle
  zenders, alle historie. Volgorde en budget volgen `matching_queue.py` (zie
  hieronder): meest gespeeld eerst. Sinds 2026-10-05: stap 1 ReccoBeats voor
  álle nummers zonder id (gratis, ~2 s per nummer), stap 2 één Spotify-
  wachtrij op aantal plays met kandidaten om te verifiëren én de nummers die
  ReccoBeats niet vond (die kan alleen Spotify vinden). Daarvoor kregen
  nieuwe nummers eerst 80% van het Spotify-budget, waardoor een nummer met
  1 play vóór een kandidaat met 20 plays ging. Voortgangsregel elke 200
  nummers. `--explain N` toont alleen de eerste N per stap en waarom (aantal
  plays, laatst gespeeld, staat), zonder iets te matchen.
  **Stap 3 (sinds 2026-12-06): no-matches opnieuw zoeken.** Met wat er van
  het Search-budget over is zoekt hij nummers opnieuw waarvoor Spotify "geen
  match" zei, als de radio ze blijft draaien: ≥ 10 plays in 90 dagen (alle
  schrijfwijzen samen, venster vanaf middernacht), laatste poging > 30 dagen
  geleden, meest gedraaid eerst, zolang het budget strekt (`--retry-limit N`
  begrenst, 0 = uit).
  Een treffer vervangt de no-match, ook voor de andere schrijfwijzen
  (`db.share_new_match`); een misser schuift de volgende poging een maand op.
  Bij de start stonden er 208 klaar (o.a. Siouxsie – Dear Prudence, Tom Petty
  – Refugee, Lloyd Cole – Rattlesnakes); `--explain` toont ze.
  Dezelfde dag gevonden waarom zulke bekende nummers geen match hadden
  (RS-021): de artiestencheck zag "&" en "and" niet als gelijk (radio
  "Siouxsie & The Banshees", Spotify "Siouxsie and the Banshees"), en een
  gecombineerde Spotify-credit ("Elvis Costello & The Attractions") werd niet
  gesplitst. Beide gerepareerd in `matching._artist_matches`.
  Daarna eenmalig (keuze Willem): de 254 Spotify-no-matches met "&" of
  " and " in de artiest gewist, zodat ze als nieuw nummer door stap 1–2 gaan
  (backup: `data/radioscrobbler.db.voor-ampersand-20261206` op de NAS).
  Uitgezonderd: Beyoncé & Jay-Z – Déjà Vu (handmatig op geen match gezet).
- **`matching_queue.py`** (module) — één gedeelde volgorde voor alles wat
  matcht (`match_tracks.py`, `sync_playlist.py`, `match_relisten.py`,
  `match_reccobeats_backlog.py`). **Popularity = aantal keer gespeeld** (+1
  per play, alle zenders, alle historie, nooit reset). Omdat `plays` nooit
  wordt opgeschoond en bij het invoegen al ontdubbelt, is het tellen van de
  rijen de teller: niets om synchroon te houden. Prioriteit = popularity,
  daarna laatst gespeeld. Verschillende schrijfwijzen van hetzelfde nummer
  (accenten, `&`/`,`/`Ft.`, versietags tussen haakjes) zijn één wachtrij-item:
  één keer opgezocht, uitkomst gedeeld (`db.copy_match`). Een nummer dat één
  keer is gespeeld, langer dan 90 dagen geleden, krijgt geen Spotify-calls
  meer (filter, geen verwijdering). Staten: `new` (geen Spotify-antwoord),
  `verify` (alleen een kandidaat-id), `done` (Spotify heeft gesproken).
- **`quota.py` — buckets:** `search_calls.bucket` markeert waarvoor een call is
  gebruikt; een bucket met een aandeel stopt met `BucketExhausted`.
  `match_tracks.py` gebruikt sinds 2026-10-05 één bucket `queue` zonder eigen
  plafond (vroeger `new` 80% / `verify`); het mechanisme blijft beschikbaar.
- **`scrape.py [station] [--source auto|relisten|onlineradiobox] [--days N]`**
  — haalt afspeelhistorie op en slaat die op in `plays`. Bron per zender:
  standaard relisten.nl voor zenders in `stations.RELISTEN_SLUGS` (Radio 2,
  KINK Distortion, NPO 3FM — jaren historie, dus `--days 90` werkt), anders
  OnlineRadioBox (max 7 dagen). Geen Spotify-calls, altijd veilig om te
  draaien; plays die beide bronnen zien worden één keer opgeslagen (zie
  `db.save_plays`). Draai dit regelmatig (dagelijks): voor de OnlineRadioBox-
  zenders (Pinguin Classics, KINK Classics, Zeilsteen, SLAM! Non Stop) is er
  geen andere bron, dus een gat langer dan 7 dagen is niet meer te vullen.
- **`relisten.py`** (module) — `get_plays()` (dagpagina's, minuut-afgerond) en
  `spotify_id_for()` (relisten's `out`-redirect naar een Spotify-track-id).
- **`match_relisten.py [--limit N]`** — zet relisten-song-id's om in
  **kandidaat**-matches (`verified=0`, `source='relisten'`), zonder Spotify-
  quota; alleen nummers die Spotify nog nooit heeft gezien. ~0,6 s per nummer.
- **`sync_playlist.py [station]`** — leest de laatste 14 dagen uit de
  database, matcht alleen *nieuwe* artiest/titel-combinaties via Spotify
  Search (rest komt uit cache), berekent lokaal het verschil met wat er al in
  de playlist staat (`to_add` / `to_remove`), en stuurt alléén dat verschil
  naar Spotify. Nummers op de blocklist worden nooit toegevoegd; geliked
  nummers (via Spotify's "Liked Songs") worden nooit verwijderd.
- **`resync_playlist.py [station]`** — haalt de écht huidige inhoud van de
  Spotify-playlist op (voor het geval je zelf iets hebt toegevoegd/verwijderd
  in de Spotify-app), zet de lokale `playlist_tracks`-cache gelijk aan de
  realiteit, en voegt handmatig verwijderde nummers toe aan de blocklist.
  Af en toe handmatig draaien, na eigen wijzigingen in Spotify.
- **`stations.py`** — mapping van zender-slug naar playlistnaam, gedeeld door
  de scripts.
- **`add_station.py <zoekterm> <playlistnaam>`** — doorzoekt OnlineRadioBox,
  laat je een kandidaat kiezen, en voegt die toe aan `stations.py`.
- **`remove_station.py <station-id>`** — het spiegelbeeld: haalt de zender
  uit `stations.py`, wist de `plays`-historie, en verwijdert uit élke
  gevolgde playlist (`playlist_tracks`) de nummers die *uitsluitend* van die
  zender kwamen (nummers die ook op een andere zender draaien blijven
  staan). Dit was tot nu toe telkens een handmatig ad-hoc scriptje (zie de
  KINK Radio- en BBC Radio 6-verwijderingen); nu een herbruikbaar commando.
  Getest met een volledige round-trip (zender toevoegen → scrapen → nummer
  in de live playlist zetten → weer verwijderen) — `stations.py` kwam er
  exact hetzelfde uit, en het testnummer werd correct uit de live playlist
  gehaald.
- **`build_playlist.py <playlistnaam> [--daynr N ...] [--daypart N ...] [--top N] [--exclude-station ID ...]`**
  — bouwt/update een playlist met de top-N nummers binnen een dag/dagdeel-
  venster (`daynr`/`daypart`, zie hierboven), bv. "vrijdagavond" of, door
  meerdere `--daynr`/`--daypart` mee te geven, een "weekend energy"-combi.
  Hergebruikt dezelfde matching/retry als `sync_playlist.py`. Sinds
  2026-12-02 zet elke run de playlist op volgorde (meest gedraaid = #1) met
  één vervang-call; vooraf leest hij de echte playlist: zelf verwijderde
  nummers gaan op de blocklist (en komen er nooit meer in, de volgende in de
  ranking schuift door), zelf toegevoegde blijven onderaan staan. Gelikete
  nummers worden niet meer beschermd: uit de top = uit de playlist. Alles op
  de Spotify-playlist "RadioScrobbler - Blocked" (die de gebruiker zelf vult)
  komt in geen enkele playlist, herkend op Spotify-id én artiest + titel; die
  playlist wordt alleen gelezen, nooit bijgewerkt. Print bewust alleen een korte samenvatting (aantal
  kandidaten, aantal matches, playlist-link) — de volledige per-nummer-log
  gaat naar een bestand onder `logs/` (genegeerd door git), zodat het
  draaien van dit script niet afhangt van hoeveel data erdoorheen gaat.
  Ontstaan uit een expliciete wens om dit soort playlist-opbouw als
  losstaand, herhaalbaar commando te kunnen draaien i.p.v. ad-hoc via losse
  Python-snippets (wat tot dan toe de gangbare aanpak was voor de
  handmatige top-30-selecties).
- **`fetch_audio_features.py`** — haalt voor alle al-gematchte Spotify-tracks
  (uit `tracks`) de ReccoBeats-kenmerken op (energy, valence,
  danceability, tempo, ...) en cachet ze in `audio_features`. Geen API-key of
  Spotify-login nodig, kan onafhankelijk van `sync_playlist.py` draaien
  zodra er matches zijn. Zie `RECCOBEATS.md`.

### Config
`.env` (niet in git, zie `.env.example`): Spotify client ID/secret/redirect
URI, standaard zender-slug/playlist-naam, en `DB_PATH` (pad naar het
SQLite-bestand — kan wijzen naar een gemounte Synology-share zodat de
geschiedenis persistent is, nu nog lokaal op de Mac).

## Lessons learned
Zie `LessonsLearned.md` voor opgeloste problemen (rate limits, dedup-bugs,
scraping-aanpak) — apart bestand zodat we niet steeds tegen hetzelfde
aanlopen. Voor Spotify specifiek: `SpotifyAPI.md` is het opgeschoonde
naslagwerk (endpoints, quota-gedrag, scopes, spotipy-valkuilen,
foutmeldingen) — begin daar als je met de Spotify-integratie werkt.

## Status (2026-09-08)
- **KINK Radio (`kink`) is uit het systeem gehaald** op verzoek (muzieksmaak
  paste niet) — verwijderd uit `stations.py`, alle `plays`-data voor die
  zender gewist, en de 14 nummers die *uitsluitend* via KINK Radio in
  "RadioScrobbled" terechtkwamen zijn er ook weer uitgehaald (nummers die
  ook op andere zenders draaiden zijn blijven staan). KINK Classics en KINK
  Distortion blijven gewoon meedoen — dit was specifiek de brede "KINK
  Radio"-zender, niet het hele KINK-merk.
- **BBC Radio 6 Music is ook uit het systeem gehaald** op verzoek (muziek
  beviel niet) — zelfde behandeling: uit `stations.py`, alle `plays`-data
  gewist (2064 rows), en de 24 nummers die *uitsluitend* via deze zender in
  "RadioScrobbled" stonden eruit gehaald (6 bleven staan, want die draaiden
  ook op Pinguin Classics/KINK Classics). Dit was tegelijk de enige zender
  met een niet-`nl`-locale (`uk/bbcradio6`); de multi-locale support in
  `scraper.py` blijft gewoon bestaan voor een eventuele toekomstige zender.
- Scrapen (`scrape.py`) getest en werkt voor de 3 resterende zenders,
  dedup bevestigd over meerdere runs.
- `sync_playlist.py` **werkt nu end-to-end, bevestigd in productie**: eerste
  echte playlist ("RadioScrobbled", een handmatige top-30-selectie over alle
  zenders behalve KINK Distortion) succesvol aangemaakt en gevuld op Spotify.
  Onderweg nog twee bugs gevonden en gefixt die alleen in de praktijk (niet
  in code review) aan het licht kwamen: spotipy's verborgen interne retry
  (RS-005) en het door Spotify geblokkeerde `user_playlist_create()`-endpoint
  (RS-006). `resync_playlist.py` is met dezelfde onderliggende functies
  gebouwd maar nog niet apart end-to-end getest.
- Matching-logica in `find_track_uri()`/`_best_candidate()` flink verbeterd
  na een echte misser (Royal Blood) en enkele valse afwijzingen (accenten,
  Spotify-titeltoevoegingen zoals "(feat. X)" of "- Single Version") — zie
  RS-007 en het vervolg daarop in `LessonsLearned.md`. "RadioScrobbled" staat
  nu op 30 correct gematchte nummers.
- Nog niet gebouwd: Level 2 (dagdelen), Docker/UI, en de "Verbannen Nummers"-feature
  (zie hieronder).
- `fetch_audio_features.py` gebouwd en getest — werkt en cachet correct. Nu
  ook echt bruikbaar: `spotify_matches` bevat sinds vandaag voor het eerst
  échte matches.
- **2026-09-18**: `add_station.py`/`remove_station.py` toegevoegd (zender
  toevoegen/verwijderen is nu een commando i.p.v. handwerk). Daarnaast
  `plays` uitgebreid met `daynr`/`hr`/`daypart` (generated columns,
  afgeleid van `played_at`) als basis voor Level 2 (dagdeel-playlists) —
  zie hierboven en RS-008. Migratie getest tegen de echte database, incl.
  een bug gevonden en gefixt vóórdat 'ie live kon gaan (zie RS-008).
  `build_playlist.py` gebouwd om daar meteen iets mee te doen: eerste run
  ("RadioScrobbler - Vrijdagavond", daynr=5/daypart=3, top 30) leverde
  29/30 gematchte nummers op, live op Spotify.
- **2026-09-19**: matching-laag genormaliseerd — `spotify_matches` vervangen
  door `artists`/`tracks`/`track_artists`/`track_match` (zie hierboven).
  `plays` blijft bewust ongewijzigd (platte tekst, geen FK naar een track).
  Bestaande 107 matches gemigreerd via `migrate_normalize_matches.py`, met
  écht van Spotify opgehaalde artiestenlijsten (niet onze eigen zoek-tekst)
  — daarbij RS-009 tegengekomen (batch-endpoint `/v1/tracks` geeft 403,
  single-item `/v1/tracks/{id}` werkt gewoon). Geverifieerd: 0 verschillen
  tussen oude en nieuwe data (109/109 rijen), en alle scripts
  (`sync_playlist.py`, `build_playlist.py`, `fetch_audio_features.py`,
  `remove_station.py`) opnieuw getest tegen de nieuwe tabellen — werken
  allemaal. Oude tabel daarna verwijderd.
- **2026-09-19 (later die dag)**: een volledige `sync_playlist.py pingclass`
  (2482 unieke nummers, waarvan ~2100 nog niet gematcht) liep tegen een
  échte Spotify-quota-blokkade aan (~22 uur). Daaruit voortgekomen: een
  zelf-calibrerend budgetsysteem (`quota.py`) i.p.v. een vast aantal — zie
  RS-010. Onderweg ontdekt dat onze eigen `retries=0`-fix (RS-005) de echte
  `Retry-After`/`reason` van élke 429 verborg via een ander spotipy-
  foutpad; gefixt met `status_forcelist=[999]`. Live geverifieerd tegen de
  actieve blokkade van vandaag: `QuotaBlocked` wordt nu binnen 0,08s
  herkend (i.p.v. 5 nutteloze retries), met de échte `reason:
  "QUOTA_EXCEEDED"` en `Retry-After`. Budget gestart op 300 calls/24u.
- **2026-09-19 (nog later)**: `quota.SearchBudget` bugfix (verhoogde limiet
  ten onrechte bij elke kleine, blokkadevrije run — nu alleen als de limiet
  ook echt is opgezocht). Daarna: ReccoBeats als fallback-zoekpad gebouwd
  (`reccobeats.py`) voor als Spotify geblokkeerd is, matching-logica
  losgetrokken naar `matching.py` om de circulaire import te vermijden, en
  `tracks` uitgebreid met `source`/`reccobeats_id`. Live getest tegen de
  nog actieve blokkade van vandaag: 7/8 nummers correct via ReccoBeats
  gematcht, en het "upgrade bij Spotify-bevestiging"-pad geverifieerd
  (geen duplicaat, `source` correct bijgewerkt). Zie RS-011.
- **2026-09-19 (avond)**: 4 nieuwe zenders toegevoegd (Zeilsteen Radio,
  SLAM! Non Stop, NPO Radio 2; NPO 3FM onderzocht maar niet toegevoegd, zie
  hieronder). Vervolgens de matching-achterstand aangepakt: van de 7.708
  unieke nummers over alle zenders was tot dan toe nog maar ~10% ooit
  geprobeerd te matchen. `match_reccobeats_backlog.py` gebouwd om dit
  proactief (los van de fallback-rol) via ReccoBeats weg te werken, zonder
  het Spotify-budget aan te spreken. Onderweg een echte bug gevonden en
  gefixt (een batch van 500 crashte op één kort titeltje, "Pa" — zie Les
  11-vervolg). Na de fix: 353/500 (70,6%) in één run gematcht, waarmee de
  achterstand van ~10% naar ~17% geprobeerd ging.

- **2026-09-20**: database losgekoppeld van Spotify (issue #2) — nieuwe
  tabel `track_services`; `tracks` heeft alleen nog `id`/`title`/`isrc`;
  `playlist_tracks`, `blocklist` en `audio_features` staan nu op `track_id`;
  `playlists` en `track_match` hebben een `service`-kolom. De migratie
  draait automatisch (en eenmalig) in `db.connect()` in één transactie en
  draait zichzelf terug als een rijaantal niet klopt. Geverifieerd op een
  kopie én op de echte database: 1.227 tracks (690 `verified`), 59
  playlist-regels, 325 audio_features, 1.286 track_match-rijen (56
  "geen match") — allemaal identiek aan vóór de migratie; `connect()` twee
  keer achter elkaar werkt; `PRAGMA foreign_key_check`/`integrity_check`
  schoon. Zie RS-012. Ook: `reccobeats.search_track()` geeft nu de `isrc`
  mee, en `resync_playlist.py` registreert handmatig toegevoegde nummers als
  track (met titel/artiesten uit Spotify) omdat de tabellen nu een track
  vereisen. Onderweg ook een bestaande bug in `resync_playlist.py` gevonden
  en gefixt: die las nog `item["track"]` i.p.v. `item["item"]` (zie
  `SpotifyAPI.md`), zou dus een lege playlist zien en daardoor álle bekende
  nummers op de blocklist zetten. Read-only getest tegen de echte playlist:
  29 op Spotify, 29 lokaal bekend, geen verschillen.
- **2026-09-20 (Spotify-ban voorbij, eerste echte batches)**: quota-limiet
  teruggezet van 0 naar 300 (zie RS-013) en de stap opgehoogd van +10 naar
  **+25** (anders duurt het te lang om het plafond te vinden). Eerste run
  (`sync_playlist.py pingclass`): 300 Spotify-calls zonder één 429 — het
  echte plafond ligt dus boven 300 — daarna nam ReccoBeats het over; limiet
  werd 310. Tweede batch (`sync_playlist.py kinkclassics`, 09:21): 10 vrije
  Spotify-calls, limiet 310 → **335**; 546/676 tracks in de playlist.
  Gemeten doorlooptijd: Spotify ~0,6 s per call (300 calls ≈ 3 min);
  ReccoBeats ~1,6–2,2 s per lookup (1.464 lookups ≈ 39 min; 455 lookups ≈
  17 min). De trage kant is dus ReccoBeats, niet Spotify — en beide
  scripts printen pas iets *na* afloop, dus een run van 15+ minuten ziet er
  bevroren uit. Bug gevonden en gefixt: een ReccoBeats-miss werd door
  `sync_playlist.py`/`build_playlist.py` als definitieve "geen match"
  gecachet terwijl Spotify het nummer nooit had gezien (361 rijen, zie
  RS-013). Stand daarna: 957 Spotify-bevestigd, 1.692 nog als kandidaat
  (ReccoBeats), 4.983 van de 7.708 unieke nummers nog nooit geprobeerd.
- **2026-09-20 (avond)**: `resolve.py` (klasse `Resolver`) gebouwd — de
  gedeelde beslislogica van `sync_playlist.py`/`build_playlist.py`: cache →
  Spotify (zolang het budget strekt) → ReccoBeats. ReccoBeats-missers worden
  onthouden (`track_match`, `service='reccobeats'`, issue #3), een eerder
  gevonden ReccoBeats-kandidaat wordt hergebruikt, en er komt elke 100
  nummers een voortgangsregel. `match_reccobeats_backlog.py` slaat zijn
  missers nu ook op. Eerste run met de nieuwe code: NPO Radio 2 —
  1.465 unieke nummers, 1.180 nieuwe lookups (allemaal ReccoBeats, Spotify-
  budget was op) in 37m46s (~1,9 s per lookup), 1.151 nummers in de
  playlist. Stand daarna: 978 Spotify-bevestigd, 2.539 ReccoBeats-
  kandidaten, 306 ReccoBeats-missers onthouden, 3.777 van de 7.708 unieke
  nummers nog nooit geprobeerd. Spotify-limiet nu 360/24u.
- **2026-09-20 (avond, vervolg)**: de overige drie zenders achter elkaar
  gematcht met de nieuwe `Resolver` (voortgangsregel nu elke 200 nummers):
  Zeilsteen 841/1.684 (50%, 42 min), KINK Distortion 363/472 (77%, 12 min),
  SLAM! Non Stop 382/554 (69%, 18 min). Bijna alles via ReccoBeats; de
  Spotify-limiet groeide per run met +25 (360 → 385 → 410 → 435) doordat
  steeds de paar net vrijgekomen calls werden opgemaakt. Zeilsteen scoort
  het laagst — nog niet onderzocht of dat aan ReccoBeats' dekking van
  minder bekende nummers ligt of aan hoe de titels/artiesten in de bron
  staan.
- **2026-09-21**: relisten.nl als tweede bron (issue #1, doel 2 en 3) en
  **NPO 3FM** toegevoegd (`npo3fm`, alleen via relisten; OnlineRadioBox heeft
  geen data). 90 dagen historie geladen: NPO 3FM 28.091 plays, Radio 2
  24.062, KINK Distortion 24.177 (elk in ~2 min, 90 verzoeken). Voor
  Pinguin Classics, KINK Classics, Zeilsteen en SLAM! Non Stop bestaat geen
  diepere bron: alleen de laatste 7 dagen van OnlineRadioBox bijgeladen;
  KINK Classics mist 9–14 sept, Pinguin Classics en de rest hebben ook
  gaten (er is sinds 8/19 sept niet gescrapet). Zie RS-014 voor het
  dubbele-plays-probleem tussen bronnen. Daarna `match_relisten.py`: 8.817
  nummers in 87 min, 7.826 kandidaat-matches (89%), 991 zonder link. Met het
  vrije Spotify-budget (313 Search-calls, meest gespeelde eerst — nieuwe
  volgorde in `match_tracks.py`) 301 kandidaten bevestigd: 1.050 → 1.351
  Spotify-bevestigd; limiet 435 → 460. Bij 97 kandidaten koos Spotify's
  Search een *ander* Spotify-nummer dan de kandidaat (59 ReccoBeats, 38
  relisten) — dat hoeft niet fout te zijn (zelfde opname op een andere
  release/compilatie), is niet uitgezocht. Stand: 94.264 plays, 15.897
  unieke nummers, ~11.100 kandidaten wachten op Spotify (≈ 25 dagen bij
  ~460 calls/dag). Er zijn bewust geen playlists aangemaakt.
- **2026-09-21 (popularity, RS-MATCH-01)**: `matching_queue.py` gebouwd en
  in gebruik (zie Scripts). Eerste blik op de wachtrij (`--explain`): 14.971
  nummers na het samenvoegen van schrijfwijzen (was 15.897 unieke teksten,
  ~6% dubbel), waarvan 2.609 `new`, 10.887 `verify`, 1.475 door Spotify
  afgehandeld; 122 schrijfwijzen kregen direct het antwoord van een
  afgehandelde broer/zus (geen API-calls). `new` bevat ook ~700 nummers die
  ReccoBeats/Relisten niet vonden — precies de nummers die alleen Spotify kan
  vinden. Eerste echte run (`--limit 40`): 33 Spotify-lookups in stap 1,
  stap 2 terecht overgeslagen (budget op), 7 via ReccoBeats in stap 3. Er
  zijn nu tests (`tests/`, `pytest`; 19 stuks: teller, dubbele bronnen,
  schrijfwijzen, volgorde, verlopen na 90 dagen, buckets, kopiëren van
  uitkomsten) — begin van RS-DEV-01.
- **2026-09-21 (ticket #4, matching verbeteren)**: `matching.text_variants()`
  probeert per nummer meerdere lezingen van de gescrapete tekst (opgeschoond,
  uit elkaar gevallen artiest samengevoegd, artiest/titel omgedraaid).
  ReccoBeats probeert ze na een miss (1 call per lezing); Spotify probeert ze
  gratis op dezelfde zoekresultaten en doet alleen bij een miss één extra
  call (de gewone query). Gemeten op 200 echte ReccoBeats-missers: 23
  (11,5%) teruggevonden (16 omgedraaid, 6 opgeschoond, 1 samengevoegd) —
  zie RS-015. `match_reccobeats_backlog.py --retry-misses` probeert oudere
  missers opnieuw (`reccobeats.ALGORITHM_DATE`) en toont hoeveel per lezing.
  27 tests. Volledige run over 2.832 nummers (1.871 nooit geprobeerd + 961
  oude missers, meest gespeeld eerst) gestart.
- **2026-09-21 (playlists openbaar)**: nieuwe playlists worden openbaar
  aangemaakt (`public=True`), en als Spotify's antwoord niet "public" zegt
  wordt dat alsnog aangezet. Opgemerkt: playlists die met `public=False`
  waren aangemaakt stonden bij Spotify al als openbaar (alle zeven bestaande
  RadioScrobbler-playlists zijn openbaar; alleen-lezen gecontroleerd), dus de
  oude vlag werd kennelijk niet gehonoreerd. Eerste playlist via
  `build_playlist.py`: "RadioScrobbler - Kink Distortion Sunday morning"
  (`--daynr 7 --daypart 1 --top 90`, zes andere zenders uitgesloten): 88 van
  de 90 nummers, waarvan 80 door Spotify bevestigd.
- **2026-09-21 (playlists vullen tot N)**: `build_playlist.py --top N` levert
  nu N nummers *met een Spotify-id*: een nummer zonder id wordt overgeslagen
  en het volgende in de ranglijst neemt de plek in (kijkt naar maximaal
  N × 5 kandidaten). Twee playlists gebouwd met `--exclude-station`
  (`--station` bestaat nog niet, RS-PLAY-01): "RadioScrobbler - Zeilsteen
  Top 90" (90 nummers, 64 bevestigd, 26 kandidaat; Zeilsteen heeft maar 9
  dagen data) en "RadioScrobbler - Kink Distortion Sunday morning" (`--daynr 7
  --daypart 1`, 90 nummers, alle 90 door Spotify bevestigd). 33 tests.
- **2026-09-21 (storing ≠ miss)**: de `--retry-misses`-run crashte na ~950
  nummers op een ReccoBeats-timeout. Gefixt (RS-016): netwerkfouten en 5xx
  geven `reccobeats.SearchFailed`, worden herhaald en daarna overgeslagen
  zonder een miss te onthouden; ook voor `match_relisten.py`. Run
  herstart voor de resterende 2.188 nummers. 37 tests.
- **2026-09-21 (avond, uitkomst `--retry-misses`)**: de herstarte run (2.188
  nummers, meest gespeeld eerst, 1u45) vond **593** kandidaat-matches: 519 met
  de tekst zoals gescrapet (vooral nooit geprobeerde nummers), **71 door
  artiest/titel om te draaien**, 3 door een samengevoegde artiest; 1.593
  onthouden als ReccoBeats-miss, 2 niet beantwoord (volgende run opnieuw).
  (De uitsplitsing geldt alleen voor deze run; de eerste, ~950 nummers, crashte
  vóór de samenvatting, zie RS-016.) Wachtrij daarna: 1.910 `new` (was 2.609),
  11.459 `verify`, 1.602 door Spotify afgehandeld; 1.459 Spotify-bevestigd,
  11.777 kandidaten.
- **2026-09-24 (volledige sync)**: alle zeven zenders gescrapet (laatste
  scrape was 22 sept, dus geen gat): 3.748 nieuwe plays. `match_relisten.py`
  (56 songs, 44 kandidaten) en `match_tracks.py` (475 Spotify, 283
  ReccoBeats; 12m49s): 2.271 Spotify-bevestigd (was 1.459), 12.055
  kandidaten. Daarna alle playlists bijgewerkt; `sync_playlist.py` crashte bij
  vier zenders op de liked-check (RS-017, batch 50 → 40), na de fix opnieuw
  gedraaid. De zes `sync_playlist`-runs achter elkaar verhoogden de limiet
  telkens met +25 en liepen tegen een échte `QUOTA_EXCEEDED` aan bij ~700
  calls in 24 uur (geblokkeerd tot 25 sept 08:07). Besluit: **vaste limiet
  van 650**, geen automatisch ophogen meer (`quota.CALL_LIMIT`). En: alleen
  nog twee playlists bijhouden (zie hieronder); de zenderplaylists waren per
  ongeluk aangemaakt en blijven staan zoals ze nu zijn.
- **2026-09-26 (matching)**: na een scrape `match_relisten.py` (71 songs,
  58 kandidaten, 13 zonder link) en `match_tracks.py`. Die crashte na ~265
  Spotify-lookups op een `502` van Spotify; herstart deed er nog 267
  (+113 ReccoBeats, 6 min), Spotify-budget daarmee op. Stand: 2.833
  Spotify-bevestigd (was 2.271), 12.036 kandidaten. Fix voor de crash:
  Spotify-storingen worden herhaald en daarna overgeslagen zonder cache
  (RS-018). 42 tests.
- **2026-09-27 (volledige sync)**: alle zeven zenders gescrapet (3.611
  nieuwe plays), `match_relisten.py` (101 songs, 89 kandidaten) en
  `match_tracks.py` (529 Spotify, geen storingen; budget op): 3.279
  Spotify-bevestigd. De twee bijgehouden playlists bijgewerkt: Zeilsteen
  Top 90 +6/−6, KD Sunday morning +10/−10 (beide 90 nummers).
- **2026-09-29 (volledige sync)**: 3.953 nieuwe plays, `match_relisten.py`
  (69 songs, 59 kandidaten), `match_tracks.py` (531 Spotify; budget op):
  3.719 Spotify-bevestigd. Nieuwe playlist "RadioScrobbler - NPO Radio 2
  Top 90" (90 nummers); bijgewerkt: Zeilsteen +3/−3, KD Sunday morning
  ongewijzigd, Vrijdagavond +13/−13.
- **2026-10-02 (volledige sync)**: 7.588 nieuwe plays, `match_relisten.py`
  (126 songs, 103 kandidaten), `match_tracks.py` (524 Spotify, 62 ReccoBeats;
  budget op): 4.147 Spotify-bevestigd. Playlists: Zeilsteen +8/−8, KD Sunday
  morning ongewijzigd, NPO Radio 2 +7/−7, Vrijdagavond +3/−3.
- **2026-10-05 (Studio Brussel)**: zender `be/studiobrussel` toegevoegd
  (OnlineRadioBox, dus max 7 dagen terug); 2.058 plays. `match_tracks.py
  be/studiobrussel`: 587 Spotify, 40 ReccoBeats. Nieuwe playlist
  "RadioScrobbler - StuBru Top 90" (90 nummers). Daarna `build_playlist.py
  --station` (include, herhaalbaar; RS-PLAY-01 deels) gebouwd en alle vijf
  playlist-commando's omgezet; een onbekend zender-ID geeft nu een fout.
  Daarna de matchvolgorde omgedraaid: eerst ReccoBeats voor alle nummers
  zonder id, dan één Spotify-wachtrij op aantal plays (zie Scripts). Faalt
  ReccoBeats drie keer op rij, dan gaat de run zonder verder. 46 tests.
- **2026-10-05 (volledige sync)**: acht zenders gescrapet (6.755 nieuwe plays
  voor de zeven oude). De StuBru-scrape crashte: het nummer dat live draait
  heeft op OnlineRadioBox geen tijd maar een label in de taal van de pagina,
  "Live" (nl) maar "En direct" (be); de code kende alleen "Live". Gefixt:
  alles wat geen `HH:MM` is, is op dag 0 het live-nummer (op eerdere dagen
  overgeslagen). `match_tracks.py` met de nieuwe volgorde: 214 ReccoBeats-
  lookups, Spotify-budget was al op (StuBru die middag). Playlists: Zeilsteen
  +8/−8, KD +10/−10, Radio 2 +6/−6, Vrijdagavond +4/−4, StuBru ongewijzigd.
  48 tests.
- **2026-10-06 (volledige sync)**: 3.236 nieuwe plays (acht zenders, StuBru-
  scrape nu zonder crash). Eerste run met de nieuwe matchvolgorde én Spotify-
  budget: 121 ReccoBeats, daarna 616 Spotify-lookups uit één wachtrij (was
  ~480-530 per dag: een kandidaat verifiëren kost meestal één call, een nieuw
  nummer vaak twee). 5.616 Spotify-bevestigd (+592). Playlists: Zeilsteen
  +8/−8, KD ongewijzigd, Radio 2 +6/−6, Vrijdagavond +1/−1, StuBru +16/−16.
- **2026-10-07 (volledige sync)**: 2.992 nieuwe plays; 120 ReccoBeats, 614
  Spotify. 6.201 Spotify-bevestigd (+585), 11.673 kandidaten. Playlists:
  Zeilsteen +7/−7, KD +1/−1, Radio 2 +4/−4, Vrijdagavond +1/−1, StuBru
  +13/−13.
- **2026-10-10 (volledige sync)**: 8.036 nieuwe plays (drie dagen); 321
  ReccoBeats, 622 Spotify. 6.802 Spotify-bevestigd (+601), 11.500 kandidaten.
  Playlists: Zeilsteen +6/−6, KD ongewijzigd, Radio 2 +5/−5, Vrijdagavond
  +9/−9, StuBru +19/−18.
- **2026-10-12 (volledige sync)**: 5.662 nieuwe plays (twee dagen); 219
  ReccoBeats, 622 Spotify (één 502, opgevangen door de retry). 7.403
  Spotify-bevestigd (+601), 11.357 kandidaten. Playlists: Zeilsteen +1/−1,
  KD +12/−11, Radio 2 +4/−4, Vrijdagavond ongewijzigd, StuBru +16/−16.
- **2026-10-13**: nieuwe playlist "RadioScrobbler - StuBru Top 90 Zondag"
  (hele zondag, `--daynr 7`), meteen 90 nummers. Basis is nog dun: twee
  zondagen (4 en 11 okt, ~640 plays), dus de top bestaat vooral uit nummers
  die twee keer gedraaid zijn. Wordt elke week scherper.
- **2026-10-13 (later)**: StuBru Top 90 Zondag vervangen door **StuBru Top 90
  Zondagochtend** (`--daypart 1`, 06–12 uur). Op Spotify hernoemd, dus dezelfde
  link; de DB-sleutel is mee hernoemd in `playlists` en `playlist_tracks`.
  Nieuw: **Zeilsteen Top 90 Zondagochtend** en **NPO Radio 2 Top 90
  Zondagochtend**. **Vrijdagavond** heeft NPO Radio 2 erbij gekregen en is nu een top 90
  (+60). Basis zondagochtend: StuBru 2 ochtenden/170 plays (dus vrijwel alles
  wat gedraaid is), Zeilsteen 5/509, Radio 2 16/1.004.
- **2026-10-15 (volledige sync, 8 playlists)**: 8.183 nieuwe plays (drie
  dagen); 339 ReccoBeats, 614 Spotify. 7.990 Spotify-bevestigd (+587), 11.240
  kandidaten. Playlists: Zeilsteen +7/−7, Radio 2 +4/−4, StuBru +16/−16,
  StuBru Zo +1/−1, Radio 2 Zo +1/−1; KD, Vrijdagavond en Zeilsteen Zo
  ongewijzigd (geen nieuwe zondag/vrijdag).
- **2026-10-19 (volledige sync)**: 10.281 nieuwe plays (vier dagen); 279
  ReccoBeats, 618 Spotify. 8.581 Spotify-bevestigd (+591), 11.129 kandidaten.
  Playlists: Zeilsteen +2/−2, KD +10/−10, Radio 2 +5/−5, Vrijdagavond
  +13/−13, StuBru +14/−13, StuBru Zo +33/−33, Zeilsteen Zo +16/−16, Radio 2
  Zo +10/−10.
- **2026-10-21 (volledige sync)**: 4.676 nieuwe plays (twee dagen); 138
  ReccoBeats, 613 Spotify. 9.171 Spotify-bevestigd (+590), 10.877 kandidaten.
  Playlists: Zeilsteen +3/−3, StuBru +4/−4, StuBru Zo +2/−2, rest +0/−0.
  **Radio 2 crashte** op `playlist_add_items` (ConnectionResetError). Spotify
  had de 5 adds en 5 removes wel uitgevoerd, maar `playlist_tracks` was nog
  niet bijgewerkt. Een gewone rerun had de 5 nummers dubbel toegevoegd. Hersteld door de DB
  gelijk te trekken met Spotify (scratchpad-script) en daarna opnieuw te bouwen: +0/−0,
  Spotify = DB. Open: playlist-writes hebben geen retry en de DB loopt achter
  bij een fout halverwege.
- **2026-10-23 (volledige sync)**: 5.391 nieuwe plays (twee dagen); 135
  ReccoBeats, 617 Spotify. 9.761 Spotify-bevestigd (+590), 10.591 kandidaten.
  Playlists: Zeilsteen +3/−3, Radio 2 +2/−2, StuBru +7/−8, StuBru Zo +1/−1,
  Zeilsteen Zo +1/−1, rest +0/−0. Geen fouten.
- **2026-10-25 (volledige sync)**: 6.816 nieuwe plays (twee dagen); 136
  ReccoBeats, 602 Spotify. 10.337 Spotify-bevestigd (+576), 10.383 kandidaten.
  Playlists: Zeilsteen +4/−4, KD +12/−12, Radio 2 +3/−3, Vrijdagavond
  +15/−15, StuBru +9/−8, StuBru Zo +26/−25, Zeilsteen Zo +12/−12, Radio 2 Zo
  +12/−12. Wintertijd (25 okt): Zeilsteen heeft 35 verschillende nummers in
  "02:xx" (twee echte uren, 4 tijdstempels dubbel). Geen dubbele plays, alleen een
  dubbel uur in de daypart-telling. Verwaarloosbaar.
- **2026-10-27 (volledige sync)**: 5.713 nieuwe plays (twee dagen); 94
  ReccoBeats, 592 Spotify. 10.906 Spotify-bevestigd (+569), 10.123 kandidaten.
  Playlists: Zeilsteen +2/−2, Radio 2 +3/−3, StuBru +10/−10, StuBru Zo +1/−1,
  Zeilsteen Zo +1/−1, rest +0/−0. Geen fouten.
- **2026-10-31 (volledige sync)**: 10.189 nieuwe plays (vier dagen); 0
  ReccoBeats, 608 Spotify. **ReccoBeats lag eruit**: HTTP 530 / Cloudflare
  1033 (tunnel naar hun server onbereikbaar). Na 3 fouten op rij is de
  fallback uitgezet, zoals bedoeld. De nieuwe nummers wachten op de volgende run;
  de plays zelf staan veilig in de DB. 11.481 Spotify-bevestigd (+575), 9.878
  kandidaten. Playlists: Zeilsteen +5/−5, Radio 2 +7/−7, Vrijdagavond
  +12/−12, StuBru +7/−8, Radio 2 Zo +1/−1, rest +0/−0.
- **2026-11-07/08 (volledige sync, na precies een week)**: 19.397 nieuwe plays;
  439 ReccoBeats (weer bereikbaar), 598 Spotify. 12.041 Spotify-bevestigd
  (+560), 10.056 kandidaten (gestegen door de vele nieuwe nummers). **Gat:** za 31 okt
  ~18:37–24:00 ontbreekt bij alle 8 zenders (~5,5 uur, schatting ~600 plays).
  De vorige run was rond 18:37 en het scrape-venster begint nu op 1 nov 00:00.
  Niet te herstellen. Geen playlist gebruikt zaterdagavond, dus alleen de Top 90's
  missen marginaal wat. Les: binnen 6 dagen opnieuw draaien. Playlists:
  Zeilsteen +4/−4, KD +12/−11, Radio 2 +6/−6, Vrijdagavond +21/−21, StuBru
  +9/−9, StuBru Zo +19/−19, Zeilsteen Zo +13/−13, Radio 2 Zo +5/−5.
- **2026-11-13 (volledige sync, na zes dagen)**: 14.625 nieuwe plays, overlap
  bij alle zenders (geen gat). 198 ReccoBeats, 590 Spotify. 12.587
  Spotify-bevestigd (+546), 10.003 kandidaten. Playlists: Zeilsteen +4/−4, KD
  +11/−11, Radio 2 +6/−6, StuBru +12/−11, StuBru Zo +21/−21, Zeilsteen Zo
  +11/−11, Radio 2 Zo +4/−4, Vrijdagavond +0/−0.
- **2026-11-17 (volledige sync, na vier dagen)**: 10.683 nieuwe plays, overlap
  bij alle zenders (geen gat). Run van 2026-11-15 mislukte op TCC-blokkade
  (SHLL-094), niets gewijzigd. 139 ReccoBeats, 575 Spotify. 13.124
  Spotify-bevestigd (+537), 9.835 kandidaten. Playlists: Zeilsteen +5/−5, KD
  +6/−5, Radio 2 +4/−4, Vrijdagavond +11/−11, StuBru +6/−6, StuBru Zo
  +12/−12, Zeilsteen Zo +9/−9, Radio 2 Zo +4/−4.
- **2026-11-19 (volledige sync, na twee dagen)**: 5.532 nieuwe plays, overlap
  bij alle zenders (geen gat). 60 ReccoBeats, 588 Spotify (budget op). 13.675
  Spotify-bevestigd (+551), 9.569 kandidaten. Playlists: Zeilsteen +2/−2, KD
  +0/−0, Radio 2 +1/−1, Vrijdagavond +0/−0, StuBru +4/−5, StuBru Zo +0/−0,
  Zeilsteen Zo +0/−0, Radio 2 Zo +0/−0.
- **2026-11-21 (volledige sync, na twee dagen)**: 5.844 nieuwe plays, overlap
  bij alle zenders (geen gat). 89 ReccoBeats, 587 Spotify (budget op). 14.216
  Spotify-bevestigd (+541), 9.334 kandidaten. Playlists: Zeilsteen +2/−2, KD
  +0/−0, Radio 2 +1/−1, Vrijdagavond +15/−15, StuBru +5/−4, StuBru Zo +0/−0,
  Zeilsteen Zo +0/−0, Radio 2 Zo +0/−0.
- **2026-11-27 (volledige sync, na zes dagen, laatste op de Mac)**: 16.812 nieuwe
  plays, overlap bij alle zenders (geen gat, maar krap: 150–240 al bekend per
  zender). 213 ReccoBeats, 554 Spotify. 14.708 Spotify-bevestigd (+492), 9.357
  kandidaten. Playlists: Zeilsteen +3/−3, KD +9/−9, Radio 2 +5/−5,
  Vrijdagavond +6/−6, StuBru +4/−4, StuBru Zo +11/−10, Zeilsteen Zo +6/−6,
  Radio 2 Zo +7/−7. Eerste poging faalde: het hulpscript stond in de
  Claude-scratchpad en macOS had die geleegd (SHLL-102).

## Draait in Docker op de NAS (sinds 2026-11-27)
De dagelijkse cyclus draait als container `radioscrobbler` op de NAS, in
`/volume1/docker/radioscrobbler/` (`src/` = de code van de gebouwde commit,
`data/` = de database, `state/` = het Spotify-token, `logs/`). Elke dag om
10:00 `full_sync.sh`; healthchecks.io-check "RadioScrobbler" meldt een gemiste
of mislukte run (grace 2 uur). **De database op de NAS is nu de enige echte.**
De kopie op de Mac is hernoemd naar
`data/radioscrobbler.db.verhuisd-naar-nas-20261127`; niet meer lokaal draaien,
anders lopen twee historieën uiteen. Bijwerken naar een nieuwe commit: zie
README, "Docker" (bouwen op de NAS, `RS_TAG` in `.env` aanpassen,
`docker compose up -d`).

**Stille zenders (2026-12-08).** Het dagrapport waarschuwt als een zender al
24 uur geen nieuwe play heeft: het onderwerp krijgt "🔇 N zender(s) stil",
er komt een blok "Stille zenders" bovenaan en een regel bij de zender zelf.
Aanleiding: OnlineRadioBox logde Penguin Classics van 4 dec 15:09 tot 7 dec
15:54 niet. De scrape faalde niet (de pagina's laadden, maar waren leeg),
dus het rapport zei alleen "0 nieuw opgehaald". Dat gat is niet meer terug
te halen, want relisten heeft geen Penguin Classics.

**Plays bij playlistwijzigingen (2026-12-24).** In het rapport staat voor
elk nummer dat in of uit een playlist ging het aantal plays tussen haakjes,
bijvoorbeeld `− (18) Therapy? – Diane`. Het aantal geldt voor het venster en de
filters van die playlist. `report.py` leest die uit de `build_playlist.py`-regel
in de log en telt zoals `top_tracks`. Een lijst staat op aantal, het hoogste
eerst. Aanleiding: Pinguin Classics wisselt elke dag zo'n 18 nummers. Dat komt
doordat 122 nummers gelijk op 18 plays rond plek 90 staan en het laatst
gedraaide nummer wint. Ervoor kiezen dat bestaande nummers bij gelijkspel
winnen, is bewust niet gedaan.

**Geslaagde terugval is een waarschuwing (2026-12-15).** relisten.nl gaf
op 15 december de hele ochtend 508/503 voor kinkdistortion en radio2. De
terugval op OnlineRadioBox haalde alles binnen, maar het rapport meldde twee
mislukte stappen. Nu telt `full_sync.sh` een station pas als mislukt als ook de
terugval faalt. Een geslaagde terugval logt `~~~ fallback used: …` en het
rapport toont die als waarschuwing. De healthcheck blijft dan groen.

**Achtergebleven kandidaten opgeruimd (2026-12-09).** "Kandidaten" in het
rapport (7.167) wachtte nergens op. Het waren drie groepen:
- 5.469 tracks met een onbevestigd Spotify-id waar geen schrijfwijze meer naar
  wijst. De schrijfwijze kreeg later via Search een ander id of werd
  no-match. `save_match`, `copy_match`, `share_new_match` en
  `adopt_sibling_matches` laten het oude track dan staan.
- 1.698 eenmalig gedraaide nummers van langer dan 90 dagen geleden. Die worden
  bewust niet gezocht.
- Al het andere was al via de rechtstreekse check (`GET /v1/tracks/{id}`)
  bevestigd. Dat is ook een bevestiging door Spotify en telt mee bij
  "bevestigd".

`db.prune_orphan_candidates` ruimt de eerste groep nu op aan het eind van elke
`match_tracks`-run. Tracks in `playlist_tracks`, `blocklist` of
`audio_features` blijven staan. Dat zijn er 2.172, allemaal in de bevroren
stations-playlists. Eenmalig opgeruimd: 3.297 tracks (backup
`data/radioscrobbler.db.voor-kandidaten-20261209`). Daarna 3.870 kandidaten
en 18.834 bevestigd.

In het rapport vervangt de tegel "Geparkeerd" de tegel "Kandidaten". Die
telt de nummers die niet beslist zijn maar ook niet in de wachtrij staan: 1×
gedraaid, langer dan 90 dagen geleden. Dat waren er 2.058.

## Welke playlists worden bijgehouden (2026-09-29)
Alle playlists die beginnen met **"RadioScrobbler - "** (via `build_playlist.py`,
zelfde opties als bij het aanmaken): Zeilsteen Top 90, Kink Distortion Sunday
morning, NPO Radio 2 Top 90 (nieuw op 2026-09-29), StuBru Top 90 (nieuw op
2026-10-05), de drie Zondagochtend-playlists (StuBru, Zeilsteen en NPO Radio 2,
nieuw op 2026-10-13) en Vrijdagavond (was van
24 t/m 29 sept bevroren). De playlists per zender (`sync_playlist.py`: Penguin
Classics, KINK Classics, KINK Distortion, Zeilsteen Radio, SLAM! Non Stop, NPO
Radio 2) en "RadioScrobbled" worden niet meer bijgewerkt; ze blijven op
Spotify staan zoals ze op 2026-09-24 waren.

```bash
.venv/bin/python3 build_playlist.py "RadioScrobbler - Zeilsteen Top 90" --top 90 --station zeilsteen
.venv/bin/python3 build_playlist.py "RadioScrobbler - Kink Distortion Sunday morning" \
  --daynr 7 --daypart 1 --top 90 --station kinkdistortion
.venv/bin/python3 build_playlist.py "RadioScrobbler - NPO Radio 2 Top 90" --top 90 --station radio2
.venv/bin/python3 build_playlist.py "RadioScrobbler - Vrijdagavond" --daynr 5 --daypart 3 --top 90 \
  --station pingclass --station kinkclassics --station radio2
.venv/bin/python3 build_playlist.py "RadioScrobbler - StuBru Top 90" --top 90 --station be/studiobrussel
.venv/bin/python3 build_playlist.py "RadioScrobbler - StuBru Top 90 Zondagochtend" --daynr 7 --daypart 1 \
  --top 90 --station be/studiobrussel
.venv/bin/python3 build_playlist.py "RadioScrobbler - Zeilsteen Top 90 Zondagochtend" --daynr 7 --daypart 1 \
  --top 90 --station zeilsteen
.venv/bin/python3 build_playlist.py "RadioScrobbler - NPO Radio 2 Top 90 Zondagochtend" --daynr 7 --daypart 1 \
  --top 90 --station radio2
# Sinds 2026-12-02 heeft elke zender een eigen Top 90. full_sync.sh maakt die zelf voor
# elke zender in stations.py (top90_playlists, namen via TOP90_NAMES): een nieuwe zender
# krijgt zijn playlist dus vanzelf bij de eerstvolgende run. Komt neer op:
.venv/bin/python3 build_playlist.py "RadioScrobbler - Pinguin Classics Top 90" --top 90 --station pingclass
.venv/bin/python3 build_playlist.py "RadioScrobbler - KINK Classics Top 90" --top 90 --station kinkclassics
.venv/bin/python3 build_playlist.py "RadioScrobbler - KINK Distortion Top 90" --top 90 --station kinkdistortion
.venv/bin/python3 build_playlist.py "RadioScrobbler - SLAM! Non Stop Top 90" --top 90 --station slamnonst
.venv/bin/python3 build_playlist.py "RadioScrobbler - NPO 3FM Top 90" --top 90 --station npo3fm
```
Afspraak (2026-10-13): nieuwe of gewijzigde playlists zijn altijd een top 90.
Sinds 2026-10-05 met `--station` (include) i.p.v. een lijst `--exclude-station`
voor alle andere zenders: een nieuwe zender hoeft dan niet aan elke playlist
te worden toegevoegd. Geverifieerd: dezelfde kandidaten als met de oude
exclude-lijsten.

## Openstaand: "Verbannen Nummers"-playlist (nog niet gebouwd, wacht op akkoord)
Idee: een Spotify-playlist "Verbannen Nummers" als zichtbare, handmatig te beheren
ban-lijst (i.p.v. of naast de lokale `blocklist`-tabel). Open vraag: is dit
één gedeelde/globale lijst voor alle zenders, of per zender? Zodra dat
akkoord is, bouwen: nummers uit main-playlists verwijderd (handmatig of via
resync gedetecteerd) → toegevoegd aan Verbannen Nummers; alles wat in Verbannen Nummers
staat (ook zelf toegevoegd) wordt bij elke sync genegeerd, maar blijft wel
gewoon in de scrape/database staan.

## Openstaand: disambiguatie tussen gelijknamige opnames (user story, nog niet gebouwd)
**Als gebruiker wil ik dat de juiste versie van een nummer gematcht wordt,
ook als er meerdere Spotify-opnames met identieke artiest+titel bestaan
(bv. akoestische vs. studioversie), zodat de playlist het nummer bevat dat
de radio daadwerkelijk speelde.**

Bevestigd probleem (2026-09-18, test met Blind Guardian - "Bright Eyes -
Remastered 2007", twee volledig verschillende opnames met identieke
titel-tekst): onze matcher heeft geen enkel tekstueel signaal om ze te
onderscheiden — hij kiest consistent (deterministisch per exacte query)
maar willekeurig (afhankelijk van Spotify's eigen zoekresultaat-ranking),
niet per se de opname die echt gedraaid is.

Onderzocht: Spotify's eigen `popularity`-veld is sinds de februari 2026 API-
wijzigingen niet meer beschikbaar voor Development Mode-apps (bevestigd,
zie `RECCOBEATS.md`/RS-006-omgeving). **ReccoBeats geeft wél een
`popularity`-score** (los van Spotify's beperking, getest en werkend) —
potentiële tie-breaker voor later, mocht dit in de praktijk echt een keer
misgaan. Bewust niet nu gebouwd: dit was een doelbewust geconstrueerd
testgeval, nooit (nog) opgedoken in de 80+ echte matches tot nu toe, en het
zou een extra ReccoBeats-call in de kern-matchingflow vereisen voor iets
dat mogelijk zelden voorkomt — en zelfs dan geen garantie geeft ("populair"
≠ "wat de radio speelde"). Oppakken zodra het echt een keer fout blijkt te
gaan in de praktijk.

## Opgelost (2026-09-21, via relisten.nl): NPO 3FM heeft geen tracklist-data op OnlineRadioBox
Getest (2026-09-19): OnlineRadioBox heeft voor `npo3fm` op **geen enkele**
van de 7 dagen tracklist-data ("Helaas gaf het radiostation geen playlist
op voor deze dag") — geen tijdelijk gat, de zender levert deze bron
kennelijk niets. Daarom (nog) niet toegevoegd aan `stations.py`.

Wél een bruikbaar spoor gevonden: `npo3fm.nl/gedraaid` heeft zelf een
"laatst gedraaid"-pagina met een ingebed JSON-blok (`__NEXT_DATA__` →
`props.pageProps.trackPlays`) met artiest, titel én exact tijdstip — werkt
betrouwbaar voor de **laatste ~12 nummers van vandaag**. De pagina claimt
17 pagina's (~200 nummers) en een `date`-parameter voor eerdere dagen te
ondersteunen, maar die worden **server-side genegeerd** (zowel de gewone
HTML-route als de lichte `_next/data/{buildId}/gedraaid.json`-route geven
altijd exact dezelfde "vandaag, pagina 1"-data terug, ongeacht `page=`/
`date=`-parameters) — de echte datum/pagina-navigatie gebeurt kennelijk via
een client-side JS-aangeroepen API die niet direct in de HTML/bundle-tekst
te vinden was. Verder uitzoeken zou dieper in de webpack-JS-bundel moeten
graven, of een headless browser vereisen.

Voor nu bewust laten zitten (op verzoek). Als dit ooit wordt opgepakt: een
simpele scraper voor de "laatste 12"-snapshot zou al werken, maar vereist
dan wél veel frequenter scrapen (elke paar uur, niet 1x per week) omdat er
geen enkele terugwerkende historie op te halen is — heel anders dan het
7-dagen-venster van OnlineRadioBox.
