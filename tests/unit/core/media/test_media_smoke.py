"""
Motet - Media smoke check tests

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-10

Description:
    Unit tests for ``motet.core.media.smoke``: the ffmpeg path run for
    real where ffmpeg is installed, the exit code and the failure line of
    the command, and the transcription step's verdicts (Whisper missing,
    no JSON written, expected words absent or present) with the Whisper
    CLI replaced by a stub.

Dependencies:
    - motet.core.media.smoke: the check under test
    - ffmpeg / ffprobe for the real-run test (skipped without them)

Usage:
    pytest tests/unit/core/media/test_media_smoke.py -q

Notes:
    - The media worker image runs the same check at build; the test
      image has no ffmpeg, so the real-run test skips there.
    - No test downloads a Whisper model.
"""

from __future__ import annotations

import json
import os
import shutil
from typing import Any, List

import pytest

from motet.core.media import smoke
from motet.core.media import video_processing as vp

pytestmark = pytest.mark.unit

needs_ffmpeg = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg/ffprobe not installed"
)


@needs_ffmpeg
def test_the_ffmpeg_path_runs_end_to_end() -> None:
    report = smoke.run_media_smoke()
    path = report["ffmpeg_path"]
    assert path["probe"] == {"duration_ms": 2000, "width": 320, "height": 240}
    assert path["keyframes"] >= 1 and path["poster_bytes"] > 0
    assert path["wav"]["channels"] == 1 and path["wav"]["sample_rate"] == 16000
    assert "transcription" not in report


@needs_ffmpeg
def test_main_prints_the_report_and_the_ok_line(capsys: pytest.CaptureFixture[str]) -> None:
    assert smoke.main([]) == 0
    out = capsys.readouterr().out
    assert out.rstrip().endswith("MEDIA_SMOKE_OK")
    assert json.loads(out[: out.rindex("MEDIA_SMOKE_OK")])["ffmpeg_path"]["keyframes"] >= 1


def test_main_exits_1_and_names_the_failure(monkeypatch: pytest.MonkeyPatch,
                                            capsys: pytest.CaptureFixture[str]) -> None:
    def fail(**_kwargs: Any) -> None:
        raise smoke.MediaSmokeError("the poster frame is not a JPEG")

    monkeypatch.setattr(smoke, "run_media_smoke", fail)
    assert smoke.main([]) == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == "MEDIA_SMOKE_FAILED MediaSmokeError: the poster frame is not a JPEG"
    assert "MEDIA_SMOKE_OK" not in captured.out


def test_transcription_needs_the_whisper_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    monkeypatch.setattr(smoke.shutil, "which", lambda _name: None)
    with pytest.raises(smoke.MediaSmokeError, match="INSTALL_WHISPER=1"):
        smoke._transcribe(str(tmp_path / "a.wav"), "base", "")


def _stub_whisper(monkeypatch: pytest.MonkeyPatch, *, write_json: bool, text: str = "") -> List[Any]:
    """Replace the Whisper run: record the config, write (or not) the JSON Whisper leaves beside the audio."""
    seen: List[Any] = []

    def transcribe(wav_path: str, config: Any, **_kwargs: Any) -> List[vp.TranscriptSegment]:
        seen.append(config)
        if not write_json:
            return []
        with open(os.path.splitext(wav_path)[0] + ".json", "w", encoding="utf-8") as handle:
            json.dump({"language": "en", "segments": [{"start": 0, "end": 1, "text": text}]}, handle)
        return [vp.TranscriptSegment(start_ms=0, end_ms=1000, text=text)] if text else []

    monkeypatch.setattr(smoke.shutil, "which", lambda name: f"/usr/local/bin/{name}")
    monkeypatch.setattr(vp, "_transcribe_wav", transcribe)
    return seen


def test_a_whisper_run_that_wrote_nothing_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    _stub_whisper(monkeypatch, write_json=False)
    with pytest.raises(smoke.MediaSmokeError, match="wrote no JSON"):
        smoke._transcribe(str(tmp_path / "a.wav"), "base", "")


def test_silence_passes_and_the_expected_words_are_held(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    wav = str(tmp_path / "a.wav")
    seen = _stub_whisper(monkeypatch, write_json=True)
    result = smoke._transcribe(wav, "base", "")
    assert (result["segments"], result["text"], result["language"]) == (0, "", "en")
    assert seen[0].video_transcription_backend == "whisper_cli" and seen[0].video_transcription_model == "base"
    assert not (tmp_path / "a.json").exists()

    _stub_whisper(monkeypatch, write_json=True, text="The quick brown fox.")
    assert smoke._transcribe(wav, "base", "quick FOX")["text"] == "The quick brown fox."
    with pytest.raises(smoke.MediaSmokeError, match=r"transcript lacks \['dog'\]"):
        smoke._transcribe(wav, "base", "quick dog")
