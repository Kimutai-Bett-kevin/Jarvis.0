"""Model provider configuration and provider-neutral chat adapters.

Legacy `call_*` helpers below remain for isolated plain-text experiments.
Production chat supports Anthropic, xAI Responses and Gemini Interactions.
"""

import concurrent.futures
import os
import json
from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class ProviderDescriptor:
    """Non-secret provider configuration and verified capability snapshot.

    `capabilities` is deliberately empty until an adapter has queried and
    verified those features. Configuration alone is not proof of support.
    """

    provider_id: str
    display_name: str
    api_key_env: str
    model_env: str
    default_model: str | None = None
    capabilities: frozenset[str] = frozenset()


PROVIDER_REGISTRY: Mapping[str, ProviderDescriptor] = {
    "xai": ProviderDescriptor("xai", "xAI", "XAI_API_KEY", "XAI_MODEL"),
    "gemini": ProviderDescriptor("gemini", "Google Gemini", "GOOGLE_API_KEY", "GEMINI_MODEL"),
    "anthropic": ProviderDescriptor("anthropic", "Anthropic", "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL"),
    "openai": ProviderDescriptor("openai", "OpenAI", "OPENAI_API_KEY", "OPENAI_MODEL"),
    "openrouter": ProviderDescriptor("openrouter", "OpenRouter", "OPENROUTER_API_KEY", "OPENROUTER_MODEL"),
}


def provider_status(environ: Mapping[str, str] | None = None) -> list[dict]:
    """Return safe, deterministic provider readiness metadata; never keys."""
    env = os.environ if environ is None else environ
    return [
        {
            "id": descriptor.provider_id,
            "name": descriptor.display_name,
            "configured": bool(env.get(descriptor.api_key_env)),
            "model": env.get(descriptor.model_env) or descriptor.default_model,
            "capabilities": sorted(descriptor.capabilities),
        }
        for descriptor in PROVIDER_REGISTRY.values()
    ]


def resolve_provider(provider_id: str, environ: Mapping[str, str] | None = None) -> ProviderDescriptor:
    """Resolve a configured provider without returning its credential."""
    try:
        descriptor = PROVIDER_REGISTRY[provider_id]
    except KeyError:
        raise ValueError(f"Unsupported provider: {provider_id}") from None
    env = os.environ if environ is None else environ
    if not env.get(descriptor.api_key_env):
        raise RuntimeError(f"{descriptor.api_key_env} is not set")
    return descriptor


def xai_tools(anthropic_tools: list[dict]) -> list[dict]:
    """Translate the existing tool schema to xAI Responses function tools."""
    return [
        {
            "type": "function",
            "name": tool["name"],
            "description": tool.get("description", ""),
            "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
        }
        for tool in anthropic_tools
    ]


def xai_input(messages: list[dict]) -> list[dict]:
    """Map stored Anthropic-shaped history into stateless Responses input."""
    result: list[dict] = []
    for message in messages:
        role, content = message.get("role"), message.get("content")
        if isinstance(content, str):
            if content:
                result.append({"role": role, "content": content})
            continue
        if not isinstance(content, list):
            continue
        xai_items = [
            block.get("item") for block in content
            if isinstance(block, dict) and block.get("type") == "xai_output_item"
        ]
        if role == "assistant" and xai_items:
            result.extend(item for item in xai_items if isinstance(item, dict))
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text"):
                result.append({"role": role, "content": block["text"]})
            elif role == "assistant" and block.get("type") == "tool_use":
                result.append({
                    "type": "function_call",
                    "call_id": block["id"],
                    "name": block["name"],
                    "arguments": json.dumps(block.get("input", {}), ensure_ascii=False),
                })
            elif role == "user" and block.get("type") == "tool_result":
                result.append({
                    "type": "function_call_output",
                    "call_id": block["tool_use_id"],
                    "output": block.get("content", ""),
                })
    return result


def anthropic_input(messages: list[dict]) -> list[dict]:
    """Remove xAI-only continuation items before sending history to Claude."""
    normalized = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list):
            content = [
                block for block in content
                if not (isinstance(block, dict) and block.get("type") == "xai_output_item")
            ]
        normalized.append({"role": message.get("role"), "content": content})
    return normalized


def gemini_tools(anthropic_tools: list[dict]) -> list[dict]:
    """Translate existing JSON tool declarations to Interactions API shape."""
    return [
        {
            "type": "function",
            "name": tool["name"],
            "description": tool.get("description", ""),
            "parameters": tool.get("input_schema", {"type": "object", "properties": {}}),
        }
        for tool in anthropic_tools
    ]


def gemini_input(messages: list[dict]) -> list[dict]:
    """Translate durable tool transcripts to stateless Gemini Interactions steps."""
    result: list[dict] = []
    call_names: dict[str, str] = {}
    for message in messages:
        role, content = message.get("role"), message.get("content")
        if isinstance(content, str):
            if content:
                result.append({"type": "user_input" if role == "user" else "model_output", "text": content})
            continue
        if not isinstance(content, list):
            continue
        raw_steps = [
            block.get("step") for block in content
            if isinstance(block, dict) and block.get("type") == "gemini_output_step"
        ]
        if role == "assistant" and raw_steps:
            result.extend(step for step in raw_steps if isinstance(step, dict))
            for step in raw_steps:
                if isinstance(step, dict) and step.get("type") == "function_call":
                    call_id = step.get("id") or step.get("call_id")
                    if call_id and step.get("name"):
                        call_names[str(call_id)] = step["name"]
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text"):
                result.append({"type": "user_input" if role == "user" else "model_output", "text": block["text"]})
            elif role == "assistant" and block.get("type") == "tool_use":
                call_id = block.get("id")
                name = block.get("name")
                if call_id and name:
                    call_names[str(call_id)] = name
                result.append({
                    "type": "function_call",
                    "id": call_id,
                    "name": name,
                    "arguments": block.get("input", {}),
                })
            elif role == "user" and block.get("type") == "tool_result":
                raw_result = block.get("content", "")
                try:
                    parsed_result = json.loads(raw_result) if isinstance(raw_result, str) else raw_result
                except json.JSONDecodeError:
                    parsed_result = raw_result
                call_id = str(block.get("tool_use_id", ""))
                result.append({
                    "type": "function_result",
                    "call_id": call_id,
                    "name": call_names.get(call_id, "unknown_tool"),
                    "result": parsed_result,
                })
    return result


def _read(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def stream_gemini_turn(*, client, model: str, system: str, messages: list[dict], tools: list[dict]):
    """Yield normalized text and function calls from a Gemini Interaction stream."""
    interaction = None
    stream = client.interactions.create(
        model=model,
        input=gemini_input(messages),
        system_instruction=system,
        tools=gemini_tools(tools),
        stream=True,
        store=False,
    )
    for event in stream:
        event_type = _read(event, "event_type", _read(event, "type", ""))
        if event_type == "step.delta":
            delta = _read(event, "delta")
            if _read(delta, "type") == "text":
                text = _read(delta, "text", "")
                if text:
                    yield {"type": "text_delta", "text": text}
        elif event_type == "interaction.completed":
            interaction = _read(event, "interaction")
        elif event_type in {"interaction.failed", "error"}:
            error = _read(event, "error")
            raise RuntimeError(f"Gemini interaction failed: {_read(error, 'message', 'provider error')}")

    if interaction is None:
        raise RuntimeError("Gemini stream ended before interaction completion")
    steps = _read(interaction, "steps", []) or []
    calls = []
    normalized_steps = []
    for step in steps:
        dump = getattr(step, "model_dump", None)
        if callable(dump):
            normalized_steps.append(dump())
        elif isinstance(step, dict):
            normalized_steps.append(step)
        if _read(step, "type") == "function_call":
            arguments = _read(step, "arguments", {}) or {}
            if not isinstance(arguments, dict):
                raise RuntimeError(f"Gemini returned invalid arguments for tool {_read(step, 'name', '')}")
            calls.append({
                "id": _read(step, "id", _read(step, "call_id", "")),
                "name": _read(step, "name", ""),
                "input": arguments,
            })
    yield {
        "type": "completed",
        "tool_calls": calls,
        "response_items": normalized_steps,
        "finish_reason": "tool_use" if calls else "end_turn",
    }


def make_gemini_client(environ: Mapping[str, str] | None = None):
    descriptor = resolve_provider("gemini", environ)
    from google import genai

    env = os.environ if environ is None else environ
    return genai.Client(api_key=env[descriptor.api_key_env])


def stream_xai_turn(
    *, client, model: str, system: str, messages: list[dict], tools: list[dict]
):
    """Yield normalized text deltas, then one completed event.

    Keeping provider objects inside this adapter lets the chat loop and tool
    broker use the same data shapes regardless of the selected model.
    """
    with client.responses.stream(
        model=model,
        instructions=system,
        input=xai_input(messages),
        tools=xai_tools(tools),
        store=False,
    ) as stream:
        for event in stream:
            if getattr(event, "type", None) == "response.output_text.delta":
                yield {"type": "text_delta", "text": event.delta}
        response = stream.get_final_response()

    calls = []
    response_items = []
    for item in getattr(response, "output", []) or []:
        dump = getattr(item, "model_dump", None)
        if callable(dump):
            response_items.append(dump())
        if getattr(item, "type", None) == "function_call":
            try:
                arguments = json.loads(item.arguments or "{}")
            except (TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"xAI returned invalid arguments for tool {item.name}") from exc
            if not isinstance(arguments, dict):
                raise RuntimeError(f"xAI returned non-object arguments for tool {item.name}")
            calls.append({
                "id": item.call_id,
                "name": item.name,
                "input": arguments,
            })
    finish_reason = "tool_use" if calls else "end_turn"
    if getattr(response, "status", None) == "incomplete":
        details = getattr(response, "incomplete_details", None)
        reason = getattr(details, "reason", None)
        if reason in {"max_output_tokens", "max_tokens"}:
            finish_reason = "max_tokens"
    yield {
        "type": "completed",
        "tool_calls": calls,
        "response_items": response_items,
        "finish_reason": finish_reason,
    }


def make_xai_client(environ: Mapping[str, str] | None = None):
    descriptor = resolve_provider("xai", environ)
    from openai import OpenAI

    env = os.environ if environ is None else environ
    return OpenAI(api_key=env[descriptor.api_key_env], base_url="https://api.x.ai/v1")


def call_claude(prompt: str, model: str = "claude-sonnet-5-5") -> str:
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


def call_xai(prompt: str, model: str | None = None) -> str:
    """One-shot, non-streaming xAI call (OpenAI-compatible chat endpoint)."""
    from openai import OpenAI

    api_key = os.environ.get("XAI_API_KEY")
    if not api_key:
        raise RuntimeError("XAI_API_KEY not set")

    model = model or os.environ.get("XAI_MODEL", "grok-4.7")
    client = OpenAI(api_key=api_key, base_url="https://api.x.ai/v1")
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


def call_opus(prompt: str) -> str:
    return call_claude(prompt, model="claude-opus-5-5")


# Only providers with keys in .env are active. To re-enable GPT or
# DeepSeek, add OPENAI_API_KEY / OPENROUTER_API_KEY and uncomment.
PROVIDERS = {
    "sonnet": call_claude,
    "opus": call_opus,
    "gemini": call_gemini,
    # "gpt": call_openai,
    # "openrouter_free": call_openrouter_free,
}

# Roadmap Step 3/4: one-shot (no tools, no streaming, not persisted to any
# conversation) fan-out to multiple providers for the same prompt, plus a
# reconciliation pass. Deliberately separate from the main tool-using chat
# loop in server.py -- this is for "what do multiple models say", not for
# running a turn of the real conversation.
COMPARE_CALLERS = {
    "anthropic": call_claude,
    "xai": call_xai,
    "gemini": call_gemini,
}
RECONCILIATION_VERDICTS = {"AGREE", "PARTIAL", "CONFLICT"}


def compare(prompt: str, provider_ids: list[str] | None = None, environ: Mapping[str, str] | None = None) -> dict:
    """Send one prompt to several configured providers in parallel, then ask
    one of the responding providers to reconcile where the answers agree,
    partially agree, or conflict.

    Returns {"answers": [...], "reconciliation": {...} | None}. Each answer
    is {"provider", "name", "model", "text"} on success or {"provider",
    "name", "error"} on failure. `reconciliation` is None when fewer than
    two providers answered successfully.
    """
    env = os.environ if environ is None else environ
    candidate_ids = provider_ids or list(COMPARE_CALLERS)
    configured: list[tuple[str, ProviderDescriptor]] = []
    for provider_id in candidate_ids:
        if provider_id not in COMPARE_CALLERS:
            continue
        try:
            configured.append((provider_id, resolve_provider(provider_id, env)))
        except (ValueError, RuntimeError):
            continue  # not a known/configured provider -- skip, don't fail the whole compare

    if not configured:
        return {
            "answers": [],
            "reconciliation": None,
            "error": "None of the requested providers are configured: " + ", ".join(candidate_ids),
        }

    def run_one(provider_id: str, descriptor: ProviderDescriptor) -> dict:
        caller = COMPARE_CALLERS[provider_id]
        model = env.get(descriptor.model_env)
        try:
            text = caller(prompt, model) if model else caller(prompt)
            return {"provider": provider_id, "name": descriptor.display_name, "model": model or "(default)", "text": text}
        except Exception as exc:
            return {"provider": provider_id, "name": descriptor.display_name, "error": str(exc)}

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(configured)) as pool:
        answers = [future.result() for future in [pool.submit(run_one, pid, d) for pid, d in configured]]

    successful = [answer for answer in answers if "text" in answer]
    reconciliation = None
    if len(successful) >= 2:
        reconciler_prompt = (
            "You are reconciling answers from multiple AI models to the same question. "
            "Start your reply with exactly one word -- AGREE, PARTIAL, or CONFLICT -- "
            "then a colon, then a 2-4 sentence summary. AGREE means the answers "
            "substantively match; PARTIAL means they mostly agree but differ in some "
            "detail; CONFLICT means they give materially different answers. If CONFLICT "
            "or PARTIAL, say specifically what differs.\n\n"
            f"Question: {prompt}\n\n"
            + "\n\n".join(f"--- {answer['name']} ---\n{answer['text']}" for answer in successful)
        )
        reconciler_id, reconciler_descriptor = configured[0]
        try:
            reconciler_model = env.get(reconciler_descriptor.model_env)
            caller = COMPARE_CALLERS[reconciler_id]
            text = (caller(reconciler_prompt, reconciler_model) if reconciler_model else caller(reconciler_prompt)).strip()
            verdict, _, summary = text.partition(":")
            verdict = verdict.strip().upper()
            reconciliation = {
                "by": reconciler_descriptor.display_name,
                "verdict": verdict if verdict in RECONCILIATION_VERDICTS else "UNKNOWN",
                "summary": summary.strip() or text,
            }
        except Exception as exc:
            reconciliation = {"error": str(exc)}

    return {"answers": answers, "reconciliation": reconciliation}
