# TrackID-Server

A self-hosted replacement backend (`meta v0.8`) and Smali/APK patcher for the discontinued **Sony TrackID** Android client (`com.sonyericsson.trackid` v4.6.C.0.19, shut down in September 2017).

Tested on **Android 15 (API 35)** with `shazamio` over-the-air audio recognition.

NOTE: Added compatibility with versions 3.60.66, 3.81.24, 4.0.A.10.0, 4.3.B.2.4. To enable it, copy and replace the .py files from /oldversionssupport to main directory (replace trackid_server.py and patch_trackid_apk.py). All versions work and recognize properly, but 3.81.24 doesn't display cover art of currently scanned track.

## Disclaimer

The server code was created using AI (Gemini Hydrogen).
This project is an independent preservation and interoperability effort for a discontinued service. No proprietary Sony APK files, Gracenote binaries, or API keys are included. Use only with your own legally obtained APK backup. Some features require an acoustid account APP API KEY linked to MusicBrainz account.

## Features

- **Audio Recognition (`/meta/v0.8/recognize`)**
  - **ShazamIO (`--recognizer shazamio`)** — Recommended for live microphone clips (3.5s–6.5s).
  - **AudD (`--recognizer audd`)** — Cloud recognition via AudD API.
  - **AcoustID (`--recognizer acoustid`)** — Chromaprint (`fpcalc`) + MusicBrainz lookup.
  - Optional `--save-audio-dir` flag to archive incoming 44.1 kHz mono WAV scan clips.
- **Rich Flux UI Pages**
  - **Home / History (`/flux/home`)** — Combines the client's local history card with a server-backed **Recently Scanned** feed persisted in `trackid_db.json`.
  - **Discover (`/flux/discover`)** — Recommends other tracks by artists you've scanned (via MusicBrainz and your local library).
  - **Track Details (`/flux/track/{id}`)** — Hero cover art, artist, album, release year, genre, label, and clickable related tracks (opened after scanning or tapping a search result).
- **Live Map & Search**
  - **Live Map (`/music/tracks/live`)** — Populates global map pins with tracks, previews, and coordinates.
  - **Search (`/search`)** — Searches your local scanned/sample library with live MusicBrainz fallback.
- **Cover Art Proxy (`/assets/cover/{id}.png`)**
  - Fetches Cover Art Archive thumbnails with a configurable timeout (`--cover-timeout`, default `4.0s`) and negative caching so slow external requests don't hang the app.
  - Falls back to a generated `128x128` vinyl-disc PNG placeholder when artwork is unavailable.
- **APK Patcher (`patch_trackid_apk.py`)**
  - Replaces hardcoded `acr.sonymobile.com` / `meta/v0.8` endpoints.
  - Fixes the `"Microphone is used by another app"` false positive on modern Android (`AudioSource.isAudioSourceAvailable`).
  - Fixes empty country code crashes (`ConfigManager` / `CountryDetails` `"US"` fallback).
  - Redirects proprietary Gracenote SDK audio identification (`IdentificationThread` / `GracenoteQuery` / `GracenoteResponse`) to `POST <base_url>/recognize`.
  - Supports HTTP cleartext traffic (`--allow-cleartext`) and optional SSL pinning bypass (`--bypass-ssl-pinning`).

## Repository Contents

```text
trackid-revival/
├── trackid_server.py      # Replacement meta v0.8 HTTP backend
├── patch_trackid_apk.py   # Automated Smali & Manifest patcher for apktool-extracted APKs
├── PATCHING_GUIDE.md      # Detailed manual & CLI patching walkthrough
├── requirements.txt       # Optional Python dependency (shazamio)
├── LICENSE                # MIT License
└── README.md
```

## Quick Start

### 1. Start the Replacement Server

Python 3.9+ is required. The core server uses only the Python standard library; install `shazamio` if you want live microphone recognition:

```bash
pip install -r requirements.txt
```
For SEARCH tab and recommendations to work properly, you have to create APP API key (normal API key won't work, only APP API key) from acoustid and replace APIKEYHERE with it in the included .bat if running on Windows (--acoustid-key APIKEYHERE) and REQUIRED to link the acoustid account with MusicBrainz account.

Run the server (replace `192.168.0.71` with your machine's IP) OR USE THE run_server.bat on Windows:

```bash
python3 trackid_server.py \
  --host 0.0.0.0 \
  --port 8743 \
  --base-url http://192.168.0.71:8743/meta/v0.8/ \
  --recognizer shazamio \
  --save-audio-dir clips
```

### 2. Patch the TrackID APK

Requires [apktool](https://apktool.org/), plus `zipalign` and `apksigner` from the Android SDK Build-Tools OR uber_apk_signer jar file for signing.
Put the apk named trackid.apk in the same folder and use the provided patch.bat script on Windows, replace server address. This will generate an unsigned APK.

```bash
# 1. Decompile the original TrackID APK (v4.6.C.0.19)
apktool d TrackID.apk -o trackid_extracted

# 2. Preview patches (optional)
python3 patch_trackid_apk.py trackid_extracted \
  --url http://192.168.0.71:8743/meta/v0.8/ \
  --allow-cleartext \
  --bypass-ssl-pinning \
  --dry-run

# 3. Apply patches
python3 patch_trackid_apk.py trackid_extracted \
  --url http://192.168.0.71:8743/meta/v0.8/ \
  --allow-cleartext \
  --bypass-ssl-pinning

# 4. Rebuild, align, and sign
apktool b trackid_extracted -o TrackID_unsigned.apk
zipalign -p 4 TrackID_unsigned.apk TrackID_aligned.apk
apksigner sign --ks my-release-key.jks --out TrackID_patched.apk TrackID_aligned.apk

OR when using uber_apk_signer:
java -jar uber-apk-signer.jar --apks new_app.apk
```

Install the patched APK on your Android device (make sure your phone and server are on the same network, or expose the server over HTTPS with `--bypass-ssl-pinning`).


## Server CLI Options

| Flag | Default | Description |
| --- | --- | --- |
| `--host` | `0.0.0.0` | Bind address |
| `--port` | `8080` | Listen port |
| `--base-url` | `http://<host>:<port>/meta/v0.8/` | Public base URL advertised by discovery |
| `--recognizer` | `acoustid` | Audio backend: `shazamio`, `audd`, or `acoustid` |
| `--acoustid-key` | `$ACOUSTID_API_KEY` | AcoustID API key (required for recommendations and acoustid recognizer) |
| `--audd-key` | `""` | AudD API token (only when using `audd`) |
| `--no-mb-search` | `false` | Disable live MusicBrainz search/discover lookups |
| `--no-remote-covers` | `false` | Always serve the local vinyl placeholder cover |
| `--cover-timeout` | `4.0` | Remote cover-art fetch timeout in seconds |
| `--save-audio-dir` | `None` | Save incoming scan clips as `.wav` files in this folder |

## Patcher CLI Options

| Flag | Description |
| --- | --- |
| `--url URL` | Required replacement base URL ending with `/meta/v0.8/` |
| `--allow-cleartext` | Add `android:usesCleartextTraffic="true"` in `AndroidManifest.xml` (needed for `http://` on Android 9+) |
| `--bypass-ssl-pinning` | Disable `PinningCertTrustManager` in `TrackIdNetwork.smali` (needed for self-signed `https://`) |
| `--skip-mic-fix` | Skip patching `AudioSource.isAudioSourceAvailable()` |
| `--skip-country-fix` | Skip patching empty country code fallback |
| `--skip-recognize-fix` | Skip redirecting Gracenote audio recognition to `/recognize` |
| `--dry-run` | Preview file modifications without writing |

## Implemented API Endpoints

- `GET /meta/v0.8/` — Service discovery & HATEOAS links
- `POST /meta/v0.8/auth/token` — Client token issuance
- `GET /meta/v0.8/countries/{code}`, `GET /meta/v0.8/update`, `GET /meta/v0.8/config/sdk` — Client bootstrap & SDK config
- `POST /meta/v0.8/recognize` — PCM audio clip recognition (`shazamio` / `audd` / `acoustid`)
- `GET /meta/v0.8/flux/discovery`, `/flux/home`, `/flux/discover`, `/flux/templates`, `/flux/track/{id}`, `/flux/album/{id}` — Flux UI JSON feeds
- `GET /meta/v0.8/music/tracks/live`, `/music/tracks/trending`, `/music/tracks/now` — Live map & charts
- `GET /meta/v0.8/search` — Local + MusicBrainz track search
- `GET /meta/v0.8/assets/cover/{id}.png`, `/assets/preview/{id}.wav` — Proxied/placeholder cover art and audio previews

## NOT implemented features
- Playing sample audio tracks
- Spotify login
- "Archive" option in app menu
- "Live" map in 4.6.x shows wrong locations.
