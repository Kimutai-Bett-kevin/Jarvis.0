#!/usr/bin/env python3
"""
Test Gemini text-to-speech standalone, no AI chat involved.

Usage:
  python3 test_tts.py "hello, this is a test"
"""

import sys
from tts_tools import synthesize_speech


def main():
    text = sys.argv[1] if len(sys.argv) > 1 else "Hello, this is a test of Jarvis voice output."
    print(f'Synthesizing: "{text}"')

    try:
        audio = synthesize_speech(text)
    except Exception as e:
        print(f"FAILED: {e}")
        sys.exit(1)

    out_path = "test_output.wav"
    with open(out_path, "wb") as f:
        f.write(audio)

    print(f"Saved {len(audio)} bytes to {out_path}")
    print(f"Play it with: aplay {out_path}")


if __name__ == "__main__":
    main()
