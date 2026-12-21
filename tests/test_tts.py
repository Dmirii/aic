from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from app.settings import Settings
from app.tts import (
    MAX_SPEECH_CHARS,
    PiperVoiceSynthesizer,
    SpeechSynthesisUnavailable,
    WindowsSystemVoiceSynthesizer,
)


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


class PiperVoiceSynthesizerTests(unittest.TestCase):
    def test_synthesizes_with_local_piper_and_encodes_opus(self) -> None:
        with TemporaryDirectory() as temporary_directory:
            voice_path = Path(temporary_directory) / "ru.onnx"
            voice_path.write_bytes(b"onnx-model")
            synthesizer = PiperVoiceSynthesizer(binary="piper", voice=str(voice_path))
            fake_os = SimpleNamespace(
                name="posix",
                environ={"PATH": "/usr/bin", "AIC_TELEGRAM_BOT_TOKEN": "token-should-never-leak"},
            )
            executables = {
                "piper": "/opt/piper/piper",
                "ffmpeg": "/usr/bin/ffmpeg",
            }

            def which(command: str) -> str | None:
                return executables.get(command)

            fake_subprocess = SimpleNamespace(
                CompletedProcess=subprocess.CompletedProcess,
                PIPE=subprocess.PIPE,
                TimeoutExpired=subprocess.TimeoutExpired,
            )
            process_calls: list[tuple[list[str], dict[str, object]]] = []

            def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
                process_calls.append((list(args), kwargs))
                if args[0] == executables["piper"]:
                    Path(args[-1]).write_bytes(b"RIFF" + bytes(160))
                else:
                    Path(args[-1]).write_bytes(TEST_OGG_OPUS)
                return subprocess.CompletedProcess(args, 0)

            with (
                patch("app.tts.os", fake_os),
                patch("app.tts.shutil.which", side_effect=which),
                patch("app.tts.subprocess.run", side_effect=fake_run),
            ):
                audio = synthesizer.synthesize(text="Проверка локального нейроголоса.")

        self.assertEqual(audio, TEST_OGG_OPUS)
        piper_call, ffmpeg_call = process_calls
        piper_args, piper_kwargs = piper_call
        self.assertEqual(piper_args[0], executables["piper"])
        self.assertEqual(piper_args[1], "--model")
        self.assertEqual(piper_args[2], str(voice_path))
        self.assertEqual(piper_args[3], "--output_file")
        self.assertEqual(piper_kwargs["input"], "Проверка локального нейроголоса.".encode("utf-8"))
        self.assertNotIn("Проверка", " ".join(piper_args))
        self.assertNotIn("token-should-leak", str(piper_kwargs["env"]))
        self.assertNotIn("token-should-leak", str(ffmpeg_call[1]["env"]))
        self.assertFalse(Path(piper_args[-1]).exists())
        self.assertEqual(ffmpeg_call[1]["timeout"], 60)

    def test_missing_local_tools_fail_before_piper_runs(self) -> None:
        synthesizer = PiperVoiceSynthesizer(binary="piper", voice="ru.onnx")
        with (
            patch("app.tts.shutil.which", return_value=None),
            patch("app.tts.subprocess.run") as run,
        ):
            with self.assertRaises(SpeechSynthesisUnavailable):
                synthesizer.synthesize(text="Тест")
        run.assert_not_called()

    def test_missing_voice_model_fails_before_piper_runs(self) -> None:
        synthesizer = PiperVoiceSynthesizer(binary="piper", voice="does/not/exist.onnx")
        with (
            patch("app.tts.shutil.which", side_effect=lambda name: f"/usr/bin/{name}"),
            patch("app.tts.subprocess.run") as run,
        ):
            with self.assertRaises(SpeechSynthesisUnavailable):
                synthesizer.synthesize(text="Тест")
        run.assert_not_called()

    def test_rejects_oversized_text_before_tool_lookup(self) -> None:
        synthesizer = PiperVoiceSynthesizer(binary="piper", voice="ru.onnx")
        with (
            patch("app.tts.shutil.which") as which,
            patch("app.tts.subprocess.run") as run,
        ):
            with self.assertRaises(SpeechSynthesisUnavailable):
                synthesizer.synthesize(text="x" * (MAX_SPEECH_CHARS + 1))
        which.assert_not_called()
        run.assert_not_called()

    def test_rejects_invalid_constructor_arguments(self) -> None:
        with self.assertRaises(ValueError):
            PiperVoiceSynthesizer(binary="piper", voice="ru.onnx", timeout_seconds=True)
        with self.assertRaises(ValueError):
            PiperVoiceSynthesizer(binary="piper", voice="ru.onnx", timeout_seconds=5)
        with self.assertRaises(ValueError):
            PiperVoiceSynthesizer(binary="  ", voice="ru.onnx")
        with self.assertRaises(ValueError):
            PiperVoiceSynthesizer(binary="piper", voice="")

    def test_run_script_and_env_template_allow_piper_settings(self) -> None:
        run_script = Path("run.ps1").read_text(encoding="utf-8")
        env_template = Path(".env.example").read_text(encoding="utf-8")
        self.assertIn("'AIC_TTS_ENGINE'", run_script)
        self.assertIn("'AIC_PIPER_BIN'", run_script)
        self.assertIn("'AIC_PIPER_VOICE'", run_script)
        self.assertIn("AIC_TTS_ENGINE=sapi", env_template)
        self.assertIn("AIC_PIPER_BIN=", env_template)
        self.assertIn("AIC_PIPER_VOICE=", env_template)


class TtsEngineSettingsTests(unittest.TestCase):
    def test_defaults_to_windows_sapi(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings.from_env()
        self.assertEqual(settings.tts_engine, "sapi")
        self.assertEqual(settings.piper_binary, "piper")
        self.assertIsNone(settings.piper_voice)

    def test_unknown_engine_is_rejected(self) -> None:
        with patch.dict(os.environ, {"AIC_TTS_ENGINE": "cloud"}, clear=True):
            with self.assertRaises(ValueError):
                Settings.from_env()

    def test_piper_engine_requires_a_voice_model(self) -> None:
        with patch.dict(os.environ, {"AIC_TTS_ENGINE": "piper"}, clear=True):
            with self.assertRaises(ValueError):
                Settings.from_env()

    def test_piper_engine_accepts_binary_and_voice(self) -> None:
        env = {
            "AIC_TTS_ENGINE": "PIPER",
            "AIC_PIPER_BIN": " C:\\tools\\piper.exe ",
            "AIC_PIPER_VOICE": "C:\\voices\\ru.onnx",
        }
        with patch.dict(os.environ, env, clear=True):
            settings = Settings.from_env()
        self.assertEqual(settings.tts_engine, "piper")
        self.assertEqual(settings.piper_binary, "C:\\tools\\piper.exe")
        self.assertEqual(settings.piper_voice, "C:\\voices\\ru.onnx")
