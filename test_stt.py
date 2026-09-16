#!/usr/bin/env python3
"""
Test Gemini speech-to-text standalone, no chat app involved.

First record a short test clip with your mic:
  arecord -d 5 -f cd test_input.wav
(speaks for up to 5 seconds, saves to test_input.wav)

Then transcribe it:
  python3 test_stt.py test_input.wav
"""

import sys
from stt_tools import transcribe_audio


def main():
    path = sys.argv[1] if len(sys.argv) > 1 else "test_input.wav"
    try:
        with open(path, "rb") as f:
            audio_bytes = f.read()
    except FileNotFoundError:
        print(f"{path} not found. Record one first: arecord -d 5 -f cd {path}")
        sys.exit(1)

    print(f"Transcribing {path} ({len(audio_bytes)} bytes)...")
    try:
        text = transcribe_audio(audio_bytes, mime_type="audio/wav")
    except Exception as e:
        print(f"FAILED: {e}")
        sys.exit(1)

    print(f"Transcribed: {text}")


if __name__ == "__main__":
    main()
