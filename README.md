# Browser DJ Lab

Experimental local DJ tooling for routing two YouTube Music tabs into a Pioneer `DJM-900NXS`, analyzing tracks, and attempting transitions with structure-aware and bass-aware heuristics.

## What is in this repo

- `scripts/chrome_audio_split.py`
  Controls a dedicated Chrome instance over CDP and routes tabs to specific audio devices.
- `scripts/dj_tools.py`
  Main CLI for deck control, playlist indexing, transition planning, relay control, and structure analysis.
- `scripts/djm_router.py`
  Relays BlackHole devices into specific DJM channel pairs.
- `scripts/djm900ctl.py`
  Reverse-engineered USB setting control for the DJM utility path.
- `scripts/pioneer_midi_monitor.py`
  MIDI monitor for Pioneer device control paths.
- `scripts/djm_autofade.py`
  Autofade experiments.
- `scripts/djm_blend.py`
  Software blend / crossfade experiments.
- `artifacts/dj/`
  Non-audio transition logs, playlist metadata, structure metadata, telemetry JSON, and graphs.

## Important exclusions

This public repo intentionally excludes downloaded track audio, stem WAV files, and other large caches derived from YouTube Music. Those files are heavyweight copyrighted cache artifacts, not source code.

## Core setup

This project assumes a macOS audio graph roughly like this:

- `direct deck`: `BlackHole 16ch -> relay -> DJM CH1/2`
- `routed deck`: `BlackHole 2ch -> relay -> DJM CH5/6`
- Pioneer mixer connected over USB as `DJM-900nexus`
- Chrome launched with remote debugging and YouTube Music tabs under tool control

The direct relay path was added to avoid one deck being routed directly to the DJM while the other went through a relay, which caused overlap timing mismatches during transitions.

## Dependencies

Python packages are listed in `requirements.txt`.

You will also need local system components:

- macOS CoreAudio
- BlackHole (`2ch` and `16ch`)
- a Pioneer `DJM-900NXS` driver / audio device path
- Chrome or Chromium with remote debugging enabled
- optional: `yt-dlp`, `ffmpeg`, `demucs`

## Example commands

Start both relay legs:

```bash
python scripts/dj_tools.py direct-relay-start --pair 1/2 --blocksize 1024 --latency high --gain 1.0
python scripts/dj_tools.py routed-start --pair 5/6 --blocksize 1024 --latency high --gain 1.35
```

Inspect live deck state:

```bash
python scripts/dj_tools.py status
python scripts/dj_tools.py direct-relay-status
python scripts/dj_tools.py routed-status
```

Choose and cue the next song:

```bash
python scripts/dj_tools.py choose-best-next --from-role direct --to-role routed --limit 1 --auto-cue
```

Run a transition preset:

```bash
python scripts/dj_tools.py preset --name loop-roll-swap --from-role direct --to-role routed --effect-seconds 0.85 --lead-in 0.12 --fade-seconds 1.3 --steps 8
```

## Notes

This codebase is experimental. The transition planner uses:

- BPM / key metadata
- phrase / structure window detection
- bass alignment
- kick alignment
- vocal clash scoring
- loudness telemetry

It still depends heavily on the stability of the live browser player and the local audio graph.
