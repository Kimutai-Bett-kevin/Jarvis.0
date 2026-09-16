#!/usr/bin/env python3
"""
Jarvis — Step 1: bare chat loop.

Purpose of this step: prove the core loop works.
You type -> Jarvis calls Claude -> Jarvis prints the answer.

No tools. No memory persistence. No agents. Just the skeleton.
Everything else gets bolted on in later steps, once this is confirmed working.
"""

import os
import sys

try:
    import anthropic
except ImportError:
    print("Missing dependency. Run: pip install anthropic --break-system-packages")
    sys.exit(1)

MODEL = "claude-sonnet-4-6"

SYSTEM_PROMPT = (
    "You are Jarvis, Logan's personal AI workmate. "
    "For now you can only talk — no tools, no memory beyond this session. "
    "Be direct and concise."
)


def get_client() -> "anthropic.Anthropic":
    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("ANTHROPIC_API_KEY is not set.")
        print("Set it with: export ANTHROPIC_API_KEY=your_key_here")
        sys.exit(1)
    return anthropic.Anthropic(api_key=api_key)


def main() -> None:
    client = get_client()
    history: list[dict] = []

    print("Jarvis (step 1 — bare chat loop). Type 'exit' to quit.\n")

    while True:
        try:
            user_input = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting.")
            break

        if not user_input:
            continue
        if user_input.lower() in ("exit", "quit"):
            break

        history.append({"role": "user", "content": user_input})

        try:
            response = client.messages.create(
                model=MODEL,
                max_tokens=1024,
                system=SYSTEM_PROMPT,
                messages=history,
            )
        except Exception as e:
            print(f"[error calling Claude: {e}]")
            history.pop()  # don't keep a broken turn in history
            continue

        reply_text = "".join(
            block.text for block in response.content if block.type == "text"
        )
        print(f"jarvis> {reply_text}\n")

        history.append({"role": "assistant", "content": reply_text})


if __name__ == "__main__":
    main()
