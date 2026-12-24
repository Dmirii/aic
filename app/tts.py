from __future__ import annotations

import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Protocol


# Emoji and pictographic symbols are shown in chat but must not be read aloud.
_SPEECH_NOISE_RE = re.compile(
    "[\U0001F000-\U0001FAFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF"
    "\uFE0E\uFE0F\u200D\u20E3]+"
)


def speech_text(text: str) -> str:
    """Return text prepared for speech: emoji removed, spacing tidied. Non-strings pass through."""
    if not isinstance(text, str):
        return text
    cleaned = _SPEECH_NOISE_RE.sub("", text)
    # Markdown markers are formatting for the chat, not words to speak.
    cleaned = re.sub(r"^[ \t]*#{1,6}[ \t]*", "", cleaned, flags=re.MULTILINE)
    cleaned = re.sub(r"\*+|~~|__|`+", "", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r" +\n", "\n", cleaned)
    return cleaned.strip()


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
    """A sanitized local speech failure with a machine-readable diagnostic stage."""

    def __init__(
        self,
        message: str,
        *,
        stage: str = "synthesis",
        code: str = "speech_unavailable",
        exit_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.exit_code = exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None


def is_bounded_ogg_opus(audio: object) -> bool:
    """Check only the bounded container/header contract required by Telegram."""
    return (
        isinstance(audio, bytes)
        and len(audio) >= 64
        and len(audio) <= MAX_OPUS_BYTES
        and audio.startswith(b"OggS")
        and b"OpusHead" in audio[:256]
    )


_WINDOWS_NTSTATUS_STACK_BUFFER_OVERRUN = 0xC0000409


def _piper_failure_code(returncode: int) -> str:
    """Classify known native crashes without retaining process output."""
    # Windows Python versions may report the same NTSTATUS as signed or unsigned.
    if returncode in {
        _WINDOWS_NTSTATUS_STACK_BUFFER_OVERRUN,
        _WINDOWS_NTSTATUS_STACK_BUFFER_OVERRUN - 0x100000000,
    }:
        return "piper_native_crash"
    return "piper_failed"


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
        raise SpeechSynthesisUnavailable(
            "FFmpeg is required for Telegram voice replies.",
            stage="ffmpeg",
            code="ffmpeg_not_found",
        )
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
    except subprocess.TimeoutExpired as exc:
        raise SpeechSynthesisUnavailable(
            "Local audio encoding timed out.",
            stage="ffmpeg",
            code="ffmpeg_timeout",
        ) from exc
    except OSError as exc:
        raise SpeechSynthesisUnavailable(
            "Local audio encoding failed to start.",
            stage="ffmpeg",
            code="ffmpeg_launch_failed",
        ) from exc
    if converted.returncode != 0:
        raise SpeechSynthesisUnavailable(
            "FFmpeg could not encode the local speech as OGG/Opus.",
            stage="ffmpeg",
            code="ffmpeg_failed",
            exit_code=converted.returncode,
        )
    if not opus_path.is_file():
        raise SpeechSynthesisUnavailable(
            "FFmpeg did not create the encoded voice note.",
            stage="ffmpeg",
            code="encoded_file_missing",
            exit_code=converted.returncode,
        )
    try:
        audio = opus_path.read_bytes()
    except OSError as exc:
        raise SpeechSynthesisUnavailable(
            "The encoded voice note could not be read.",
            stage="ffmpeg",
            code="encoded_file_read_failed",
        ) from exc
    if not is_bounded_ogg_opus(audio):
        raise SpeechSynthesisUnavailable(
            "The local encoder did not return a bounded OGG/Opus voice note.",
            stage="audio_validation",
            code="ogg_opus_invalid",
        )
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
        text = speech_text(text)
        if os.name != "nt":
            raise SpeechSynthesisUnavailable(
                "Windows system speech is not available on this host.",
                stage="system_speech",
                code="windows_speech_unavailable",
            )
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_SPEECH_CHARS:
            raise SpeechSynthesisUnavailable(
                "Text is empty or exceeds the local voice limit.",
                stage="input",
                code="text_invalid",
            )

        powershell = shutil.which("powershell.exe") or shutil.which("powershell")
        ffmpeg = shutil.which("ffmpeg.exe") or shutil.which("ffmpeg")
        if not powershell:
            raise SpeechSynthesisUnavailable(
                "Windows PowerShell is required for Telegram voice replies.",
                stage="system_speech",
                code="powershell_not_found",
            )
        if not ffmpeg:
            raise SpeechSynthesisUnavailable(
                "FFmpeg is required for Telegram voice replies.",
                stage="ffmpeg",
                code="ffmpeg_not_found",
            )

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
            except subprocess.TimeoutExpired as exc:
                raise SpeechSynthesisUnavailable(
                    "Windows local speech generation timed out.",
                    stage="system_speech",
                    code="system_speech_timeout",
                ) from exc
            except OSError as exc:
                raise SpeechSynthesisUnavailable(
                    "Windows local speech generation failed to start.",
                    stage="system_speech",
                    code="system_speech_launch_failed",
                ) from exc
            if result.returncode != 0:
                raise SpeechSynthesisUnavailable(
                    "No usable local Russian system voice is installed.",
                    stage="system_speech",
                    code="system_speech_failed",
                    exit_code=result.returncode,
                )
            if not wave_path.is_file():
                raise SpeechSynthesisUnavailable(
                    "Windows local speech did not create audio.",
                    stage="system_speech",
                    code="system_speech_no_wave",
                    exit_code=result.returncode,
                )
            try:
                wave_size = wave_path.stat().st_size
            except OSError as exc:
                raise SpeechSynthesisUnavailable(
                    "The local speech engine did not produce readable audio.",
                    stage="wave_validation",
                    code="wave_read_failed",
                ) from exc
            if wave_size <= 44 or wave_size > MAX_WAVE_BYTES:
                raise SpeechSynthesisUnavailable(
                    "The generated local audio is outside the safe size limits.",
                    stage="wave_validation",
                    code="wave_invalid",
                )

            return _encode_wave_to_opus(
                wave_path=wave_path,
                folder=folder,
                timeout_seconds=self.timeout_seconds,
                environment=environment,
            )


class PiperVoiceSynthesizer:
    """Synthesize with a local Piper neural voice (CPU) and local FFmpeg.

    Piper is an offline neural TTS: the binary runs with a local ``.onnx``
    voice model, reads the text from stdin and writes a WAV file. The WAV file
    is encoded to the same bounded OGG/Opus format as the SAPI path.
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
        text = speech_text(text)
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_SPEECH_CHARS:
            raise SpeechSynthesisUnavailable(
                "Text is empty or exceeds the local voice limit.",
                stage="input",
                code="text_invalid",
            )
        piper = shutil.which(self.binary)
        if not piper:
            raise SpeechSynthesisUnavailable(
                "Local Piper is required for Telegram voice replies.",
                stage="piper",
                code="piper_not_found",
            )
        ffmpeg = shutil.which("ffmpeg.exe") or shutil.which("ffmpeg")
        if not ffmpeg:
            raise SpeechSynthesisUnavailable(
                "FFmpeg is required for Telegram voice replies.",
                stage="ffmpeg",
                code="ffmpeg_not_found",
            )
        voice_path = Path(self.voice)
        if not voice_path.is_file():
            raise SpeechSynthesisUnavailable(
                "The configured Piper voice model was not found.",
                stage="voice_model",
                code="voice_model_not_found",
            )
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
            except subprocess.TimeoutExpired as exc:
                raise SpeechSynthesisUnavailable(
                    "Local Piper speech generation timed out.",
                    stage="piper",
                    code="piper_timeout",
                ) from exc
            except OSError as exc:
                raise SpeechSynthesisUnavailable(
                    "Local Piper speech generation failed to start.",
                    stage="piper",
                    code="piper_launch_failed",
                ) from exc
            if result.returncode != 0:
                raise SpeechSynthesisUnavailable(
                    "Piper did not produce audio; check the binary and voice model.",
                    stage="piper",
                    code=_piper_failure_code(result.returncode),
                    exit_code=result.returncode,
                )
            if not wave_path.is_file():
                raise SpeechSynthesisUnavailable(
                    "Piper did not create a WAV file.",
                    stage="piper",
                    code="piper_no_wave",
                    exit_code=result.returncode,
                )
            try:
                wave_size = wave_path.stat().st_size
            except OSError as exc:
                raise SpeechSynthesisUnavailable(
                    "The local speech engine did not produce readable audio.",
                    stage="wave_validation",
                    code="wave_read_failed",
                ) from exc
            if wave_size <= 44 or wave_size > MAX_WAVE_BYTES:
                raise SpeechSynthesisUnavailable(
                    "The generated local audio is outside the safe size limits.",
                    stage="wave_validation",
                    code="wave_invalid",
                )
            return _encode_wave_to_opus(
                wave_path=wave_path,
                folder=folder,
                timeout_seconds=self.timeout_seconds,
                environment=environment,
            )
