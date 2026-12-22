from __future__ import annotations

from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.tts import PiperVoiceSynthesizer, SpeechSynthesisUnavailable


TEST_OGG_OPUS = b"OggS" + bytes(24) + b"OpusHead" + bytes(80)
VALID_WAVE = b"RIFF" + bytes(160)


class VoiceCrashMatrixTests(unittest.TestCase):
    def _run_piper(
        self,
        *,
        piper_returncode: int = 0,
        piper_exception: Exception | None = None,
        wave_bytes: bytes | None = None,
        ffmpeg_returncode: int = 0,
        ffmpeg_exception: Exception | None = None,
        ffmpeg_output: bytes | None = TEST_OGG_OPUS,
        piper_available: bool = True,
        ffmpeg_available: bool = True,
        voice_exists: bool = True,
    ) -> tuple[Exception | None, list[list[str]]]:
        """Run Piper with fake processes and return only the sanitized error/calls."""
        with TemporaryDirectory() as directory:
            voice = Path(directory) / "voice.onnx"
            if voice_exists:
                voice.write_bytes(b"model")
            synthesizer = PiperVoiceSynthesizer(binary="piper", voice=str(voice))
            executables = {"piper": "/opt/piper/piper", "ffmpeg": "/usr/bin/ffmpeg"}
            calls: list[list[str]] = []

            def which(name: str) -> str | None:
                if name == "piper":
                    return executables["piper"] if piper_available else None
                if name in {"ffmpeg", "ffmpeg.exe"}:
                    return executables["ffmpeg"] if ffmpeg_available else None
                return None

            def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
                calls.append(args)
                if args[0] == executables["piper"]:
                    if piper_exception is not None:
                        raise piper_exception
                    if wave_bytes is not None:
                        Path(args[-1]).write_bytes(wave_bytes)
                    return subprocess.CompletedProcess(args, piper_returncode)
                if ffmpeg_exception is not None:
                    raise ffmpeg_exception
                if ffmpeg_output is not None:
                    Path(args[-1]).write_bytes(ffmpeg_output)
                return subprocess.CompletedProcess(args, ffmpeg_returncode)

            fake_os = SimpleNamespace(name="nt", environ={})
            with (
                patch("app.tts.os", fake_os),
                patch("app.tts.shutil.which", side_effect=which),
                patch("app.tts.subprocess.run", side_effect=fake_run),
            ):
                try:
                    synthesizer.synthesize("private-message-marker")
                except Exception as exc:
                    return exc, calls
                return None, calls

    def assert_failure(
        self,
        error: Exception | None,
        *,
        stage: str,
        code: str,
        exit_code: int | None = None,
    ) -> None:
        self.assertIsInstance(error, SpeechSynthesisUnavailable)
        self.assertEqual(error.stage, stage)
        self.assertEqual(error.code, code)
        self.assertEqual(error.exit_code, exit_code)
        self.assertNotIn("private-message-marker", str(error))
        self.assertNotIn("private-process-marker", str(error))

    def test_piper_crash_variants(self) -> None:
        cases = [
            ("generic_nonzero", {"piper_returncode": 1}, "piper", "piper_failed", 1),
            (
                "native_unsigned",
                {"piper_returncode": 3221226505},
                "piper",
                "piper_native_crash",
                3221226505,
            ),
            (
                "native_signed",
                {"piper_returncode": -1073740791},
                "piper",
                "piper_native_crash",
                -1073740791,
            ),
            (
                "other_windows_crash",
                {"piper_returncode": 0xC0000005},
                "piper",
                "piper_failed",
                0xC0000005,
            ),
            (
                "timeout",
                {"piper_exception": subprocess.TimeoutExpired("piper", 90, stderr=b"private-process-marker")},
                "piper",
                "piper_timeout",
                None,
            ),
            (
                "launch_failure",
                {"piper_exception": OSError("private-process-marker")},
                "piper",
                "piper_launch_failed",
                None,
            ),
            (
                "zero_without_wave",
                {"piper_returncode": 0, "wave_bytes": None},
                "piper",
                "piper_no_wave",
                0,
            ),
            (
                "invalid_wave",
                {"piper_returncode": 0, "wave_bytes": b"RIFF"},
                "wave_validation",
                "wave_invalid",
                None,
            ),
        ]
        for name, kwargs, stage, code, exit_code in cases:
            with self.subTest(name=name):
                error, calls = self._run_piper(**kwargs)
                self.assert_failure(error, stage=stage, code=code, exit_code=exit_code)
                self.assertEqual(len(calls), 1, "FFmpeg must not run after a Piper failure")

    def test_piper_preflight_variants(self) -> None:
        cases = [
            ({"piper_available": False}, "piper", "piper_not_found"),
            ({"ffmpeg_available": False}, "ffmpeg", "ffmpeg_not_found"),
            ({"voice_exists": False}, "voice_model", "voice_model_not_found"),
        ]
        for kwargs, stage, code in cases:
            with self.subTest(code=code):
                error, calls = self._run_piper(**kwargs)
                self.assert_failure(error, stage=stage, code=code)
                self.assertEqual(calls, [])

    def test_ffmpeg_crash_variants(self) -> None:
        cases = [
            (
                "timeout",
                {"ffmpeg_exception": subprocess.TimeoutExpired("ffmpeg", 60, stderr=b"private-process-marker")},
                "ffmpeg",
                "ffmpeg_timeout",
                None,
            ),
            (
                "launch_failure",
                {"ffmpeg_exception": OSError("private-process-marker")},
                "ffmpeg",
                "ffmpeg_launch_failed",
                None,
            ),
            (
                "nonzero",
                {"ffmpeg_returncode": 9},
                "ffmpeg",
                "ffmpeg_failed",
                9,
            ),
            (
                "missing_output",
                {"ffmpeg_output": None},
                "ffmpeg",
                "encoded_file_missing",
                0,
            ),
            (
                "invalid_ogg",
                {"ffmpeg_output": b"not-an-ogg-file"},
                "audio_validation",
                "ogg_opus_invalid",
                None,
            ),
        ]
        for name, kwargs, stage, code, exit_code in cases:
            with self.subTest(name=name):
                error, calls = self._run_piper(wave_bytes=VALID_WAVE, **kwargs)
                self.assert_failure(error, stage=stage, code=code, exit_code=exit_code)
                self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
