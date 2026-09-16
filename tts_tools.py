"""
Jarvis — text-to-speech via Gemini.

Kept standalone for now, same pattern as email_tools.py: prove it works
on its own before wiring it into server.py's chat flow.

Model/voice names are configurable via env vars because I can't verify
the current live catalog from here — run list_gemini_models.py first if
GEMINI_TTS_MODEL below turns out to be wrong/retired.

Env vars:
  GOOGLE_API_KEY     (already in use for Gemini text chat)
  GEMINI_TTS_MODEL   optional override, default below
  GEMINI_TTS_VOICE   optional override, default below
"""

import io
import os
import wave


def synthesize_speech(text: str, voice: str | None = None, model: str | None = None) -> bytes:
    """Returns a complete WAV file (bytes) — playable directly, no extra conversion needed."""
    from google import genai
    from google.genai import types

    api_key = os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY not set")

    model = model or os.environ.get("GEMINI_TTS_MODEL", "gemini-3.1-flash-tts-preview")
    voice = voice or os.environ.get("GEMINI_TTS_VOICE", "Kore")

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model,
        contents=text,
        config=types.GenerateContentConfig(
            response_modalities=["AUDIO"],
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice)
                )
            ),
        ),
    )

    pcm_data = response.candidates[0].content.parts[0].inline_data.data

    # Gemini TTS returns raw 16-bit mono PCM at 24kHz — wrap it in a WAV
    # header so it's a normal playable file, not just raw samples.
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(pcm_data)
    return buf.getvalue()
