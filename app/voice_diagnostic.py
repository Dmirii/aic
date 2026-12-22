from __future__ import annotations

from dataclasses import dataclass
import re

from .remote_channels import _build_speech_synthesizer
from .settings import Settings
from .tts import SpeechSynthesisUnavailable, SpeechSynthesizer, is_bounded_ogg_opus


TEST_VOICE_TEXT = "Проверка локальной голосовой заметки AIC."


@dataclass(frozen=True, slots=True)
class VoiceDiagnosticOutcome:
    code: str
    stage: str
    ok: bool = False
    exit_code: int | None = None
    audio_bytes: int | None = None


def diagnose_voice(
    synthesizer: SpeechSynthesizer,
    *,
    text: str = TEST_VOICE_TEXT,
) -> VoiceDiagnosticOutcome:
    """Run the real local synthesizer once, without Telegram or persistent audio."""
    try:
        audio = synthesizer.synthesize(text)
    except SpeechSynthesisUnavailable as exc:
        return VoiceDiagnosticOutcome(
            code=exc.code,
            stage=exc.stage,
            exit_code=exc.exit_code,
        )
    except Exception:
        # Unexpected exception text can contain paths, model keys or message data.
        return VoiceDiagnosticOutcome(code="synthesis_error", stage="synthesis")
    if not is_bounded_ogg_opus(audio):
        return VoiceDiagnosticOutcome(
            code="invalid_ogg_opus",
            stage="audio_validation",
            audio_bytes=len(audio) if isinstance(audio, bytes) else None,
        )
    return VoiceDiagnosticOutcome(
        code="ogg_opus_valid",
        stage="audio_validation",
        ok=True,
        audio_bytes=len(audio),
    )


def _safe_token(value: object, fallback: str) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[a-z0-9_]{1,80}", value) else fallback


def _stage_message(stage: str, code: str = "") -> str:
    if code == "piper_native_crash":
        return "Piper terminated with a Windows native error. Try a compatible Windows Piper runtime; raw stderr was suppressed."
    if stage == "piper":
        return "Piper failed; check the local binary and companion .onnx.json. Raw stderr was suppressed."
    if stage == "ffmpeg":
        return "FFmpeg/libopus failed; check the local FFmpeg installation. Raw stderr was suppressed."
    if stage == "voice_model":
        return "The configured Piper .onnx model was not found; its path was not displayed."
    if stage in {"wave_validation", "audio_validation"}:
        return "The generated audio did not pass the bounded WAV/OGG/Opus validation."
    if stage == "system_speech":
        return "Windows System.Speech failed; check the installed Russian system voice."
    if stage == "input":
        return "The fixed diagnostic text was rejected by the local synthesizer."
    return "Local speech synthesis failed; raw exception details were suppressed."


def main() -> int:
    print("Local voice diagnostic: Piper/SAPI -> WAV -> FFmpeg/libopus -> OGG/Opus")
    print("No Telegram request is made; no message text, secret, path or audio file is displayed or retained.")
    try:
        settings = Settings.from_env()
        synthesizer = _build_speech_synthesizer(settings)
    except Exception:
        print("Result: config_invalid")
        print("Stage: configuration")
        print("Check the local TTS/Telegram settings without sharing their values.")
        return 2

    engine = getattr(synthesizer, "engine_name", "local_voice")
    print(f"Engine: {_safe_token(engine, 'local_voice')}")
    result = diagnose_voice(synthesizer)
    print(f"Result: {_safe_token(result.code, 'speech_unavailable')}")
    print(f"Stage: {_safe_token(result.stage, 'synthesis')}")
    if result.exit_code is not None:
        print(f"Exit code: {result.exit_code}")
    if result.audio_bytes is not None:
        print(f"Audio bytes: {result.audio_bytes}")
    print(
        "OK: local OGG/Opus synthesis passed; Telegram delivery is still untested."
        if result.ok
        else _stage_message(result.stage, result.code)
    )
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
