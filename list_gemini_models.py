#!/usr/bin/env python3
"""
List Gemini models from the live API, filtered by keyword, so we can find
the correct current TTS model name rather than guessing (their catalog
changes — we already hit this once today with gemini-2.0-flash being
retired).

Usage:
  python3 list_gemini_models.py tts
  python3 list_gemini_models.py          # defaults to "tts"

Requires GOOGLE_API_KEY to be set.
"""

import os
import sys
from google import genai


def main():
    api_key = os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        print("GOOGLE_API_KEY is not set.")
        sys.exit(1)

    keyword = (sys.argv[1] if len(sys.argv) > 1 else "tts").lower()

    client = genai.Client(api_key=api_key)
    found = False
    for m in client.models.list():
        text = str(m).lower()
        if keyword in text:
            found = True
            print(m)
            print("-" * 80)

    if not found:
        print(f"No models matched '{keyword}'. Try a broader keyword, "
              f"or run with no argument to see the default 'tts' search, "
              f"or remove the filter entirely to see everything Gemini offers.")


if __name__ == "__main__":
    main()
