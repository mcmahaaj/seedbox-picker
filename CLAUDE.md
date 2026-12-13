# Seedbox Picker: notes for Claude (read this instead of reading the whole code)

Flask app on the user's Plex PC (Windows): browse a seedbox over FTPS/SFTP, copy picked items into Plex library folders, search Prowlarr, track torrents, find missing episodes/movies, watch Plex.

## Layout (do NOT re-read everything; open only the file you need)
`seedbox_picker.py` is just a launcher. It runs `src/*.py` in the order listed in `files.txt`, all sharing ONE global namespace (as if one file). So no imports between src files, and a name defined in an earlier file is visible in later ones. Shared imports are at the top of `src/config.py`.

| File | What is in it |
|---|---|
| `src/config.py` | imports, APP_DIR, load_config, get_password (keyring), CFG/PASSWORD globals |
| `src/seedbox.py` | FTPSRemote / SFTPRemote, connect(), safe_remote |
| `src/copy_jobs.py` | copy jobs, download_file/tree, Plex library scan after copy, run_job |
| `src/routes_files.py` | Flask `app`, PIN check, /api/list, subfolders, find_show, plex_search, copy, jobs |
| `src/torrents.py` | add torrent, ruTorrent/qBittorrent/Deluge/Transmission clients, /api/torrents |
| `src/search.py` | Prowlarr search, seedbox target folders, auto_map_seedbox_dirs, send_torrent |
| `src/assets.py` | loads web/ files, `build_page`, routes for /, icons, manifest |
| `src/discover.py` | Discover/trending (Prowlarr browse) |
| `src/wantlist.py` | Letterboxd/IMDb/pasted list vs library, in-Plex index, /api/inplex, /api/wantlist |
| `src/have_index.py` | "have it" index and episode parsing (`_episodes_of`), /api/inplex |
| `src/missing_episodes.py` | Missing episodes (TVmaze) |
| `src/missing_movies.py` | Missing movies (Wikidata) |
| `src/autocopy.py` | /api/grab, auto-copy loop after a seedbox download finishes |
| `src/update.py` | self-update (downloads files in `files.txt` from main), /api/update/* |
| `src/background.py` | hidden background mode, autostart, restart_self |
| `src/settings.py` | /api/settings |
| `src/plexwatch.py` | Plex Media Server watchdog |
| `src/prowlarr_setup.py` | one-click Prowlarr install |
| `src/setup.py` | first-run setup wizard (separate Flask app `setup_app`, page `web/setup.html`) |
| `src/main.py` | `main()` startup |

Web page: `web/index.html` includes `web/css/*.css` and `web/js/*.js` via `@@include path` lines, in order. JS files are plain script text concatenated in one `<script>`: they share globals, no modules. JS map: 01 core/init, 02 discover+want list, 03 search results/columns, 04 Now bar/settings/update, 05 destination picker, 06 missing episodes, 07 missing movies, 08 file browser, 09 transfers/hub/jobs, 10 cats + `init()`. CSS: 01 layout, 02 missing dialogs, 03 panels/search/discover, 04 lists, 05 loader/Now bar. The page is built once at startup, so restart the app to see edits.

## Rules
- **Adding/renaming/removing any file under src/ or web/ means editing `files.txt`** (self-update only downloads what it lists). `python tools/check.py` verifies this and catches undefined names across src files. Run it before committing.
- **Version**: every change bumps `VERSION` (format `2026.12.11-NN`, next number after latest on main AND open PRs; several threads work concurrently, rebase and renumber). Commit titles end with `(v2026.12.11-NN)`; every message to Alex states the version.
- Merging to main only after Alex OKs. The app updates from main only when he clicks "Update available". Old installs that fetch an update fall back to `_fetch_missing_files()` in the launcher; keep `seedbox_picker.py` and `files.txt` at the repo root.
- Never touch the seedbox (read-only) or overwrite/delete Plex-side files. Never commit config.json, caches or `__pycache__`.

## Run / test
- Needs `pip install -r requirements.txt` (flask, waitress, keyring, paramiko, truststore, certifi). Real runs need a seedbox, so for checks: exec `seedbox_picker.py` into a dict (`__name__` not `__main__`), set `CFG = load_config()` with a throwaway config.json, and use `g["app"].test_client()`. To run for real, patch `get_password` and `connect` with fakes then call `main()`.
- Cloud sessions cannot reach Wikidata, so missing-movies queries can only be syntax-checked.
- Screenshots cost a lot of tokens: take one only when the change is visual, and crop it.
