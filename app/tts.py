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


class SpeechSynthesisUnavailable(RuntimeError):
    """The configured local speech path cannot safely produce a voice note."""


class WindowsSystemVoiceSynthesizer:
    """Synthesize with an installed Windows Russian SAPI voice and local FFmpeg."""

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
            opus_path = folder / "reply.ogg"
            safe_environment_keys = {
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
            environment = {
                key: value for key, value in os.environ.items() if key.upper() in safe_environment_keys
            }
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
                    timeout=min(self.timeout_seconds, 60),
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
