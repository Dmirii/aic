from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Protocol


class SpeechSynthesizer(Protocol):
    def synthesize(self, text: str) -> bytes:
        """Return an OGG/Opus voice note without retaining it after the call."""


MAX_SPEECH_CHARS = 1800
MAX_WAVE_BYTES = 48 * 1024 * 1024
MAX_OPUS_BYTES = 10 * 1024 * 1024

_SAFE_ENVIRONMENT_KEYS = frozenset(
    {
        "PATH",
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "HOMEDRIVE",
        "HOMEPATH",
        "LOCALAPPDATA",
        "APPDATA",
    }
)


class SpeechSynthesisUnavailable(RuntimeError):
    """The configured local speech path cannot safely produce a voice note."""


def _encode_wave_to_opus(
    *,
    wave_path: Path,
    folder: Path,
    timeout_seconds: int,
    environment: dict[str, str],
) -> bytes:
    """Encode a local WAV file to a bounded OGG/Opus voice note with local FFmpeg."""
    ffmpeg = shutil.which("ffmpeg.exe") or shutil.which("ffmpeg")
    if not ffmpeg:
        raise SpeechSynthesisUnavailable("FFmpeg is required for Telegram voice replies.")
    opus_path = folder / "reply.ogg"
    try:
        converted = subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(wave_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                "48000",
                "-c:a",
                "libopus",
                "-b:a",
                "32k",
                "-vbr",
                "on",
                "-application",
                "voip",
                "-f",
                "ogg",
                str(opus_path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=min(timeout_seconds, 60),
            check=False,
            env=environment,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SpeechSynthesisUnavailable("Local audio encoding failed.") from exc
    if converted.returncode != 0 or not opus_path.is_file():
        raise SpeechSynthesisUnavailable("FFmpeg could not encode the local speech as OGG/Opus.")
    try:
        audio = opus_path.read_bytes()
    except OSError as exc:
        raise SpeechSynthesisUnavailable("The encoded voice note could not be read.") from exc
    if (
        len(audio) < 64
        or len(audio) > MAX_OPUS_BYTES
        or not audio.startswith(b"OggS")
        or b"OpusHead" not in audio[:256]
    ):
        raise SpeechSynthesisUnavailable("The local encoder did not return a bounded OGG/Opus voice note.")
    return audio


class WindowsSystemVoiceSynthesizer:
    """Synthesize with an installed Windows Russian SAPI voice and local FFmpeg."""

    engine_name = "windows_system_voice"

    _POWERSHELL_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
try {
    Add-Type -AssemblyName System.Speech
    $inputStream = [Console]::OpenStandardInput()
    $memory = New-Object System.IO.MemoryStream
    $inputStream.CopyTo($memory)
    $json = [System.Text.Encoding]::UTF8.GetString($memory.ToArray())
    $payload = ConvertFrom-Json -InputObject $json
    if ($null -eq $payload -or $payload.text -isnot [string]) { exit 20 }
    $text = [string]$payload.text
    if ([string]::IsNullOrWhiteSpace($text)) { exit 21 }

    $synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
    try {
        $russian = @($synth.GetInstalledVoices() | Where-Object {
            $_.Enabled -and $_.VoiceInfo.Culture.Name -like 'ru*'
        })
        if ($russian.Count -eq 0) { exit 22 }
        $male = @($russian | Where-Object {
            $_.VoiceInfo.Gender -eq [System.Speech.Synthesis.VoiceGender]::Male
        })
        if ($male.Count -gt 0) { $selected = $male[0] } else { $selected = $russian[0] }
        $synth.SelectVoice($selected.VoiceInfo.Name)
        $synth.Rate = -1
        $synth.SetOutputToWaveFile($env:AIC_TTS_WAVE_PATH)
        $synth.Speak($text)
    }
    finally {
        $synth.Dispose()
    }
}
catch {
    [Console]::Error.WriteLine('LOCAL_SPEECH_FAILED')
    exit 1
}
"""

    def __init__(self, *, timeout_seconds: int = 90) -> None:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int) or not 10 <= timeout_seconds <= 180:
            raise ValueError("Speech timeout must be between 10 and 180 seconds.")
        self.timeout_seconds = timeout_seconds

    def synthesize(self, text: str) -> bytes:
        if os.name != "nt":
            raise SpeechSynthesisUnavailable("Windows system speech is not available on this host.")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_SPEECH_CHARS:
            raise SpeechSynthesisUnavailable("Text is empty or exceeds the local voice limit.")

        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
        ffmpeg = shutil.which("ffmpeg.exe") or shutil.which("ffmpeg")
        if not powershell or not ffmpeg:
            raise SpeechSynthesisUnavailable("Windows PowerShell and FFmpeg are required for Telegram voice replies.")

        with tempfile.TemporaryDirectory(prefix="aic-voice-") as temporary_directory:
            folder = Path(temporary_directory)
            wave_path = folder / "reply.wav"
            environment = {key: value for key, value in os.environ.items() if key.upper() in _SAFE_ENVIRONMENT_KEYS}
            environment["AIC_TTS_WAVE_PATH"] = str(wave_path)
            payload = json.dumps({"text": text}, ensure_ascii=False).encode("utf-8")
            try:
                result = subprocess.run(
                    [powershell, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", self._POWERSHELL_SCRIPT],
                    input=payload,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=self.timeout_seconds,
                    check=False,
                    env=environment,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise SpeechSynthesisUnavailable("Windows local speech generation failed.") from exc
            if result.returncode != 0 or not wave_path.is_file():
                raise SpeechSynthesisUnavailable("No usable local Russian system voice is installed.")
            try:
                wave_size = wave_path.stat().st_size
            except OSError as exc:
                raise SpeechSynthesisUnavailable("The local speech engine did not produce audio.") from exc
            if wave_size <= 44 or wave_size > MAX_WAVE_BYTES:
                raise SpeechSynthesisUnavailable("The generated local audio is outside the safe size limits.")

            return _encode_wave_to_opus(
                wave_path=wave_path,
                folder=folder,
                timeout_seconds=self.timeout_seconds,
                environment=environment,
            )


class PiperVoiceSynthesizer:
    """Synthesize with a local Piper neural voice (CPU) and local FFmpeg.

    Piper is an offline neural TTS: the binary runs with a local ``.onnx``
    voice model, reads the text from stdin and writes a WAV file. The WAV is
    encoded to the same bounded OGG/Opus format as the SAPI path.
    """

    engine_name = "piper_voice"

    def __init__(self, *, binary: str, voice: str, timeout_seconds: int = 90) -> None:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, int)
            or not 10 <= timeout_seconds <= 180
        ):
            raise ValueError("Speech timeout must be between 10 and 180 seconds.")
        if not isinstance(binary, str) or not binary.strip():
            raise ValueError("Piper binary must be a non-empty command or path.")
        if not isinstance(voice, str) or not voice.strip():
            raise ValueError("Piper voice model path must be a non-empty string.")
        self.timeout_seconds = timeout_seconds
        self.binary = binary.strip()
        self.voice = voice.strip()

    def synthesize(self, text: str) -> bytes:
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_SPEECH_CHARS:
            raise SpeechSynthesisUnavailable("Text is empty or exceeds the local voice limit.")
        piper = shutil.which(self.binary)
        ffmpeg = shutil.which("ffmpeg.exe") or shutil.which("ffmpeg")
        if not piper or not ffmpeg:
            raise SpeechSynthesisUnavailable("Local Piper and FFmpeg are required for Telegram voice replies.")
        voice_path = Path(self.voice)
        if not voice_path.is_file():
            raise SpeechSynthesisUnavailable("The configured Piper voice model was not found.")
        with tempfile.TemporaryDirectory(prefix="aic-voice-") as temporary_directory:
            folder = Path(temporary_directory)
            wave_path = folder / "reply.wav"
            environment = {key: value for key, value in os.environ.items() if key.upper() in _SAFE_ENVIRONMENT_KEYS}
            try:
                result = subprocess.run(
                    [
                        piper,
                        "--model",
                        str(voice_path),
                        "--output_file",
                        str(wave_path),
                    ],
                    input=text.encode("utf-8"),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=self.timeout_seconds,
                    check=False,
                    env=environment,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise SpeechSynthesisUnavailable("Local Piper speech generation failed.") from exc
            if result.returncode != 0 or not wave_path.is_file():
                raise SpeechSynthesisUnavailable("Piper did not produce audio; check the binary and voice model.")
            try:
                wave_size = wave_path.stat().st_size
            except OSError as exc:
                raise SpeechSynthesisUnavailable("The local speech engine did not produce audio.") from exc
            if wave_size <= 44 or wave_size > MAX_WAVE_BYTES:
                raise SpeechSynthesisUnavailable("The generated local audio is outside the safe size limits.")
            return _encode_wave_to_opus(
                wave_path=wave_path,
                folder=folder,
                timeout_seconds=self.timeout_seconds,
                environment=environment,
            )
