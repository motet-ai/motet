"""
Motet - Media Smoke Check

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    Exercises the media image end to end, offline: it makes a two-second
    test video with ffmpeg, then runs it through the functions the
    ``core.media`` commands use (``ffprobe_json``, ``extract_poster``,
    ``extract_keyframes``, ``extract_audio_wav``) and checks what comes
    back. With ``--transcribe`` it also runs the ``whisper_cli`` backend
    (``_transcribe_wav``) on the extracted audio, or on a file given with
    ``--audio``, and checks that Whisper ran and wrote its JSON; with
    ``--expect`` the transcript must contain those words.

    The media image runs the ffmpeg part at build, so an image whose
    ffmpeg, interpreter or media code cannot convert a video fails its
    build. A deploy or a bench runs it in a media container or guest with
    the image's own Python.

Dependencies:
    - motet.core.media.video_processing: the probe, frame, audio and
      transcription functions under test
    - ffmpeg / ffprobe (the media image), and the Whisper CLI for
      ``--transcribe``

Usage:
    python -m motet.core.media.smoke                      # ffmpeg path, offline
    python -m motet.core.media.smoke --transcribe         # plus Whisper on the test tone
    python -m motet.core.media.smoke --transcribe --audio speech.wav --expect "quick brown fox"

    from motet.core.media.smoke import run_media_smoke
    report = run_media_smoke(transcribe=False)

Notes:
    - Prints one JSON report and ``MEDIA_SMOKE_OK``; exits 1 with the
      error on a failure.
    - ``--transcribe`` downloads the Whisper model on first use unless it
      is already in Whisper's cache, so that part needs the network once.
    - The test tone has no speech: its transcript may be empty. The check
      there is that Whisper loaded its model and produced output.
    - Stdlib and the media module only; no Valkey, no artifact store.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

from motet.core.media.exceptions import DerivationError

TEST_VIDEO_SECONDS = 2
_JPEG_MAGIC = b"\xff\xd8\xff"


class MediaSmokeError(RuntimeError):
    """A step of the media smoke check did not produce what it must."""


def _make_test_video(path: str) -> None:
    """A two-second 320x240 H.264 video with a 440 Hz AAC tone, from ffmpeg's own sources."""
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-f", "lavfi", "-i", f"testsrc=duration={TEST_VIDEO_SECONDS}:size=320x240:rate=10",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={TEST_VIDEO_SECONDS}",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", path,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    if result.returncode != 0 or not os.path.getsize(path):
        raise MediaSmokeError(f"ffmpeg could not make the test video: {result.stderr.strip()}")


def _wav_summary(path: str) -> Dict[str, Any]:
    import wave

    with wave.open(path, "rb") as handle:
        return {
            "channels": handle.getnchannels(),
            "sample_rate": handle.getframerate(),
            "seconds": round(handle.getnframes() / float(handle.getframerate() or 1), 2),
        }


def _transcribe(wav_path: str, model: str, expect: str) -> Dict[str, Any]:
    from motet.core.media import video_processing as vp

    if not shutil.which("whisper"):
        raise MediaSmokeError("the whisper CLI is not on PATH (build the media image with INSTALL_WHISPER=1)")
    config = SimpleNamespace(
        video_transcription_enabled=True,
        video_transcription_backend="whisper_cli",
        video_transcription_model=model,
        video_transcription_language="en",
    )
    started = time.perf_counter()
    segments = vp._transcribe_wav(wav_path, config)  # type: ignore[arg-type]
    seconds = round(time.perf_counter() - started, 2)
    # _transcribe_wav returns [] for a failed run and for silence alike; Whisper's
    # own JSON beside the audio is what tells them apart.
    json_path = os.path.splitext(wav_path)[0] + ".json"
    if not os.path.exists(json_path):
        raise MediaSmokeError("whisper ran but wrote no JSON: see the video_transcription_failed log line")
    with open(json_path, "r", encoding="utf-8") as handle:
        payload = json.load(handle)
    os.unlink(json_path)
    text = " ".join(seg.text for seg in segments).strip()
    if expect:
        wanted = [word for word in expect.lower().split() if word]
        heard = text.lower()
        missing = [word for word in wanted if word not in heard]
        if missing:
            raise MediaSmokeError(f"transcript lacks {missing}: {text!r}")
    return {
        "model": model,
        "seconds": seconds,
        "segments": len(segments),
        "language": payload.get("language"),
        "text": text,
    }


def run_media_smoke(
    *, transcribe: bool = False, audio: Optional[str] = None, model: str = "base", expect: str = ""
) -> Dict[str, Any]:
    """Run the check and return its report; raises ``MediaSmokeError`` (or the media module's error) on a failure."""
    from motet.core.media import video_processing as vp

    report: Dict[str, Any] = {"python": sys.version.split()[0]}
    version = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, timeout=30, check=False)
    report["ffmpeg"] = (version.stdout.splitlines() or [""])[0]
    workdir = tempfile.mkdtemp(prefix="motet-media-smoke-")
    wav_path = ""
    try:
        video = os.path.join(workdir, "smoke.mp4")
        started = time.perf_counter()
        _make_test_video(video)
        probe = vp.ffprobe_json(video)
        if not (1500 <= probe.duration_ms <= 3000) or (probe.width, probe.height) != (320, 240) or not probe.has_audio:
            raise MediaSmokeError(f"ffprobe read the test video wrongly: {probe}")
        poster = vp.extract_poster(video, duration_ms=probe.duration_ms)
        if not poster.startswith(_JPEG_MAGIC):
            raise MediaSmokeError("the poster frame is not a JPEG")
        frames = vp.extract_keyframes(
            video, strategy=vp.KeyframeStrategy.INTERVAL, max_keyframes=3, duration_ms=probe.duration_ms
        )
        if not frames or not all(frame.data.startswith(_JPEG_MAGIC) for frame in frames):
            raise MediaSmokeError("keyframe extraction returned no JPEG frames")
        wav_path = vp.extract_audio_wav(video)
        wav = _wav_summary(wav_path)
        if wav["channels"] != 1 or wav["sample_rate"] != 16000 or wav["seconds"] < 1.5:
            raise MediaSmokeError(f"the extracted audio is not 16 kHz mono of the video's length: {wav}")
        report["ffmpeg_path"] = {
            "seconds": round(time.perf_counter() - started, 2),
            "probe": {"duration_ms": probe.duration_ms, "width": probe.width, "height": probe.height},
            "poster_bytes": len(poster),
            "keyframes": len(frames),
            "wav": wav,
        }
        if transcribe:
            source = wav_path
            if audio:
                # Any audio or video file: the same extraction the transcript command runs first.
                os.unlink(wav_path)
                wav_path = source = vp.extract_audio_wav(audio)
            report["transcription"] = _transcribe(source, model, expect)
    finally:
        if wav_path:
            for leftover in (wav_path, os.path.splitext(wav_path)[0] + ".json"):
                try:
                    os.unlink(leftover)
                except OSError:
                    pass
        shutil.rmtree(workdir, ignore_errors=True)
    return report


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Motet media smoke check")
    parser.add_argument("--transcribe", action="store_true", help="also run the whisper_cli backend")
    parser.add_argument("--audio", default=None, help="an audio or video file to transcribe (default: the test tone)")
    parser.add_argument("--model", default="base", help="the Whisper model (default: base, the runtime's default)")
    parser.add_argument("--expect", default="", help="words the transcript must contain")
    args = parser.parse_args(argv)
    try:
        report = run_media_smoke(transcribe=args.transcribe, audio=args.audio, model=args.model, expect=args.expect)
    except (MediaSmokeError, DerivationError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"MEDIA_SMOKE_FAILED {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    print("MEDIA_SMOKE_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
