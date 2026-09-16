"""
Jarvis — model gateway, pass 1: plain chat only (no tools yet).

Goal of this file right now: prove each provider's API key and basic
wiring work, with the SAME call shape regardless of provider:

    call_<provider>(prompt: str, model: str | None = None) -> str

Once all four are confirmed working here, the next step wires tool-use
into each one (that's a bigger change per-provider since they don't all
speak Claude's tool format — OpenAI/DeepSeek share one shape, Gemini has
its own, Claude has its own).

Env vars (only set the ones for providers you're testing):
  ANTHROPIC_API_KEY   (already in use)
  OPENAI_API_KEY
  OPENROUTER_API_KEY  (used for the free general-purpose model via OpenRouter)
  GOOGLE_API_KEY
"""

import os


def call_claude(prompt: str, model: str = "claude-sonnet-5") -> str:
    import anthropic

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        raise RuntimeError("ANTHROPIC_API_KEY not set")

    client = anthropic.Anthropic(api_key=api_key)
    response = client.messages.create(
        model=model,
        max_tokens=1024,
        messages=[{"role": "user", "content": prompt}],
    )
    return "".join(b.text for b in response.content if b.type == "text")


def call_openai(prompt: str, model: str = "gpt-4o") -> str:
    from openai import OpenAI

    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY not set")

    client = OpenAI(api_key=api_key)
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
    )
    return response.choices[0].message.content


def call_openrouter_free(prompt: str, model: str | None = None) -> str:
    # Routed through OpenRouter instead of DeepSeek's own paid API, using a
    # free-tier model (no credits consumed on OpenRouter's side).
    #
    # IMPORTANT: I can't browse the web from here, so I can't confirm
    # OpenRouter's exact current free-model slug for DeepSeek — their
    # catalog changes. Check https://openrouter.ai/models , filter to
    # "DeepSeek" + free, and either pass the exact slug as OPENROUTER_MODEL
    # or update the default below.
    from openai import OpenAI

    api_key = os.environ.get("OPENROUTER_API_KEY")
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY not set")

    model = model or os.environ.get("OPENROUTER_MODEL", "z-ai/glm-5.2:free")

    client = OpenAI(api_key=api_key, base_url="https://openrouter.ai/api/v1")
    response = client.chat.completions.create(
        model=model,
        messages=[{"role": "user", "content": prompt}],
    )
    return response.choices[0].message.content


def call_gemini(prompt: str, model: str = "gemini-3.6-flash") -> str:
    from google import genai

    api_key = os.environ.get("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY not set")

    client = genai.Client(api_key=api_key)
    response = client.models.generate_content(model=model, contents=prompt)
    return response.text


PROVIDERS = {
    "claude": call_claude,
    "gpt": call_openai,
    "openrouter_free": call_openrouter_free,
    "gemini": call_gemini,
}
