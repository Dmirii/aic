from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.tts import SpeechSynthesisUnavailable, WindowsSystemVoiceSynthesizer


TEST_OGG_OPUS = b"OggS" + bytes(24) + b"OpusHead" + bytes(80)


class WindowsSystemVoiceSynthesizerTests(unittest.TestCase):
    def test_fails_closed_outside_windows_without_starting_processes(self) -> None:
        synthesizer = WindowsSystemVoiceSynthesizer()
        fake_os = SimpleNamespace(name="posix", environ={})
        with patch("app.tts.os", fake_os), patch("app.tts.subprocess.run") as run:
            with self.assertRaises(SpeechSynthesisUnavailable):
                synthesizer.synthesize("Русский текст")
        run.assert_not_called()

    def test_rejects_oversized_text_before_looking_up_executables(self) -> None:
        synthesizer = WindowsSystemVoiceSynthesizer()
        fake_os = SimpleNamespace(name="nt", environ={})
        with patch("app.tts.os", fake_os), patch("app.tts.shutil.which") as which:
            with self.assertRaises(SpeechSynthesisUnavailable):
                synthesizer.synthesize("я" * 1801)
        which.assert_not_called()

    def test_uses_fixed_local_commands_and_cleans_temporary_audio(self) -> None:
        synthesizer = WindowsSystemVoiceSynthesizer()
        inherited_environment = os.environ.copy()
        inherited_environment["AIC_TELEGRAM_BOT_TOKEN"] = "not-for-child-processes"
        fake_os = SimpleNamespace(name="nt", environ=inherited_environment)
        executables = {
            "powershell.exe": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
            "ffmpeg.exe": r"C:\tools\ffmpeg.exe",
        }
        temporary_paths: list[Path] = []
        process_calls: list[tuple[list[str], dict]] = []
        text = "Привет. Это локальный ответ AIC."

        def fake_run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
            process_calls.append((args, kwargs))
            if "-Command" in args:
                wave_path = Path(kwargs["env"]["AIC_TTS_WAVE_PATH"])
                temporary_paths.append(wave_path.parent)
                wave_path.write_bytes(b"RIFF" + bytes(160))
            else:
                output_path = Path(args[-1])
                output_path.write_bytes(TEST_OGG_OPUS)
            return subprocess.CompletedProcess(args, 0)

        with (
            patch("app.tts.os", fake_os),
            patch("app.tts.shutil.which", side_effect=lambda name: executables.get(name)),
            patch("app.tts.subprocess.run", side_effect=fake_run),
        ):
            audio = synthesizer.synthesize(text)

        self.assertEqual(audio, TEST_OGG_OPUS)
        self.assertEqual(len(process_calls), 2)
        for _, kwargs in process_calls:
            self.assertNotIn("AIC_TELEGRAM_BOT_TOKEN", kwargs["env"])
            self.assertIn("AIC_TTS_WAVE_PATH", kwargs["env"])
        powershell_args, powershell_kwargs = process_calls[0]
        ffmpeg_args, ffmpeg_kwargs = process_calls[1]
        self.assertEqual(powershell_args[0], executables["powershell.exe"])
        self.assertEqual(ffmpeg_args[0], executables["ffmpeg.exe"])
        self.assertEqual(json.loads(powershell_kwargs["input"].decode("utf-8")), {"text": text})
        self.assertNotIn(text, powershell_args[-1])
        self.assertIn("System.Speech.Synthesis.SpeechSynthesizer", powershell_args[-1])
        self.assertIn("libopus", ffmpeg_args)
        self.assertIn("ogg", ffmpeg_args)
        self.assertEqual(powershell_kwargs["timeout"], 90)
        self.assertEqual(ffmpeg_kwargs["timeout"], 60)
        self.assertEqual(len(temporary_paths), 1)
        self.assertFalse(temporary_paths[0].exists())

    def test_missing_local_tools_raise_a_sanitized_unavailable_error(self) -> None:
        synthesizer = WindowsSystemVoiceSynthesizer()
        fake_os = SimpleNamespace(name="nt", environ={})
        with (
            patch("app.tts.os", fake_os),
            patch("app.tts.shutil.which", return_value=None),
            patch("app.tts.subprocess.run") as run,
        ):
            with self.assertRaises(SpeechSynthesisUnavailable) as error:
                synthesizer.synthesize("Русский текст")
        self.assertNotIn("powershell.exe", str(error.exception))
        run.assert_not_called()

    def test_invalid_timeout_is_rejected(self) -> None:
        for value in (True, 9, 181, "90"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                WindowsSystemVoiceSynthesizer(timeout_seconds=value)

    def test_run_script_accepts_voice_flag_while_template_keeps_it_off(self) -> None:
        project_root = Path(__file__).resolve().parents[1]
        run_script = (project_root / "run.ps1").read_text(encoding="utf-8")
        env_template = (project_root / ".env.example").read_text(encoding="utf-8")
        self.assertIn("'AIC_TELEGRAM_VOICE_REPLIES_ENABLED'", run_script)
        self.assertIn("AIC_TELEGRAM_VOICE_REPLIES_ENABLED=false", env_template)


if __name__ == "__main__":
    unittest.main()
