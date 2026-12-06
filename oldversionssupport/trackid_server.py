#!/usr/bin/env python3
"""
Replacement backend server for Sony TrackID (4.6.x / meta v0.8 API) with AcoustID/MusicBrainz,
optional ShazamIO/AudD over-the-air recognizers, fast cover-art proxy with vinyl placeholder
fallback, and rich Flux UI pages (Home/History, Discover, Track details).

Requirements:
    - AcoustID mode (default): fpcalc (Chromaprint) on PATH + --acoustid-key
    - ShazamIO mode (--recognizer shazamio): `pip install shazamio` (best for short mic clips)
    - AudD mode (--recognizer audd --audd-key KEY): AudD API key (zero extra Python deps)

Usage:
    python3 trackid_server.py --host 0.0.0.0 --port 8743 --base-url http://192.168.0.71:8743/meta/v0.8/ --recognizer shazamio --save-audio-dir clips
"""

import argparse
import asyncio
import base64
import copy
import json
import math
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import wave
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DB_LOCK = threading.Lock()
DB_PATH = Path("trackid_db.json")
COVER_CACHE_LOCK = threading.Lock()
COVER_CACHE: Dict[str, Tuple[str, bytes, float]] = {}
ARTIST_DISCOVER_LOCK = threading.Lock()
ARTIST_DISCOVER_CACHE: Dict[str, Tuple[float, List[Dict[str, Any]]]] = {}

SAMPLE_TRACKS = [
    {
        "id": "track-001",
        "track": "Midnight City",
        "artist": "M83",
        "album": "Hurry Up, We're Dreaming",
        "genre": "Electronic",
        "label": "Naive",
        "releaseYear": "2011",
        "trackNum": 2,
        "identifiers": [
            {"provider": "spotify", "id": "1eyzqe2QqGZUmfcPZtrIyt", "type": "track", "label": "Spotify"},
            {"provider": "deezer", "id": "14306285", "type": "track", "label": "Deezer"},
        ],
        "links": [],
    },
    {
        "id": "track-002",
        "track": "Instant Crush",
        "artist": "Daft Punk feat. Julian Casablancas",
        "album": "Random Access Memories",
        "genre": "Synthpop",
        "label": "Columbia",
        "releaseYear": "2013",
        "trackNum": 5,
        "identifiers": [
            {"provider": "spotify", "id": "2cGxRwrMyEAp8dEbuZaVv6", "type": "track", "label": "Spotify"},
            {"provider": "deezer", "id": "67238735", "type": "track", "label": "Deezer"},
        ],
        "links": [],
    },
    {
        "id": "track-003",
        "track": "Take On Me",
        "artist": "a-ha",
        "album": "Hunting High and Low",
        "genre": "Synthpop",
        "label": "Warner Bros.",
        "releaseYear": "1985",
        "trackNum": 1,
        "identifiers": [
            {"provider": "spotify", "id": "2WfaOiMkCvy7F5fcp2zZ8L", "type": "track", "label": "Spotify"},
        ],
        "links": [],
    },
    {
        "id": "track-004",
        "track": "Starlight",
        "artist": "Muse",
        "album": "Black Holes and Revelations",
        "genre": "Alternative Rock",
        "label": "Warner Bros.",
        "releaseYear": "2006",
        "trackNum": 2,
        "identifiers": [
            {"provider": "spotify", "id": "3skn2lauGk7Dx6bVIt5DVj", "type": "track", "label": "Spotify"},
        ],
        "links": [],
    },
    {
        "id": "track-005",
        "track": "Levels",
        "artist": "Avicii",
        "album": "Levels",
        "genre": "Dance",
        "label": "Universal",
        "releaseYear": "2011",
        "trackNum": 1,
        "identifiers": [
            {"provider": "spotify", "id": "5UqCQaDshqbIk3pkhy4Pjg", "type": "track", "label": "Spotify"},
        ],
        "links": [],
    },
]

DYNAMIC_TRACKS: List[Dict[str, Any]] = []

LIVE_COUNTRIES: List[Tuple[str, str]] = [
    ("US", "United States"),
    ("GB", "United Kingdom"),
    ("SE", "Sweden"),
    ("DE", "Germany"),
    ("NO", "Norway"),
    ("ES", "Spain"),
    ("FR", "France"),
    ("JP", "Japan"),
    ("BR", "Brazil"),
    ("AU", "Australia"),
    ("CA", "Canada"),
    ("RU", "Russia"),
]

SAMPLE_ARTISTS = {
    "M83": {
        "id": "artist-001",
        "artist": "M83",
        "biography": "French electronic music project formed in Antibes in 1999 by Anthony Gonzalez.",
        "links": [],
    },
    "Daft Punk feat. Julian Casablancas": {
        "id": "artist-002",
        "artist": "Daft Punk",
        "biography": "French electronic music duo formed in 1993 in Paris by Guy-Manuel de Homem-Christo and Thomas Bangalter.",
        "links": [],
    },
    "a-ha": {
        "id": "artist-003",
        "artist": "a-ha",
        "biography": "Norwegian synth-pop band formed in Oslo in 1982.",
        "links": [],
    },
}

SAMPLE_ALBUMS = {
    "Hurry Up, We're Dreaming": {
        "id": "album-001",
        "album": "Hurry Up, We're Dreaming",
        "artist": "M83",
        "releaseYear": "2011",
        "tracks": [SAMPLE_TRACKS[0]],
        "links": [],
    },
    "Random Access Memories": {
        "id": "album-002",
        "album": "Random Access Memories",
        "artist": "Daft Punk",
        "releaseYear": "2013",
        "tracks": [SAMPLE_TRACKS[1]],
        "links": [],
    },
    "Hunting High and Low": {
        "id": "album-003",
        "album": "Hunting High and Low",
        "artist": "a-ha",
        "releaseYear": "1985",
        "tracks": [SAMPLE_TRACKS[2]],
        "links": [],
    },
}


def load_db() -> None:
    if DB_PATH.exists():
        try:
            data = json.loads(DB_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                DYNAMIC_TRACKS.clear()
                DYNAMIC_TRACKS.extend(data)
                print(f"[DB] Loaded {len(DYNAMIC_TRACKS)} track(s) from {DB_PATH}")
        except Exception as exc:
            print(f"[DB] Failed to load {DB_PATH}: {exc}")


def save_track_to_db(track: Dict[str, Any]) -> None:
    with DB_LOCK:
        existing = next((t for t in DYNAMIC_TRACKS if t.get("id") == track.get("id")), None)
        if existing and existing.get("scanned") and not track.get("scanned"):
            track = dict(track)
            track["scanned"] = True
            track["scannedAt"] = existing.get("scannedAt", int(time.time()))
        DYNAMIC_TRACKS[:] = [t for t in DYNAMIC_TRACKS if t.get("id") != track.get("id")]
        DYNAMIC_TRACKS.insert(0, track)
        del DYNAMIC_TRACKS[250:]
        try:
            DB_PATH.write_text(json.dumps(DYNAMIC_TRACKS, indent=2), encoding="utf-8")
        except Exception as exc:
            print(f"[DB] Failed to save {DB_PATH}: {exc}")


def all_tracks() -> List[Dict[str, Any]]:
    with DB_LOCK:
        seen = set()
        merged: List[Dict[str, Any]] = []
        for t in DYNAMIC_TRACKS + SAMPLE_TRACKS:
            tid = t.get("id")
            if tid not in seen:
                seen.add(tid)
                merged.append(t)
        return merged


def scanned_tracks() -> List[Dict[str, Any]]:
    with DB_LOCK:
        scanned = [t for t in DYNAMIC_TRACKS if t.get("scanned")]
        return scanned if scanned else list(DYNAMIC_TRACKS)


def find_fpcalc() -> Optional[str]:
    for candidate in ("fpcalc", "fpcalc.exe"):
        found = shutil.which(candidate)
        if found:
            return found
        local = Path(candidate)
        if local.is_file():
            return str(local.resolve())
    return None


def _lookup_acoustid(wav_target: str, acoustid_key: str) -> Dict[str, Any]:
    if not acoustid_key:
        print("[RECOGNIZE] No AcoustID API key configured (--acoustid-key or ACOUSTID_API_KEY).")
        return {"match": False, "error": "missing_acoustid_key"}

    fpcalc_bin = find_fpcalc()
    if not fpcalc_bin:
        print("[RECOGNIZE] fpcalc binary not found on PATH or current directory.")
        return {"match": False, "error": "missing_fpcalc"}

    proc = subprocess.run(
        [fpcalc_bin, "-json", wav_target],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if proc.returncode != 0:
        print(f"[RECOGNIZE] fpcalc failed: {proc.stderr.strip()}")
        return {"match": False, "error": "fpcalc_failed"}

    fp_info = json.loads(proc.stdout)
    duration = max(1, int(round(float(fp_info.get("duration", 0)))))
    fingerprint = fp_info.get("fingerprint", "")
    if not fingerprint:
        return {"match": False, "error": "empty_fingerprint"}

    form = urllib.parse.urlencode(
        {
            "client": acoustid_key,
            "duration": str(duration),
            "fingerprint": fingerprint,
            "meta": "recordings releasegroups releases compress",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        "https://api.acoustid.org/v2/lookup",
        data=form,
        headers={"User-Agent": "TrackID-Replacement/1.5"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[RECOGNIZE] AcoustID request failed: {exc}")
        return {"match": False, "error": str(exc)}

    results = data.get("results") or []
    best_recording = None
    best_score = -1.0
    for res in results:
        score = float(res.get("score", 0.0))
        recs = res.get("recordings") or []
        if recs and score > best_score:
            best_score = score
            best_recording = recs[0]

    if not best_recording:
        print(f"[RECOGNIZE] AcoustID returned no recording match (results={len(results)}).")
        return {"match": False}

    title = best_recording.get("title") or "Unknown Track"
    artists = [a.get("name", "") for a in (best_recording.get("artists") or []) if a.get("name")]
    artist = ", ".join(artists) if artists else "Unknown Artist"
    rgs = best_recording.get("releasegroups") or []
    album = rgs[0].get("title") if rgs and rgs[0].get("title") else title
    rg_id = rgs[0].get("id") if rgs else None
    rec_id = best_recording.get("id") or f"acoustid-{int(time.time())}"
    track_id = f"mb-{rec_id}"

    track_entry = {
        "id": track_id,
        "track": title,
        "artist": artist,
        "album": album,
        "genre": "Music",
        "label": "MusicBrainz / AcoustID",
        "releaseYear": "",
        "trackNum": 1,
        "identifiers": [],
        "coverUrl": f"https://coverartarchive.org/release-group/{rg_id}/front-250" if rg_id else "",
        "scanned": True,
        "scannedAt": int(time.time()),
        "links": [],
    }
    save_track_to_db(track_entry)
    print(f"[RECOGNIZE] AcoustID match ({best_score:.2f}): {artist} - {title} [{album}]")
    return {
        "match": True,
        "isMatch": True,
        "id": track_id,
        "track": title,
        "title": title,
        "artist": artist,
        "album": album,
        "albumArtist": artist,
        "score": best_score,
    }


def _lookup_shazamio(wav_target: str) -> Dict[str, Any]:
    try:
        from shazamio import Shazam  # type: ignore
    except ImportError:
        print("[RECOGNIZE] shazamio is not installed. Run: pip install shazamio")
        return {"match": False, "error": "missing_shazamio"}

    async def _run() -> Dict[str, Any]:
        shazam = Shazam()
        return await shazam.recognize(wav_target)

    try:
        data = asyncio.run(_run())
    except Exception as exc:
        print(f"[RECOGNIZE] ShazamIO failed: {exc}")
        return {"match": False, "error": str(exc)}

    track = (data or {}).get("track")
    if not track:
        print("[RECOGNIZE] ShazamIO returned no match.")
        return {"match": False}

    title = track.get("title") or "Unknown Track"
    artist = track.get("subtitle") or "Unknown Artist"
    album = title
    label = "Shazam"
    release_year = ""
    for section in track.get("sections") or []:
        for meta in section.get("metadata") or []:
            mtitle = meta.get("title")
            mtext = meta.get("text")
            if not mtext:
                continue
            if mtitle == "Album":
                album = mtext
            elif mtitle == "Label":
                label = mtext
            elif mtitle == "Released":
                release_year = mtext[:4]
    images = track.get("images") or {}
    cover_url = images.get("coverarthq") or images.get("coverart") or ""
    track_id = f"shazam-{track.get('key') or int(time.time())}"

    track_entry = {
        "id": track_id,
        "track": title,
        "artist": artist,
        "album": album,
        "genre": ((track.get("genres") or {}).get("primary")) or "Music",
        "label": label,
        "releaseYear": release_year,
        "trackNum": 1,
        "identifiers": [],
        "coverUrl": cover_url,
        "scanned": True,
        "scannedAt": int(time.time()),
        "links": [],
    }
    save_track_to_db(track_entry)
    print(f"[RECOGNIZE] ShazamIO match: {artist} - {title} [{album}]")
    return {
        "match": True,
        "isMatch": True,
        "id": track_id,
        "track": title,
        "title": title,
        "artist": artist,
        "album": album,
        "albumArtist": artist,
    }


def _lookup_audd(wav_target: str, audd_key: str) -> Dict[str, Any]:
    if not audd_key:
        print("[RECOGNIZE] No AudD API key configured (--audd-key or AUDD_API_KEY).")
        return {"match": False, "error": "missing_audd_key"}

    boundary = f"----TrackIDBoundary{uuid.uuid4().hex}"
    wav_bytes = Path(wav_target).read_bytes()
    parts = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"api_token\"\r\n\r\n{audd_key}\r\n".encode("utf-8"),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"return\"\r\n\r\nspotify\r\n".encode("utf-8"),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"clip.wav\"\r\nContent-Type: audio/wav\r\n\r\n".encode("utf-8"),
        wav_bytes,
        f"\r\n--{boundary}--\r\n".encode("utf-8"),
    ]
    body = b"".join(parts)
    req = urllib.request.Request(
        "https://api.audd.io/",
        data=body,
        headers={
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "User-Agent": "TrackID-Replacement/1.5",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        print(f"[RECOGNIZE] AudD request failed: {exc}")
        return {"match": False, "error": str(exc)}

    res = (data or {}).get("result")
    if not res:
        print("[RECOGNIZE] AudD returned no match.")
        return {"match": False}

    title = res.get("title") or "Unknown Track"
    artist = res.get("artist") or "Unknown Artist"
    album = res.get("album") or title
    spotify = res.get("spotify") or {}
    cover_images = ((spotify.get("album") or {}).get("images")) or []
    cover_url = cover_images[0].get("url") if cover_images else ""
    track_id = f"audd-{spotify.get('id') or int(time.time())}"

    track_entry = {
        "id": track_id,
        "track": title,
        "artist": artist,
        "album": album,
        "genre": "Music",
        "label": res.get("label") or "AudD",
        "releaseYear": (res.get("release_date") or "")[:4],
        "trackNum": 1,
        "identifiers": [],
        "coverUrl": cover_url,
        "scanned": True,
        "scannedAt": int(time.time()),
        "links": [],
    }
    save_track_to_db(track_entry)
    print(f"[RECOGNIZE] AudD match: {artist} - {title} [{album}]")
    return {
        "match": True,
        "isMatch": True,
        "id": track_id,
        "track": title,
        "title": title,
        "artist": artist,
        "album": album,
        "albumArtist": artist,
    }


def recognize_audio(
    pcm_payload: str,
    recognizer: str = "acoustid",
    acoustid_key: str = "",
    audd_key: str = "",
    save_audio_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    if not pcm_payload.startswith("PCM:"):
        return {"match": False, "error": "invalid_payload"}

    parts = pcm_payload.split(":", 2)
    if len(parts) != 3:
        return {"match": False, "error": "invalid_payload"}

    sample_rate = int(parts[1])
    try:
        b64_clean = re.sub(r"\s+", "", parts[2])
        b64_clean += "=" * (-len(b64_clean) % 4)
        pcm_bytes = base64.b64decode(b64_clean)
    except Exception as exc:
        return {"match": False, "error": f"invalid_base64: {exc}"}
    num_samples = len(pcm_bytes) // 2
    peak = 0
    if num_samples > 0:
        samples = struct.unpack(f"<{num_samples}h", pcm_bytes[: num_samples * 2])
        peak = max(abs(s) for s in samples)
    est_sec = num_samples / float(sample_rate) if sample_rate else 0.0

    saved_path: Optional[Path] = None
    tmp_path = None
    try:
        if save_audio_dir is not None:
            save_audio_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d_%H%M%S")
            ms = int((time.time() % 1) * 1000)
            saved_path = save_audio_dir / f"scan_{stamp}_{ms:03d}.wav"
            wav_target = str(saved_path)
        else:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                tmp_path = tf.name
            wav_target = tmp_path

        with wave.open(wav_target, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_bytes)

        if saved_path is not None:
            print(f"[RECOGNIZE] Saved clip: {saved_path} ({sample_rate} Hz, {est_sec:.2f}s, peak={peak}/32767)")
        else:
            print(f"[RECOGNIZE] Clip received ({sample_rate} Hz, {est_sec:.2f}s, peak={peak}/32767)")

        if recognizer == "shazamio":
            return _lookup_shazamio(wav_target)
        if recognizer == "audd":
            return _lookup_audd(wav_target, audd_key)
        return _lookup_acoustid(wav_target, acoustid_key)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def search_musicbrainz(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    url = "https://musicbrainz.org/ws/2/recording/?" + urllib.parse.urlencode(
        {"query": query, "fmt": "json", "limit": str(limit)}
    )
    req = urllib.request.Request(url, headers={"User-Agent": "TrackID-Replacement/1.5 (local)"})
    out: List[Dict[str, Any]] = []
    try:
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        for rec in data.get("recordings") or []:
            rec_id = rec.get("id")
            title = rec.get("title") or "Unknown Track"
            ac = rec.get("artist-credit") or []
            artist = "".join(
                (c.get("name") or (c.get("artist") or {}).get("name") or "") + (c.get("joinphrase") or "")
                for c in ac
            ).strip() or "Unknown Artist"
            releases = rec.get("releases") or []
            album = releases[0].get("title") if releases and releases[0].get("title") else title
            rg_id = ((releases[0].get("release-group") or {}).get("id")) if releases else None
            entry = {
                "id": f"mb-{rec_id}",
                "track": title,
                "artist": artist,
                "album": album,
                "genre": "Music",
                "label": "MusicBrainz",
                "releaseYear": (releases[0].get("date") or "")[:4] if releases else "",
                "trackNum": 1,
                "identifiers": [],
                "coverUrl": f"https://coverartarchive.org/release-group/{rg_id}/front-250" if rg_id else "",
                "links": [],
            }
            save_track_to_db(entry)
            out.append(entry)
    except Exception:
        pass
    return out


def discover_by_scanned_artists(enable_mb: bool = True) -> List[Dict[str, Any]]:
    scanned = scanned_tracks()
    if not scanned:
        return []
    seen_artists: List[str] = []
    scanned_titles = {(t.get("artist", "").lower(), t.get("track", "").lower()) for t in scanned}
    for t in scanned:
        art = (t.get("artist") or "").strip()
        if art and art not in seen_artists:
            seen_artists.append(art)
        if len(seen_artists) >= 3:
            break

    recs: List[Dict[str, Any]] = []
    seen_ids = set()
    now = time.time()
    for artist in seen_artists:
        if enable_mb:
            with ARTIST_DISCOVER_LOCK:
                cached = ARTIST_DISCOVER_CACHE.get(artist)
            if cached and (now - cached[0]) < 600:
                candidates = cached[1]
            else:
                candidates = search_musicbrainz(f'artist:"{artist}"', limit=4)
                with ARTIST_DISCOVER_LOCK:
                    ARTIST_DISCOVER_CACHE[artist] = (now, candidates)
        else:
            candidates = [t for t in all_tracks() if t.get("artist", "").lower() == artist.lower()]

        for c in candidates:
            key = (c.get("artist", "").lower(), c.get("track", "").lower())
            if key in scanned_titles or c["id"] in seen_ids:
                continue
            seen_ids.add(c["id"])
            recs.append(c)
    return recs[:10]


def make_vinyl_placeholder_png(size: int = 128, accent: Tuple[int, int, int] = (63, 81, 181)) -> bytes:
    """Builds a clean 128x128 vinyl-disc album art placeholder PNG using Python stdlib only."""
    cx = (size - 1) / 2.0
    cy = (size - 1) / 2.0
    r_outer = size * 0.44
    r_groove1 = size * 0.34
    r_groove2 = size * 0.26
    r_label = size * 0.17
    r_hole = size * 0.045

    rows = bytearray()
    for y in range(size):
        rows.append(0)
        dy = y - cy
        for x in range(size):
            dx = x - cx
            dist = math.hypot(dx, dy)
            if dist <= r_hole:
                r, g, b = 235, 238, 245
            elif dist <= r_label:
                r, g, b = accent
            elif dist <= r_outer:
                if abs(dist - r_groove1) < 1.1 or abs(dist - r_groove2) < 1.1:
                    r, g, b = 56, 62, 74
                else:
                    r, g, b = 28, 32, 40
            else:
                r, g, b = 38, 43, 54
            rows.extend((r, g, b))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b"")


def make_silent_wav(duration_ms: int = 500, sample_rate: int = 8000) -> bytes:
    num_samples = int(sample_rate * duration_ms / 1000)
    data_size = num_samples * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_size,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        sample_rate,
        sample_rate * 2,
        2,
        16,
        b"data",
        data_size,
    )
    return header + (b"\x00\x00" * num_samples)


COVER_COLORS: Dict[str, Tuple[int, int, int]] = {
    "track-001": (40, 53, 147),
    "track-002": (183, 28, 28),
    "track-003": (0, 105, 92),
    "track-004": (74, 20, 140),
    "track-005": (230, 81, 0),
}


def get_cover_bytes(tid: str, tracks: List[Dict[str, Any]], fetch_remote: bool = True, timeout_sec: float = 4.0) -> Tuple[str, bytes]:
    now = time.time()
    with COVER_CACHE_LOCK:
        cached = COVER_CACHE.get(tid)
        if cached is not None:
            ctype, data, expires_at = cached
            if expires_at == 0 or now < expires_at:
                return ctype, data

    track = next((t for t in tracks if t.get("id") == tid), None)
    cover_url = (track or {}).get("coverUrl") or ""
    if fetch_remote and cover_url.startswith(("http://", "https://")):
        try:
            req = urllib.request.Request(cover_url, headers={"User-Agent": "TrackID-Replacement/1.5"})
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                ctype = resp.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
                data = resp.read()
                if resp.status == 200 and data and ctype.startswith("image/"):
                    with COVER_CACHE_LOCK:
                        COVER_CACHE[tid] = (ctype, data, 0.0)
                    return ctype, data
        except Exception:
            pass

    rgb = COVER_COLORS.get(tid, ((hash(tid) & 0x7F) + 50, ((hash(tid) >> 8) & 0x7F) + 50, ((hash(tid) >> 16) & 0x7F) + 70))
    fallback = ("image/png", make_vinyl_placeholder_png(128, rgb))
    with COVER_CACHE_LOCK:
        # Negative-cache failed/missing covers briefly (30s) so slow networks can retry later.
        COVER_CACHE[tid] = (fallback[0], fallback[1], now + 30.0)
    return fallback


def enrich_track(track: Dict[str, Any], base_url: str) -> Dict[str, Any]:
    b = base_url.rstrip("/")
    t = copy.deepcopy(track)
    tid = t["id"]
    t["links"] = [
        {
            "rel": "image",
            "type": "image/png",
            "href": f"{b}/assets/cover/{urllib.parse.quote(tid, safe='')}.png",
            "dominantColor": "#283593",
        },
        {
            "rel": "preview",
            "type": "audio/wav",
            "provider": "spotify",
            "href": f"{b}/assets/preview/{urllib.parse.quote(tid, safe='')}.wav",
        },
    ]
    return t


def make_entrypoint(mime_type: str, href: str, methods: Optional[List[str]] = None, scopes: Optional[List[str]] = None) -> Dict[str, Any]:
    return {
        "type": mime_type,
        "description": mime_type,
        "methods": methods or ["GET"],
        "scopes": scopes or ["device"],
        "links": [{"rel": "api-entrypoint", "href": href, "type": mime_type}],
    }


def build_discovery(base_url: str) -> Dict[str, Any]:
    b = base_url.rstrip("/")
    return {
        "realms": [
            {
                "name": "meta",
                "authEndpoints": [
                    {
                        "type": "oauth2",
                        "description": "Local OAuth2 stub",
                        "methods": ["POST"],
                        "links": [{"rel": "oauth2", "href": f"{b}/auth/token"}],
                    }
                ],
                "entrypoints": [
                    make_entrypoint("application/com.sony.acr.update+json", f"{b}/update{{?platform,applicationVersionCode,country,lang}}"),
                    make_entrypoint("application/com.sonymobile.acr.config.sdk+json", f"{b}/config/sdk{{?country,lang}}"),
                    make_entrypoint("application/com.sonymobile.acr.countries+json", f"{b}/countries{{?lang,filter}}"),
                    make_entrypoint("application/com.sonymobile.acr.countries.country+json", f"{b}/countries/{{cc}}{{?lang}}"),
                    make_entrypoint("application/com.sonymobile.acr.flux.discovery+json", f"{b}/flux/discovery{{?platform,platformVersion,applicationId,applicationVersion,applicationVersionCode,model,manufacturer,country,seed,smallestWidth,simOperator,simOperatorName,networkOperator,networkOperatorName,cid,lang}}"),
                    make_entrypoint("application/com.sonymobile.acr.music.track+json", f"{b}/music/track/{{id}}{{?country,lang}}"),
                    make_entrypoint("application/com.sonymobile.acr.music.album+json", f"{b}/music/album/{{id}}{{?country,lang}}"),
                    make_entrypoint("application/com.sonymobile.acr.music.artist+json", f"{b}/music/artist/{{id}}{{?country,lang}}"),
                    make_entrypoint("application/com.sonymobile.acr.music.tracks.trending+json", f"{b}/music/tracks/trending{{?country,lang,limit,trendingOffset,uniqueAlbums,uniqueArtists,image}}"),
                    make_entrypoint("application/com.sonymobile.acr.music.tracks.live+json", f"{b}/music/tracks/live{{?country,lang,limit}}"),
                    make_entrypoint("application/com.sonymobile.acr.music.tracks.now+json", f"{b}/music/tracks/now{{?country,lang}}"),
                    make_entrypoint("application/com.sonymobile.acr.music.tracks.new+json", f"{b}/music/tracks/new{{?country,lang}}"),
                    make_entrypoint("application/com.sonymobile.acr.music.playlist.providers+json", f"{b}/music/playlists/providers{{?country,lang}}"),
                    make_entrypoint("application/com.sony.acr.search+json", f"{b}/search{{?q,limit,country,lang}}"),
                    make_entrypoint("application/com.sony.acr.user.profile+json", f"{b}/user/profile{{?uid,lang}}", methods=["GET", "POST", "DELETE"], scopes=["user"]),
                    make_entrypoint("application/com.sony.acr.user.activity+json", f"{b}/user/activity{{?uid,lang}}", methods=["GET", "POST", "DELETE"], scopes=["user"]),
                    make_entrypoint("application/com.sony.acr.activity-v1+json", f"{b}/activity{{?uid,lang}}", methods=["GET", "POST", "DELETE"], scopes=["user"]),
                ],
            }
        ]
    }


def build_flux_discovery(base_url: str) -> Dict[str, Any]:
    b = base_url.rstrip("/")
    return {
        "properties": {
            "country": "US",
            "lang": "en",
        },
        "entrypoints": [
            make_entrypoint("application/flux/com.sonymobile.flux.tabs+json", f"{b}/flux/tabs{{?country,lang}}"),
            make_entrypoint("application/flux/com.sonymobile.flux.home+json", f"{b}/flux/home{{?country,lang}}"),
            make_entrypoint("application/flux/com.sonymobile.flux.discover+json", f"{b}/flux/discover{{?country,lang}}"),
            make_entrypoint("application/flux/com.sonymobile.flux.track+json", f"{b}/flux/track/{{id}}{{?country,lang}}"),
            make_entrypoint("application/flux/com.sonymobile.flux.album+json", f"{b}/flux/album/{{id}}{{?country,lang}}"),
            make_entrypoint("application/flux/com.sonymobile.flux.artist+json", f"{b}/flux/artist/{{id}}{{?country,lang}}"),
            make_entrypoint("application/flux/com.sonymobile.flux.templates+json", f"{b}/flux/templates{{?country,lang}}"),
            make_entrypoint("application/flux/com.sonymobile.flux.closed+json", f"{b}/flux/closed{{?country,lang}}"),
            make_entrypoint("application/flux/com.sonymobile.flux.closed.more+json", f"{b}/flux/closed/more{{?country,lang}}"),
        ],
    }


def flux_track_item(track: Dict[str, Any], base_url: str, guid_prefix: str, index_label: str = "") -> Dict[str, Any]:
    b = base_url.rstrip("/")
    tid = track["id"]
    encoded_id = urllib.parse.quote(tid, safe="")
    cover_url = f"{b}/assets/cover/{encoded_id}.png"
    flux_url = f"{b}/flux/track/{encoded_id}?country=US&lang=en"
    artist = track.get("artist") or "Unknown Artist"
    album = track.get("album") or ""
    subtitle = f"{artist} — {album}" if album and album != track.get("track") else artist
    item: Dict[str, Any] = {
        "type": 1003,
        "typeName": "list-image-item",
        "guid": f"{guid_prefix}-{tid}",
        "colorScheme": "light",
        "image": {"url": cover_url},
        "title": {"text": track.get("track") or "Unknown Track"},
        "description": {"text": subtitle},
        "action": {
            "type": "view-music",
            "parameters": {
                "mimeType": "application/flux/com.sonymobile.flux.track+json",
                "uri": flux_url,
            },
        },
    }
    if index_label:
        item["label"] = {"text": index_label}
    return item


def build_flux_list_card(guid: str, heading: str, subheading: str, items: List[Dict[str, Any]]) -> Dict[str, Any]:
    header = {
        "type": 1001,
        "typeName": "header-item",
        "guid": f"{guid}-hdr",
        "colorScheme": "light",
        "title": {"text": heading},
        "description": {"text": subheading},
    }
    return {
        "type": 101,
        "typeName": "list-card",
        "guid": guid,
        "colorScheme": "light",
        "items": [header] + items,
    }


def build_flux_home_page(base_url: str) -> Dict[str, Any]:
    cards: List[Dict[str, Any]] = [
        {
            "type": 109,
            "typeName": "history-card",
            "guid": "home-native-history",
            "name": "history-top",
            "parameters": {"start": 0},
        }
    ]
    scans = scanned_tracks()
    if scans:
        items = [flux_track_item(t, base_url, "home-scan", f"#{i + 1}") for i, t in enumerate(scans[:12])]
        cards.append(build_flux_list_card("home-scanned-card", "Scanned History", "Tracks identified on this server", items))
    else:
        cards.append(
            {
                "type": 104,
                "typeName": "transparent-card",
                "guid": "home-empty",
                "name": "no-history",
                "colorScheme": "light",
                "items": [
                    {
                        "type": 1021,
                        "typeName": "centered-item",
                        "guid": "home-empty-title",
                        "colorScheme": "light",
                        "title": {"text": "No Scans Yet"},
                        "description": {"text": "Tap the TrackID button below to identify a song"},
                    }
                ],
            }
        )
    cards.append(
        {
            "type": 104,
            "typeName": "transparent-card",
            "guid": "home-bottom-pad",
            "items": [{"type": 1016, "typeName": "padding-item", "guid": "home-pad-item", "topDivider": False, "height": "145dp"}],
        }
    )
    return {
        "context": "Home",
        "title": {"text": "History", "behaviors": ["fixed"]},
        "colorScheme": "light",
        "cards": cards,
    }


def build_flux_discover_page(base_url: str, enable_mb_search: bool) -> Dict[str, Any]:
    cards: List[Dict[str, Any]] = []
    artist_recs = discover_by_scanned_artists(enable_mb=enable_mb_search)
    if artist_recs:
        rec_items = [flux_track_item(t, base_url, "disc-artist") for t in artist_recs]
        cards.append(build_flux_list_card("disc-artist-card", "More by Artists You Scanned", "From MusicBrainz", rec_items))

    library_items = [flux_track_item(t, base_url, "disc-lib", f"#{i + 1}") for i, t in enumerate(all_tracks()[:15])]
    cards.append(build_flux_list_card("disc-lib-card", "Trending & Library", "Tap any track for details", library_items))
    cards.append(
        {
            "type": 104,
            "typeName": "transparent-card",
            "guid": "disc-bottom-pad",
            "items": [{"type": 1016, "typeName": "padding-item", "guid": "disc-pad-item", "topDivider": False, "height": "145dp"}],
        }
    )
    return {
        "context": "Discover",
        "title": {"text": "Discover", "behaviors": ["fixed"]},
        "colorScheme": "light",
        "cards": cards,
    }


def build_flux_track_page(track: Dict[str, Any], base_url: str) -> Dict[str, Any]:
    b = base_url.rstrip("/")
    tid = track["id"]
    encoded_id = urllib.parse.quote(tid, safe="")
    cover_url = f"{b}/assets/cover/{encoded_id}.png"
    title = track.get("track") or "Unknown Track"
    artist = track.get("artist") or "Unknown Artist"
    album = track.get("album") or "Unknown Album"
    meta_parts = [p for p in (track.get("genre"), track.get("releaseYear"), track.get("label")) if p]
    meta_line = " · ".join(meta_parts) if meta_parts else "Identified via TrackID Server"

    hero_card = {
        "type": 101,
        "typeName": "list-card",
        "guid": f"track-hero-{tid}",
        "colorScheme": "light",
        "items": [
            {
                "type": 1015,
                "typeName": "hero-track-item",
                "guid": f"track-art-{tid}",
                "colorScheme": "light",
                "image": {"url": cover_url},
                "title": {"text": title},
                "description": {"text": artist},
                "label": {"text": album},
            },
            {
                "type": 1001,
                "typeName": "info-artist",
                "guid": f"track-artist-{tid}",
                "colorScheme": "light",
                "title": {"text": "Artist"},
                "description": {"text": artist},
            },
            {
                "type": 1001,
                "typeName": "info-album",
                "guid": f"track-album-{tid}",
                "colorScheme": "light",
                "title": {"text": "Album"},
                "description": {"text": album},
            },
            {
                "type": 1001,
                "typeName": "info-meta",
                "guid": f"track-meta-{tid}",
                "colorScheme": "light",
                "title": {"text": "Details"},
                "description": {"text": meta_line},
            },
        ],
    }

    cards: List[Dict[str, Any]] = [hero_card]
    others = [t for t in all_tracks() if t.get("id") != tid][:6]
    if others:
        other_items = [flux_track_item(t, base_url, f"rel-{tid}") for t in others]
        cards.append(build_flux_list_card(f"track-more-{tid}", "Related & Recent Tracks", "Tap to open", other_items))

    return {
        "context": "Track",
        "title": {"text": title, "behaviors": ["fixed"]},
        "colorScheme": "light",
        "cards": cards,
    }


def build_flux_page(context: str, title_text: str, subtitle_text: str, cards: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    return {
        "context": context,
        "title": {"text": title_text, "behaviors": ["fixed"]},
        "colorScheme": "light",
        "cards": cards
        or [
            {
                "type": 104,
                "typeName": "transparent-card",
                "guid": f"card-{context.lower()}-1",
                "name": f"{context.lower()}-banner",
                "colorScheme": "light",
                "items": [
                    {
                        "type": 1021,
                        "typeName": "centered-item",
                        "guid": f"item-{context.lower()}-title",
                        "colorScheme": "light",
                        "title": {"text": title_text},
                        "description": {"text": subtitle_text},
                    }
                ],
            }
        ],
    }


def build_country_details(code: str, name: str) -> Dict[str, Any]:
    return {
        "countryCode": code.upper(),
        "countryName": name,
        "enablers": {
            "auth": {"facebook": False, "googleOpenId": False},
            "playlists": {"filtr": False},
            "streaming": {"spotify": True, "deezer": True},
            "features": {
                "ads": False,
                "adsXperia": False,
                "auth": False,
                "filtrPlaylists": False,
                "geocoding": False,
                "musicAudioSearch": True,
                "musicDownload": False,
                "musicLyricsSearch": True,
                "musicNow": True,
                "musicRichNoMatchResult": True,
                "musicTextSearch": True,
                "musicTrending": True,
                "notificationTimeIntervalMs": 86400000,
                "notificationsEnable": False,
                "notificationsMaxRemoveInARow": 3,
                "sendLocationData": False,
                "tvAudioSearch": False,
                "tvTeleport": False,
            },
        },
        "musicProperties": {
            "defaultPreviewProvider": "spotify",
            "maxPendingSearches": 20,
        },
        "notificationProperties": {
            "notifyInactiveEnabled": False,
            "notifyInactiveMaxDismissedBeforeDisable": 3,
            "notifyInactiveTimeIntervalDays": 14,
        },
    }



COUNTRY_COORDS = {
    "US": (-95.7129, 37.0902),
    "GB": (-3.4360, 55.3781),
    "SE": (18.6435, 60.1282),
    "DE": (10.4515, 51.1657),
    "NO": (8.4689, 60.4720),
    "ES": (-3.7492, 40.4637),
    "FR": (2.2137, 46.2276),
    "JP": (138.2529, 36.2048),
    "BR": (-51.9253, -14.2350),
    "AU": (133.7751, -25.2744),
    "CA": (-106.3468, 56.1304),
    "RU": (105.3188, 61.5240),
}


def _xml_esc(val: Any) -> str:
    s = str(val if val is not None else "")
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def build_trackid3_atom_feed(
    title: str,
    tracks: List[Dict[str, Any]],
    base_url: str,
    include_location: bool = False,
) -> bytes:
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    exp_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    entries: List[str] = []
    for idx, t in enumerate(tracks):
        tid = _xml_esc(t.get("id") or f"track-{idx+1}")
        tname = _xml_esc(t.get("track") or "Unknown Track")
        artist = _xml_esc(t.get("artist") or "Unknown Artist")
        album = _xml_esc(t.get("album") or "")
        genre = _xml_esc(t.get("genre") or "Music")
        year = _xml_esc(t.get("releaseYear") or "")
        label = _xml_esc(t.get("label") or "")
        track_no = _xml_esc(t.get("trackNum") or 1)
        cover_url = _xml_esc(f"{base_url}/assets/cover/{urllib.parse.quote(str(t.get('id') or 'track-001'))}.png")
        cc = str(t.get("countryCode") or LIVE_COUNTRIES[idx % len(LIVE_COUNTRIES)][0]).upper()
        lon, lat = COUNTRY_COORDS.get(cc, (-95.7129, 37.0902))
        loc_xml = f'<location long="{lon}" lat="{lat}"/><country>{_xml_esc(cc)}</country>' if include_location else ""
        entries.append(
            f"<entry>"
            f"<title>{tname}</title>"
            f"<id>{tid}</id>"
            f"<category term=\"track\"/>"
            f"<content type=\"application/xml\">"
            f"<item id=\"{tid}\" timestamp=\"{now_iso}\">"
            f"<track id=\"{tid}\" genre=\"{genre}\" trackNo=\"{track_no}\" rating=\"0\" isrc=\"\" mbid=\"\" pnid=\"\" publicid=\"{tid}\">{tname}</track>"
            f"<artist id=\"artist-{tid}\">{artist}</artist>"
            f"<album id=\"album-{tid}\" year=\"{year}\" label=\"{label}\">{album}</album>"
            f"<coverart id=\"cover-{tid}\" size=\"large\" type=\"image/png\" href=\"{cover_url}\"/>"
            f"<rank>{idx + 1}</rank>"
            f"{loc_xml}"
            f"</item>"
            f"</content>"
            f"</entry>"
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" xmlns:age="http://purl.org/atompub/age/1.0">'
        f"<title>{_xml_esc(title)}</title>"
        f"<id>urn:trackid:{_xml_esc(title.lower().replace(' ', '-'))}</id>"
        "<author><name>TrackID</name><uri>http://localhost</uri></author>"
        f"<updated>{now_iso}</updated>"
        f"<age:expires>{exp_iso}</age:expires>"
        + "".join(entries)
        + "</feed>"
    )
    return xml.encode("utf-8")


def build_trackid3_match_xml(res: dict[str, Any], base_url: str) -> bytes:
    if not (res.get("match") or res.get("isMatch")):
        return b'<?xml version="1.0" encoding="UTF-8"?><nomatch provider="shazamio"/>'
    tid = _xml_esc(str(res.get("id") or "track-match"))
    title = _xml_esc(str(res.get("track") or res.get("title") or "Unknown Track"))
    artist = _xml_esc(str(res.get("artist") or "Unknown Artist"))
    album = _xml_esc(str(res.get("album") or ""))
    artist_id = _xml_esc(str(res.get("artistId") or f"artist-{tid}"))
    album_id = _xml_esc(str(res.get("albumId") or f"album-{tid}"))
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
    cover_url = _xml_esc(f"{base_url}/assets/cover/{urllib.parse.quote(str(res.get('id') or 'track-match'))}.png")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<match provider="shazamio" branding="TrackID Revival">'
        f'<item id="{tid}" timestamp="{ts}">'
        f'<track id="{tid}" publicid="{tid}">{title}</track>'
        f'<artist id="{artist_id}">{artist}</artist>'
        f'<album id="{album_id}" label="" year="">{album}</album>'
        f'<coverart id="{tid}" size="large" type="image/png" href="{cover_url}"/>'
        '</item>'
        '</match>'
    )
    return xml.encode("utf-8")


def _extract_pcm_from_trackid3_body(raw_body: bytes) -> Optional[str]:
    txt = raw_body.decode("utf-8", errors="ignore")
    m = re.search(r"PCM:\d+:[A-Za-z0-9+/=_-]+", txt)
    if m:
        return m.group(0)
    # TrackID 3.60 wraps fingerprint bytes in MIME base64 (76-char line wraps) inside <clip>...</clip>
    for b64_cand in re.findall(r"[A-Za-z0-9+/=\r\n]{16,}", txt):
        cleaned = re.sub(r"\s+", "", b64_cand)
        if len(cleaned) < 16:
            continue
        cleaned += "=" * (-len(cleaned) % 4)
        try:
            decoded = base64.b64decode(cleaned, validate=False).decode("utf-8", errors="ignore")
        except Exception:
            continue
        m2 = re.search(r"PCM:\d+:[A-Za-z0-9+/=_-]+", decoded)
        if m2:
            return m2.group(0)
    return None


class TrackIdHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TrackID-Replacement/1.5"
    override_base_url: Optional[str] = None
    recognizer: str = "acoustid"
    acoustid_key: str = ""
    audd_key: str = ""
    enable_mb_search: bool = True
    fetch_remote_covers: bool = True
    cover_timeout_sec: float = 4.0
    save_audio_dir: Optional[Path] = None

    def _base_url(self) -> str:
        if self.override_base_url:
            return self.override_base_url.rstrip("/")
        host = self.headers.get("Host") or f"127.0.0.1:{self.server.server_port}"
        return f"http://{host}/meta/v0.8"

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, indent=2).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _send_xml(self, status: int, body: bytes) -> None:
        self._send_bytes(status, "application/xml; charset=utf-8", body)

    def _handle_trackid3(self, path: str, raw_body: bytes = b"") -> bool:
        if not path.startswith("/trackid3"):
            return False
        base_url = self._base_url()
        tracks = all_tracks()
        if "/clientversion/" in path:
            self._send_xml(200, b'<?xml version="1.0" encoding="UTF-8"?><version/>')
            return True
        if "/hello/" in path:
            base_root = re.sub(r"/(?:meta/)?v\d+\.\d+/?$", "", base_url.rstrip("/"))
            musicinfo_href = _xml_esc(f"{base_root}/trackid3/mobile/musicinfo/3.0/")
            self._send_xml(
                200,
                f'<?xml version="1.0" encoding="UTF-8"?><authorized token="trackid-local-token" href="{musicinfo_href}"/>'.encode("utf-8"),
            )
            return True
        if "/live/" in path:
            live = [{**tracks[i % len(tracks)], "countryCode": code} for i, (code, _) in enumerate(LIVE_COUNTRIES)]
            self._send_xml(200, build_trackid3_atom_feed("Live", live, base_url, include_location=True))
            return True
        if "/countries/" in path:
            self._send_xml(200, build_trackid3_atom_feed("Charts", tracks, base_url))
            return True
        if "/tracks/history" in path:
            self._send_xml(200, build_trackid3_atom_feed("History", scanned_tracks() or tracks, base_url))
            return True
        if "/musicinfo/" in path:
            if raw_body:
                pcm_payload = _extract_pcm_from_trackid3_body(raw_body)
                if pcm_payload:
                    res = recognize_audio(
                        pcm_payload,
                        recognizer=self.recognizer,
                        acoustid_key=self.acoustid_key,
                        audd_key=self.audd_key,
                        save_audio_dir=self.save_audio_dir,
                    )
                    self._send_xml(200, build_trackid3_match_xml(res, base_url))
                    return True
            self._send_xml(200, b'<?xml version="1.0" encoding="UTF-8"?><nomatch provider="shazamio"/>')
            return True
        self._send_xml(200, build_trackid3_atom_feed("TrackID", [], base_url))
        return True

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(length) if length > 0 else b""

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path.startswith("/v0.7"):
            path = "/meta/v0.8" + path[len("/v0.7"):]
        if self._handle_trackid3(path):
            return
        qs = urllib.parse.parse_qs(parsed.query)
        base_url = self._base_url()

        # Root / Discovery
        if path in ("/", "/meta/v0.8"):
            return self._send_json(200, build_discovery(base_url))

        tracks = all_tracks()

        # Local cover art proxy (configurable timeout + vinyl placeholder PNG fallback) & audio preview stubs
        m = re.match(r"^/meta/v0\.8/assets/cover/([^/]+)\.png$", path)
        if m:
            tid = urllib.parse.unquote(m.group(1))
            ctype, data = get_cover_bytes(
                tid,
                tracks,
                fetch_remote=self.fetch_remote_covers,
                timeout_sec=self.cover_timeout_sec,
            )
            return self._send_bytes(200, ctype, data)

        m = re.match(r"^/meta/v0\.8/assets/preview/([^/]+)\.wav$", path)
        if m:
            return self._send_bytes(200, "audio/wav", make_silent_wav())

        # Update check (never return "displayClosed")
        if path == "/meta/v0.8/update":
            return self._send_json(200, {"action": None, "beta": False, "betaMessage": "", "usage": "ok"})

        # Audio SDK config
        if path == "/meta/v0.8/config/sdk":
            return self._send_json(
                200,
                {
                    "profileName": "default",
                    "properties": {
                        "audioBoostFactor": 1.0,
                        "audioTimeToDiscardFromSoundBufferMs": 200,
                        "maxTimeForGracenoteQueryMs": 15000,
                        "maxTimeForRecognitionLookupMs": 20000,
                        "minTimeToGetANoMatchResultMs": 6000,
                        "numberOfTriesThatMayContainNoMatchRetry": 1,
                        "preferredSampleRate": 44100,
                        "timeUntilInternetConsideredSlowMs": 5000,
                        "timeUntilResendQueryToGracenoteMs": 4000,
                    },
                },
            )

        # Countries
        if path == "/meta/v0.8/countries":
            return self._send_json(
                200,
                {"data": [{"countryCode": code, "countryName": name} for code, name in LIVE_COUNTRIES]},
            )

        m = re.match(r"^/meta/v0\.8/countries/([^/]+)$", path)
        if m:
            code = urllib.parse.unquote(m.group(1)).upper()
            return self._send_json(200, build_country_details(code, code))

        # Flux Discovery & Pages
        if path == "/meta/v0.8/flux/discovery":
            return self._send_json(200, build_flux_discovery(base_url))

        if path == "/meta/v0.8/flux/tabs":
            return self._send_json(200, {"tabs": ["home", "discover"]})

        if path == "/meta/v0.8/flux/home":
            return self._send_json(200, build_flux_home_page(base_url))

        if path == "/meta/v0.8/flux/discover":
            return self._send_json(200, build_flux_discover_page(base_url, self.enable_mb_search))

        if path == "/meta/v0.8/flux/templates":
            return self._send_json(200, {"templates": []})

        if path in ("/meta/v0.8/flux/closed", "/meta/v0.8/flux/closed/more"):
            return self._send_json(200, build_flux_page("Closed", "Service Active", "Replacement server is running"))

        enriched_tracks = [enrich_track(t, base_url) for t in tracks]

        m = re.match(r"^/meta/v0\.8/flux/(track|album|artist)/(.+)$", path)
        if m:
            kind, item_id = m.group(1), urllib.parse.unquote(m.group(2))
            matched = next((t for t in tracks if t["id"] == item_id), None)
            if kind == "track":
                return self._send_json(200, build_flux_track_page(matched or tracks[0], base_url))
            return self._send_json(200, build_flux_page(kind.capitalize(), f"{kind.capitalize()}: {item_id}", "Metadata served by TrackID replacement server"))

        # Music Track / Album / Artist
        m = re.match(r"^/meta/v0\.8/music/track/(.+)$", path)
        if m:
            tid = urllib.parse.unquote(m.group(1))
            track = next((t for t in enriched_tracks if t["id"] == tid), enriched_tracks[0])
            return self._send_json(200, track)

        m = re.match(r"^/meta/v0\.8/music/album/(.+)$", path)
        if m:
            aid = urllib.parse.unquote(m.group(1))
            album = next((a for a in SAMPLE_ALBUMS.values() if a["id"] == aid), list(SAMPLE_ALBUMS.values())[0])
            return self._send_json(200, album)

        m = re.match(r"^/meta/v0\.8/music/artist/(.+)$", path)
        if m:
            art_id = urllib.parse.unquote(m.group(1))
            artist = next((a for a in SAMPLE_ARTISTS.values() if a["id"] == art_id), list(SAMPLE_ARTISTS.values())[0])
            return self._send_json(200, artist)

        # Charts, Live, Now, New
        if path in ("/meta/v0.8/music/tracks/trending", "/meta/v0.8/music/tracks/now", "/meta/v0.8/music/tracks/new"):
            return self._send_json(200, {"data": enriched_tracks})

        if path == "/meta/v0.8/music/tracks/live":
            live_items = [
                {
                    "countryCode": code,
                    "countryName": name,
                    "track": enriched_tracks[idx % len(enriched_tracks)],
                }
                for idx, (code, name) in enumerate(LIVE_COUNTRIES)
            ]
            return self._send_json(200, {"data": live_items})

        if path == "/meta/v0.8/music/playlists/providers":
            return self._send_json(200, {"data": []})

        # Text Search Ping & Search
        if path == "/meta/v0.8/search/ping":
            return self._send_json(200, {"status": "ok"})

        if path == "/meta/v0.8/search":
            q = (qs.get("q") or [""])[0].strip()
            q_lower = q.lower()
            t0 = time.time()
            matched_tracks = [
                t for t in enriched_tracks
                if not q_lower or q_lower in t["track"].lower() or q_lower in t["artist"].lower() or q_lower in t["album"].lower()
            ]
            if self.enable_mb_search and len(q) >= 3 and len(matched_tracks) < 3:
                mb_results = search_musicbrainz(q)
                existing_ids = {t["id"] for t in matched_tracks}
                for mb_t in mb_results:
                    if mb_t["id"] not in existing_ids:
                        matched_tracks.append(enrich_track(mb_t, base_url))
                        existing_ids.add(mb_t["id"])

            matched_artists = [a for a in SAMPLE_ARTISTS.values() if not q_lower or q_lower in a["artist"].lower()]
            matched_albums = [a for a in SAMPLE_ALBUMS.values() if not q_lower or q_lower in a["album"].lower() or q_lower in a["artist"].lower()]
            elapsed = int((time.time() - t0) * 1000)
            return self._send_json(
                200,
                {
                    "searchTerm": q,
                    "tracks": matched_tracks,
                    "artists": matched_artists,
                    "albums": matched_albums,
                    "info": {"totalTimeMs": elapsed},
                    "networkTimMs": elapsed,
                },
            )

        # User stubs
        if path in ("/meta/v0.8/user/profile", "/meta/v0.8/user/activity", "/meta/v0.8/activity"):
            return self._send_json(200, {"id": "local-user", "data": []})

        self._send_json(404, {"error": "Not found", "path": path})

    def do_POST(self) -> None:
        raw_body = self._read_body()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path.startswith("/v0.7"):
            path = "/meta/v0.8" + path[len("/v0.7"):]
        if self._handle_trackid3(path, raw_body):
            return

        if path.startswith("/meta/v0.8/assets/"):
            return self.do_GET()

        if path == "/meta/v0.8/recognize":
            payload = raw_body.decode("utf-8", errors="ignore")
            result = recognize_audio(
                payload,
                recognizer=self.recognizer,
                acoustid_key=self.acoustid_key,
                audd_key=self.audd_key,
                save_audio_dir=self.save_audio_dir,
            )
            return self._send_json(200, result)

        if path == "/meta/v0.8/auth/token":
            return self._send_json(
                200,
                {
                    "access_token": "local-dev-token",
                    "expires_in": "86400",
                    "refresh_token": "local-refresh-token",
                    "scope": "device user",
                    "token_type": "Bearer",
                    "user_id": "local-user",
                },
            )
        if path in ("/meta/v0.8/user/profile", "/meta/v0.8/user/activity", "/meta/v0.8/activity"):
            return self._send_json(200, {"status": "ok"})
        self._send_json(404, {"error": "Not found", "path": path})

    def do_DELETE(self) -> None:
        self._read_body()
        self._send_json(200, {"status": "deleted"})


def main() -> None:
    parser = argparse.ArgumentParser(description="Sony TrackID replacement backend server (meta v0.8)")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8080, help="Listen port (default: 8080)")
    parser.add_argument("--base-url", default=None, help="Explicit public base URL (e.g. http://192.168.1.50:8080/meta/v0.8/)")
    parser.add_argument("--recognizer", choices=["acoustid", "shazamio", "audd"], default="acoustid", help="Audio recognition backend (default: acoustid)")
    parser.add_argument("--acoustid-key", default=os.environ.get("ACOUSTID_API_KEY", ""), help="AcoustID API key (or set ACOUSTID_API_KEY)")
    parser.add_argument("--audd-key", default=os.environ.get("AUDD_API_KEY", ""), help="AudD API key (for --recognizer audd)")
    parser.add_argument("--no-mb-search", action="store_true", help="Disable live MusicBrainz search fallback on /search and /discover")
    parser.add_argument("--no-remote-covers", action="store_true", help="Always serve local vinyl placeholder covers")
    parser.add_argument("--cover-timeout", type=float, default=4.0, help="Remote cover fetch timeout in seconds (default: 4.0)")
    parser.add_argument("--save-audio-dir", default=None, help="Directory to save incoming scan WAV clips")
    args = parser.parse_args()

    load_db()
    TrackIdHandler.override_base_url = args.base_url
    TrackIdHandler.recognizer = args.recognizer
    TrackIdHandler.acoustid_key = args.acoustid_key
    TrackIdHandler.audd_key = args.audd_key
    TrackIdHandler.enable_mb_search = not args.no_mb_search
    TrackIdHandler.fetch_remote_covers = not args.no_remote_covers
    TrackIdHandler.cover_timeout_sec = args.cover_timeout
    TrackIdHandler.save_audio_dir = Path(args.save_audio_dir) if args.save_audio_dir else None

    if args.recognizer == "acoustid":
        if not args.acoustid_key:
            print("[WARN] No --acoustid-key provided; /recognize will return no-match until configured.")
        if not find_fpcalc():
            print("[WARN] fpcalc not found on PATH; install Chromaprint fpcalc for AcoustID.")
    elif args.recognizer == "audd" and not args.audd_key:
        print("[WARN] No --audd-key provided; /recognize will return no-match until configured.")

    server = ThreadingHTTPServer((args.host, args.port), TrackIdHandler)
    print(f"TrackID replacement server listening on http://{args.host}:{args.port}/meta/v0.8/ (recognizer={args.recognizer})")
    if args.base_url:
        print(f"Advertising discovery base URL: {args.base_url}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
        server.server_close()


if __name__ == "__main__":
    main()