#!/usr/bin/env python3
"""Small DJ control surface for the current YouTube Music + DJM setup."""

from __future__ import annotations

import argparse
import difflib
import html
import json
import math
import os
import re
import signal
import subprocess
import sys
import time
import statistics
import urllib.parse
import urllib.request
import urllib.error
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from chrome_audio_split import (  # noqa: E402
    ChromeCDP,
    analyze_media_script,
    choose_track_script,
    page_status_script,
    persistent_audio_control_script,
    playlist_tracks_script,
    queue_lock_script,
    select_music_pages,
    set_rate_script,
    set_sink_script,
    set_volume_script,
    transport_script,
    command_crossfade,
    command_staged_mix,
)


PORT = 9333
DIRECT_LABEL = "DJM-900nexus"
DIRECT_RELAY_LABEL = "BlackHole 16ch"
ROUTED_LABEL = "BlackHole 2ch"
ROUTER_PIDFILE = Path("/tmp/dj_tools_routed.pid")
ROUTER_LOG = Path("/tmp/dj_tools_routed.log")
ROUTER_CONTROL = Path("/tmp/dj_tools_routed_control.json")
DIRECT_ROUTER_PIDFILE = Path("/tmp/dj_tools_direct.pid")
DIRECT_ROUTER_LOG = Path("/tmp/dj_tools_direct.log")
DIRECT_ROUTER_CONTROL = Path("/tmp/dj_tools_direct_control.json")
DEFAULT_INDEX_PATH = Path("artifacts/dj/house_playlist_index.json")
TRANSITION_DIR = Path("artifacts/dj")
STEM_CACHE_DIR = Path("artifacts/dj/stems")
STEM_RENDER_DIR = Path("artifacts/dj/stem_renders")
YT_DLP_BIN = os.environ.get("YT_DLP_BIN", "yt-dlp")
STEM_PREVIEW_SECONDS = 48.0
STRUCTURE_ANALYSIS_VERSION = 2
SEMITONES = {
    "C": 0,
    "B#": 0,
    "C#": 1,
    "DB": 1,
    "D": 2,
    "D#": 3,
    "EB": 3,
    "E": 4,
    "FB": 4,
    "F": 5,
    "E#": 5,
    "F#": 6,
    "GB": 6,
    "G": 7,
    "G#": 8,
    "AB": 8,
    "A": 9,
    "A#": 10,
    "BB": 10,
    "B": 11,
    "CB": 11,
}


def page_status(cdp: ChromeCDP, page) -> dict[str, object]:
    status = cdp.eval(page, page_status_script())
    if not isinstance(status, dict):
        raise SystemExit("Unexpected page status payload")
    return status


def classify_page(status: dict[str, object]) -> str | None:
    desired = status.get("desired")
    if not isinstance(desired, dict):
        return None
    label = str(desired.get("label", ""))
    if DIRECT_LABEL.lower() in label.lower() or DIRECT_RELAY_LABEL.lower() in label.lower():
        return "direct"
    if ROUTED_LABEL.lower() in label.lower():
        return "routed"
    return None


def resolve_roles(port: int = PORT) -> dict[str, tuple[object, dict[str, object]]]:
    cdp = ChromeCDP(port)
    roles: dict[str, tuple[object, dict[str, object]]] = {}
    for page in select_music_pages(cdp):
        status = page_status(cdp, page)
        role = classify_page(status)
        if role:
            roles[role] = (page, status)
    return roles


def queue_looks_locked(status: dict[str, object] | None) -> bool:
    if not isinstance(status, dict):
        return False
    repeat_label = str(status.get("repeatLabel") or "")
    shuffle_label = str(status.get("shuffleLabel") or "")
    return bool(re.search(r"repeat off", repeat_label, re.I)) and bool(re.search(r"shuffle$", shuffle_label, re.I))


def ensure_queue_locked(
    role: str,
    *,
    port: int = PORT,
    cdp: ChromeCDP | None = None,
    roles: dict[str, tuple[object, dict[str, object]]] | None = None,
) -> dict[str, object]:
    if roles is None:
        roles = resolve_roles(port)
    if role not in roles:
        raise SystemExit(f"Role not found: {role}")
    page, status = roles[role]
    local_cdp = cdp or ChromeCDP(port)
    if queue_looks_locked(status):
        return {"role": role, "lock": {"ok": True, "skipped": True}, "status": status}
    result = local_cdp.eval(page, queue_lock_script(repeat_off=True, shuffle_off=True))
    return {"role": role, "lock": result, "status": page_status(local_cdp, page)}


def media_clock_seconds(status: dict[str, object] | None) -> float | None:
    if not isinstance(status, dict):
        return None
    values = status.get("currentTime")
    if not isinstance(values, list) or not values:
        return None
    raw = values[0]
    if not isinstance(raw, (int, float)):
        return None
    return float(raw)


def wait_for_role_progress(
    role: str,
    *,
    port: int = PORT,
    timeout: float = 4.0,
    min_progress: float = 0.18,
    interval: float = 0.12,
    min_duration: float = 5.0,
) -> dict[str, object]:
    cdp = ChromeCDP(port)
    roles = resolve_roles(port)
    if role not in roles:
        raise SystemExit(f"Role not found: {role}")
    page, initial_status = roles[role]
    start_status = initial_status
    start_time = media_clock_seconds(start_status)
    started_at = time.monotonic()
    last_status = start_status
    while time.monotonic() - started_at <= timeout:
        status = page_status(cdp, page)
        last_status = status
        paused = status.get("paused") if isinstance(status, dict) else None
        duration = status.get("duration") if isinstance(status, dict) else None
        media_count = status.get("mediaCount") if isinstance(status, dict) else 0
        current_time = media_clock_seconds(status)
        duration_value = None
        if isinstance(duration, list) and duration and isinstance(duration[0], (int, float)):
            duration_value = float(duration[0])
        if (
            media_count
            and duration_value is not None
            and duration_value >= min_duration
            and isinstance(paused, list)
            and paused
            and paused[0] is False
            and current_time is not None
            and start_time is not None
            and (current_time - start_time) >= min_progress
        ):
            return {
                "ok": True,
                "role": role,
                "waited_seconds": round(time.monotonic() - started_at, 3),
                "status": status,
            }
        time.sleep(interval)
    return {
        "ok": False,
        "role": role,
        "waited_seconds": round(time.monotonic() - started_at, 3),
        "status": last_status,
        "error": "media-did-not-advance",
    }


def ensure_role_playing(
    role: str,
    *,
    port: int = PORT,
    timeout: float = 4.0,
) -> dict[str, object]:
    cdp = ChromeCDP(port)
    page, status = role_page_and_status(role, port=port)
    paused = status.get("paused") if isinstance(status, dict) else None
    transport = None
    if isinstance(paused, list) and paused and paused[0] is True:
        transport = cdp.eval(page, transport_script(action="play"))
        time.sleep(0.15)
    readiness = wait_for_role_progress(role, port=port, timeout=timeout)
    return {
        "role": role,
        "transport": transport,
        "readiness": readiness,
    }


def expected_sink_label(role: str) -> str:
    if role == "direct":
        return DIRECT_RELAY_LABEL if router_running(read_router_pid(DIRECT_ROUTER_PIDFILE)) else DIRECT_LABEL
    if role == "routed":
        return ROUTED_LABEL
    raise SystemExit(f"Unsupported role: {role}")


def reapply_role_controls(
    role: str,
    *,
    volume: float | None = None,
    playback_rate: float | None = None,
    muted: bool | None = None,
    port: int = PORT,
) -> dict[str, object]:
    cdp = ChromeCDP(port)
    roles = resolve_roles(port)
    if role not in roles:
        raise SystemExit(f"Role not found: {role}")
    page, status = roles[role]
    sink_label = expected_sink_label(role)
    desired = status.get("desired") if isinstance(status, dict) else None
    desired_label = str(desired.get("label", "")) if isinstance(desired, dict) else ""
    desired_sink_id = str(desired.get("sinkId", "")) if isinstance(desired, dict) else ""
    sink_ids = [str(value) for value in status.get("sinkIds", []) if value] if isinstance(status, dict) else []
    sink_matches = (
        sink_label.lower() in desired_label.lower()
        and bool(desired_sink_id)
        and bool(sink_ids)
        and all(value == desired_sink_id for value in sink_ids)
    )
    if not sink_matches:
        cdp.eval(page, set_sink_script(sink_label, play=False))
    if playback_rate is not None or volume is not None:
        cdp.eval(
            page,
            persistent_audio_control_script(
                rate=playback_rate,
                volume=volume,
                muted=muted if muted is not None else (False if volume is not None else None),
            ),
        )
    return page_status(cdp, page)


def lock_role_queue(role: str, *, port: int = PORT) -> dict[str, object]:
    return ensure_queue_locked(role, port=port)


def set_role_volume(role: str, volume: float, port: int = PORT, muted: bool | None = False) -> dict[str, object]:
    cdp = ChromeCDP(port)
    roles = resolve_roles(port)
    if role not in roles:
        raise SystemExit(f"Role not found: {role}")
    page, _ = roles[role]
    result = cdp.eval(page, set_volume_script(volume, muted=muted))
    status = page_status(cdp, page)
    return {"role": role, "result": result, "status": status}


def park_role_silent(role: str, *, port: int = PORT, playback_rate: float | None = None) -> dict[str, object]:
    return reapply_role_controls(role, volume=0.0, playback_rate=playback_rate, muted=True, port=port)


def role_page_and_status(role: str, port: int = PORT):
    roles = resolve_roles(port)
    if role not in roles:
        raise SystemExit(f"Role not found: {role}")
    return roles[role]


def command_status(args: argparse.Namespace) -> None:
    roles = resolve_roles(args.port)
    rendered = {}
    for role, (_page, status) in roles.items():
        rendered[role] = status
    print(json.dumps(rendered, indent=2))


def command_hot(args: argparse.Namespace) -> None:
    cold_role = "routed" if args.role == "direct" else "direct"
    result = [
        set_role_volume(args.role, 1.0, port=args.port, muted=False),
        park_role_silent(cold_role, port=args.port),
    ]
    print(json.dumps(result, indent=2))


def command_lock_queue(args: argparse.Namespace) -> None:
    print(json.dumps(lock_role_queue(args.role, port=args.port), indent=2))


def command_playlist(args: argparse.Namespace) -> None:
    cdp = ChromeCDP(args.port)
    page, status = role_page_and_status(args.role, port=args.port)
    tracks = cdp.eval(page, playlist_tracks_script())
    print(json.dumps({"role": args.role, "status": status, "playlist": tracks}, indent=2))


def choose_role_track(
    role: str,
    *,
    title: str | None = None,
    index: int | None = None,
    settle_seconds: float = 1.5,
    port: int = PORT,
) -> dict[str, object]:
    if (title is None) == (index is None):
        raise SystemExit("Provide exactly one of --title or --index")
    cdp = ChromeCDP(port)
    roles = resolve_roles(port)
    if role not in roles:
        raise SystemExit(f"Role not found: {role}")
    page, status = roles[role]
    ensure_queue_locked(role, port=port, cdp=cdp, roles=roles)
    result = cdp.eval(page, choose_track_script(title_substring=title, index=index))
    time.sleep(settle_seconds)
    current_volume = None
    current_rate = None
    volumes = status.get("volume") if isinstance(status, dict) else None
    rates = status.get("playbackRate") if isinstance(status, dict) else None
    if volumes:
        current_volume = float(volumes[0])
    if rates:
        current_rate = float(rates[0])
    if current_volume is not None and current_volume <= 1e-3:
        reapply_role_controls(
            role,
            volume=0.0,
            playback_rate=current_rate,
            muted=True,
            port=port,
        )
    ready = ensure_role_playing(role, port=port, timeout=max(2.0, settle_seconds + 1.5))
    post = reapply_role_controls(role, volume=current_volume, playback_rate=current_rate, port=port)
    if current_volume is not None and current_volume <= 1e-3:
        post = reapply_role_controls(role, volume=0.0, playback_rate=current_rate, muted=True, port=port)
    return {"role": role, "choose": result, "ready": ready, "status": post}


def command_choose(args: argparse.Namespace) -> None:
    print(json.dumps(choose_role_track(args.role, title=args.title, index=args.index, settle_seconds=args.settle_seconds, port=args.port), indent=2))


def command_transport(args: argparse.Namespace) -> None:
    if args.action.startswith("seek") and args.seconds is None:
        raise SystemExit("--seconds is required for seek-abs and seek-rel")
    cdp = ChromeCDP(args.port)
    page, _status = role_page_and_status(args.role, port=args.port)
    if args.action in {"next", "prev"}:
        cdp.eval(page, queue_lock_script(repeat_off=True, shuffle_off=True))
    result = cdp.eval(page, transport_script(action=args.action, seconds=args.seconds))
    time.sleep(args.settle_seconds)
    post = reapply_role_controls(args.role, port=args.port)
    print(json.dumps({"role": args.role, "transport": result, "status": post}, indent=2))


def playlist_tracks_for_role(role: str, port: int = PORT) -> tuple[list[dict[str, object]], dict[str, object]]:
    cdp = ChromeCDP(port)
    page, status = role_page_and_status(role, port=port)
    payload = cdp.eval(page, playlist_tracks_script())
    tracks = payload.get("tracks") if isinstance(payload, dict) else None
    if not isinstance(tracks, list):
        raise SystemExit("Could not read playlist tracks from the current role")
    normalized = [track for track in tracks if isinstance(track, dict)]
    return normalized, status


def primary_artist(track: dict[str, object]) -> str:
    subtitle = str(track.get("subtitle") or "").strip()
    if not subtitle:
        return ""
    return subtitle.split(" • ", 1)[0].strip()


def slugify(value: str) -> str:
    text = simplify_for_match(value)
    text = re.sub(r"[^a-z0-9]+", "-", text)
    return text.strip("-") or "track"


def video_id_from_url(url: str | None) -> str | None:
    if not url:
        return None
    parsed = urllib.parse.urlparse(url)
    query = urllib.parse.parse_qs(parsed.query)
    values = query.get("v")
    if values and values[0]:
        return values[0]
    return None


def stem_track_key(record: dict[str, object]) -> str:
    video_id = video_id_from_url(str(record.get("url") or ""))
    if video_id:
        return video_id
    artist = primary_artist(record)
    title = str(record.get("title") or "track")
    return slugify(f"{artist}-{title}")


def stem_track_dir(record: dict[str, object]) -> Path:
    return STEM_CACHE_DIR / stem_track_key(record)


def stem_source_path(record: dict[str, object]) -> Path:
    return stem_track_dir(record) / "source.wav"


def stem_metadata_path(record: dict[str, object]) -> Path:
    return stem_track_dir(record) / "stem_analysis.json"


def stem_preview_path(record: dict[str, object]) -> Path:
    return stem_track_dir(record) / "source_preview.wav"


def stem_output_dir(record: dict[str, object]) -> Path:
    return stem_track_dir(record) / "preview_demucs" / "htdemucs" / stem_preview_path(record).stem


def stem_paths(record: dict[str, object]) -> dict[str, Path]:
    root = stem_output_dir(record)
    return {
        "vocals": root / "vocals.wav",
        "drums": root / "drums.wav",
        "bass": root / "bass.wav",
        "other": root / "other.wav",
    }


def match_index_record(payload: dict[str, object], track: dict[str, object]) -> dict[str, object] | None:
    records = payload.get("records")
    if not isinstance(records, list):
        return None
    target_url = str(track.get("url") or "")
    target_title = normalize_title(str(track.get("title") or ""))
    target_artist = normalize_title(primary_artist(track))
    best: tuple[float, dict[str, object]] | None = None
    for candidate in records:
        if not isinstance(candidate, dict):
            continue
        if target_url and str(candidate.get("url") or "") == target_url:
            return candidate
        score = title_match_score(target_title, str(candidate.get("title") or ""))
        if target_artist:
            score = 0.8 * score + 0.2 * artist_match_score(target_artist, str(candidate.get("primary_artist") or ""))
        if best is None or score > best[0]:
            best = (score, candidate)
    if best and best[0] >= 0.72:
        return best[1]
    return None


def current_track_record_for_role(role: str, *, port: int = PORT, index_payload: dict[str, object] | None = None) -> tuple[dict[str, object], dict[str, object]]:
    tracks, status = playlist_tracks_for_role(role, port=port)
    current_title = normalize_title(str(status.get("playerBarTitle") or status.get("title") or ""))
    current_artist = normalize_title(str(status.get("playerBarByline") or ""))
    best: tuple[float, dict[str, object]] | None = None
    for track in tracks:
        title_score = title_match_score(current_title, str(track.get("title") or ""))
        artist_score = artist_match_score(current_artist, str(track.get("subtitle") or ""))
        score = 0.8 * title_score + 0.2 * artist_score
        if best is None or score > best[0]:
            best = (score, track)
    if best and best[0] >= 0.68:
        chosen = dict(best[1])
    else:
        chosen = {
            "index": None,
            "title": status.get("playerBarTitle") or status.get("title"),
            "subtitle": status.get("playerBarByline"),
            "primary_artist": str(status.get("playerBarByline") or "").split(" • ", 1)[0].strip(),
            "url": status.get("url"),
        }
    if index_payload:
        matched = match_index_record(index_payload, chosen)
        if matched:
            merged = dict(matched)
            for key, value in chosen.items():
                if merged.get(key) in (None, "", []):
                    merged[key] = value
            chosen = merged
    return chosen, status


def recommended_entry_seconds(record: dict[str, object]) -> float:
    stem_meta = stem_metadata_for_record(record)
    if isinstance(stem_meta, dict):
        analysis = stem_meta.get("analysis")
        if isinstance(analysis, dict):
            value = analysis.get("instrumental_entry_seconds")
            if isinstance(value, (int, float)):
                return float(value)
    structure_meta = structure_metadata_for_record(record)
    if isinstance(structure_meta, dict):
        analysis = structure_meta.get("analysis")
        if isinstance(analysis, dict):
            value = analysis.get("recommended_entry_seconds")
            if isinstance(value, (int, float)):
                return float(value)
    bpm = metric_bpm(record)
    if bpm is None or bpm <= 0:
        return 12.0

    online = record.get("online")
    metrics = online.get("metrics") if isinstance(online, dict) else None
    duration_text = metrics.get("duration") if isinstance(metrics, dict) else None
    total_seconds = None
    if isinstance(duration_text, str) and ":" in duration_text:
        try:
            mins, secs = duration_text.split(":", 1)
            total_seconds = int(mins) * 60 + int(secs)
        except ValueError:
            total_seconds = None

    title = normalize_title(str(record.get("title") or ""))
    has_long_intro = any(token in title for token in ("remix", "mix", "edit", "extended"))
    bars = 16 if has_long_intro or (total_seconds is not None and total_seconds >= 240) else 8
    seconds = (60.0 / bpm) * 4 * bars
    return max(8.0, min(32.0, round(seconds, 2)))


def extract_songbpm_metrics(html_text: str) -> dict[str, object] | None:
    title_match = re.search(r"<h1[^>]*>\s*(.*?)\s*</h1>", html_text, re.S)
    artist_match = re.search(r"\|\s*Tempo for .*? by (.*?) \| SongBPM", html_text, re.S)
    metrics_match = re.search(
        r"Song Metrics.*?Key\s*</dt>\s*<dd[^>]*>\s*(.*?)\s*</dd>.*?Duration\s*</dt>\s*<dd[^>]*>\s*(.*?)\s*</dd>.*?Tempo \(BPM\)\s*</dt>\s*<dd[^>]*>\s*(\d{2,3})\s*</dd>",
        html_text,
        re.S,
    )
    if not title_match or not metrics_match:
        return None
    energy_match = re.search(r"has\s*<span[^>]*>\s*([^<]+?)\s*</span>\s*energy", html_text, re.S)
    dance_match = re.search(r"and is\s*<span[^>]*>\s*([^<]+?)\s*</span>\s*with a time signature", html_text, re.S)
    time_signature_match = re.search(r"time signature of\s*<span[^>]*>\s*(\d+)\s*beats per bar", html_text, re.S)
    return {
        "title": html.unescape(title_match.group(1).strip()),
        "artist": html.unescape(artist_match.group(1).strip()) if artist_match else None,
        "key": html.unescape(metrics_match.group(1).strip()),
        "duration": html.unescape(metrics_match.group(2).strip()),
        "bpm": int(metrics_match.group(3)),
        "energy_text": html.unescape(energy_match.group(1).strip()) if energy_match else None,
        "danceability_text": html.unescape(dance_match.group(1).strip()) if dance_match else None,
        "time_signature_beats": int(time_signature_match.group(1)) if time_signature_match else None,
    }


def http_get_text(url: str) -> str:
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return response.read().decode("utf-8", errors="replace")


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def songbpm_search_page(query: str) -> str:
    body = urllib.parse.urlencode({"query": query}).encode("utf-8")
    request = urllib.request.Request(
        "https://songbpm.com/searches",
        data=body,
        method="POST",
        headers={
            "User-Agent": "Mozilla/5.0",
            "Origin": "https://songbpm.com",
            "Referer": "https://songbpm.com/",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    opener = urllib.request.build_opener(NoRedirectHandler())
    try:
        response = opener.open(request, timeout=20)
        location = response.headers.get("Location")
    except urllib.error.HTTPError as exc:
        if exc.code not in (301, 302, 303, 307, 308):
            raise
        location = exc.headers.get("Location")
    if not location:
        raise RuntimeError("SongBPM search did not return a redirect location")
    if location.startswith("/"):
        return "https://songbpm.com" + location
    return location


def songbpm_result_url(query: str) -> str | None:
    search_page_url = songbpm_search_page(query)
    search_html = http_get_text(search_page_url)
    candidates = re.findall(r'href="(/@[^"#]+)"', search_html)
    for candidate in candidates:
        if candidate.endswith("/apple-music"):
            continue
        if candidate.count("/") < 2:
            continue
        return "https://songbpm.com" + candidate
    return None


def best_songbpm_match(track: dict[str, object]) -> dict[str, object] | None:
    title = str(track.get("title") or "").strip()
    artist = primary_artist(track)
    query = title + (f" {artist}" if artist else "")
    search_page_url = songbpm_search_page(query)
    search_html = http_get_text(search_page_url)
    seen: set[str] = set()
    candidate_urls: list[str] = []
    for candidate in re.findall(r'href="(/@[^"#]+)"', search_html):
        if candidate.endswith("/apple-music"):
            continue
        if candidate.count("/") < 2:
            continue
        full_url = "https://songbpm.com" + candidate
        if full_url in seen:
            continue
        seen.add(full_url)
        candidate_urls.append(full_url)

    best: dict[str, object] | None = None
    for candidate_url in candidate_urls[:5]:
        try:
            candidate_html = http_get_text(candidate_url)
            metrics = extract_songbpm_metrics(candidate_html)
        except Exception:
            continue
        if metrics is None:
            continue
        title_score = title_match_score(title, str(metrics.get("title") or ""))
        artist_score = artist_match_score(artist, metrics.get("artist"))
        total = 0.8 * title_score + 0.2 * artist_score
        entry = {
            "url": candidate_url,
            "metrics": metrics,
            "title_score": title_score,
            "artist_score": artist_score,
            "match_score": total,
        }
        if best is None or float(entry["match_score"]) > float(best["match_score"]):
            best = entry

    return best


def resolve_online_track_metadata(track: dict[str, object]) -> dict[str, object]:
    title = str(track.get("title") or "").strip()
    artist = primary_artist(track)
    query = title
    if artist:
        query += f" {artist}"

    result: dict[str, object] = {
        "query": query,
        "source": None,
        "url": None,
        "metrics": None,
        "status": "not-found",
    }
    best_match = best_songbpm_match(track)
    if not best_match:
        return result

    result["source"] = "SongBPM"
    result["url"] = best_match["url"]
    result["metrics"] = best_match["metrics"]
    result["match_score"] = round(float(best_match["match_score"]), 4)
    result["title_score"] = round(float(best_match["title_score"]), 4)
    result["artist_score"] = round(float(best_match["artist_score"]), 4)
    if float(best_match["match_score"]) < 0.72:
        result["status"] = "low-confidence"
        return result
    result["status"] = "ok"
    return result


def normalize_title(value: str) -> str:
    normalized = value.lower().strip()
    normalized = normalized.replace("’", "'").replace("‘", "'")
    normalized = normalized.replace("“", '"').replace("”", '"')
    normalized = re.sub(r"\s+\|\s+youtube music$", "", normalized)
    normalized = re.sub(r"\s+", " ", normalized)
    return normalized


def simplify_for_match(value: str) -> str:
    value = normalize_title(value)
    value = value.replace("&", " and ")
    value = value.replace("+", " ")
    value = re.sub(r"[\[\]\(\)\-_/,:;.!?]", " ", value)
    value = re.sub(r"\bfeat(?:uring)?\b", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value


def token_set(value: str) -> set[str]:
    return {token for token in re.findall(r"[a-z0-9]+", simplify_for_match(value)) if len(token) > 1}


def title_match_score(expected_title: str, candidate_title: str) -> float:
    expected_simple = simplify_for_match(expected_title)
    candidate_simple = simplify_for_match(candidate_title)
    if not expected_simple or not candidate_simple:
        return 0.0
    ratio = difflib.SequenceMatcher(None, expected_simple, candidate_simple).ratio()
    expected_tokens = token_set(expected_title)
    candidate_tokens = token_set(candidate_title)
    overlap = len(expected_tokens & candidate_tokens)
    coverage = overlap / max(1, len(expected_tokens))
    precision = overlap / max(1, len(candidate_tokens))
    return 0.5 * ratio + 0.35 * coverage + 0.15 * precision


def artist_match_score(expected_artist: str, candidate_artist: str | None) -> float:
    if not expected_artist or not candidate_artist:
        return 0.0
    expected_simple = simplify_for_match(expected_artist)
    candidate_simple = simplify_for_match(candidate_artist)
    if not expected_simple or not candidate_simple:
        return 0.0
    ratio = difflib.SequenceMatcher(None, expected_simple, candidate_simple).ratio()
    expected_tokens = token_set(expected_artist)
    candidate_tokens = token_set(candidate_artist)
    overlap = len(expected_tokens & candidate_tokens)
    coverage = overlap / max(1, len(expected_tokens))
    return 0.65 * ratio + 0.35 * coverage


def load_index(path: Path) -> dict[str, object]:
    if not path.exists():
        raise SystemExit(f"Index file not found: {path}")
    payload = json.loads(path.read_text())
    if not isinstance(payload, dict) or not isinstance(payload.get("records"), list):
        raise SystemExit(f"Invalid index payload in {path}")
    return payload


def metric_bpm(record: dict[str, object]) -> float | None:
    online = record.get("online")
    if isinstance(online, dict) and online.get("status") == "ok":
        metrics = online.get("metrics")
        if isinstance(metrics, dict):
            value = metrics.get("bpm")
            if isinstance(value, (int, float)):
                return float(value)
    local_scan = record.get("local_scan")
    if isinstance(local_scan, dict):
        bpm_payload = local_scan.get("bpm")
        if isinstance(bpm_payload, dict):
            value = bpm_payload.get("bpm")
            if isinstance(value, (int, float)):
                return float(value)
    structure = structure_metadata_for_record(record)
    analysis = structure.get("analysis") if isinstance(structure, dict) else None
    if isinstance(analysis, dict):
        value = analysis.get("tempo_bpm")
        if isinstance(value, (int, float)):
            return float(value)
    return None


def metric_key(record: dict[str, object]) -> str | None:
    online = record.get("online")
    if isinstance(online, dict) and online.get("status") == "ok":
        metrics = online.get("metrics")
        if isinstance(metrics, dict):
            value = metrics.get("key")
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def metric_danceability(record: dict[str, object]) -> str | None:
    online = record.get("online")
    if isinstance(online, dict) and online.get("status") == "ok":
        metrics = online.get("metrics")
        if isinstance(metrics, dict):
            value = metrics.get("danceability_text")
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def stem_metadata_for_record(record: dict[str, object]) -> dict[str, object] | None:
    path = stem_metadata_path(record)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text())
    except Exception:
        return None
    if isinstance(payload, dict):
        return payload
    return None


def structure_metadata_path(record: dict[str, object]) -> Path:
    return stem_track_dir(record) / "structure_analysis.json"


def structure_metadata_for_record(record: dict[str, object]) -> dict[str, object] | None:
    path = structure_metadata_path(record)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text())
    except Exception:
        return None
    if isinstance(payload, dict):
        return payload
    return None


def ensure_track_audio(record: dict[str, object]) -> Path:
    source = stem_source_path(record)
    if source.exists() and source.stat().st_size > 0:
        return source
    url = str(record.get("url") or "")
    if not url:
        raise SystemExit("Track URL is missing; cannot download source audio")
    source.parent.mkdir(parents=True, exist_ok=True)
    command = [
        YT_DLP_BIN,
        "--no-playlist",
        "-x",
        "--audio-format",
        "wav",
        "-o",
        str(source),
        url,
    ]
    try:
        subprocess.run(command, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    except subprocess.CalledProcessError as exc:
        if not (source.exists() and source.stat().st_size > 0):
            stderr = exc.stderr.strip() if isinstance(exc.stderr, str) else str(exc)
            raise SystemExit(f"yt-dlp failed for {url}: {stderr}") from exc
    if not source.exists():
        raise SystemExit(f"yt-dlp completed but source file was not created: {source}")
    return source


def ensure_preview_audio(record: dict[str, object], *, preview_seconds: float = STEM_PREVIEW_SECONDS) -> Path:
    preview = stem_preview_path(record)
    if preview.exists() and preview.stat().st_size > 0:
        try:
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(preview),
                ],
                check=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            duration = float((probe.stdout or "0").strip() or 0.0)
        except Exception:
            duration = 0.0
        if 0.0 < duration <= preview_seconds + 0.75:
            return preview
    preview.parent.mkdir(parents=True, exist_ok=True)
    source = ensure_track_audio(record)
    command = [
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(source),
        "-t",
        f"{float(preview_seconds):.3f}",
        str(preview),
    ]
    subprocess.run(command, check=True)
    if not preview.exists():
        raise SystemExit(f"ffmpeg completed but preview audio was not created: {preview}")
    return preview


def ensure_track_stems(record: dict[str, object], *, model: str = "htdemucs") -> dict[str, Path]:
    source = ensure_preview_audio(record)
    stems = stem_paths(record)
    if all(path.exists() and path.stat().st_size > 0 for path in stems.values()):
        return stems
    out_dir = stem_track_dir(record) / "preview_demucs"
    out_dir.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        "-m",
        "demucs.separate",
        "-n",
        model,
        "-d",
        "cpu",
        "-o",
        str(out_dir),
        str(source),
    ]
    subprocess.run(command, check=True)
    missing = [name for name, path in stems.items() if not path.exists()]
    if missing:
        raise SystemExit(f"Demucs finished but stems are missing: {', '.join(missing)}")
    return stems


def _window_slice(values, times, start_seconds: float, end_seconds: float):
    import numpy as np

    mask = (times >= start_seconds) & (times < end_seconds)
    selected = values[mask]
    if selected.size:
        return selected
    nearest = int(np.argmin(np.abs(times - start_seconds)))
    return values[max(0, nearest - 1):nearest + 2]


def _safe_percentile(values, q: float, fallback: float) -> float:
    import numpy as np

    if values.size == 0:
        return fallback
    return float(np.percentile(values, q))


def _classify_window(window: dict[str, float]) -> str:
    if window["outgoing_score"] >= max(window["incoming_score"], 1.0):
        if window["position_ratio"] >= 0.7:
            return "outro"
        if window["valley_score"] >= 0.45:
            return "breakdown"
        return "release"
    if window["entry_score"] >= 0.65 and window["position_ratio"] <= 0.25:
        return "intro"
    if window["build_score"] >= 0.35 and window["drop_score"] >= 0.2:
        return "build-drop"
    if window["entry_sparsity"] >= 0.55:
        return "instrumental-entry"
    return "phrase"


def _normalize_pattern(values: list[float]) -> list[float]:
    if not values:
        return []
    mean = statistics.fmean(values)
    centered = [value - mean for value in values]
    energy = math.sqrt(sum(value * value for value in centered))
    if energy <= 1e-9:
        return [0.0 for _ in centered]
    return [value / energy for value in centered]


def bass_pattern_alignment(source_pattern: list[float], target_pattern: list[float], *, max_shift: int = 2) -> dict[str, float]:
    if not source_pattern or not target_pattern:
        return {"score": 0.0, "shift": 0.0}
    length = min(len(source_pattern), len(target_pattern))
    if length <= 1:
        return {"score": 0.0, "shift": 0.0}
    source = _normalize_pattern(source_pattern[:length])
    target = _normalize_pattern(target_pattern[:length])
    best_score = -1.0
    best_shift = 0
    for shift in range(-max_shift, max_shift + 1):
        aligned_source: list[float] = []
        aligned_target: list[float] = []
        for index in range(length):
            j = index + shift
            if 0 <= j < length:
                aligned_source.append(source[index])
                aligned_target.append(target[j])
        if len(aligned_source) < 2:
            continue
        score = sum(a * b for a, b in zip(aligned_source, aligned_target)) / len(aligned_source)
        if score > best_score:
            best_score = score
            best_shift = shift
    return {"score": max(0.0, round(best_score, 4)), "shift": float(best_shift)}


def analyze_track_structure(record: dict[str, object], *, force: bool = False) -> dict[str, object]:
    import librosa
    import numpy as np
    from scipy import signal as scipy_signal

    cached = structure_metadata_for_record(record)
    if (
        not force
        and isinstance(cached, dict)
        and int(cached.get("version", 0)) == STRUCTURE_ANALYSIS_VERSION
    ):
        return cached

    source = ensure_track_audio(record)
    audio, sample_rate = librosa.load(str(source), sr=22050, mono=True)
    if audio.size == 0:
        raise SystemExit(f"Unable to analyze empty audio file: {source}")

    hop_length = 512
    frame_length = 2048
    duration_seconds = float(audio.size / sample_rate)
    rms = librosa.feature.rms(y=audio, frame_length=frame_length, hop_length=hop_length)[0]
    onset_env = librosa.onset.onset_strength(y=audio, sr=sample_rate, hop_length=hop_length)
    centroid = librosa.feature.spectral_centroid(y=audio, sr=sample_rate, hop_length=hop_length)[0]
    band_sos = scipy_signal.butter(4, [35.0, 180.0], btype="bandpass", fs=sample_rate, output="sos")
    low_band = scipy_signal.sosfiltfilt(band_sos, audio).astype("float32", copy=False)
    low_rms = librosa.feature.rms(y=low_band, frame_length=frame_length, hop_length=hop_length)[0]
    low_flux = np.maximum(0.0, np.diff(low_rms, prepend=low_rms[:1]))
    frame_times = librosa.frames_to_time(np.arange(len(rms)), sr=sample_rate, hop_length=hop_length)

    tempo, beat_frames = librosa.beat.beat_track(
        onset_envelope=onset_env,
        sr=sample_rate,
        hop_length=hop_length,
    )
    try:
        tempo_value = float(tempo)
    except TypeError:
        import numpy as np

        tempo_value = float(np.asarray(tempo).reshape(-1)[0])
    beat_times = librosa.frames_to_time(beat_frames, sr=sample_rate, hop_length=hop_length)
    metric = metric_bpm(record)
    if beat_times.size < 24:
        fallback_bpm = metric or (tempo_value if tempo_value > 0 else 120.0)
        beat_interval = 60.0 / max(1e-6, fallback_bpm)
        beat_times = np.arange(0.0, duration_seconds, beat_interval, dtype=np.float32)
        tempo_value = fallback_bpm

    rms_ref = max(_safe_percentile(rms, 90, 1e-4), 1e-4)
    onset_ref = max(_safe_percentile(onset_env, 90, 1e-4), 1e-4)
    centroid_ref = max(_safe_percentile(centroid, 90, 1.0), 1.0)
    low_rms_ref = max(_safe_percentile(low_rms, 90, 1e-4), 1e-4)
    low_flux_ref = max(_safe_percentile(low_flux, 90, 1e-4), 1e-4)

    beat_low_levels: list[float] = []
    beat_kick_levels: list[float] = []
    for beat_index in range(len(beat_times) - 1):
        beat_start = float(beat_times[beat_index])
        beat_end = float(beat_times[beat_index + 1])
        beat_chunk = _window_slice(low_rms, frame_times, beat_start, beat_end)
        kick_chunk = _window_slice(low_flux, frame_times, beat_start, beat_end)
        beat_low_levels.append(float(np.mean(beat_chunk) / low_rms_ref) if beat_chunk.size else 0.0)
        beat_kick_levels.append(float(np.mean(kick_chunk) / low_flux_ref) if kick_chunk.size else 0.0)

    stem_meta = stem_metadata_for_record(record)
    stem_candidates = []
    if isinstance(stem_meta, dict):
        stem_analysis = stem_meta.get("analysis")
        if isinstance(stem_analysis, dict):
            raw_candidates = stem_analysis.get("candidates")
            if isinstance(raw_candidates, list):
                stem_candidates = [item for item in raw_candidates if isinstance(item, dict)]

    windows: list[dict[str, float | str]] = []
    stride = 4
    beats_per_phrase = 8
    for index in range(beats_per_phrase, max(beats_per_phrase, len(beat_times) - beats_per_phrase), stride):
        boundary = float(beat_times[index])
        prev_start = float(beat_times[index - beats_per_phrase])
        next_end = float(beat_times[min(index + beats_per_phrase, len(beat_times) - 1)])
        prev_rms = float(np.mean(_window_slice(rms, frame_times, prev_start, boundary)) / rms_ref)
        next_rms = float(np.mean(_window_slice(rms, frame_times, boundary, next_end)) / rms_ref)
        prev_onset = float(np.mean(_window_slice(onset_env, frame_times, prev_start, boundary)) / onset_ref)
        next_onset = float(np.mean(_window_slice(onset_env, frame_times, boundary, next_end)) / onset_ref)
        prev_centroid = float(np.mean(_window_slice(centroid, frame_times, prev_start, boundary)) / centroid_ref)
        next_centroid = float(np.mean(_window_slice(centroid, frame_times, boundary, next_end)) / centroid_ref)
        prev_low_rms = float(np.mean(_window_slice(low_rms, frame_times, prev_start, boundary)) / low_rms_ref)
        next_low_rms = float(np.mean(_window_slice(low_rms, frame_times, boundary, next_end)) / low_rms_ref)
        prev_low_flux = float(np.mean(_window_slice(low_flux, frame_times, prev_start, boundary)) / low_flux_ref)
        next_low_flux = float(np.mean(_window_slice(low_flux, frame_times, boundary, next_end)) / low_flux_ref)
        position_ratio = boundary / max(duration_seconds, 1e-6)
        valley_score = max(0.0, prev_rms - next_rms) + 0.8 * max(0.0, prev_onset - next_onset)
        drop_score = max(0.0, next_rms - prev_rms) + 0.65 * max(0.0, next_onset - prev_onset)
        build_score = 0.55 * max(0.0, next_onset - prev_onset) + 0.35 * max(0.0, next_centroid - prev_centroid)
        entry_sparsity = max(0.0, 1.1 - next_onset) + 0.6 * max(0.0, 1.0 - next_rms)
        outro_bias = max(0.0, min(1.0, (position_ratio - 0.62) / 0.28))
        intro_bias = max(0.0, min(1.0, (0.3 - position_ratio) / 0.3))
        stem_bonus = 0.0
        vocal_penalty = 0.0
        stem_vocals = 0.0
        stem_instrumental_score = 0.0
        if stem_candidates:
            nearest = min(stem_candidates, key=lambda item: abs(float(item.get("start_seconds", 0.0)) - boundary))
            if abs(float(nearest.get("start_seconds", 0.0)) - boundary) <= 6.0:
                stem_instrumental_score = max(0.0, float(nearest.get("instrumental_score", 0.0)))
                stem_vocals = max(0.0, float(nearest.get("vocals", 0.0)))
                stem_bonus = stem_instrumental_score * 0.18
                vocal_penalty = max(0.0, stem_vocals - 0.55) * 0.45
        bass_release = max(0.0, prev_low_rms - next_low_rms) + 0.8 * max(0.0, prev_low_flux - next_low_flux)
        bass_pickup = max(0.0, next_low_rms - prev_low_rms) + 0.8 * max(0.0, next_low_flux - prev_low_flux)
        outgoing_score = 1.15 * valley_score + 0.95 * bass_release + 0.8 * outro_bias + 0.28 * entry_sparsity - 0.4 * vocal_penalty
        incoming_score = 0.85 * intro_bias + 0.72 * build_score + 0.62 * entry_sparsity + 0.3 * drop_score + 0.95 * bass_pickup + stem_bonus - 0.25 * vocal_penalty
        entry_score = incoming_score
        beat_index = max(0, min(index, len(beat_low_levels)))
        outgoing_bass_pattern = [round(value, 4) for value in beat_low_levels[max(0, beat_index - beats_per_phrase):beat_index]]
        incoming_bass_pattern = [round(value, 4) for value in beat_low_levels[beat_index:min(len(beat_low_levels), beat_index + beats_per_phrase)]]
        outgoing_kick_pattern = [round(value, 4) for value in beat_kick_levels[max(0, beat_index - beats_per_phrase):beat_index]]
        incoming_kick_pattern = [round(value, 4) for value in beat_kick_levels[beat_index:min(len(beat_kick_levels), beat_index + beats_per_phrase)]]
        window = {
            "boundary_seconds": round(boundary, 2),
            "prev_start_seconds": round(prev_start, 2),
            "next_end_seconds": round(next_end, 2),
            "position_ratio": round(position_ratio, 4),
            "prev_rms": round(prev_rms, 4),
            "next_rms": round(next_rms, 4),
            "prev_onset": round(prev_onset, 4),
            "next_onset": round(next_onset, 4),
            "prev_centroid": round(prev_centroid, 4),
            "next_centroid": round(next_centroid, 4),
            "prev_low_rms": round(prev_low_rms, 4),
            "next_low_rms": round(next_low_rms, 4),
            "prev_low_flux": round(prev_low_flux, 4),
            "next_low_flux": round(next_low_flux, 4),
            "valley_score": round(valley_score, 4),
            "drop_score": round(drop_score, 4),
            "build_score": round(build_score, 4),
            "bass_release": round(bass_release, 4),
            "bass_pickup": round(bass_pickup, 4),
            "entry_sparsity": round(entry_sparsity, 4),
            "entry_score": round(entry_score, 4),
            "outgoing_score": round(outgoing_score, 4),
            "incoming_score": round(incoming_score, 4),
            "stem_bonus": round(stem_bonus, 4),
            "vocal_penalty": round(vocal_penalty, 4),
            "stem_vocals": round(stem_vocals, 4),
            "stem_instrumental_score": round(stem_instrumental_score, 4),
            "outgoing_bass_pattern": outgoing_bass_pattern,
            "incoming_bass_pattern": incoming_bass_pattern,
            "outgoing_kick_pattern": outgoing_kick_pattern,
            "incoming_kick_pattern": incoming_kick_pattern,
        }
        window["label"] = _classify_window(window)  # type: ignore[index]
        windows.append(window)

    top_outgoing = sorted(windows, key=lambda item: float(item["outgoing_score"]), reverse=True)[:8]
    top_incoming = sorted(windows, key=lambda item: float(item["incoming_score"]), reverse=True)[:8]
    best_entry = top_incoming[0]["boundary_seconds"] if top_incoming else recommended_entry_seconds(record)
    metadata = {
        "version": STRUCTURE_ANALYSIS_VERSION,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "track": {
            "title": record.get("title"),
            "primary_artist": record.get("primary_artist") or primary_artist(record),
            "url": record.get("url"),
            "key": stem_track_key(record),
        },
        "source_audio": str(source),
        "analysis": {
            "sample_rate": sample_rate,
            "duration_seconds": round(duration_seconds, 3),
            "tempo_bpm": round(float(tempo_value), 3),
            "beat_count": int(beat_times.size),
            "recommended_entry_seconds": best_entry,
            "top_outgoing_windows": top_outgoing,
            "top_incoming_windows": top_incoming,
        },
    }
    path = structure_metadata_path(record)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(metadata, indent=2) + "\n")
    return metadata


def detect_transition_windows_between(
    source_record: dict[str, object],
    target_record: dict[str, object],
    *,
    force: bool = False,
) -> dict[str, object]:
    source_structure = analyze_track_structure(source_record, force=force)
    target_structure = analyze_track_structure(target_record, force=force)
    source_analysis = source_structure.get("analysis") if isinstance(source_structure.get("analysis"), dict) else {}
    target_analysis = target_structure.get("analysis") if isinstance(target_structure.get("analysis"), dict) else {}
    source_windows = source_analysis.get("top_outgoing_windows") if isinstance(source_analysis, dict) else []
    target_windows = target_analysis.get("top_incoming_windows") if isinstance(target_analysis, dict) else []
    if not isinstance(source_windows, list) or not isinstance(target_windows, list):
        raise SystemExit("Missing structure windows for pair detection")

    normalized = normalize_bpm_pair(metric_bpm(source_record), metric_bpm(target_record))
    bpm_delta = normalized.get("delta")
    if bpm_delta is None:
        bpm_score = 0.0
    else:
        bpm_score = max(0.0, 1.0 - min(float(bpm_delta), 12.0) / 12.0)
    key_score, key_reason = key_compatibility_score(metric_key(source_record), metric_key(target_record))

    pairings: list[dict[str, object]] = []
    for source_window in source_windows[:6]:
        for target_window in target_windows[:6]:
            bass_alignment = bass_pattern_alignment(
                [float(value) for value in source_window.get("outgoing_bass_pattern", [])],
                [float(value) for value in target_window.get("incoming_bass_pattern", [])],
            )
            kick_alignment = bass_pattern_alignment(
                [float(value) for value in source_window.get("outgoing_kick_pattern", [])],
                [float(value) for value in target_window.get("incoming_kick_pattern", [])],
                max_shift=1,
            )
            bass_swap_shape = (
                0.7 * max(0.0, float(source_window.get("bass_release", 0.0)))
                + 0.7 * max(0.0, float(target_window.get("bass_pickup", 0.0)))
                + 0.35 * max(0.0, float(source_window.get("prev_low_rms", 0.0)) - float(target_window.get("prev_low_rms", 0.0)))
            )
            vocal_clash = max(
                0.0,
                float(source_window.get("stem_vocals", 0.0)) + float(target_window.get("stem_vocals", 0.0)) - 0.78,
            )
            overlap_risk = (
                0.55 * max(0.0, float(source_window.get("next_rms", 0.0)) - 0.85)
                + 0.45 * max(0.0, float(target_window.get("next_rms", 0.0)) - 0.95)
                + 0.35 * max(0.0, float(source_window.get("next_onset", 0.0)) + float(target_window.get("next_onset", 0.0)) - 1.75)
                + 0.25 * max(0.0, float(source_window.get("next_low_rms", 0.0)) + float(target_window.get("next_low_rms", 0.0)) - 1.55)
                + 0.45 * vocal_clash
            )
            handoff_bonus = 0.0
            source_label = str(source_window.get("label") or "")
            target_label = str(target_window.get("label") or "")
            if source_label in {"outro", "breakdown", "release"}:
                handoff_bonus += 0.35
            if target_label in {"intro", "instrumental-entry", "build-drop"}:
                handoff_bonus += 0.35
            score = (
                0.42 * float(source_window.get("outgoing_score", 0.0))
                + 0.48 * float(target_window.get("incoming_score", 0.0))
                + 0.3 * float(bass_alignment.get("score", 0.0))
                + 0.26 * float(kick_alignment.get("score", 0.0))
                + 0.24 * bass_swap_shape
                + 0.35 * bpm_score
                + 0.15 * key_score
                + handoff_bonus
                - 0.55 * overlap_risk
                - 0.4 * vocal_clash
            )
            if (
                bpm_delta is not None
                and bpm_delta <= 3
                and overlap_risk <= 0.42
                and float(bass_alignment.get("score", 0.0)) >= 0.18
                and float(kick_alignment.get("score", 0.0)) >= 0.22
                and vocal_clash <= 0.08
            ):
                transition = "bass-swap"
            elif overlap_risk <= 0.58 and vocal_clash <= 0.18:
                transition = "loop-roll-swap"
            else:
                transition = "transform-swap"
            pairings.append(
                {
                    "score": round(score, 4),
                    "recommended_transition": transition,
                    "source_boundary_seconds": source_window.get("boundary_seconds"),
                    "target_entry_seconds": target_window.get("boundary_seconds"),
                    "source_label": source_label,
                    "target_label": target_label,
                    "overlap_risk": round(overlap_risk, 4),
                    "bass_alignment_score": round(float(bass_alignment.get("score", 0.0)), 4),
                    "bass_alignment_shift_beats": round(float(bass_alignment.get("shift", 0.0)), 4),
                    "kick_alignment_score": round(float(kick_alignment.get("score", 0.0)), 4),
                    "kick_alignment_shift_beats": round(float(kick_alignment.get("shift", 0.0)), 4),
                    "bass_swap_shape": round(bass_swap_shape, 4),
                    "vocal_clash_score": round(vocal_clash, 4),
                    "bpm_delta": bpm_delta,
                    "key_reason": key_reason,
                    "source_window": source_window,
                    "target_window": target_window,
                }
            )
    pairings.sort(key=lambda item: float(item["score"]), reverse=True)
    return {
        "source_track": {
            "title": source_record.get("title"),
            "bpm": metric_bpm(source_record),
            "key": metric_key(source_record),
        },
        "target_track": {
            "title": target_record.get("title"),
            "bpm": metric_bpm(target_record),
            "key": metric_key(target_record),
        },
        "normalized_bpm": normalized,
        "key_reason": key_reason,
        "pairings": pairings[:8],
        "source_structure": source_structure,
        "target_structure": target_structure,
    }


def analyze_prepared_stems(record: dict[str, object]) -> dict[str, object]:
    import numpy as np
    import soundfile as sf

    stems = ensure_track_stems(record)
    buffers: dict[str, np.ndarray] = {}
    sample_rate = None
    for name, path in stems.items():
        audio, sr = sf.read(path, always_2d=True)
        if sample_rate is None:
            sample_rate = int(sr)
        elif int(sr) != sample_rate:
            raise SystemExit(f"Stem sample-rate mismatch in {path}")
        buffers[name] = audio.mean(axis=1).astype("float32", copy=False)

    if sample_rate is None:
        raise SystemExit("Could not read prepared stems")
    duration = min(len(buffer) for buffer in buffers.values()) / sample_rate
    bpm = metric_bpm(record)
    bar_seconds = (60.0 / bpm) * 4 if bpm and bpm > 0 else 2.0
    window_seconds = min(max(bar_seconds * 4, 6.0), 16.0)
    hop_seconds = min(max(bar_seconds, 1.0), 4.0)
    search_start = 8.0
    search_end = min(max(duration * 0.55, 40.0), max(search_start + window_seconds, duration - window_seconds))

    refs: dict[str, float] = {}
    for name, buffer in buffers.items():
        rms = np.sqrt(np.maximum(1e-12, np.convolve(buffer * buffer, np.ones(2048) / 2048, mode="valid")))
        refs[name] = float(np.percentile(rms, 85)) if rms.size else 1e-4
        refs[name] = max(refs[name], 1e-4)

    candidates: list[dict[str, float]] = []
    position = search_start
    while position + window_seconds <= search_end + 1e-6:
        start = int(position * sample_rate)
        stop = int((position + window_seconds) * sample_rate)
        features: dict[str, float] = {}
        for name, buffer in buffers.items():
            chunk = buffer[start:stop]
            rms = float(np.sqrt(np.mean(np.square(chunk)))) if chunk.size else 0.0
            features[name] = rms / refs[name]
        rhythm = 1.25 * features["drums"] + 0.85 * features["bass"] + 0.7 * features["other"]
        vocal_penalty = 2.3 * features["vocals"]
        quiet_penalty = max(0.0, 0.8 - (features["drums"] + features["other"])) * 1.8
        instrumental_score = rhythm - vocal_penalty - quiet_penalty
        candidates.append(
            {
                "start_seconds": round(position, 2),
                "end_seconds": round(position + window_seconds, 2),
                "instrumental_score": round(instrumental_score, 4),
                "vocals": round(features["vocals"], 4),
                "drums": round(features["drums"], 4),
                "bass": round(features["bass"], 4),
                "other": round(features["other"], 4),
            }
        )
        position += hop_seconds

    ranked = sorted(candidates, key=lambda item: item["instrumental_score"], reverse=True)
    best = ranked[0] if ranked else {"start_seconds": 12.0}
    metadata = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "track": {
            "title": record.get("title"),
            "primary_artist": record.get("primary_artist") or primary_artist(record),
            "url": record.get("url"),
            "key": stem_track_key(record),
        },
        "source_audio": str(stem_source_path(record)),
        "preview_audio": str(stem_preview_path(record)),
        "stems": {name: str(path) for name, path in stems.items()},
        "analysis": {
            "sample_rate": sample_rate,
            "duration_seconds": round(duration, 3),
            "preview_seconds": STEM_PREVIEW_SECONDS,
            "window_seconds": round(window_seconds, 3),
            "hop_seconds": round(hop_seconds, 3),
            "instrumental_entry_seconds": best["start_seconds"],
            "candidates": ranked[:8],
        },
    }
    metadata_path = stem_metadata_path(record)
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(json.dumps(metadata, indent=2) + "\n")
    return metadata


def render_stem_mix(
    record: dict[str, object],
    *,
    vocals: float,
    drums: float,
    bass: float,
    other: float,
) -> Path:
    import numpy as np
    import soundfile as sf

    stems = ensure_track_stems(record)
    STEM_RENDER_DIR.mkdir(parents=True, exist_ok=True)
    parts = []
    sample_rate = None
    mixed = None
    for name, gain in (("vocals", vocals), ("drums", drums), ("bass", bass), ("other", other)):
        audio, sr = sf.read(stems[name], always_2d=True)
        if sample_rate is None:
            sample_rate = int(sr)
            mixed = np.zeros_like(audio, dtype=np.float32)
        elif int(sr) != sample_rate:
            raise SystemExit(f"Stem sample-rate mismatch in {stems[name]}")
        mixed += audio.astype(np.float32, copy=False) * float(gain)
        parts.append(f"{name[0]}{gain:g}")
    assert mixed is not None and sample_rate is not None
    peak = float(np.max(np.abs(mixed))) if mixed.size else 0.0
    if peak > 0.999:
        mixed = mixed / peak * 0.999
    output = STEM_RENDER_DIR / f"{stem_track_key(record)}__{'_'.join(parts)}.wav"
    sf.write(output, mixed, sample_rate, subtype="PCM_16")
    return output


def key_to_pitch_class(key: str | None) -> int | None:
    if not key:
        return None
    token = key.split("/", 1)[0].strip()
    token = token.replace("♯", "#").replace("♭", "b").upper()
    return SEMITONES.get(token)


def key_compatibility_score(a: str | None, b: str | None) -> tuple[float, str]:
    a_pc = key_to_pitch_class(a)
    b_pc = key_to_pitch_class(b)
    if a_pc is None or b_pc is None:
        return 0.0, "missing key"
    delta = min((a_pc - b_pc) % 12, (b_pc - a_pc) % 12)
    if delta == 0:
        return 1.0, "same key"
    if delta in (5, 7):
        return 0.7, "compatible fifth/fourth"
    if delta in (1, 2):
        return 0.35, "nearby key"
    return 0.0, "distant key"


def title_similarity_bonus(source_title: str, candidate_title: str) -> float:
    source_tokens = {token for token in re.findall(r"[a-z0-9]+", normalize_title(source_title)) if len(token) > 2}
    candidate_tokens = {token for token in re.findall(r"[a-z0-9]+", normalize_title(candidate_title)) if len(token) > 2}
    if not source_tokens or not candidate_tokens:
        return 0.0
    overlap = len(source_tokens & candidate_tokens)
    return min(0.1, overlap * 0.03)


def danceability_score(source: str | None, candidate: str | None) -> float:
    if not source or not candidate:
        return 0.0
    if source == candidate:
        return 0.1
    if "very danceable" in (source, candidate) and "somewhat danceable" in (source, candidate):
        return 0.05
    return 0.0


def find_record_by_live_title(index_payload: dict[str, object], live_title: str) -> dict[str, object] | None:
    target = normalize_title(live_title)
    for record in index_payload["records"]:
        if not isinstance(record, dict):
            continue
        record_title = str(record.get("title") or "")
        if normalize_title(record_title) == target:
            return record
    return None


def score_candidate(source: dict[str, object], candidate: dict[str, object]) -> dict[str, object]:
    source_bpm = metric_bpm(source)
    candidate_bpm = metric_bpm(candidate)
    normalized = normalize_bpm_pair(source_bpm, candidate_bpm)
    bpm_delta = normalized.get("delta")
    if bpm_delta is None:
        bpm_score = 0.0
        bpm_reason = "missing bpm"
    elif bpm_delta <= 1:
        bpm_score = 1.0
        bpm_reason = f"tight bpm ({bpm_delta:.1f})"
    elif bpm_delta <= 3:
        bpm_score = 0.82
        bpm_reason = f"close bpm ({bpm_delta:.1f})"
    elif bpm_delta <= 6:
        bpm_score = 0.56
        bpm_reason = f"workable bpm ({bpm_delta:.1f})"
    elif bpm_delta <= 10:
        bpm_score = 0.26
        bpm_reason = f"wide bpm ({bpm_delta:.1f})"
    else:
        bpm_score = 0.0
        bpm_reason = f"bad bpm ({bpm_delta:.1f})"

    key_score, key_reason = key_compatibility_score(metric_key(source), metric_key(candidate))
    dance_score = danceability_score(metric_danceability(source), metric_danceability(candidate))
    title_bonus = title_similarity_bonus(str(source.get("title") or ""), str(candidate.get("title") or ""))
    remix_bonus = 0.05 if ("remix" in normalize_title(str(candidate.get("title") or "")) or "edit" in normalize_title(str(candidate.get("title") or ""))) else 0.0
    total = 100 * (0.7 * bpm_score + 0.2 * key_score + 0.05 * dance_score + 0.03 * title_bonus + 0.02 * remix_bonus)
    return {
        "score": round(total, 2),
        "bpm_delta": bpm_delta,
        "normalized_bpm": normalized,
        "reasons": [bpm_reason, key_reason],
    }


def recommend_candidates(index_payload: dict[str, object], *, from_role: str, to_role: str, port: int = PORT, limit: int = 5) -> dict[str, object]:
    roles = resolve_roles(port)
    if from_role not in roles or to_role not in roles:
        raise SystemExit("Both roles must be live")
    _from_page, from_status = roles[from_role]
    _to_page, to_status = roles[to_role]

    from_live_title = str(from_status.get("playerBarTitle") or from_status.get("title") or "")
    to_live_title = str(to_status.get("playerBarTitle") or to_status.get("title") or "")
    source_record = find_record_by_live_title(index_payload, from_live_title)
    target_record = find_record_by_live_title(index_payload, to_live_title)
    if source_record is None:
        raise SystemExit(f"Current {from_role} track not found in index: {from_live_title!r}")

    source_title_norm = normalize_title(str(source_record.get("title") or ""))
    target_title_norm = normalize_title(str(target_record.get("title") or "")) if target_record else ""

    scored: list[dict[str, object]] = []
    for candidate in index_payload["records"]:
        if not isinstance(candidate, dict):
            continue
        candidate_title = str(candidate.get("title") or "")
        candidate_norm = normalize_title(candidate_title)
        if candidate_norm == source_title_norm:
            continue
        if target_title_norm and candidate_norm == target_title_norm:
            continue
        ranking = score_candidate(source_record, candidate)
        scored.append(
            {
                "index": candidate.get("index"),
                "title": candidate_title,
                "subtitle": candidate.get("subtitle"),
                "bpm": metric_bpm(candidate),
                "key": metric_key(candidate),
                "danceability": metric_danceability(candidate),
                "suggested_entry_seconds": recommended_entry_seconds(candidate),
                "score": ranking["score"],
                "bpm_delta": ranking["bpm_delta"],
                "normalized_bpm": ranking["normalized_bpm"],
                "reasons": ranking["reasons"],
            }
        )

    scored.sort(key=lambda item: (-float(item["score"]), abs(item["bpm_delta"] or 999), str(item["title"])))
    return {
        "from_role": from_role,
        "to_role": to_role,
        "from_track": {
            "title": source_record.get("title"),
            "subtitle": source_record.get("subtitle"),
            "bpm": metric_bpm(source_record),
            "key": metric_key(source_record),
            "danceability": metric_danceability(source_record),
        },
        "to_current_track": {
            "title": target_record.get("title"),
            "subtitle": target_record.get("subtitle"),
            "bpm": metric_bpm(target_record) if target_record else None,
            "key": metric_key(target_record) if target_record else None,
        } if target_record else None,
        "recommendations": scored[:limit],
    }


def run_fade(args: argparse.Namespace) -> dict[str, object]:
    cdp = ChromeCDP(args.port)
    roles = resolve_roles(args.port)
    if args.from_role not in roles or args.to_role not in roles:
        raise SystemExit("Both from-role and to-role must resolve to live tabs")
    if args.from_role == args.to_role:
        raise SystemExit("from-role and to-role must be different")

    from_page, _from_status = roles[args.from_role]
    to_page, _to_status = roles[args.to_role]
    seconds = max(0.0, float(args.seconds))
    cdp.eval(from_page, persistent_audio_control_script(volume=1.0, muted=False))
    cdp.eval(to_page, persistent_audio_control_script(volume=0.0, muted=False))

    duration_ms = int(round(seconds * 1000))
    from_script = volume_ramp_script(mode=args.mode, side="from", duration_ms=duration_ms)
    to_script = volume_ramp_script(mode=args.mode, side="to", duration_ms=duration_ms)
    cdp.eval(from_page, from_script)
    cdp.eval(to_page, to_script)
    if seconds > 0:
        time.sleep(seconds + 0.15)

    final_from = reapply_role_controls(args.from_role, volume=0.0, muted=True, port=args.port)
    final_to = reapply_role_controls(args.to_role, volume=1.0, muted=False, port=args.port)
    return {
        "from": {
            "role": args.from_role,
            "status": final_from,
        },
        "to": {
            "role": args.to_role,
            "status": final_to,
        },
        "seconds": seconds,
        "mode": args.mode,
    }


def command_fade(args: argparse.Namespace) -> None:
    print(json.dumps(run_fade(args), indent=2))


def run_bass_swap_transition(
    from_role: str,
    to_role: str,
    *,
    seconds: float,
    steps: int,
    port: int = PORT,
    incoming_low_start: float = 0.18,
) -> dict[str, object]:
    if to_role != "routed":
        raise SystemExit("bass-swap currently requires the incoming track to be on the routed role")

    total_seconds = max(1.5, float(seconds))
    total_steps = max(6, int(steps))
    step_seconds = total_seconds / total_steps
    router_control = read_router_control()
    base_gain = float(router_control.get("gain", 1.35))
    max_gain = min(1.7, max(base_gain * 1.15, base_gain + 0.15))
    min_gain = max(1.0, base_gain * 0.95)

    lock_role_queue(from_role, port=port)
    lock_role_queue(to_role, port=port)
    set_role_volume(from_role, 1.0, port=port, muted=False)
    set_role_volume(to_role, 0.0, port=port, muted=True)
    write_router_control(gain=base_gain, low_gain=incoming_low_start, mid_gain=1.0, high_gain=1.0)
    baseline_samples = []
    for _ in range(5):
        baseline_samples.append(sample_role_rms(from_role, seconds=0.18, interval_ms=25, port=port))
        time.sleep(0.04)
    positive_baseline = [sample for sample in baseline_samples if sample > 0]
    baseline_rms = max(1e-4, float(statistics.median(positive_baseline) if positive_baseline else 1e-4))
    telemetry: list[dict[str, float]] = []
    started_at = time.monotonic()
    combined_history = [baseline_rms]

    for index in range(total_steps + 1):
        progress = index / total_steps
        theta = progress * (math.pi / 2.0)
        outgoing_volume = math.cos(theta)
        incoming_volume = math.sin(theta)

        if progress < 0.45:
            low_gain = incoming_low_start
        elif progress < 0.8:
            inner = (progress - 0.45) / 0.35
            low_gain = incoming_low_start + (0.95 - incoming_low_start) * inner
        else:
            inner = (progress - 0.8) / 0.2
            low_gain = 0.95 + 0.05 * inner

        set_role_volume(to_role, incoming_volume, port=port, muted=(incoming_volume <= 1e-4))
        write_router_control(gain=base_gain, low_gain=low_gain)
        set_role_volume(from_role, outgoing_volume, port=port, muted=(outgoing_volume <= 1e-4))
        settle = step_seconds * 0.55
        if index < total_steps:
            time.sleep(settle)

        outgoing_rms = sample_role_rms(from_role, seconds=0.18, interval_ms=25, port=port)
        incoming_rms = sample_role_rms(to_role, seconds=0.18, interval_ms=25, port=port)
        combined_rms = math.sqrt(outgoing_rms * outgoing_rms + incoming_rms * incoming_rms)
        combined_history.append(combined_rms)
        combined_history = combined_history[-5:]
        smoothed_combined = float(statistics.median(combined_history))
        if smoothed_combined > 1e-4:
            correction = max(0.94, min(1.1, baseline_rms / smoothed_combined))
        else:
            correction = 1.0
        gain_boost = base_gain * correction
        adjusted_gain = max(min_gain, min(max_gain, gain_boost))
        write_router_control(gain=adjusted_gain, low_gain=low_gain)
        telemetry.append(
            {
                "elapsed": round(time.monotonic() - started_at, 3),
                "progress": round(progress, 4),
                "from_volume": round(outgoing_volume, 4),
                "to_volume": round(incoming_volume, 4),
                "from_rms": outgoing_rms,
                "to_rms": incoming_rms,
                "combined_rms": combined_rms,
                "smoothed_combined_rms": smoothed_combined,
                "target_rms": baseline_rms,
                "router_gain": adjusted_gain,
                "low_gain": low_gain,
            }
        )
        if index < total_steps:
            remainder = max(0.0, step_seconds - settle)
            if remainder > 0:
                time.sleep(remainder)

    final_from = reapply_role_controls(from_role, volume=0.0, muted=True, port=port)
    final_to = reapply_role_controls(to_role, volume=1.0, muted=False, port=port)
    write_router_control(gain=base_gain, low_gain=1.0)
    graph = save_transition_graph(telemetry, baseline_rms)
    summary = summarize_transition_telemetry(telemetry, baseline_rms)
    return {
        "from": {"role": from_role, "status": final_from},
        "to": {"role": to_role, "status": final_to},
        "preset": "bass-swap",
        "seconds": total_seconds,
        "steps": total_steps,
        "telemetry": {
            "points": len(telemetry),
            "target_rms": baseline_rms,
            "summary": summary,
            "json": str(graph["json"]),
            "png": str(graph["png"]),
        },
    }


def volume_ramp_script(*, mode: str, side: str, duration_ms: int) -> str:
    if mode not in {"crossfade", "staged"}:
        raise SystemExit(f"Unsupported fade mode: {mode}")
    if side not in {"from", "to"}:
        raise SystemExit(f"Unsupported fade side: {side}")
    return f"""
(() => {{
  const element = document.querySelector('audio,video');
  if (!element) return {{ ok: false, error: 'no-media-element' }};
  const side = {side!r};
  const mode = {mode!r};
  const durationMs = Math.max(0, {duration_ms});
  window.__codexVolumeRampCancel && window.__codexVolumeRampCancel();
  const start = performance.now();
  let stopped = false;
  function stop() {{
    stopped = true;
  }}
  window.__codexVolumeRampCancel = stop;
  function clamp(v) {{
    return Math.max(0, Math.min(1, v));
  }}
  function targetVolume(progress) {{
    progress = clamp(progress);
    if (mode === 'crossfade') {{
      if (side === 'from') return Math.cos(progress * Math.PI / 2);
      return Math.sin(progress * Math.PI / 2);
    }}
    if (side === 'from') {{
      if (progress < 0.35) return 1;
      const tail = (progress - 0.35) / 0.65;
      return clamp(1 - tail);
    }}
    if (progress < 0.2) return progress / 0.2 * 0.65;
    if (progress < 0.55) return 0.65 + ((progress - 0.2) / 0.35) * 0.35;
    return 1;
  }}
  function tick(now) {{
    if (stopped) return;
    const progress = durationMs <= 0 ? 1 : Math.min(1, (now - start) / durationMs);
    element.volume = targetVolume(progress);
    if (progress < 1) {{
      requestAnimationFrame(tick);
      return;
    }}
    element.volume = side === 'from' ? 0 : 1;
  }}
  requestAnimationFrame(tick);
  return {{ ok: true, mode, side, durationMs }};
}})()
""".strip()


def write_router_control(
    *,
    gain: float | None = None,
    low_gain: float | None = None,
    mid_gain: float | None = None,
    high_gain: float | None = None,
    control_path: Path = ROUTER_CONTROL,
) -> None:
    payload = {}
    if control_path.exists():
        try:
            payload = json.loads(control_path.read_text())
        except Exception:
            payload = {}
    if gain is not None:
        payload["gain"] = gain
    if low_gain is not None:
        payload["low_gain"] = low_gain
    if mid_gain is not None:
        payload["mid_gain"] = mid_gain
    if high_gain is not None:
        payload["high_gain"] = high_gain
    control_path.write_text(json.dumps(payload))


def read_router_control(control_path: Path = ROUTER_CONTROL) -> dict[str, float]:
    if not control_path.exists():
        return {}
    try:
        payload = json.loads(control_path.read_text())
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    return {key: float(value) for key, value in payload.items() if isinstance(value, (int, float))}


def summarize_transition_telemetry(telemetry: list[dict[str, float]], baseline_rms: float) -> dict[str, float]:
    combined = [float(point.get("combined_rms", 0.0)) for point in telemetry if point.get("combined_rms") is not None]
    if not combined:
        return {
            "target_rms": float(baseline_rms),
            "min_ratio": 0.0,
            "max_ratio": 0.0,
            "avg_ratio": 0.0,
            "mean_abs_error_ratio": 0.0,
            "dip_penalty": 0.0,
            "overshoot_penalty": 0.0,
            "reward_score": 0.0,
        }
    target = max(1e-6, float(baseline_rms))
    ratios = [value / target for value in combined]
    errors = [abs(ratio - 1.0) for ratio in ratios]
    mean_abs_error = sum(errors) / len(errors)
    dip_penalty = sum(max(0.0, 1.0 - ratio) for ratio in ratios) / len(ratios)
    overshoot_penalty = sum(max(0.0, ratio - 1.0) for ratio in ratios) / len(ratios)
    reward = max(0.0, 100.0 - 55.0 * mean_abs_error - 30.0 * dip_penalty - 20.0 * overshoot_penalty)
    return {
        "target_rms": target,
        "min_ratio": min(ratios),
        "max_ratio": max(ratios),
        "avg_ratio": sum(ratios) / len(ratios),
        "mean_abs_error_ratio": mean_abs_error,
        "dip_penalty": dip_penalty,
        "overshoot_penalty": overshoot_penalty,
        "reward_score": reward,
    }


def save_transition_graph(telemetry: list[dict[str, float]], baseline_rms: float) -> dict[str, Path]:
    TRANSITION_DIR.mkdir(parents=True, exist_ok=True)
    stem = f"transition_{time.strftime('%Y%m%d_%H%M%S')}"
    json_path = TRANSITION_DIR / f"{stem}.json"
    png_path = TRANSITION_DIR / f"{stem}.png"
    summary = summarize_transition_telemetry(telemetry, baseline_rms)
    json_path.write_text(json.dumps({"target_rms": baseline_rms, "summary": summary, "telemetry": telemetry}, indent=2) + "\n")

    if telemetry:
        try:
            import matplotlib.pyplot as plt  # type: ignore
        except Exception:
            script = f"""
import json
from pathlib import Path
import matplotlib.pyplot as plt
payload = json.loads(Path({str(json_path)!r}).read_text())
telemetry = payload.get("telemetry", [])
if not telemetry:
    raise SystemExit(0)
xs = [point["elapsed"] for point in telemetry]
combined = [point["combined_rms"] for point in telemetry]
target = [point["target_rms"] for point in telemetry]
gain = [point["router_gain"] for point in telemetry]
from_vol = [point["from_volume"] for point in telemetry]
to_vol = [point["to_volume"] for point in telemetry]
ratios = [c / max(1e-6, t) for c, t in zip(combined, target)]
fig, axes = plt.subplots(3, 1, figsize=(8, 8), sharex=True)
axes[0].plot(xs, combined, label="combined_rms", color="#0b84f3", linewidth=2)
axes[0].plot(xs, target, label="target_rms", color="#f39c12", linestyle="--", linewidth=1.5)
axes[0].set_ylabel("RMS")
axes[0].legend(loc="upper right")
axes[0].grid(alpha=0.25)
axes[1].plot(xs, ratios, label="combined/target", color="#16a085", linewidth=2)
axes[1].axhline(1.0, color="#e67e22", linestyle="--", linewidth=1.2)
axes[1].set_ylabel("Ratio")
axes[1].legend(loc="upper right")
axes[1].grid(alpha=0.25)
axes[2].plot(xs, from_vol, label="from_volume", color="#e74c3c", linewidth=2)
axes[2].plot(xs, to_vol, label="to_volume", color="#27ae60", linewidth=2)
axes[2].plot(xs, gain, label="router_gain", color="#8e44ad", linewidth=1.5)
axes[2].set_ylabel("Control")
axes[2].set_xlabel("Seconds")
axes[2].legend(loc="upper right")
axes[2].grid(alpha=0.25)
fig.tight_layout()
fig.savefig({str(png_path)!r}, dpi=160)
plt.close(fig)
"""
            try:
                subprocess.run(["python3", "-c", script], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            except Exception:
                return {"json": json_path, "png": png_path}
            return {"json": json_path, "png": png_path}
        xs = [point["elapsed"] for point in telemetry]
        combined = [point["combined_rms"] for point in telemetry]
        target = [point["target_rms"] for point in telemetry]
        gain = [point["router_gain"] for point in telemetry]
        from_vol = [point["from_volume"] for point in telemetry]
        to_vol = [point["to_volume"] for point in telemetry]
        ratios = [c / max(1e-6, t) for c, t in zip(combined, target)]

        fig, axes = plt.subplots(3, 1, figsize=(8, 8), sharex=True)
        axes[0].plot(xs, combined, label="combined_rms", color="#0b84f3", linewidth=2)
        axes[0].plot(xs, target, label="target_rms", color="#f39c12", linestyle="--", linewidth=1.5)
        axes[0].set_ylabel("RMS")
        axes[0].legend(loc="upper right")
        axes[0].grid(alpha=0.25)

        axes[1].plot(xs, ratios, label="combined/target", color="#16a085", linewidth=2)
        axes[1].axhline(1.0, color="#e67e22", linestyle="--", linewidth=1.2)
        axes[1].set_ylabel("Ratio")
        axes[1].legend(loc="upper right")
        axes[1].grid(alpha=0.25)

        axes[2].plot(xs, from_vol, label="from_volume", color="#e74c3c", linewidth=2)
        axes[2].plot(xs, to_vol, label="to_volume", color="#27ae60", linewidth=2)
        axes[2].plot(xs, gain, label="router_gain", color="#8e44ad", linewidth=1.5)
        axes[2].set_ylabel("Control")
        axes[2].set_xlabel("Seconds")
        axes[2].legend(loc="upper right")
        axes[2].grid(alpha=0.25)

        fig.tight_layout()
        fig.savefig(png_path, dpi=160)
        plt.close(fig)

    return {"json": json_path, "png": png_path}


def sample_role_rms(role: str, *, seconds: float = 0.12, interval_ms: int = 20, port: int = PORT) -> float:
    cdp = ChromeCDP(port)
    page, _status = role_page_and_status(role, port=port)
    payload = cdp.eval(page, analyze_media_script(seconds, interval_ms=interval_ms))
    if isinstance(payload, dict):
        value = payload.get("avgRms")
        if isinstance(value, (int, float)):
            return float(value)
    return 0.0


def read_router_pid(pidfile: Path = ROUTER_PIDFILE) -> int | None:
    if not pidfile.exists():
        return None
    try:
        return int(pidfile.read_text().strip())
    except Exception:
        return None


def router_running(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def start_router_process(
    *,
    input_label: str,
    pair: str,
    blocksize: int,
    latency: str,
    gain: float,
    delay_seconds: float,
    low_gain: float,
    mid_gain: float,
    high_gain: float,
    pidfile: Path,
    logfile: Path,
    control_file: Path,
) -> dict[str, object]:
    pid = read_router_pid(pidfile)
    if router_running(pid):
        os.kill(pid, signal.SIGTERM)
        time.sleep(0.2)

    cmd = [
        sys.executable,
        str(SCRIPT_DIR / "djm_router.py"),
        "route",
        "--input",
        input_label,
        "--pair",
        pair,
        "--blocksize",
        str(blocksize),
        "--latency",
        latency,
        "--gain",
        str(gain),
        "--delay-seconds",
        str(delay_seconds),
        "--low-gain",
        str(low_gain),
        "--mid-gain",
        str(mid_gain),
        "--high-gain",
        str(high_gain),
        "--control-file",
        str(control_file),
    ]
    write_router_control(
        gain=gain,
        low_gain=low_gain,
        mid_gain=mid_gain,
        high_gain=high_gain,
        control_path=control_file,
    )
    with logfile.open("ab") as log:
        process = subprocess.Popen(  # noqa: S603
            cmd,
            cwd=str(SCRIPT_DIR.parent),
            stdout=log,
            stderr=log,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    pidfile.write_text(str(process.pid))
    return {"ok": True, "pid": process.pid, "log": str(logfile), "cmd": cmd}


def command_routed_start(args: argparse.Namespace) -> None:
    print(
        json.dumps(
            start_router_process(
                input_label=ROUTED_LABEL,
                pair=args.pair,
                blocksize=args.blocksize,
                latency=args.latency,
                gain=args.gain,
                delay_seconds=args.delay_seconds,
                low_gain=args.low_gain,
                mid_gain=args.mid_gain,
                high_gain=args.high_gain,
                pidfile=ROUTER_PIDFILE,
                logfile=ROUTER_LOG,
                control_file=ROUTER_CONTROL,
            ),
            indent=2,
        )
    )


def command_routed_stop(args: argparse.Namespace) -> None:
    pid = read_router_pid(ROUTER_PIDFILE)
    if not router_running(pid):
        print(json.dumps({"ok": True, "message": "router not running"}, indent=2))
        return
    os.kill(pid, signal.SIGTERM)
    ROUTER_PIDFILE.unlink(missing_ok=True)
    ROUTER_CONTROL.unlink(missing_ok=True)
    print(json.dumps({"ok": True, "stopped_pid": pid}, indent=2))


def command_routed_status(args: argparse.Namespace) -> None:
    pid = read_router_pid(ROUTER_PIDFILE)
    payload = {
        "pid": pid,
        "running": router_running(pid),
        "log": str(ROUTER_LOG),
    }
    if ROUTER_LOG.exists():
        payload["log_tail"] = ROUTER_LOG.read_text()[-1000:]
    if ROUTER_CONTROL.exists():
        try:
            payload["control"] = json.loads(ROUTER_CONTROL.read_text())
        except Exception:
            payload["control"] = ROUTER_CONTROL.read_text()
    print(json.dumps(payload, indent=2))


def command_routed_set_fx(args: argparse.Namespace) -> None:
    write_router_control(
        gain=args.gain,
        low_gain=args.low_gain,
        mid_gain=args.mid_gain,
        high_gain=args.high_gain,
        control_path=ROUTER_CONTROL,
    )
    payload = {"ok": True}
    if ROUTER_CONTROL.exists():
        payload["control"] = json.loads(ROUTER_CONTROL.read_text())
    print(json.dumps(payload, indent=2))


def command_direct_relay_start(args: argparse.Namespace) -> None:
    payload = start_router_process(
        input_label=DIRECT_RELAY_LABEL,
        pair=args.pair,
        blocksize=args.blocksize,
        latency=args.latency,
        gain=args.gain,
        delay_seconds=args.delay_seconds,
        low_gain=1.0,
        mid_gain=1.0,
        high_gain=1.0,
        pidfile=DIRECT_ROUTER_PIDFILE,
        logfile=DIRECT_ROUTER_LOG,
        control_file=DIRECT_ROUTER_CONTROL,
    )
    reapply_role_controls("direct", port=args.port)
    print(json.dumps(payload, indent=2))


def command_direct_relay_stop(args: argparse.Namespace) -> None:
    pid = read_router_pid(DIRECT_ROUTER_PIDFILE)
    if not router_running(pid):
        print(json.dumps({"ok": True, "message": "direct relay not running"}, indent=2))
        return
    os.kill(pid, signal.SIGTERM)
    DIRECT_ROUTER_PIDFILE.unlink(missing_ok=True)
    DIRECT_ROUTER_CONTROL.unlink(missing_ok=True)
    reapply_role_controls("direct", port=args.port)
    print(json.dumps({"ok": True, "stopped_pid": pid}, indent=2))


def command_direct_relay_status(args: argparse.Namespace) -> None:
    pid = read_router_pid(DIRECT_ROUTER_PIDFILE)
    payload = {
        "pid": pid,
        "running": router_running(pid),
        "log": str(DIRECT_ROUTER_LOG),
    }
    if DIRECT_ROUTER_LOG.exists():
        payload["log_tail"] = DIRECT_ROUTER_LOG.read_text()[-1000:]
    if DIRECT_ROUTER_CONTROL.exists():
        try:
            payload["control"] = json.loads(DIRECT_ROUTER_CONTROL.read_text())
        except Exception:
            payload["control"] = DIRECT_ROUTER_CONTROL.read_text()
    print(json.dumps(payload, indent=2))


def analyze_role(role: str, seconds: float, port: int = PORT) -> dict[str, object]:
    cdp = ChromeCDP(port)
    roles = resolve_roles(port)
    if role not in roles:
        raise SystemExit(f"Role not found: {role}")
    page, status = roles[role]
    analysis = cdp.eval(page, analyze_media_script(seconds))
    return {"role": role, "analysis": analysis, "status": status}


def extract_bpm(analysis_payload: dict[str, object]) -> float | None:
    bpm_payload = analysis_payload.get("bpm")
    if isinstance(bpm_payload, dict):
        value = bpm_payload.get("bpm")
        if isinstance(value, (int, float)):
            return float(value)
    return None


def normalize_bpm_pair(a: float | None, b: float | None) -> dict[str, float | None]:
    if a is None or b is None:
        return {"a": a, "b": b, "delta": None}
    candidates = []
    for ma in (0.5, 1.0, 2.0):
        for mb in (0.5, 1.0, 2.0):
            na = a * ma
            nb = b * mb
            delta = abs(na - nb)
            if 70 <= na <= 180 and 70 <= nb <= 180:
                candidates.append((delta, na, nb))
    if not candidates:
        delta = abs(a - b)
        return {"a": a, "b": b, "delta": delta}
    delta, na, nb = min(candidates, key=lambda item: item[0])
    return {"a": na, "b": nb, "delta": delta}


def extract_energy(analysis_payload: dict[str, object]) -> float:
    value = analysis_payload.get("rmsP95")
    if isinstance(value, (int, float)):
        return float(value)
    return 0.0


def recommend_transition(direct_analysis: dict[str, object], routed_analysis: dict[str, object]) -> dict[str, object]:
    direct_bpm = extract_bpm(direct_analysis)
    routed_bpm = extract_bpm(routed_analysis)
    normalized = normalize_bpm_pair(direct_bpm, routed_bpm)
    direct_energy = extract_energy(direct_analysis)
    routed_energy = extract_energy(routed_analysis)
    energy_delta = abs(direct_energy - routed_energy)
    bpm_delta = normalized.get("delta")

    if bpm_delta is None:
        return {
            "transition": "manual",
            "reason": "missing BPM estimate",
        }
    if bpm_delta <= 3 and energy_delta <= 0.12:
        return {
            "transition": "bass-swap",
            "reason": "close BPM and similar energy; phrase bass swap is safer than a hard cut",
            "normalized_bpm": normalized,
            "energy_delta": energy_delta,
        }
    if bpm_delta <= 6:
        return {
            "transition": "loop-roll-swap",
            "reason": "moderate BPM gap; use creative cover transition",
            "normalized_bpm": normalized,
            "energy_delta": energy_delta,
        }
    return {
        "transition": "power-off-swap",
        "reason": "large BPM gap; abrupt reset transition is safer than blending",
        "normalized_bpm": normalized,
        "energy_delta": energy_delta,
    }


def command_analyze(args: argparse.Namespace) -> None:
    direct = analyze_role("direct", args.seconds, port=args.port)
    routed = analyze_role("routed", args.seconds, port=args.port)
    direct_analysis = direct.get("analysis") if isinstance(direct.get("analysis"), dict) else {}
    routed_analysis = routed.get("analysis") if isinstance(routed.get("analysis"), dict) else {}
    result = {
        "direct": direct,
        "routed": routed,
        "recommendation": recommend_transition(direct_analysis, routed_analysis),
    }
    print(json.dumps(result, indent=2))


def command_scan_bpm(args: argparse.Namespace) -> None:
    all_tracks, status = playlist_tracks_for_role(args.role, port=args.port)
    start = max(0, args.start_index)
    stop = len(all_tracks) if args.limit is None else min(len(all_tracks), start + args.limit)
    target_tracks = all_tracks[start:stop]

    current_title = str(status.get("title", "")).replace(" | YouTube Music", "").strip()
    original_index = None
    for track in all_tracks:
        if isinstance(track, dict) and track.get("title") == current_title:
            original_index = int(track["index"])
            break

    results: list[dict[str, object]] = []
    for track in target_tracks:
        if not isinstance(track, dict):
            continue
        choose_role_track(args.role, index=int(track["index"]), settle_seconds=args.settle_seconds, port=args.port)
        analysis_payload = analyze_role(args.role, args.seconds, port=args.port)
        analysis = analysis_payload.get("analysis") if isinstance(analysis_payload.get("analysis"), dict) else {}
        bpm_payload = analysis.get("bpm") if isinstance(analysis, dict) else None
        results.append(
            {
                "index": track.get("index"),
                "title": track.get("title"),
                "subtitle": track.get("subtitle"),
                "url": track.get("url"),
                "bpm": bpm_payload,
                "energy": {
                    "rmsP95": analysis.get("rmsP95"),
                    "avgRms": analysis.get("avgRms"),
                    "avgCentroidHz": analysis.get("avgCentroidHz"),
                    "fluxMean": analysis.get("fluxMean"),
                },
            }
        )

    restored = None
    if original_index is not None:
        restored = choose_role_track(args.role, index=original_index, settle_seconds=args.settle_seconds, port=args.port)

    print(
        json.dumps(
            {
                "role": args.role,
                "playlist_count": len(all_tracks),
                "scanned_count": len(results),
                "start_index": start,
                "stop_index": stop,
                "results": results,
                "restored": restored,
            },
            indent=2,
        )
    )


def command_build_index(args: argparse.Namespace) -> None:
    all_tracks, status = playlist_tracks_for_role(args.role, port=args.port)
    start = max(0, args.start_index)
    stop = len(all_tracks) if args.limit is None else min(len(all_tracks), start + args.limit)
    target_tracks = all_tracks[start:stop]
    current_title = str(status.get("playerBarTitle") or status.get("title", "")).replace(" | YouTube Music", "").strip()
    original_index = None
    for track in all_tracks:
        if isinstance(track, dict) and track.get("title") == current_title:
            original_index = int(track["index"])
            break

    output_path = Path(args.output)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    records: list[dict[str, object]] = []
    for track in target_tracks:
        record = {
            "index": track.get("index"),
            "title": track.get("title"),
            "subtitle": track.get("subtitle"),
            "primary_artist": primary_artist(track),
            "url": track.get("url"),
            "online": None,
            "local_scan": None,
        }
        try:
            online = resolve_online_track_metadata(track)
        except Exception as exc:
            online = {"status": "error", "error": str(exc), "query": str(track.get("title") or "")}
        record["online"] = online

        need_local = args.scan_missing and (not isinstance(online, dict) or online.get("status") != "ok")
        if need_local:
            choose_role_track(args.role, index=int(track["index"]), settle_seconds=args.settle_seconds, port=args.port)
            analysis_payload = analyze_role(args.role, args.seconds, port=args.port)
            analysis = analysis_payload.get("analysis") if isinstance(analysis_payload.get("analysis"), dict) else {}
            record["local_scan"] = analysis

        records.append(record)
        if args.pause_between > 0:
            time.sleep(args.pause_between)

    restored = None
    if original_index is not None and args.restore_original:
        restored = choose_role_track(args.role, index=original_index, settle_seconds=args.settle_seconds, port=args.port)

    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "role": args.role,
        "playlist_count": len(all_tracks),
        "start_index": start,
        "stop_index": stop,
        "records": records,
        "restored": restored,
    }
    output_path.write_text(json.dumps(payload, indent=2) + "\n")
    print(
        json.dumps(
            {
                "ok": True,
                "output": str(output_path),
                "record_count": len(records),
                "online_ok": sum(1 for record in records if isinstance(record.get("online"), dict) and record["online"].get("status") == "ok"),
                "online_missing": sum(1 for record in records if isinstance(record.get("online"), dict) and record["online"].get("status") != "ok"),
            },
            indent=2,
        )
    )


def command_recommend_next(args: argparse.Namespace) -> None:
    payload = load_index(Path(args.index_path))
    print(
        json.dumps(
            recommend_candidates(
                payload,
                from_role=args.from_role,
                to_role=args.to_role,
                port=args.port,
                limit=args.limit,
            ),
            indent=2,
        )
    )


def command_choose_best_next(args: argparse.Namespace) -> None:
    payload = load_index(Path(args.index_path))
    recommendation = recommend_candidates(
        payload,
        from_role=args.from_role,
        to_role=args.to_role,
        port=args.port,
        limit=max(args.limit, 1),
    )
    suggestions = recommendation.get("recommendations") or []
    if not suggestions:
        raise SystemExit("No recommendations available")
    best = suggestions[0]
    if float(best["score"]) < args.min_score:
        raise SystemExit(
            f"Best candidate score {best['score']:.2f} is below min-score {args.min_score:.2f}"
        )
    chosen_record = next(record for record in payload["records"] if int(record.get("index", -1)) == int(best["index"]))
    chosen = choose_role_track(
        args.to_role,
        index=int(best["index"]),
        settle_seconds=args.settle_seconds,
        port=args.port,
    )
    if args.auto_cue:
        analyze_track_structure(chosen_record)
    cue_seconds = recommended_entry_seconds(chosen_record)
    cue_result = None
    if args.auto_cue:
        cdp = ChromeCDP(args.port)
        page, _status = role_page_and_status(args.to_role, port=args.port)
        cue_result = cdp.eval(page, transport_script(action="seek-abs", seconds=cue_seconds))
        time.sleep(args.settle_seconds)
        readiness = ensure_role_playing(args.to_role, port=args.port, timeout=max(2.5, args.settle_seconds + 1.0))
        if isinstance(cue_result, dict):
            cue_result["readiness"] = readiness
    print(
        json.dumps(
            {
                "recommendation": recommendation["from_track"],
                "chosen_candidate": best,
                "suggested_entry_seconds": cue_seconds,
                "choose_result": chosen,
                "cue_result": cue_result,
            },
            indent=2,
        )
    )


def resolve_track_record(
    *,
    role: str,
    title: str | None,
    index: int | None,
    port: int,
    index_path: str | None,
) -> tuple[dict[str, object], dict[str, object], dict[str, object] | None]:
    index_payload = None
    if index_path:
        path = Path(index_path)
        if path.exists():
            index_payload = load_index(path)
    if title is None and index is None:
        record, status = current_track_record_for_role(role, port=port, index_payload=index_payload)
        return record, status, index_payload

    tracks, status = playlist_tracks_for_role(role, port=port)
    match = None
    if index is not None:
        for track in tracks:
            if int(track.get("index", -1)) == int(index):
                match = dict(track)
                break
    else:
        desired = normalize_title(title or "")
        best: tuple[float, dict[str, object]] | None = None
        for track in tracks:
            score = title_match_score(desired, str(track.get("title") or ""))
            if best is None or score > best[0]:
                best = (score, dict(track))
        if best and best[0] >= 0.68:
            match = best[1]
    if match is None:
        raise SystemExit("Could not resolve the requested playlist track")
    if index_payload:
        merged = match_index_record(index_payload, match)
        if merged:
            resolved = dict(merged)
            for key, value in match.items():
                if resolved.get(key) in (None, "", []):
                    resolved[key] = value
            match = resolved
    return match, status, index_payload


def command_stem_prep(args: argparse.Namespace) -> None:
    record, status, _index_payload = resolve_track_record(
        role=args.role,
        title=args.title,
        index=args.index,
        port=args.port,
        index_path=args.index_path,
    )
    metadata = analyze_prepared_stems(record)
    print(
        json.dumps(
            {
                "role": args.role,
                "live_status": status,
                "track": record,
                "stem_metadata": metadata,
            },
            indent=2,
        )
    )


def command_stem_status(args: argparse.Namespace) -> None:
    record, status, _index_payload = resolve_track_record(
        role=args.role,
        title=args.title,
        index=args.index,
        port=args.port,
        index_path=args.index_path,
    )
    metadata = stem_metadata_for_record(record)
    print(
        json.dumps(
            {
                "role": args.role,
                "live_status": status,
                "track": record,
                "source_audio": str(stem_source_path(record)),
                "preview_audio": str(stem_preview_path(record)),
                "stems": {name: str(path) for name, path in stem_paths(record).items()},
                "stem_metadata": metadata,
            },
            indent=2,
        )
    )


def command_detect_transition_windows(args: argparse.Namespace) -> None:
    payload = load_index(Path(args.index_path))
    roles = resolve_roles(args.port)
    if args.from_role not in roles or args.to_role not in roles:
        raise SystemExit("Both roles must be live")
    source_record, _source_status = current_track_record_for_role(args.from_role, port=args.port, index_payload=payload)
    target_record, _target_status = current_track_record_for_role(args.to_role, port=args.port, index_payload=payload)
    if args.prepare_stems:
        analyze_prepared_stems(target_record)
    detection = detect_transition_windows_between(source_record, target_record)
    print(json.dumps(detection, indent=2))


def command_prewarm(args: argparse.Namespace) -> None:
    payload = load_index(Path(args.index_path))
    source_record, source_status = current_track_record_for_role(args.from_role, port=args.port, index_payload=payload)
    recommendation = recommend_candidates(
        payload,
        from_role=args.from_role,
        to_role=args.to_role,
        port=args.port,
        limit=max(1, args.limit),
    )
    prepared: list[dict[str, object]] = []
    analyze_track_structure(source_record)
    if args.prepare_stems:
        analyze_prepared_stems(source_record)
    for candidate in recommendation.get("recommendations", []):
        if not isinstance(candidate, dict):
            continue
        index_value = candidate.get("index")
        if not isinstance(index_value, int):
            continue
        record = next((item for item in payload["records"] if isinstance(item, dict) and int(item.get("index", -1)) == index_value), None)
        if not isinstance(record, dict):
            continue
        structure = analyze_track_structure(record)
        stems_ready = False
        if args.prepare_stems:
            analyze_prepared_stems(record)
            stems_ready = True
        prepared.append(
            {
                "title": record.get("title"),
                "index": record.get("index"),
                "suggested_entry_seconds": recommended_entry_seconds(record),
                "structure_duration_seconds": ((structure.get("analysis") or {}) if isinstance(structure, dict) else {}).get("duration_seconds"),
                "stems_prepared": stems_ready,
                "score": candidate.get("score"),
            }
        )
    print(
        json.dumps(
            {
                "source_track": source_record,
                "source_status": source_status,
                "prepared_candidates": prepared,
            },
            indent=2,
        )
    )


def command_stem_render(args: argparse.Namespace) -> None:
    record, status, _index_payload = resolve_track_record(
        role=args.role,
        title=args.title,
        index=args.index,
        port=args.port,
        index_path=args.index_path,
    )
    preset_gains = {
        "instrumental": {"vocals": 0.0, "drums": 1.0, "bass": 1.0, "other": 1.0},
        "drums-bass": {"vocals": 0.0, "drums": 1.0, "bass": 1.0, "other": 0.35},
        "drums-only": {"vocals": 0.0, "drums": 1.0, "bass": 0.0, "other": 0.0},
        "acapella": {"vocals": 1.0, "drums": 0.0, "bass": 0.0, "other": 0.0},
        "no-bass": {"vocals": 1.0, "drums": 1.0, "bass": 0.0, "other": 1.0},
    }[args.preset]
    output = render_stem_mix(
        record,
        vocals=args.vocals if args.vocals is not None else preset_gains["vocals"],
        drums=args.drums if args.drums is not None else preset_gains["drums"],
        bass=args.bass if args.bass is not None else preset_gains["bass"],
        other=args.other if args.other is not None else preset_gains["other"],
    )
    metadata = stem_metadata_for_record(record) or analyze_prepared_stems(record)
    print(
        json.dumps(
            {
                "role": args.role,
                "live_status": status,
                "track": record,
                "preset": args.preset,
                "output": str(output),
                "suggested_entry_seconds": recommended_entry_seconds(record),
                "stem_metadata": metadata,
            },
            indent=2,
        )
    )


def phrase_wait_seconds(current_time: float, bpm: float, beats: int = 8) -> float:
    beat = 60.0 / bpm
    phrase = beat * beats
    remainder = current_time % phrase
    return phrase - remainder if remainder > 0 else 0.0


def choose_live_transition_pairing(
    detection: dict[str, object],
    *,
    current_source_time: float,
    min_lead_seconds: float = 1.0,
    max_wait_seconds: float = 48.0,
) -> dict[str, object]:
    pairings = detection.get("pairings")
    if not isinstance(pairings, list) or not pairings:
        raise SystemExit("No transition pairings available")
    future: list[dict[str, object]] = []
    fallback: list[dict[str, object]] = []
    for pairing in pairings:
        if not isinstance(pairing, dict):
            continue
        boundary = pairing.get("source_boundary_seconds")
        if not isinstance(boundary, (int, float)):
            continue
        delta = float(boundary) - current_source_time
        if delta >= min_lead_seconds and delta <= max_wait_seconds:
            enriched = dict(pairing)
            enriched["wait_seconds"] = round(delta, 3)
            future.append(enriched)
        elif delta >= -2.0:
            enriched = dict(pairing)
            enriched["wait_seconds"] = max(0.0, round(delta, 3))
            fallback.append(enriched)
    if future:
        return max(future, key=lambda item: float(item.get("score", 0.0)))
    if fallback:
        return max(fallback, key=lambda item: float(item.get("score", 0.0)))
    best = pairings[0]
    if not isinstance(best, dict):
        raise SystemExit("Invalid transition pairing payload")
    chosen = dict(best)
    chosen["wait_seconds"] = 0.0
    return chosen


def mapped_live_source_time(
    structure: dict[str, object],
    status: dict[str, object],
) -> tuple[float | None, dict[str, float | bool]]:
    analysis = structure.get("analysis") if isinstance(structure.get("analysis"), dict) else {}
    analyzed_duration = analysis.get("duration_seconds")
    duration_list = status.get("duration") if isinstance(status, dict) else None
    current_time_list = status.get("currentTime") if isinstance(status, dict) else None
    live_duration = float(duration_list[0]) if duration_list else None
    live_current_time = float(current_time_list[0]) if current_time_list else None
    if live_current_time is None or not isinstance(analyzed_duration, (int, float)):
        return None, {"usable": False}
    analyzed_duration = float(analyzed_duration)
    if live_duration and live_duration > 1e-3:
        ratio = analyzed_duration / live_duration
        if 0.67 <= ratio <= 1.5:
            return live_current_time * ratio, {
                "usable": True,
                "scale": ratio,
                "ratio": ratio,
                "live_duration": live_duration,
                "analyzed_duration": analyzed_duration,
            }
        return None, {
            "usable": False,
            "ratio": ratio,
            "live_duration": live_duration,
            "analyzed_duration": analyzed_duration,
        }
    return live_current_time, {
        "usable": True,
        "ratio": 1.0,
        "live_duration": 0.0,
        "analyzed_duration": analyzed_duration,
    }


def preset_args_for_pairing(pairing: dict[str, object], args: argparse.Namespace) -> argparse.Namespace:
    transition = str(pairing.get("recommended_transition") or "transform-swap")
    source_label = str(pairing.get("source_label") or "")
    target_label = str(pairing.get("target_label") or "")

    if transition == "bass-swap":
        fade_seconds = 4.6 if source_label == "outro" and target_label == "intro" else max(4.0, min(6.0, args.seconds))
        return argparse.Namespace(
            name="bass-swap",
            from_role=args.from_role,
            to_role=args.to_role,
            effect_seconds=0.0,
            lead_in=0.0,
            fade_seconds=fade_seconds,
            steps=max(10, min(14, args.steps)),
            loop_seconds=0.5,
            gate_ms=125,
            port=args.port,
        )
    if transition == "loop-roll-swap":
        effect_seconds = 0.85 if target_label == "intro" else 1.0
        return argparse.Namespace(
            name="loop-roll-swap",
            from_role=args.from_role,
            to_role=args.to_role,
            effect_seconds=effect_seconds,
            lead_in=0.12,
            fade_seconds=1.3,
            steps=max(8, min(12, args.steps)),
            loop_seconds=0.5,
            gate_ms=100,
            port=args.port,
        )
    if transition == "power-off-swap":
        return argparse.Namespace(
            name="transform-swap",
            from_role=args.from_role,
            to_role=args.to_role,
            effect_seconds=0.8,
            lead_in=0.1,
            fade_seconds=1.0,
            steps=max(8, min(12, args.steps)),
            loop_seconds=0.5,
            gate_ms=90,
            port=args.port,
        )
    return argparse.Namespace(
        name="transform-swap",
        from_role=args.from_role,
        to_role=args.to_role,
        effect_seconds=0.8,
        lead_in=0.1,
        fade_seconds=1.0,
        steps=max(8, min(12, args.steps)),
        loop_seconds=0.5,
        gate_ms=90,
        port=args.port,
    )


def command_assist(args: argparse.Namespace) -> None:
    index_payload = None
    index_path = Path(args.index_path)
    if index_path.exists():
        index_payload = load_index(index_path)
    analysis_from = analyze_role(args.from_role, args.analyze_seconds, port=args.port)
    analysis_to = analyze_role(args.to_role, args.analyze_seconds, port=args.port)
    from_analysis = analysis_from.get("analysis") if isinstance(analysis_from.get("analysis"), dict) else {}
    to_analysis = analysis_to.get("analysis") if isinstance(analysis_to.get("analysis"), dict) else {}
    from_bpm = ((from_analysis.get("bpm") or {}) if isinstance(from_analysis, dict) else {})
    to_bpm = ((to_analysis.get("bpm") or {}) if isinstance(to_analysis, dict) else {})
    source_record = None
    target_record = None
    structure_plan = None
    preset_namespace = None
    cue_result = None
    if index_payload:
        try:
            source_record, source_status = current_track_record_for_role(args.from_role, port=args.port, index_payload=index_payload)
            target_record, _target_status = current_track_record_for_role(args.to_role, port=args.port, index_payload=index_payload)
            detection = detect_transition_windows_between(source_record, target_record)
            mapped_time, timing_meta = mapped_live_source_time(detection.get("source_structure") if isinstance(detection, dict) else {}, source_status)
            if mapped_time is not None:
                structure_plan = choose_live_transition_pairing(
                    detection,
                    current_source_time=mapped_time,
                    min_lead_seconds=max(0.75, float(args.min_structure_lead)),
                    max_wait_seconds=max(8.0, float(args.max_structure_wait)),
                )
                if isinstance(structure_plan, dict):
                    structure_plan["timing_meta"] = timing_meta
                    preset_namespace = preset_args_for_pairing(structure_plan, args)
            else:
                structure_plan = {"timing_meta": timing_meta, "warning": "live duration does not match analyzed structure closely enough"}
            target_entry_seconds = structure_plan.get("target_entry_seconds")
            if isinstance(target_entry_seconds, (int, float)):
                cdp = ChromeCDP(args.port)
                page, _status = role_page_and_status(args.to_role, port=args.port)
                cue_result = cdp.eval(page, transport_script(action="seek-abs", seconds=float(target_entry_seconds)))
                time.sleep(min(1.0, args.analyze_seconds / 3))
                readiness = ensure_role_playing(args.to_role, port=args.port, timeout=3.5)
                if isinstance(cue_result, dict):
                    cue_result["readiness"] = readiness
        except Exception as exc:
            structure_plan = {"error": str(exc)}

    recommendation = recommend_transition(
        from_analysis if args.from_role == "direct" else to_analysis,
        to_analysis if args.to_role == "routed" else from_analysis,
    )

    wait_seconds = 0.0
    from_status = analysis_from.get("status") or {}
    if structure_plan and isinstance(structure_plan, dict) and structure_plan.get("wait_seconds") is not None:
        wait_seconds = float(structure_plan["wait_seconds"])
        if wait_seconds > 0:
            time.sleep(wait_seconds)
    elif args.wait_phrase and isinstance(from_bpm, dict) and from_bpm.get("bpm"):
        current_time_list = from_status.get("currentTime") if isinstance(from_status, dict) else None
        current_time = float(current_time_list[0]) if current_time_list else 0.0
        wait_seconds = min(16.0, phrase_wait_seconds(current_time, float(from_bpm["bpm"]), beats=args.phrase_beats))
        if wait_seconds > 0:
            time.sleep(wait_seconds)

    if args.to_role == "routed":
        write_router_control(low_gain=args.incoming_low_gain, mid_gain=1.0, high_gain=1.05)
    chosen_mode = args.mode
    if args.mode == "auto":
        chosen_mode = "staged" if recommendation["transition"] == "staged" else "crossfade"

    if preset_namespace is not None:
        command_preset(preset_namespace)
        if args.to_role == "routed":
            write_router_control(low_gain=1.0)
        print(
            json.dumps(
                {
                    "ok": True,
                    "wait_seconds": wait_seconds,
                    "from_bpm": from_bpm,
                    "to_bpm": to_bpm,
                    "recommendation": recommendation,
                    "structure_plan": structure_plan,
                    "cue_result": cue_result,
                    "source_track": source_record,
                    "target_track": target_record,
                },
                indent=2,
            )
        )
        return

    if recommendation["transition"] == "loop-roll-swap":
        command_preset(
            argparse.Namespace(
                name="loop-roll-swap",
                from_role=args.from_role,
                to_role=args.to_role,
                effect_seconds=2.0,
                lead_in=0.6,
                fade_seconds=max(3.0, min(6.0, args.seconds)),
                steps=max(16, min(32, args.steps)),
                loop_seconds=0.5,
                gate_ms=125,
                port=args.port,
            )
        )
    elif recommendation["transition"] == "bass-swap":
        command_preset(
            argparse.Namespace(
                name="bass-swap",
                from_role=args.from_role,
                to_role=args.to_role,
                effect_seconds=0.0,
                lead_in=0.0,
                fade_seconds=max(5.0, min(8.0, args.seconds)),
                steps=max(10, min(18, args.steps)),
                loop_seconds=0.5,
                gate_ms=125,
                port=args.port,
            )
        )
    elif recommendation["transition"] == "power-off-swap":
        command_preset(
            argparse.Namespace(
                name="power-off-swap",
                from_role=args.from_role,
                to_role=args.to_role,
                effect_seconds=2.0,
                lead_in=0.5,
                fade_seconds=max(2.5, min(5.0, args.seconds)),
                steps=max(16, min(24, args.steps)),
                loop_seconds=0.5,
                gate_ms=125,
                port=args.port,
            )
        )
    else:
        command_fade(
            argparse.Namespace(
                from_role=args.from_role,
                to_role=args.to_role,
                mode=chosen_mode,
                seconds=args.seconds,
                steps=args.steps,
                port=args.port,
            )
        )
    if args.to_role == "routed":
        write_router_control(low_gain=1.0)
    print(
        json.dumps(
            {
                "ok": True,
                "wait_seconds": wait_seconds,
                "from_bpm": from_bpm,
                "to_bpm": to_bpm,
                "recommendation": recommendation,
                "structure_plan": structure_plan,
                "cue_result": cue_result,
            },
            indent=2,
        )
    )


def effect_script(effect: str, *, seconds: float, loop_seconds: float, gate_ms: int) -> str:
    if effect == "loop-roll":
        return f"""
(() => {{
  const element = document.querySelector('audio,video');
  if (!element) return {{ ok: false, error: 'no-media-element' }};
  const startTime = element.currentTime;
  const startedAt = performance.now();
  const durationMs = {seconds * 1000!r};
  const loopSeconds = {loop_seconds!r};
  window.__codexEffectTimer && clearInterval(window.__codexEffectTimer);
  window.__codexEffectFinish && clearTimeout(window.__codexEffectFinish);
  window.__codexEffectTimer = setInterval(() => {{
    const elapsed = (performance.now() - startedAt) / 1000;
    const loopEnd = startTime + loopSeconds;
    if (element.currentTime >= loopEnd || element.currentTime < startTime) {{
      element.currentTime = startTime;
    }}
    if (elapsed >= durationMs / 1000) {{
      clearInterval(window.__codexEffectTimer);
    }}
  }}, 25);
  window.__codexEffectFinish = setTimeout(() => {{
    const elapsed = (performance.now() - startedAt) / 1000;
    clearInterval(window.__codexEffectTimer);
    element.currentTime = startTime + elapsed;
  }}, durationMs);
  return {{ ok: true, effect: 'loop-roll', startTime, loopSeconds, durationMs }};
}})()
""".strip()
    if effect == "power-off":
        return f"""
(() => {{
  const element = document.querySelector('audio,video');
  if (!element) return {{ ok: false, error: 'no-media-element' }};
  const durationMs = {seconds * 1000!r};
  const startedAt = performance.now();
  const startRate = element.playbackRate || 1;
  window.__codexEffectTimer && clearInterval(window.__codexEffectTimer);
  window.__codexEffectTimer = setInterval(() => {{
    const progress = Math.min(1, (performance.now() - startedAt) / durationMs);
    const rate = Math.max(0.1, startRate * (1 - 0.85 * progress));
    element.playbackRate = rate;
    if (progress >= 1) clearInterval(window.__codexEffectTimer);
  }}, 30);
  return {{ ok: true, effect: 'power-off', durationMs, startRate }};
}})()
""".strip()
    if effect == "transform":
        return f"""
(() => {{
  const element = document.querySelector('audio,video');
  if (!element) return {{ ok: false, error: 'no-media-element' }};
  const durationMs = {seconds * 1000!r};
  const gateMs = {gate_ms!r};
  const startVolume = element.volume;
  const startedAt = performance.now();
  let on = true;
  window.__codexEffectTimer && clearInterval(window.__codexEffectTimer);
  window.__codexEffectFinish && clearTimeout(window.__codexEffectFinish);
  window.__codexEffectTimer = setInterval(() => {{
    on = !on;
    element.volume = on ? startVolume : 0;
  }}, gateMs);
  window.__codexEffectFinish = setTimeout(() => {{
    clearInterval(window.__codexEffectTimer);
    element.volume = startVolume;
  }}, durationMs);
  return {{ ok: true, effect: 'transform', durationMs, gateMs }};
}})()
""".strip()
    raise SystemExit(f"Unsupported effect: {effect}")


def run_effect(role: str, *, effect: str, seconds: float, loop_seconds: float, gate_ms: int, port: int = PORT) -> dict[str, object]:
    cdp = ChromeCDP(port)
    roles = resolve_roles(port)
    if role not in roles:
        raise SystemExit(f"Role not found: {role}")
    page, status = roles[role]
    result = cdp.eval(page, effect_script(effect, seconds=seconds, loop_seconds=loop_seconds, gate_ms=gate_ms))
    return {"role": role, "effect": result, "status": status}


def command_effect(args: argparse.Namespace) -> None:
    print(
        json.dumps(
            run_effect(
                args.role,
                effect=args.effect,
                seconds=args.seconds,
                loop_seconds=args.loop_seconds,
                gate_ms=args.gate_ms,
                port=args.port,
            ),
            indent=2,
        )
    )


def command_preset(args: argparse.Namespace) -> None:
    start = time.perf_counter()
    roles = resolve_roles(args.port)
    cdp = ChromeCDP(args.port)
    queue_from = ensure_queue_locked(args.from_role, port=args.port, cdp=cdp, roles=roles)
    queue_to = ensure_queue_locked(args.to_role, port=args.port, cdp=cdp, roles=roles)
    readiness = ensure_role_playing(args.to_role, port=args.port, timeout=3.0)
    if args.name == "bass-swap":
        payload = run_bass_swap_transition(
            args.from_role,
            args.to_role,
            seconds=args.fade_seconds,
            steps=args.steps,
            port=args.port,
        )
        payload["debug"] = {
            "queue_from": queue_from,
            "queue_to": queue_to,
            "incoming_readiness": readiness,
            "elapsed_seconds": round(time.perf_counter() - start, 3),
        }
        print(json.dumps(payload, indent=2))
        return
    if args.name == "loop-roll-swap":
        effect_result = run_effect(
            args.from_role,
            effect="loop-roll",
            seconds=args.effect_seconds,
            loop_seconds=args.loop_seconds,
            gate_ms=args.gate_ms,
            port=args.port,
        )
        time.sleep(max(0.0, args.lead_in))
        fade_payload = run_fade(
            argparse.Namespace(
                from_role=args.from_role,
                to_role=args.to_role,
                mode="crossfade",
                seconds=args.fade_seconds,
                steps=args.steps,
                port=args.port,
            )
        )
        payload = {
            "preset": args.name,
            "effect": effect_result,
            "fade": fade_payload,
            "debug": {
                "queue_from": queue_from,
                "queue_to": queue_to,
                "incoming_readiness": readiness,
                "elapsed_seconds": round(time.perf_counter() - start, 3),
            },
        }
        print(json.dumps(payload, indent=2))
        return
    if args.name == "power-off-swap":
        effect_result = run_effect(
            args.from_role,
            effect="power-off",
            seconds=args.effect_seconds,
            loop_seconds=args.loop_seconds,
            gate_ms=args.gate_ms,
            port=args.port,
        )
        time.sleep(max(0.0, args.lead_in))
        fade_payload = run_fade(
            argparse.Namespace(
                from_role=args.from_role,
                to_role=args.to_role,
                mode="crossfade",
                seconds=args.fade_seconds,
                steps=args.steps,
                port=args.port,
            )
        )
        payload = {
            "preset": args.name,
            "effect": effect_result,
            "fade": fade_payload,
            "debug": {
                "queue_from": queue_from,
                "queue_to": queue_to,
                "incoming_readiness": readiness,
                "elapsed_seconds": round(time.perf_counter() - start, 3),
            },
        }
        print(json.dumps(payload, indent=2))
        return
    if args.name == "transform-swap":
        effect_result = run_effect(
            args.from_role,
            effect="transform",
            seconds=args.effect_seconds,
            loop_seconds=args.loop_seconds,
            gate_ms=args.gate_ms,
            port=args.port,
        )
        time.sleep(max(0.0, args.lead_in))
        fade_payload = run_fade(
            argparse.Namespace(
                from_role=args.from_role,
                to_role=args.to_role,
                mode="crossfade",
                seconds=max(0.35, float(args.fade_seconds)),
                steps=max(6, int(args.steps)),
                port=args.port,
            )
        )
        payload = {
            "preset": args.name,
            "effect": effect_result,
            "fade": fade_payload,
            "debug": {
                "queue_from": queue_from,
                "queue_to": queue_to,
                "incoming_readiness": readiness,
                "elapsed_seconds": round(time.perf_counter() - start, 3),
            },
        }
        print(json.dumps(payload, indent=2))
        return
    raise SystemExit(f"Unsupported preset: {args.name}")


def command_watch(args: argparse.Namespace) -> None:
    start = time.monotonic()
    samples: list[dict[str, object]] = []
    while True:
        elapsed = time.monotonic() - start
        snapshot: dict[str, object] = {"elapsed": round(elapsed, 3)}
        roles = resolve_roles(args.port)
        for role, (_page, status) in roles.items():
            snapshot[role] = {
                "title": status.get("title"),
                "currentTime": status.get("currentTime"),
                "volume": status.get("volume"),
                "playbackRate": status.get("playbackRate"),
                "paused": status.get("paused"),
            }
        samples.append(snapshot)
        if elapsed >= args.seconds:
            break
        time.sleep(args.interval)
    print(json.dumps(samples, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    status = sub.add_parser("status")
    status.add_argument("--port", type=int, default=PORT)
    status.set_defaults(func=command_status)

    hot = sub.add_parser("hot", help="Set one role hot and the other silent")
    hot.add_argument("role", choices=["direct", "routed"])
    hot.add_argument("--port", type=int, default=PORT)
    hot.set_defaults(func=command_hot)

    lock_queue = sub.add_parser("lock-queue", help="Force repeat/shuffle into the stable queue state")
    lock_queue.add_argument("--role", choices=["direct", "routed"], required=True)
    lock_queue.add_argument("--port", type=int, default=PORT)
    lock_queue.set_defaults(func=command_lock_queue)

    playlist = sub.add_parser("playlist", help="List playlist tracks visible in one live role")
    playlist.add_argument("--role", choices=["direct", "routed"], required=True)
    playlist.add_argument("--port", type=int, default=PORT)
    playlist.set_defaults(func=command_playlist)

    choose = sub.add_parser("choose", help="Choose a playlist track in one live role by title or index")
    choose.add_argument("--role", choices=["direct", "routed"], required=True)
    choose.add_argument("--title", help="Case-insensitive title substring")
    choose.add_argument("--index", type=int, help="Visible playlist index")
    choose.add_argument("--settle-seconds", type=float, default=1.5)
    choose.add_argument("--port", type=int, default=PORT)
    choose.set_defaults(func=command_choose)

    transport = sub.add_parser("transport", help="Play/pause/next/prev/seek on one live role")
    transport.add_argument("--role", choices=["direct", "routed"], required=True)
    transport.add_argument("--action", choices=["play", "pause", "next", "prev", "seek-abs", "seek-rel"], required=True)
    transport.add_argument("--seconds", type=float, help="Used for seek-abs/seek-rel")
    transport.add_argument("--settle-seconds", type=float, default=0.8)
    transport.add_argument("--port", type=int, default=PORT)
    transport.set_defaults(func=command_transport)

    fade = sub.add_parser("fade", help="Fade between the live direct/routed tabs by role")
    fade.add_argument("--from-role", choices=["direct", "routed"], required=True)
    fade.add_argument("--to-role", choices=["direct", "routed"], required=True)
    fade.add_argument("--mode", choices=["staged", "crossfade"], default="staged")
    fade.add_argument("--seconds", type=float, default=12.0)
    fade.add_argument("--steps", type=int, default=48)
    fade.add_argument("--port", type=int, default=PORT)
    fade.set_defaults(func=command_fade)

    routed_start = sub.add_parser("routed-start", help="Start the routed BlackHole -> DJM leg with FX")
    routed_start.add_argument("--pair", default="5/6")
    routed_start.add_argument("--blocksize", type=int, default=1024)
    routed_start.add_argument("--latency", choices=["low", "high"], default="high")
    routed_start.add_argument("--gain", type=float, default=1.35)
    routed_start.add_argument("--delay-seconds", type=float, default=0.0)
    routed_start.add_argument("--low-gain", type=float, default=1.0)
    routed_start.add_argument("--mid-gain", type=float, default=1.0)
    routed_start.add_argument("--high-gain", type=float, default=1.0)
    routed_start.set_defaults(func=command_routed_start)

    routed_stop = sub.add_parser("routed-stop")
    routed_stop.set_defaults(func=command_routed_stop)

    routed_status = sub.add_parser("routed-status")
    routed_status.set_defaults(func=command_routed_status)

    routed_set = sub.add_parser("routed-set-fx", help="Update live gain/EQ on the routed leg")
    routed_set.add_argument("--gain", type=float)
    routed_set.add_argument("--low-gain", type=float)
    routed_set.add_argument("--mid-gain", type=float)
    routed_set.add_argument("--high-gain", type=float)
    routed_set.set_defaults(func=command_routed_set_fx)

    direct_relay_start = sub.add_parser("direct-relay-start", help="Start the matched-latency direct leg via BlackHole 16ch -> DJM")
    direct_relay_start.add_argument("--pair", default="1/2")
    direct_relay_start.add_argument("--blocksize", type=int, default=1024)
    direct_relay_start.add_argument("--latency", choices=["low", "high"], default="high")
    direct_relay_start.add_argument("--gain", type=float, default=1.0)
    direct_relay_start.add_argument("--delay-seconds", type=float, default=0.0)
    direct_relay_start.add_argument("--port", type=int, default=PORT)
    direct_relay_start.set_defaults(func=command_direct_relay_start)

    direct_relay_stop = sub.add_parser("direct-relay-stop")
    direct_relay_stop.add_argument("--port", type=int, default=PORT)
    direct_relay_stop.set_defaults(func=command_direct_relay_stop)

    direct_relay_status = sub.add_parser("direct-relay-status")
    direct_relay_status.set_defaults(func=command_direct_relay_status)

    analyze = sub.add_parser("analyze", help="Analyze current direct/routed roles")
    analyze.add_argument("--seconds", type=float, default=6.0)
    analyze.add_argument("--port", type=int, default=PORT)
    analyze.set_defaults(func=command_analyze)

    scan_bpm = sub.add_parser("scan-bpm", help="Scan visible playlist tracks for rough BPM on one role")
    scan_bpm.add_argument("--role", choices=["direct", "routed"], required=True)
    scan_bpm.add_argument("--start-index", type=int, default=0)
    scan_bpm.add_argument("--limit", type=int, help="How many tracks to scan from the visible playlist")
    scan_bpm.add_argument("--seconds", type=float, default=5.0, help="Analyze this many seconds per track")
    scan_bpm.add_argument("--settle-seconds", type=float, default=1.5)
    scan_bpm.add_argument("--port", type=int, default=PORT)
    scan_bpm.set_defaults(func=command_scan_bpm)

    build_index = sub.add_parser("build-index", help="Build a saved playlist index with online BPM metadata")
    build_index.add_argument("--role", choices=["direct", "routed"], required=True)
    build_index.add_argument("--output", default=str(DEFAULT_INDEX_PATH))
    build_index.add_argument("--start-index", type=int, default=0)
    build_index.add_argument("--limit", type=int, help="How many playlist rows to index")
    build_index.add_argument("--scan-missing", action="store_true", help="Run local BPM scan when online lookup fails")
    build_index.add_argument("--seconds", type=float, default=5.0, help="Analyze this many seconds for local fallback scans")
    build_index.add_argument("--settle-seconds", type=float, default=1.5)
    build_index.add_argument("--pause-between", type=float, default=0.0)
    build_index.add_argument("--restore-original", action="store_true", default=True)
    build_index.add_argument("--port", type=int, default=PORT)
    build_index.set_defaults(func=command_build_index)

    recommend_next = sub.add_parser("recommend-next", help="Recommend better next songs from the saved playlist index")
    recommend_next.add_argument("--from-role", choices=["direct", "routed"], required=True)
    recommend_next.add_argument("--to-role", choices=["direct", "routed"], required=True)
    recommend_next.add_argument("--index-path", default=str(DEFAULT_INDEX_PATH))
    recommend_next.add_argument("--limit", type=int, default=5)
    recommend_next.add_argument("--port", type=int, default=PORT)
    recommend_next.set_defaults(func=command_recommend_next)

    choose_best = sub.add_parser("choose-best-next", help="Switch the target role to the best recommended next song")
    choose_best.add_argument("--from-role", choices=["direct", "routed"], required=True)
    choose_best.add_argument("--to-role", choices=["direct", "routed"], required=True)
    choose_best.add_argument("--index-path", default=str(DEFAULT_INDEX_PATH))
    choose_best.add_argument("--limit", type=int, default=5)
    choose_best.add_argument("--min-score", type=float, default=45.0)
    choose_best.add_argument("--auto-cue", action="store_true")
    choose_best.add_argument("--settle-seconds", type=float, default=1.5)
    choose_best.add_argument("--port", type=int, default=PORT)
    choose_best.set_defaults(func=command_choose_best_next)

    stem_prep = sub.add_parser("stem-prep", help="Download, separate, and analyze stems for a playlist/current track")
    stem_prep.add_argument("--role", choices=["direct", "routed"], required=True)
    stem_prep.add_argument("--title", help="Prep a specific visible playlist title without changing the live deck")
    stem_prep.add_argument("--index", type=int, help="Prep a specific visible playlist index without changing the live deck")
    stem_prep.add_argument("--index-path", default=str(DEFAULT_INDEX_PATH))
    stem_prep.add_argument("--port", type=int, default=PORT)
    stem_prep.set_defaults(func=command_stem_prep)

    stem_status = sub.add_parser("stem-status", help="Show cached stem assets and metadata for a playlist/current track")
    stem_status.add_argument("--role", choices=["direct", "routed"], required=True)
    stem_status.add_argument("--title")
    stem_status.add_argument("--index", type=int)
    stem_status.add_argument("--index-path", default=str(DEFAULT_INDEX_PATH))
    stem_status.add_argument("--port", type=int, default=PORT)
    stem_status.set_defaults(func=command_stem_status)

    detect_windows = sub.add_parser("detect-transition-windows", help="Detect structural transition windows between the live tracks")
    detect_windows.add_argument("--from-role", choices=["direct", "routed"], required=True)
    detect_windows.add_argument("--to-role", choices=["direct", "routed"], required=True)
    detect_windows.add_argument("--index-path", default=str(DEFAULT_INDEX_PATH))
    detect_windows.add_argument("--prepare-stems", action="store_true", help="Run stem prep on the target track first for better entry scoring")
    detect_windows.add_argument("--port", type=int, default=PORT)
    detect_windows.set_defaults(func=command_detect_transition_windows)

    prewarm = sub.add_parser("prewarm", help="Precompute structure/stem analysis for the hot deck and likely next songs")
    prewarm.add_argument("--from-role", choices=["direct", "routed"], required=True)
    prewarm.add_argument("--to-role", choices=["direct", "routed"], required=True)
    prewarm.add_argument("--index-path", default=str(DEFAULT_INDEX_PATH))
    prewarm.add_argument("--limit", type=int, default=4)
    prewarm.add_argument("--prepare-stems", action="store_true")
    prewarm.add_argument("--port", type=int, default=PORT)
    prewarm.set_defaults(func=command_prewarm)

    stem_render = sub.add_parser("stem-render", help="Render a stem mix preset such as instrumental or drums-bass")
    stem_render.add_argument("--role", choices=["direct", "routed"], required=True)
    stem_render.add_argument("--title")
    stem_render.add_argument("--index", type=int)
    stem_render.add_argument("--index-path", default=str(DEFAULT_INDEX_PATH))
    stem_render.add_argument("--preset", choices=["instrumental", "drums-bass", "drums-only", "acapella", "no-bass"], default="instrumental")
    stem_render.add_argument("--vocals", type=float)
    stem_render.add_argument("--drums", type=float)
    stem_render.add_argument("--bass", type=float)
    stem_render.add_argument("--other", type=float)
    stem_render.add_argument("--port", type=int, default=PORT)
    stem_render.set_defaults(func=command_stem_render)

    assist = sub.add_parser("assist", help="Analyze, optionally wait for a phrase boundary, then mix")
    assist.add_argument("--from-role", choices=["direct", "routed"], required=True)
    assist.add_argument("--to-role", choices=["direct", "routed"], required=True)
    assist.add_argument("--mode", choices=["auto", "staged", "crossfade"], default="auto")
    assist.add_argument("--seconds", type=float, default=12.0)
    assist.add_argument("--steps", type=int, default=48)
    assist.add_argument("--analyze-seconds", type=float, default=6.0)
    assist.add_argument("--wait-phrase", action="store_true")
    assist.add_argument("--phrase-beats", type=int, default=8)
    assist.add_argument("--incoming-low-gain", type=float, default=0.45)
    assist.add_argument("--index-path", default=str(DEFAULT_INDEX_PATH))
    assist.add_argument("--min-structure-lead", type=float, default=1.0)
    assist.add_argument("--max-structure-wait", type=float, default=48.0)
    assist.add_argument("--port", type=int, default=PORT)
    assist.set_defaults(func=command_assist)

    effect = sub.add_parser("effect", help="Apply a creative transition effect to one live role")
    effect.add_argument("--role", choices=["direct", "routed"], required=True)
    effect.add_argument("--effect", choices=["loop-roll", "power-off", "transform"], required=True)
    effect.add_argument("--seconds", type=float, default=2.0)
    effect.add_argument("--loop-seconds", type=float, default=0.5)
    effect.add_argument("--gate-ms", type=int, default=125)
    effect.add_argument("--port", type=int, default=PORT)
    effect.set_defaults(func=command_effect)

    preset = sub.add_parser("preset", help="Run a creative transition preset")
    preset.add_argument("--name", choices=["loop-roll-swap", "power-off-swap", "transform-swap", "bass-swap"], required=True)
    preset.add_argument("--from-role", choices=["direct", "routed"], required=True)
    preset.add_argument("--to-role", choices=["direct", "routed"], required=True)
    preset.add_argument("--effect-seconds", type=float, default=1.25)
    preset.add_argument("--lead-in", type=float, default=0.2)
    preset.add_argument("--fade-seconds", type=float, default=1.8)
    preset.add_argument("--steps", type=int, default=8)
    preset.add_argument("--loop-seconds", type=float, default=0.5)
    preset.add_argument("--gate-ms", type=int, default=125)
    preset.add_argument("--port", type=int, default=PORT)
    preset.set_defaults(func=command_preset)

    watch = sub.add_parser("watch", help="Log direct/routed tab state over time")
    watch.add_argument("--seconds", type=float, default=10.0)
    watch.add_argument("--interval", type=float, default=1.0)
    watch.add_argument("--port", type=int, default=PORT)
    watch.set_defaults(func=command_watch)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
