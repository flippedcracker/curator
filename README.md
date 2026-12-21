# Curator

A web-based media manager, in the spirit of tinyMediaManager. Curator scans
your movie and TV folders and matches each title against TMDB. It writes
Kodi-style `.nfo` files and artwork next to your media, which Kodi, Jellyfin,
Emby, Plex's local-media agent and BackScore all read. It also finds TV intros
and serves those markers to other apps.

## What it does (first version)

- **Scan** the movie and TV folders. Category folders such as `movies-kids` or
  `shows-horror` appear as categories. Each title is marked with what it is
  missing: `.nfo`, poster, fanart, clear logo, season posters and episode `.nfo`s.
- **Match** against TMDB. Ids already in a folder name (`{tmdb-949}`,
  `[imdbid-tt0113277]`) or in an existing `.nfo` are used first. Otherwise
  Curator searches by title and year and accepts only clear winners. Anything
  in doubt is marked "Pick a match" and shows the candidates, and you can
  search TMDB by hand from the item's panel.
- **Catch broken files.** An image only counts if it really is one: empty
  files, files of zeros and text saved as `.jpg` are listed as broken. An
  episode `.nfo` that names another show or episode counts as broken too.
  "Write missing files" replaces broken files.
- **Write** the files listed below. Existing files are kept unless you choose
  "Replace all files". Each file is written to a temporary name first and then
  renamed, so a half-written file never appears.
- **Keep up with new downloads.** The library is rescanned every 6 hours
  (Settings), and opening a title re-reads its folder. With "Fill in missing
  files automatically" on, each scan writes the missing files of every title
  Curator can match with confidence, and finds intros for new episodes of
  shows that already have them. Titles that need a match picked wait for you,
  and gaps TMDB can't fill (say, no clear logo) aren't retried every scan.
  Turn off the Kodi metadata writers in Sonarr and Radarr so only one tool
  writes these files.
- **Episodes numbered differently.** Sonarr names files by TVDB's numbering,
  which sometimes differs from TMDB's (a two-part pilot counted as one episode,
  say). Before writing an episode's .nfo, Curator compares the title in the file
  name with TMDB's: if it names another TMDB episode, that one is used (the
  .nfo keeps the file's own numbers); if it matches none, nothing is written
  for that episode and the activity log says why. Files without a title in
  their name are matched by number.
- **Find intros** in TV episodes, using chapter markers or by comparing audio
  fingerprints across a season. This is BackScore's detector. Results are kept
  in `/data/markers.json` and served by the marker API.

| Item | Files |
|---|---|
| Movie in its own folder | `<file>.nfo`, `poster.jpg`, `fanart.jpg`, `clearlogo.png` |
| Movies sharing a folder | `<file>.nfo`, `<file>-poster.jpg`, `<file>-fanart.jpg`, `<file>-clearlogo.png` |
| Show folder | `tvshow.nfo`, `poster.jpg`, `fanart.jpg`, `clearlogo.png`, `season01-poster.jpg`…, `season-specials-poster.jpg` |
| Episode | `<file>.nfo`, `<file>-thumb.jpg` |

Posters and logos come in the metadata language first, then English. Fanart
comes textless first.

Not in this version: recap and credits markers, renaming files, editing
metadata by hand, and sending markers to Jellyfin.

## Markers in the .nfo files

Every intro Curator finds is also written into the episode's `.nfo`, inside
the (first) `<episodedetails>`. Only this block is added or changed; the rest
of the file stays as it was:

```xml
<curator>
  <intro start="0.0" end="31.3" source="detected"/>
</curator>
```

Other apps (BackScore) read the marker straight from the `.nfo`, without
talking to Curator, and Kodi and Jellyfin ignore the block. If another tool
rewrites an `.nfo` and drops the block, Curator's next library scan puts it
back. If Curator's own data is lost, markers found in `.nfo` files are taken
back in. Recap and credits markers will go in the same block.

## Marker API

BackScore and other apps can read markers with the key shown in Settings,
sent as an `X-Api-Key` header (or `?api_key=`). No sign-in is needed.

- `GET /api/markers?path=shows/Chucky/Season 01/Chucky - S01E01 - ….mkv`
  returns `{"intro": {"start": 31.2, "end": 92.4, "source": "detected"}, "recap": null, "credits": null, …}`
- `GET /api/markers/all` returns `{"markers": {"<path>": {"start", "end", "source"}, …}}`

Paths are relative to the TV folder. Mount the same host folder in both
apps (e.g. `/mnt/user/television`) so the paths match BackScore's.

**Jellyfin** has no supported way to import markers from outside. Its media
segments come from server plugins (segment providers), so Jellyfin support
needs a small provider plugin that reads this API. **Plex** can't import
markers at all and does its own intro detection.

## Running it

Unraid: use `unraid/curator.xml`. The Movies and TV folders are mounted
read-write. Set `PUID`/`PGID` (99/100 on Unraid) so new files get the usual
owner. Get a TMDB key at https://www.themoviedb.org/settings/api and either
set `TMDB_API_KEY` or enter it in Settings.

| Variable | Default | |
|---|---|---|
| `MOVIES_DIR` / `TV_DIR` | `/movies` / `/tv` | Library folders |
| `DATA_DIR` | `/data` | Settings, matches, markers, users. Back it up. |
| `CACHE_DIR` | `/cache` | Library index, TMDB responses, thumbnails. Safe to delete. |
| `TMDB_API_KEY` | | Used when no key is saved in Settings |
| `PUID` / `PGID` | | Owner of the files Curator writes |
| `AUTH_MODE` | `off` | `authelia` puts every page behind an Authelia sign-in |
| `AUTHELIA_URL`, `AUTHELIA_PORTAL_URL`, `APP_URL` | | Direct Authelia sign-in, as in BackScore |
| `AUTH_ALLOWED_GROUPS` | | Only these Authelia groups may sign in |

Turn sign-in on whenever Curator can be reached by anyone but you: it writes
into your library.

## Development

```sh
./scripts/dev.sh                         # sample library in .dev/, http://localhost:8080
TMDB_API_KEY=… ./scripts/dev.sh          # with TMDB lookups
.venv/bin/python tests/test_offline.py   # offline end-to-end test (stubbed TMDB)
```

To test on real titles, copy them from the server first. NFOs and artwork
come as they are, and videos become empty placeholders, so a show is a few
MB. Add `--with-video` when you need real videos (intro detection):

```sh
# scripts/server.env (not committed): SERVER=sdg TV_ROOT=/mnt/user/television MOVIES_ROOT=/mnt/user/Movies
./scripts/copy-from-server.sh "shows/Alias" "movies/Heat (1995)"
TMDB_API_KEY=… ./scripts/dev.sh real    # uses .dev/real/{movies,tv}
```

Delete `.dev/real` to start again from fresh copies.

Curator writes into the library folders, so in development point it at
copies, never at the real shares.

## Credits

<a href="https://www.themoviedb.org/"><img src="app/static/tmdb.svg" alt="TMDB" height="14"></a>

Metadata and artwork come from [The Movie Database (TMDB)](https://www.themoviedb.org/).
This product uses TMDB and the TMDB APIs but is not endorsed, certified, or otherwise approved by TMDB. Curator shows this notice and TMDB's logo at the bottom of every page and
under Settings → About, as [TMDB's API terms](https://www.themoviedb.org/api-terms-of-use)
require. TMDB's API is free for non-commercial use; commercial use needs an
agreement with TMDB. TMDB responses are cached for 7 days (the terms allow up to 6 months).

The Docker image includes [FFmpeg](https://ffmpeg.org/) and
[Chromaprint](https://acoustid.org/chromaprint) from Debian (LGPL/GPL; the
license texts are in the image under `/usr/share/doc`). Python libraries:
[FastAPI](https://github.com/fastapi/fastapi) (MIT),
[Uvicorn](https://github.com/encode/uvicorn) (BSD-3-Clause),
[Pillow](https://github.com/python-pillow/Pillow) (MIT-CMU),
[NumPy](https://github.com/numpy/numpy) (BSD-3-Clause).
