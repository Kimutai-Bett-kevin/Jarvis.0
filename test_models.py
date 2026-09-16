#!/usr/bin/env python3
"""
Test each AI provider independently before wiring them into Jarvis.

Usage:
  python3 test_models.py "what is 12 * 4"

Skips any provider whose API key env var isn't set, so you can test
them one at a time as you get each key, rather than needing all four
at once.
"""

import sys
import model_gateway


def main():
    if len(sys.argv) < 2:
        prompt = "Reply with just the word 'working' and nothing else."
    else:
        prompt = sys.argv[1]

    print(f'Prompt: "{prompt}"\n')

    for name, fn in model_gateway.PROVIDERS.items():
        print(f"--- {name} ---")
        try:
            reply = fn(prompt)
            print(reply.strip())
        except RuntimeError as e:
            print(f"[skipped: {e}]")
        except Exception as e:
            print(f"[FAILED: {type(e).__name__}: {e}]")
        print()


if __name__ == "__main__":
    main()
