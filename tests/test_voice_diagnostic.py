from __future__ import annotations

from contextlib import redirect_stdout
import io
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.tts import PiperVoiceSynthesizer, SpeechSynthesisUnavailable
from app.voice_diagnostic import TEST_VOICE_TEXT, diagnose_voice, main


TEST_OGG_OPUS = b"OggS" + bytes(24) + b"OpusHead" + bytes(80)


class FakeSynthesizer:
    def __init__(self, *, audio: bytes = TEST_OGG_OPUS, error: Exception | None = None) -> None:
        self.audio = audio
        self.error = error
        self.texts: list[str] = []

    def synthesize(self, text: str) -> bytes:
        self.texts.append(text)
        if self.error is not None:
            raise self.error
        return self.audio


class LocalVoiceDiagnosticTests(unittest.TestCase):
    def test_success_reports_only_safe_audio_metadata(self) -> None:
        synthesizer = FakeSynthesizer()
        result = diagnose_voice(synthesizer)
        self.assertTrue(result.ok)
        self.assertEqual(result.code, "ogg_opus_valid")
        self.assertEqual(result.stage, "audio_validation")
        self.assertEqual(result.audio_bytes, len(TEST_OGG_OPUS))
        self.assertEqual(synthesizer.texts, [TEST_VOICE_TEXT])
        self.assertNotIn(TEST_VOICE_TEXT, str(result))

    def test_piper_failure_keeps_stage_code_and_exit_code_without_stderr(self) -> None:
        with TemporaryDirectory() as directory:
            voice = Path(directory) / "private-voice.onnx"
            voice.write_bytes(b"model")
            synthesizer = PiperVoiceSynthesizer(binary="piper", voice=str(voice))
            executables = {"piper": "/opt/piper/piper", "ffmpeg": "/usr/bin/ffmpeg"}
            fake_os = SimpleNamespace(name="posix", environ={})

            def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
                return subprocess.CompletedProcess(args, 7, stderr=b"private-codepoint-marker")

            with (
                patch("app.tts.os", fake_os),
                patch("app.tts.shutil.which", side_effect=lambda name: executables.get(name)),
                patch("app.tts.subprocess.run", side_effect=fake_run),
            ):
                with self.assertRaises(SpeechSynthesisUnavailable) as caught:
                    synthesizer.synthesize("private-message-marker")

        error = caught.exception
        self.assertEqual(error.stage, "piper")
        self.assertEqual(error.code, "piper_failed")
        self.assertEqual(error.exit_code, 7)
        self.assertNotIn("private-codepoint-marker", str(error))
        self.assertNotIn("private-message-marker", str(error))
        self.assertNotIn(str(voice), str(error))

    def test_windows_native_piper_crash_is_classified_for_both_exit_code_forms(self) -> None:
        for returncode in (3221226505, -1073740791):
            with self.subTest(returncode=returncode), TemporaryDirectory() as directory:
                voice = Path(directory) / "voice.onnx"
                voice.write_bytes(b"model")
                synthesizer = PiperVoiceSynthesizer(binary="piper", voice=str(voice))
                executables = {"piper": "/opt/piper/piper", "ffmpeg": "/usr/bin/ffmpeg"}
                fake_os = SimpleNamespace(name="nt", environ={})
                calls: list[list[str]] = []

                def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
                    calls.append(args)
                    return subprocess.CompletedProcess(args, returncode, stderr=b"private-native-marker")

                with (
                    patch("app.tts.os", fake_os),
                    patch("app.tts.shutil.which", side_effect=lambda name: executables.get(name)),
                    patch("app.tts.subprocess.run", side_effect=fake_run),
                ):
                    with self.assertRaises(SpeechSynthesisUnavailable) as caught:
                        synthesizer.synthesize("private-message-marker")

                self.assertEqual(caught.exception.stage, "piper")
                self.assertEqual(caught.exception.code, "piper_native_crash")
                self.assertEqual(caught.exception.exit_code, returncode)
                self.assertEqual(len(calls), 1, "FFmpeg must not run after a Piper crash")
                self.assertNotIn("private-native-marker", str(caught.exception))
                self.assertNotIn("private-message-marker", str(caught.exception))

    def test_native_crash_cli_message_is_safe_and_actionable(self) -> None:
        error = SpeechSynthesisUnavailable(
            "private-native-error",
            stage="piper",
            code="piper_native_crash",
            exit_code=-1073740791,
        )
        output = io.StringIO()
        with (
            patch("app.voice_diagnostic.Settings.from_env", return_value=object()),
            patch(
                "app.voice_diagnostic._build_speech_synthesizer",
                return_value=FakeSynthesizer(error=error),
            ),
            redirect_stdout(output),
        ):
            exit_code = main()

        self.assertEqual(exit_code, 1)
        self.assertIn("Result: piper_native_crash", output.getvalue())
        self.assertIn("compatible Windows Piper runtime", output.getvalue())
        self.assertNotIn("private-native-error", output.getvalue())
        self.assertNotIn(TEST_VOICE_TEXT, output.getvalue())

    def test_ffmpeg_failure_is_a_separate_stage(self) -> None:
        with TemporaryDirectory() as directory:
            voice = Path(directory) / "voice.onnx"
            voice.write_bytes(b"model")
            synthesizer = PiperVoiceSynthesizer(binary="piper", voice=str(voice))
            executables = {"piper": "/opt/piper/piper", "ffmpeg": "/usr/bin/ffmpeg"}
            fake_os = SimpleNamespace(name="posix", environ={})

            def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
                if args[0] == executables["piper"]:
                    Path(args[-1]).write_bytes(b"RIFF" + bytes(160))
                    return subprocess.CompletedProcess(args, 0)
                return subprocess.CompletedProcess(args, 9, stderr=b"private-ffmpeg-marker")

            with (
                patch("app.tts.os", fake_os),
                patch("app.tts.shutil.which", side_effect=lambda name: executables.get(name)),
                patch("app.tts.subprocess.run", side_effect=fake_run),
            ):
                with self.assertRaises(SpeechSynthesisUnavailable) as caught:
                    synthesizer.synthesize("Тест")

        self.assertEqual(caught.exception.stage, "ffmpeg")
        self.assertEqual(caught.exception.code, "ffmpeg_failed")
        self.assertEqual(caught.exception.exit_code, 9)
        self.assertNotIn("private-ffmpeg-marker", str(caught.exception))

    def test_piper_zero_exit_without_wave_is_a_piper_failure(self) -> None:
        with TemporaryDirectory() as directory:
            voice = Path(directory) / "voice.onnx"
            voice.write_bytes(b"model")
            synthesizer = PiperVoiceSynthesizer(binary="piper", voice=str(voice))
            executables = {"piper": "/opt/piper/piper", "ffmpeg": "/usr/bin/ffmpeg"}
            fake_os = SimpleNamespace(name="posix", environ={})

            def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
                return subprocess.CompletedProcess(args, 0)

            with (
                patch("app.tts.os", fake_os),
                patch("app.tts.shutil.which", side_effect=lambda name: executables.get(name)),
                patch("app.tts.subprocess.run", side_effect=fake_run),
            ):
                with self.assertRaises(SpeechSynthesisUnavailable) as caught:
                    synthesizer.synthesize("Тест")

        self.assertEqual(caught.exception.stage, "piper")
        self.assertEqual(caught.exception.code, "piper_no_wave")
        self.assertEqual(caught.exception.exit_code, 0)

    def test_invalid_encoded_audio_is_a_validation_failure(self) -> None:
        with TemporaryDirectory() as directory:
            voice = Path(directory) / "voice.onnx"
            voice.write_bytes(b"model")
            synthesizer = PiperVoiceSynthesizer(binary="piper", voice=str(voice))
            executables = {"piper": "/opt/piper/piper", "ffmpeg": "/usr/bin/ffmpeg"}
            fake_os = SimpleNamespace(name="posix", environ={})

            def fake_run(args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
                if args[0] == executables["piper"]:
                    Path(args[-1]).write_bytes(b"RIFF" + bytes(160))
                else:
                    Path(args[-1]).write_bytes(b"not-an-ogg-file")
                return subprocess.CompletedProcess(args, 0)

            with (
                patch("app.tts.os", fake_os),
                patch("app.tts.shutil.which", side_effect=lambda name: executables.get(name)),
                patch("app.tts.subprocess.run", side_effect=fake_run),
            ):
                with self.assertRaises(SpeechSynthesisUnavailable) as caught:
                    synthesizer.synthesize("Тест")

        self.assertEqual(caught.exception.stage, "audio_validation")
        self.assertEqual(caught.exception.code, "ogg_opus_invalid")

    def test_missing_model_and_ffmpeg_have_distinct_safe_codes(self) -> None:
        with TemporaryDirectory() as directory:
            missing_voice = Path(directory) / "missing.onnx"
            synthesizer = PiperVoiceSynthesizer(binary="piper", voice=str(missing_voice))
            with patch("app.tts.shutil.which", return_value="/usr/bin/tool"):
                with self.assertRaises(SpeechSynthesisUnavailable) as missing_model:
                    synthesizer.synthesize("Тест")
            self.assertEqual(missing_model.exception.stage, "voice_model")
            self.assertEqual(missing_model.exception.code, "voice_model_not_found")

            voice = Path(directory) / "voice.onnx"
            voice.write_bytes(b"model")
            synthesizer = PiperVoiceSynthesizer(binary="piper", voice=str(voice))
            with (
                patch("app.tts.shutil.which", side_effect=lambda name: "/opt/piper" if name == "piper" else None),
                patch("app.tts.subprocess.run") as run,
            ):
                with self.assertRaises(SpeechSynthesisUnavailable) as missing_ffmpeg:
                    synthesizer.synthesize("Тест")
            self.assertEqual(missing_ffmpeg.exception.stage, "ffmpeg")
            self.assertEqual(missing_ffmpeg.exception.code, "ffmpeg_not_found")
            run.assert_not_called()

    def test_unexpected_cli_error_is_suppressed(self) -> None:
        result = diagnose_voice(FakeSynthesizer(error=RuntimeError("private-exception-marker")))
        self.assertEqual(result.code, "synthesis_error")
        self.assertEqual(result.stage, "synthesis")
        self.assertNotIn("private-exception-marker", str(result))

    def test_main_prints_safe_success_and_does_not_start_telegram(self) -> None:
        output = io.StringIO()
        with (
            patch("app.voice_diagnostic.Settings.from_env", return_value=object()),
            patch("app.voice_diagnostic._build_speech_synthesizer", return_value=FakeSynthesizer()),
            redirect_stdout(output),
        ):
            exit_code = main()
        self.assertEqual(exit_code, 0)
        self.assertIn("Result: ogg_opus_valid", output.getvalue())
        self.assertIn("Telegram delivery is still untested", output.getvalue())
        self.assertNotIn(TEST_VOICE_TEXT, output.getvalue())
        self.assertNotIn("AIC_TELEGRAM_BOT_TOKEN", output.getvalue())

    def test_main_config_error_does_not_print_exception_values(self) -> None:
        output = io.StringIO()
        with (
            patch("app.voice_diagnostic.Settings.from_env", side_effect=ValueError("private-config-value")),
            redirect_stdout(output),
        ):
            exit_code = main()
        self.assertEqual(exit_code, 2)
        self.assertIn("Result: config_invalid", output.getvalue())
        self.assertNotIn("private-config-value", output.getvalue())

    def test_powershell_entry_point_is_module_based_and_does_not_start_server(self) -> None:
        script = Path("run.ps1").read_text(encoding="utf-8")
        self.assertIn("[switch]$DiagnoseVoice", script)
        self.assertIn("& $python -m app.voice_diagnostic", script)
        self.assertIn("no second AIC server and no Telegram request", script)


if __name__ == "__main__":
    unittest.main()
