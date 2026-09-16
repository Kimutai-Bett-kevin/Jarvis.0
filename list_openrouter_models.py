#!/usr/bin/env python3
"""
List DeepSeek (or any keyword) models from OpenRouter's live catalog,
so you don't have to hunt through the website by eye.

Usage:
  python3 list_openrouter_models.py deepseek
  python3 list_openrouter_models.py          # defaults to "deepseek"

No API key needed — this endpoint is public.
"""

import sys
import json
import urllib.request


def main():
    keyword = (sys.argv[1] if len(sys.argv) > 1 else "deepseek").lower()

    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/models",
        headers={"Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.load(resp)

    matches = [m for m in data.get("data", []) if keyword in m.get("id", "").lower()]

    if not matches:
        print(f"No models found matching '{keyword}'")
        return

    print(f"{'MODEL ID':55} {'PROMPT $':>10} {'COMPLETION $':>13}")
    print("-" * 82)
    for m in matches:
        mid = m.get("id", "")
        pricing = m.get("pricing", {})
        prompt_price = pricing.get("prompt", "?")
        completion_price = pricing.get("completion", "?")
        free_marker = " <-- FREE" if mid.endswith(":free") else ""
        print(f"{mid:55} {str(prompt_price):>10} {str(completion_price):>13}{free_marker}")


if __name__ == "__main__":
    main()
