"""
Jarvis — speech-to-text via Gemini.

Kept standalone for now, same pattern as tts_tools.py: prove it works on
its own before wiring into server.py / the browser microphone.

Uses the same general-purpose Gemini text model as chat (gemini-3.6-flash)
rather than a dedicated STT model — Gemini's multimodal models can take
audio directly as input. If this turns out to need a different/dedicated
model, override via GEMINI_STT_MODEL.

Env vars:
  GOOGLE_API_KEY    (already in use)
  GEMINI_STT_MODEL  optional override
"""

import os


def transcribe_audio(audio_bytes: bytes, mime_type: str = "audio/wav", model: str | None = None) -> str:
    from google import genai
    from google.genai import types

    api_key = os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY not set")

    model = model or os.environ.get("GEMINI_STT_MODEL", "gemini-3.6-flash")

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(
        model=model,
        contents=[
            types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
            "Transcribe this audio exactly. Output only the spoken words, "
            "nothing else — no commentary, no quotation marks, no labels.",
        ],
    )
    return response.text.strip()
