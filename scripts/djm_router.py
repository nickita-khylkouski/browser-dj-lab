#!/usr/bin/env python3
"""Route virtual/CoreAudio devices into specific DJM-900nexus channel pairs."""

from __future__ import annotations

import argparse
import json
import math
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import sounddevice as sd

try:
    from scipy.signal import lfilter
except Exception:  # noqa: BLE001
    lfilter = None


TARGET_DEVICE = "DJM-900nexus"
LOW_SPLIT_HZ = 180.0
HIGH_SPLIT_HZ = 2400.0


@dataclass(frozen=True)
class DeviceInfo:
    index: int
    name: str
    input_channels: int
    output_channels: int


def iter_devices() -> list[DeviceInfo]:
    devices = []
    for index, raw in enumerate(sd.query_devices()):
        devices.append(
            DeviceInfo(
                index=index,
                name=str(raw["name"]),
                input_channels=int(raw["max_input_channels"]),
                output_channels=int(raw["max_output_channels"]),
            )
        )
    return devices


def find_device(name: str, *, wants_input: bool = False, wants_output: bool = False) -> DeviceInfo:
    lowered = name.lower()
    for device in iter_devices():
        if lowered in device.name.lower():
            if wants_input and device.input_channels <= 0:
                continue
            if wants_output and device.output_channels <= 0:
                continue
            return device
    raise SystemExit(f"Device not found: {name!r}")


def list_devices() -> None:
    for device in iter_devices():
        print(
            f"{device.index:>2}  {device.name}  "
            f"in={device.input_channels} out={device.output_channels}"
        )


def parse_pair(pair: str) -> tuple[int, int]:
    cleaned = pair.replace("/", "").replace("-", "")
    if cleaned not in {"12", "34", "56", "78"}:
        raise SystemExit("pair must be one of: 1/2, 3/4, 5/6, 7/8")
    first = int(cleaned[0]) - 1
    second = int(cleaned[1]) - 1
    return first, second


class StereoFx:
    def __init__(
        self,
        *,
        samplerate: int,
        gain: float,
        delay_seconds: float,
        low_gain: float,
        mid_gain: float,
        high_gain: float,
    ) -> None:
        self.gain = np.float32(gain)
        self.low_gain = np.float32(low_gain)
        self.mid_gain = np.float32(mid_gain)
        self.high_gain = np.float32(high_gain)
        self.low_alpha = np.float32(1.0 - math.exp((-2.0 * math.pi * LOW_SPLIT_HZ) / samplerate))
        self.high_alpha = np.float32(1.0 - math.exp((-2.0 * math.pi * HIGH_SPLIT_HZ) / samplerate))
        self.low_pole = np.float32(1.0 - self.low_alpha)
        self.high_pole = np.float32(1.0 - self.high_alpha)
        self.low_state = np.zeros(2, dtype=np.float32)
        self.high_lp_state = np.zeros(2, dtype=np.float32)
        self.low_zi = np.zeros((1, 2), dtype=np.float32)
        self.high_lp_zi = np.zeros((1, 2), dtype=np.float32)

        delay_frames = max(0, int(round(delay_seconds * samplerate)))
        self.delay_frames = delay_frames
        if delay_frames > 0:
            self.delay_buffer = np.zeros((delay_frames, 2), dtype=np.float32)
        else:
            self.delay_buffer = None
        self.delay_index = 0

    def _is_flat_eq(self) -> bool:
        return (
            abs(float(self.low_gain) - 1.0) < 1e-4
            and abs(float(self.mid_gain) - 1.0) < 1e-4
            and abs(float(self.high_gain) - 1.0) < 1e-4
        )

    def _apply_delay(self, stereo: np.ndarray) -> np.ndarray:
        if self.delay_buffer is None:
            return stereo
        frames = stereo.shape[0]
        out = np.empty_like(stereo, dtype=np.float32)
        idx = self.delay_index
        remaining = frames
        offset = 0
        while remaining > 0:
            chunk = min(remaining, self.delay_frames - idx)
            out[offset : offset + chunk] = self.delay_buffer[idx : idx + chunk]
            self.delay_buffer[idx : idx + chunk] = stereo[offset : offset + chunk]
            idx = (idx + chunk) % self.delay_frames
            offset += chunk
            remaining -= chunk
        self.delay_index = idx
        return out

    def update_params(
        self,
        *,
        gain: float | None = None,
        low_gain: float | None = None,
        mid_gain: float | None = None,
        high_gain: float | None = None,
    ) -> None:
        if gain is not None:
            self.gain = np.float32(gain)
        if low_gain is not None:
            self.low_gain = np.float32(low_gain)
        if mid_gain is not None:
            self.mid_gain = np.float32(mid_gain)
        if high_gain is not None:
            self.high_gain = np.float32(high_gain)

    def process(self, stereo: np.ndarray) -> np.ndarray:
        if self._is_flat_eq():
            gained = np.clip(stereo * self.gain, -1.0, 1.0).astype(np.float32, copy=False)
            return self._apply_delay(gained)

        if lfilter is not None:
            x = np.asarray(stereo, dtype=np.float32) * self.gain
            low, self.low_zi = lfilter(
                [float(self.low_alpha)],
                [1.0, -float(self.low_pole)],
                x,
                axis=0,
                zi=self.low_zi,
            )
            high_lp, self.high_lp_zi = lfilter(
                [float(self.high_alpha)],
                [1.0, -float(self.high_pole)],
                x,
                axis=0,
                zi=self.high_lp_zi,
            )
            low = np.asarray(low, dtype=np.float32)
            high_lp = np.asarray(high_lp, dtype=np.float32)
            self.low_state = low[-1].copy()
            self.high_lp_state = high_lp[-1].copy()
            high = x - high_lp
            mid = x - low - high
            shaped = low * self.low_gain + mid * self.mid_gain + high * self.high_gain
            return self._apply_delay(np.clip(shaped, -1.0, 1.0).astype(np.float32, copy=False))

        out = np.zeros_like(stereo, dtype=np.float32)
        for i in range(stereo.shape[0]):
            x = stereo[i] * self.gain
            self.low_state += self.low_alpha * (x - self.low_state)
            low = self.low_state.copy()
            self.high_lp_state += self.high_alpha * (x - self.high_lp_state)
            high = x - self.high_lp_state
            mid = x - low - high
            y = low * self.low_gain + mid * self.mid_gain + high * self.high_gain
            y = np.clip(y, -1.0, 1.0)
            if self.delay_buffer is not None:
                delayed = self.delay_buffer[self.delay_index].copy()
                self.delay_buffer[self.delay_index] = y
                self.delay_index = (self.delay_index + 1) % self.delay_frames
                out[i] = delayed
            else:
                out[i] = y
        return out


def route_input_to_djm(
    input_name: str,
    pair: str,
    samplerate: int,
    blocksize: int,
    latency: str,
    gain: float,
    delay_seconds: float,
    low_gain: float,
    mid_gain: float,
    high_gain: float,
    control_file: str | None,
) -> None:
    input_device = find_device(input_name, wants_input=True)
    output_device = find_device(TARGET_DEVICE, wants_output=True)
    ch_a, ch_b = parse_pair(pair)

    if output_device.output_channels < max(ch_a, ch_b) + 1:
        raise SystemExit(f"{output_device.name} doesn't expose channels for pair {pair}")

    print(
        f"Routing {input_device.name} -> {output_device.name} channels {pair}. "
        f"gain={gain:.2f} delay={delay_seconds:.2f}s blocksize={blocksize} latency={latency} "
        f"low={low_gain:.2f} mid={mid_gain:.2f} high={high_gain:.2f}. "
        "Press Ctrl+C to stop."
    )

    # Allow this relay to survive shell exit when started under nohup.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    fx = StereoFx(
        samplerate=samplerate,
        gain=gain,
        delay_seconds=delay_seconds,
        low_gain=low_gain,
        mid_gain=mid_gain,
        high_gain=high_gain,
    )
    control_path = Path(control_file) if control_file else None
    control_mtime: float | None = None
    last_poll = 0.0

    def maybe_reload_control() -> None:
        nonlocal control_mtime, last_poll
        if control_path is None:
            return
        now = time.monotonic()
        if now - last_poll < 0.5:
            return
        last_poll = now
        try:
            stat = control_path.stat()
        except FileNotFoundError:
            return
        if control_mtime is not None and stat.st_mtime <= control_mtime:
            return
        control_mtime = stat.st_mtime
        try:
            payload = json.loads(control_path.read_text())
        except Exception as exc:  # noqa: BLE001
            print(f"warning: failed to parse control file {control_path}: {exc}", file=sys.stderr)
            return
        fx.update_params(
            gain=payload.get("gain"),
            low_gain=payload.get("low_gain"),
            mid_gain=payload.get("mid_gain"),
            high_gain=payload.get("high_gain"),
        )

    def callback(indata, outdata, frames, time_info, status):  # noqa: ANN001
        if status:
            print(status, file=sys.stderr)
        maybe_reload_control()
        outdata.fill(0)
        processed = fx.process(np.asarray(indata, dtype=np.float32))
        outdata[:, ch_a] = processed[:, 0]
        outdata[:, ch_b] = processed[:, 1]

    with sd.Stream(
        device=(input_device.index, output_device.index),
        samplerate=samplerate,
        blocksize=blocksize,
        latency=latency,
        dtype="float32",
        channels=(2, output_device.output_channels),
        callback=callback,
    ):
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass


def play_test_tone(pair: str, seconds: float, samplerate: int, hz: float) -> None:
    output_device = find_device(TARGET_DEVICE, wants_output=True)
    ch_a, ch_b = parse_pair(pair)
    frames = int(seconds * samplerate)

    t = np.arange(frames, dtype=np.float32) / np.float32(samplerate)
    wave = (0.18 * np.sin(np.float32(2.0 * math.pi) * np.float32(hz) * t)).astype(np.float32)
    out = np.zeros((frames, output_device.output_channels), dtype=np.float32)
    out[:, ch_a] = wave
    out[:, ch_b] = wave

    print(f"Playing {hz:.1f} Hz tone on {output_device.name} channels {pair} for {seconds:.1f}s")
    sd.play(out, samplerate=samplerate, device=output_device.index, blocking=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("list-devices", help="List CoreAudio devices visible to PortAudio")

    route_parser = subparsers.add_parser(
        "route", help="Route a stereo input device into a stereo pair on the DJM"
    )
    route_parser.add_argument("--input", required=True, help="Input device substring, e.g. 'BlackHole 2ch'")
    route_parser.add_argument("--pair", default="3/4", help="DJM output pair: 1/2, 3/4, 5/6, or 7/8")
    route_parser.add_argument("--samplerate", type=int, default=48000)
    route_parser.add_argument("--blocksize", type=int, default=1024)
    route_parser.add_argument("--latency", choices=["low", "high"], default="high")
    route_parser.add_argument("--gain", type=float, default=1.0, help="Digital gain for the routed stereo input")
    route_parser.add_argument("--delay-seconds", type=float, default=0.0, help="Optional fixed delay on the routed stereo input")
    route_parser.add_argument("--low-gain", type=float, default=1.0, help="Low-band gain for the routed stereo input")
    route_parser.add_argument("--mid-gain", type=float, default=1.0, help="Mid-band gain for the routed stereo input")
    route_parser.add_argument("--high-gain", type=float, default=1.0, help="High-band gain for the routed stereo input")
    route_parser.add_argument("--control-file", help="Optional JSON control file for live gain/EQ updates")

    tone_parser = subparsers.add_parser("test-tone", help="Play a tone directly to a DJM stereo pair")
    tone_parser.add_argument("--pair", default="3/4", help="DJM output pair: 1/2, 3/4, 5/6, or 7/8")
    tone_parser.add_argument("--seconds", type=float, default=4.0)
    tone_parser.add_argument("--samplerate", type=int, default=48000)
    tone_parser.add_argument("--hz", type=float, default=523.25)

    args = parser.parse_args()

    if args.command == "list-devices":
        list_devices()
        return

    if args.command == "route":
        route_input_to_djm(
            input_name=args.input,
            pair=args.pair,
            samplerate=args.samplerate,
            blocksize=args.blocksize,
            latency=args.latency,
            gain=args.gain,
            delay_seconds=args.delay_seconds,
            low_gain=args.low_gain,
            mid_gain=args.mid_gain,
            high_gain=args.high_gain,
            control_file=args.control_file,
        )
        return

    if args.command == "test-tone":
        play_test_tone(
            pair=args.pair,
            seconds=args.seconds,
            samplerate=args.samplerate,
            hz=args.hz,
        )
        return

    raise SystemExit(f"Unknown command: {args.command}")


if __name__ == "__main__":
    main()
