#!/usr/bin/env python3
"""
Jarvis — Step 4: web server + login + email tools + shell command tool,
all via Claude tool-use.

- POST /login        -> checks password, sets a session cookie
- GET  /             -> chat page (redirects to /login if not authed)
- POST /api/chat     -> the actual Claude call, requires login

Jarvis can now call three tools on its own:
  - read_recent_emails   -> executes immediately (read-only, low risk)
  - send_email             -> only STAGES a draft, never sent until the
                              user explicitly confirms.
  - run_shell_command      -> only STAGES a command, never run until the
                              user explicitly confirms. ALL commands go
                              through this gate, not just "risky" ones —
                              simplest safe default for a first version.

This is the approval-gate design from the original vision doc: no
high-risk action executes without explicit human sign-off, and only one
action can be pending confirmation at a time.

Single-user assumption (this is your personal workmate, not multi-tenant),
so conversation history and pending-action state are simple in-memory
values, not per-session. Resets when the server restarts — persistent
memory is a later step.
"""

import json
import pathlib
import os
import re
import subprocess
import sys

try:
    import anthropic
    from fastapi import FastAPI, Request, Depends, HTTPException, Form
    from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse, Response, FileResponse
    from starlette.middleware.sessions import SessionMiddleware
except ImportError:
    print("Missing dependencies. Run:")
    print("  pip install anthropic fastapi 'uvicorn[standard]' itsdangerous --break-system-packages")
    sys.exit(1)

import email_tools
import tts_tools
import stt_tools

MODEL = os.environ.get("JARVIS_MODEL", "claude-sonnet-5")

OUTPUT_DIR = pathlib.Path(
    os.environ.get("JARVIS_OUTPUT_DIR", os.path.expanduser("~/jarvis/outputs"))
)
MAX_FILE_CONTENT_CHARS = 500_000  # ~500KB of text, generous for an HTML mockup

ALLOWED_OUTPUT_EXTENSIONS = {".html", ".md", ".txt", ".css", ".js", ".json", ".svg"}


def write_file(filename: str, content: str) -> dict:
    """Create a file in the sandboxed outputs/ folder and return a link to
    view/download it. Auto-executes — safe because it can ONLY write inside
    OUTPUT_DIR (path traversal stripped) and only for a small set of safe
    text-based extensions, never overwriting anything outside that folder
    or anything system-related."""
    safe_name = pathlib.Path(filename).name  # strips any directory components — "../../x" -> "x"
    if not safe_name:
        return {"error": "invalid filename"}
    ext = pathlib.Path(safe_name).suffix.lower()
    if ext not in ALLOWED_OUTPUT_EXTENSIONS:
        return {
            "error": f"'{ext}' is not an allowed output type. Allowed: "
            f"{', '.join(sorted(ALLOWED_OUTPUT_EXTENSIONS))}"
        }
    if len(content) > MAX_FILE_CONTENT_CHARS:
        return {"error": f"content too large ({len(content)} chars, max {MAX_FILE_CONTENT_CHARS})"}

    try:
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        path = OUTPUT_DIR / safe_name
        path.write_text(content)
    except Exception as e:
        return {"error": str(e)}

    return {
        "status": "saved",
        "filename": safe_name,
        "view_url": f"/outputs/{safe_name}",
        "note": "Tell the user this relative link — it opens correctly from the chat page on any device.",
    }


KNOWLEDGE_DIR = pathlib.Path(
    os.environ.get("JARVIS_KNOWLEDGE_DIR", os.path.expanduser("~/jarvis/knowledge"))
)


def load_knowledge() -> str:
    """Load every .md file in the knowledge folder into the system prompt.
    Missing folder or no files = no-op, Jarvis just runs without extra
    domain knowledge. This is the 'Business Knowledge Layer' from the
    original vision doc — drop a .md file in for any project/domain and
    Jarvis picks it up on next restart, no code change needed."""
    if not KNOWLEDGE_DIR.exists():
        return ""
    parts = []
    for f in sorted(KNOWLEDGE_DIR.glob("*.md")):
        try:
            parts.append(f"\n\n## Knowledge: {f.stem}\n\n{f.read_text()}")
        except Exception as e:
            print(f"[knowledge load error: {f}] {e}")
    return "".join(parts)


BASE_SYSTEM_PROMPT = (
    "You are Jarvis, Logan's personal AI workmate. Be direct and concise. "
    "When investigating something with multiple tool calls, don't narrate "
    "each step — do the work silently and give ONE final, direct answer "
    "(e.g. '35 in market, 12 in warehouse'), not a transcript of what you "
    "checked along the way. If something errors, state it briefly and "
    "either fix-and-retry silently (if the fix is itself read-only) or "
    "explain what's needed and stop, rather than showing every intermediate "
    "attempt.\n\n"
    "Email tools:\n"
    "- read_recent_emails: reads real emails immediately.\n"
    "- send_email: this only DRAFTS an email. It is never sent until the "
    "user explicitly confirms afterward (e.g. 'yes', 'send it').\n\n"
    "Shell tool:\n"
    "- run_shell_command: this only STAGES a command on Logan's Kali machine. "
    "It is never actually run until the user explicitly confirms afterward. "
    "Always show the user the exact command before they confirm.\n\n"
    "IMPORTANT: each run_shell_command call executes in a fresh, isolated "
    "shell — NOT a persistent terminal session. Environment variables set "
    "in one command do not carry over to the next command. For any task "
    "that needs sourced credentials or environment setup (see any project "
    "knowledge below for specifics), that sourcing step must be included "
    "in the SAME command string as the actual work, chained with &&, every "
    "single time — never assume a previous command's environment persists.\n\n"
    "Only one action (email or command) can be pending confirmation at a time. "
    "Never tell the user an email was sent or a command was run unless the "
    "system has told you it actually happened — do not assume or claim an "
    "action occurred that you have not been confirmed to have completed."
)

GDL_ENV_FILE = "/etc/gdl-pipeline.env"
GDL_PG_HOST = "10.50.175.24"
GDL_PG_USER = "postgres"
GDL_PG_DB = "postgres"

# Defense in depth: even though the system prompt tells the model this tool
# is for read-only work only, this check enforces it structurally — a
# mutating statement is rejected here regardless of what the model intends.
WRITE_KEYWORDS_RE = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|grant|revoke|create|"
    r"copy|merge|vacuum|reindex|refresh\s+materialized|"
    r"set|reset|set_config|do|call|lo_import|lo_export|lo_unlink|"
    r"pg_terminate_backend|pg_cancel_backend|pg_reload_conf|dblink_exec)\b",
    re.I,
)

# psql meta-commands are processed client-side, so \! (shell), \o (write
# file), \copy etc. would bypass the keyword check entirely. Only the
# schema-describing ones are allowed, and only one per call (no second
# backslash, since psql runs several meta-commands on one line).
ALLOWED_META_RE = re.compile(r"^\\(d[A-Za-z]*\+?|l\+?)(\s[^\\]*)?$")


def _load_gdl_env() -> dict:
    """Parse /etc/gdl-pipeline.env directly (KEY=VALUE lines) instead of
    shelling out to `source`, so credentials pass to subprocess as real env
    vars with no shell-quoting risk at all."""
    result = {}
    with open(GDL_ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            result[key.strip()] = value.strip().strip('"').strip("'")
    return result


def query_gdl_database(sql: str) -> dict:
    """Run a read-only query against the GDL Postgres database immediately —
    no staging, no confirmation needed, since write statements are rejected
    below before anything executes."""
    stripped = sql.strip()
    if stripped.startswith("\\") and not ALLOWED_META_RE.match(stripped):
        return {
            "error": (
                "Rejected: only the schema-describing psql meta-commands "
                "(\\d, \\dt, \\d+ <table>, \\l, ...) are allowed here, one per call."
            )
        }
    if WRITE_KEYWORDS_RE.search(sql):
        return {
            "error": (
                "Rejected: this tool only runs read-only queries. The SQL "
                "contains a keyword that looks like it writes/modifies data "
                "or schema. Use run_shell_command instead for anything that "
                "writes — that path requires the user's explicit confirmation."
            )
        }

    try:
        gdl_env = _load_gdl_env()
    except Exception as e:
        return {"error": f"could not read GDL credentials file ({GDL_ENV_FILE}): {e}"}

    env = os.environ.copy()
    env.update(gdl_env)
    env["PGPASSWORD"] = gdl_env.get("PG_PASS", "")
    # Server-side backstop: every transaction in this session is read-only.
    env["PGOPTIONS"] = "-c default_transaction_read_only=on"

    try:
        result = subprocess.run(
            ["psql", "-X", "-h", GDL_PG_HOST, "-U", GDL_PG_USER, "-d", GDL_PG_DB, "-c", sql],
            env=env,
            capture_output=True,
            text=True,
            timeout=SHELL_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return {"error": f"query timed out after {SHELL_TIMEOUT_SECONDS}s"}
    except FileNotFoundError:
        return {"error": "psql is not installed/not on PATH on this machine"}

    output = (result.stdout or "") + (result.stderr or "")
    output = output.strip() or "(no output)"
    if len(output) > MAX_OUTPUT_CHARS:
        output = output[:MAX_OUTPUT_CHARS] + "\n[... truncated]"
    return {"exit_code": result.returncode, "output": output}


GITHUB_TEXT_MAX_CHARS = 5000


def _github_request(url: str, accept: str = "application/vnd.github+json"):
    """Shared GitHub API GET helper. Returns (data_or_text, error)."""
    import urllib.request
    import urllib.error

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return None, "GITHUB_TOKEN not set"

    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": accept,
            "User-Agent": "jarvis-personal-assistant",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read(), None
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, "not found (wrong repo name, or no access)"
        return None, f"GitHub API error {e.code}: {e.reason}"
    except Exception as e:
        return None, str(e)


def get_github_readme(repo_full_name: str) -> dict:
    """Fetch a repo's README as raw text — the fastest way to understand
    what a project actually does. Read-only, auto-executes."""
    raw, err = _github_request(
        f"https://api.github.com/repos/{repo_full_name}/readme",
        accept="application/vnd.github.raw",
    )
    if err:
        return {"error": err}
    text = raw.decode("utf-8", errors="replace")
    if len(text) > GITHUB_TEXT_MAX_CHARS:
        text = text[:GITHUB_TEXT_MAX_CHARS] + "\n\n[... truncated]"
    return {"repo": repo_full_name, "readme": text}


def get_github_file_content(repo_full_name: str, path: str) -> dict:
    """Fetch the raw content of any specific file in a repo (not just the
    README) — e.g. an existing mockup, a config file, a specific script.
    Read-only, auto-executes."""
    raw, err = _github_request(
        f"https://api.github.com/repos/{repo_full_name}/contents/{path}",
        accept="application/vnd.github.raw",
    )
    if err:
        return {"error": err}
    text = raw.decode("utf-8", errors="replace")
    if len(text) > GITHUB_TEXT_MAX_CHARS:
        text = text[:GITHUB_TEXT_MAX_CHARS] + "\n\n[... truncated]"
    return {"repo": repo_full_name, "path": path, "content": text}


def list_github_repo_files(repo_full_name: str, path: str = "") -> dict:
    """List files/folders at a path in a repo (top level by default) — use
    when there's no README, or to understand a project's structure beyond
    what the README says. Read-only, auto-executes."""
    raw, err = _github_request(
        f"https://api.github.com/repos/{repo_full_name}/contents/{path}"
    )
    if err:
        return {"error": err}
    data = json.loads(raw)
    if not isinstance(data, list):
        return {"error": f"'{path}' is a file, not a directory"}
    entries = [{"name": e["name"], "type": e["type"]} for e in data]
    return {"repo": repo_full_name, "path": path or "/", "entries": entries}


def list_github_repos() -> dict:
    """List repos accessible to Logan's GitHub account — owned, collaborator,
    or org member. Read-only, auto-executes. Uses the GITHUB_TOKEN env var
    (a personal access token with at least 'repo' scope)."""
    import urllib.request
    import urllib.error

    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return {"error": "GITHUB_TOKEN not set"}

    url = (
        "https://api.github.com/user/repos"
        "?affiliation=owner,collaborator,organization_member"
        "&sort=updated&per_page=50"
    )
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "jarvis-personal-assistant",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.load(resp)
    except urllib.error.HTTPError as e:
        return {"error": f"GitHub API error {e.code}: {e.reason}"}
    except Exception as e:
        return {"error": str(e)}

    repos = [
        {
            "name": r["full_name"],
            "owner": r["owner"]["login"],
            "private": r["private"],
            "description": r.get("description"),
            "updated_at": r["updated_at"],
            "url": r["html_url"],
        }
        for r in data
    ]
    return {"repos": repos, "your_username": "Kimutai-Bett-kevin"}


LEARNED_KNOWLEDGE_FILE = KNOWLEDGE_DIR / "learned_facts.md"


def remember_db_fact(fact: str) -> dict:
    """Append a durable fact to the learned-knowledge file. Auto-executes —
    this only appends a note to a file, no risk, no confirmation needed.
    Takes effect starting the NEXT restart (system prompt is built once at
    startup), not this instant — the file watcher picks up .md changes in
    the knowledge folder too, so this happens automatically within moments,
    not just on the next code deploy."""
    try:
        KNOWLEDGE_DIR.mkdir(parents=True, exist_ok=True)
        with open(LEARNED_KNOWLEDGE_FILE, "a") as f:
            f.write(f"\n- {fact.strip()}\n")
        return {
            "status": "saved",
            "note": "Saved. Will be part of Jarvis's baseline knowledge starting next restart.",
        }
    except Exception as e:
        return {"error": str(e)}


def get_system_prompt() -> str:
    """Recomputed on every call (not cached) — reads knowledge/*.md fresh
    each time, so a fact Jarvis just learned via remember_db_fact is part
    of its own context on its very next model call, same conversation, no
    restart needed. Reading a few small .md files is cheap enough to do
    per-request."""
    return BASE_SYSTEM_PROMPT + load_knowledge()

TOOLS = [
    {
        "name": "query_gdl_database",
        "description": (
            "Run a READ-ONLY query (SELECT, \\d, EXPLAIN, information_schema "
            "lookups) against the GDL Postgres database. Executes immediately, "
            "no confirmation needed — use this freely for any investigation: "
            "finding tables, checking schemas, checking freshness, pulling "
            "numbers to answer a question. Chain as many calls as needed "
            "silently; do not narrate each query to the user or ask them to "
            "confirm — only the FINAL answer needs to reach them, concise and "
            "direct (e.g. '35 in market, 12 in warehouse'), not a step-by-step "
            "transcript. If a query errors, state the error briefly; if the "
            "fix is itself read-only, just retry with this tool — only fall "
            "back to run_shell_command (which requires confirmation) if a "
            "genuine write/schema change turns out to be necessary. Never "
            "pass a write statement here — it will be rejected."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "sql": {"type": "string", "description": "the read-only SQL to run"},
            },
            "required": ["sql"],
        },
    },
    {
        "name": "remember_db_fact",
        "description": (
            "Save a durable fact you just discovered about the GDL database "
            "(a table's purpose, which of two similar tables is the live/"
            "correct one, a useful query pattern, a schema quirk) so future "
            "conversations don't have to rediscover it. Use this whenever you "
            "learn something concrete and reusable — not for one-off answers "
            "to the user's actual question, just for genuinely durable schema/"
            "database knowledge. Auto-executes immediately, no confirmation "
            "needed — this only appends a note to a knowledge file."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "fact": {"type": "string", "description": "the fact to remember, written clearly enough to stand alone"},
            },
            "required": ["fact"],
        },
    },
    {
        "name": "list_github_repos",
        "description": (
            "List GitHub repos Logan has access to — owned, collaborator, "
            "or org member. Read-only, executes immediately, no confirmation "
            "needed. Use this when asked about 'my projects on GitHub', "
            "'repos I'm included in', etc."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_github_readme",
        "description": (
            "Fetch a repo's README to understand what it actually does — "
            "use this to study/understand a project's goal, not just its "
            "name. Read-only, executes immediately."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "repo_full_name": {"type": "string", "description": "e.g. 'Kimutai-Bett-kevin/jarvis'"},
            },
            "required": ["repo_full_name"],
        },
    },
    {
        "name": "get_github_file_content",
        "description": (
            "Fetch the raw content of any specific file in a repo (not just "
            "the README) — use this to pull an existing file's actual "
            "content, e.g. an existing mockup, config, or script, rather "
            "than rebuilding it from scratch. Read-only, executes immediately."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "repo_full_name": {"type": "string", "description": "e.g. 'Kimutai-Bett-kevin/jarvis'"},
                "path": {"type": "string", "description": "file path within the repo, e.g. 'docs/plan/mockup/x.html'"},
            },
            "required": ["repo_full_name", "path"],
        },
    },
    {
        "name": "list_github_repo_files",
        "description": (
            "List files/folders in a repo at a given path (top level by "
            "default). Use when there's no README, or to understand a "
            "project's structure beyond what the README says. Read-only, "
            "executes immediately."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "repo_full_name": {"type": "string", "description": "e.g. 'Kimutai-Bett-kevin/jarvis'"},
                "path": {"type": "string", "description": "subfolder path, omit for repo root"},
            },
            "required": ["repo_full_name"],
        },
    },
    {
        "name": "write_file",
        "description": (
            "Create a file (HTML mockup, markdown doc, etc.) that the user "
            "can view/download via a link. Auto-executes immediately — safe "
            "because it's sandboxed to a dedicated outputs folder and a "
            "small set of text-based file types only. Give the user the "
            "returned view_url as a link after this succeeds."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string", "description": "e.g. 'jarvis-mockup.html' — extension required"},
                "content": {"type": "string", "description": "the full file content"},
            },
            "required": ["filename", "content"],
        },
    },
    {
        "name": "read_recent_emails",
        "description": "Read the N most recent emails from the inbox, including sender, subject, date, and the actual message body text.",
        "input_schema": {
            "type": "object",
            "properties": {
                "n": {"type": "integer", "description": "how many recent emails to fetch, default 5"}
            },
        },
    },
    {
        "name": "send_email",
        "description": (
            "Draft an email to send. This does NOT send it — it only stages "
            "a draft that requires explicit user confirmation before it is "
            "actually sent."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "recipient email address"},
                "subject": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["to", "subject", "body"],
        },
    },
    {
        "name": "run_shell_command",
        "description": (
            "Propose a shell command to run on Logan's Kali machine. This does "
            "NOT run it — it only stages the command, requiring explicit user "
            "confirmation before it is actually executed."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "the exact shell command to run"},
                "reason": {"type": "string", "description": "brief reason for running this command"},
            },
            "required": ["command"],
        },
    },
]

CONFIRM_RE = re.compile(r"\b(yes|yep|yeah|send it|confirm|go ahead|do it|run it|execute)\b", re.I)

APP_PASSWORD = os.environ.get("JARVIS_PASSWORD")
SESSION_SECRET = os.environ.get("JARVIS_SESSION_SECRET")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")

if not APP_PASSWORD:
    print("JARVIS_PASSWORD is not set. Set a password: export JARVIS_PASSWORD=something-only-you-know")
    sys.exit(1)
if not SESSION_SECRET:
    print("JARVIS_SESSION_SECRET is not set. Set any random string: export JARVIS_SESSION_SECRET=$(openssl rand -hex 32)")
    sys.exit(1)
if not ANTHROPIC_API_KEY:
    print("ANTHROPIC_API_KEY is not set.")
    sys.exit(1)

client = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)

HISTORY_FILE = pathlib.Path(os.environ.get("JARVIS_HISTORY_FILE", os.path.expanduser("~/.jarvis_history.json")))
MAX_HISTORY_MESSAGES = int(os.environ.get("JARVIS_MAX_HISTORY", "200"))


def load_history() -> list[dict]:
    if HISTORY_FILE.exists():
        try:
            with open(HISTORY_FILE, "r") as f:
                return json.load(f)
        except Exception as e:
            print(f"[history load error, starting fresh] {e}")
    return []


def save_history(hist: list[dict]) -> None:
    try:
        with open(HISTORY_FILE, "w") as f:
            json.dump(hist, f)
    except Exception as e:
        print(f"[history save error] {e}")


def add_message(role: str, content) -> None:
    """Append a turn in memory and trim if over the cap. Does NOT save to
    disk here — that happens once per completed request (see event_stream),
    not on every individual append, so a tool-using turn doesn't trigger
    multiple full-file rewrites in a row."""
    history.append({"role": role, "content": content})
    if len(history) > MAX_HISTORY_MESSAGES:
        del history[: len(history) - MAX_HISTORY_MESSAGES]


history: list[dict] = load_history()
pending_action: dict | None = None  # {"type": "send_email"|"run_shell_command", "payload": {...}}

SHELL_TIMEOUT_SECONDS = int(os.environ.get("SHELL_TIMEOUT_SECONDS", "120"))
MAX_OUTPUT_CHARS = 3000


def run_tool(name: str, tool_input: dict) -> dict:
    """Execute a tool call. send_email and run_shell_command are both
    intercepted here — neither actually happens yet, they only stage
    pending_action for the confirmation gate in api_chat."""
    global pending_action

    if name == "read_recent_emails":
        n = tool_input.get("n") or 5
        try:
            return {"emails": email_tools.read_recent_emails(n=n)}
        except Exception as e:
            return {"error": str(e)}

    if name == "query_gdl_database":
        return query_gdl_database(tool_input["sql"])

    if name == "remember_db_fact":
        return remember_db_fact(tool_input["fact"])

    if name == "list_github_repos":
        return list_github_repos()

    if name == "get_github_readme":
        return get_github_readme(tool_input["repo_full_name"])

    if name == "get_github_file_content":
        return get_github_file_content(tool_input["repo_full_name"], tool_input["path"])

    if name == "list_github_repo_files":
        return list_github_repo_files(tool_input["repo_full_name"], tool_input.get("path", ""))

    if name == "write_file":
        return write_file(tool_input["filename"], tool_input["content"])

    if name == "send_email":
        payload = {
            "to": tool_input["to"],
            "subject": tool_input["subject"],
            "body": tool_input["body"],
        }
        pending_action = {"type": "send_email", "payload": payload}
        return {
            "status": "drafted_not_sent",
            "note": (
                "Drafted but NOT sent. Show the user the exact to/subject/body "
                "and wait for explicit confirmation before assuming it sends."
            ),
            "draft": payload,
        }

    if name == "run_shell_command":
        payload = {
            "command": tool_input["command"],
            "reason": tool_input.get("reason", ""),
        }
        pending_action = {"type": "run_shell_command", "payload": payload}
        return {
            "status": "staged_not_run",
            "note": (
                "Command staged but NOT executed. Show the user the exact "
                "command and wait for explicit confirmation before assuming "
                "it ran."
            ),
            "command": payload["command"],
        }

    return {"error": f"unknown tool: {name}"}


def execute_pending_action() -> str:
    """Called only from the confirmation intercept in api_chat, after the
    user has explicitly confirmed. Returns the reply text to show them."""
    global pending_action
    action = pending_action
    pending_action = None

    if action["type"] == "send_email":
        draft = action["payload"]
        try:
            email_tools.send_email(**draft)
            return f'Sent the email to {draft["to"]} with subject "{draft["subject"]}".'
        except Exception as e:
            return f"Tried to send but it failed: {e}"

    if action["type"] == "run_shell_command":
        command = action["payload"]["command"]
        try:
            result = subprocess.run(
                command,
                shell=True,
                executable="/bin/bash",
                capture_output=True,
                text=True,
                timeout=SHELL_TIMEOUT_SECONDS,
            )
            output = (result.stdout or "") + (result.stderr or "")
            output = output.strip() or "(no output)"
            if len(output) > MAX_OUTPUT_CHARS:
                output = output[:MAX_OUTPUT_CHARS] + "\n[... truncated]"
            return f"Ran `{command}` (exit code {result.returncode}):\n{output}"
        except subprocess.TimeoutExpired:
            return f"`{command}` timed out after {SHELL_TIMEOUT_SECONDS}s and was killed."
        except Exception as e:
            return f"Tried to run `{command}` but it failed: {e}"

    return "Nothing was pending to confirm."

app = FastAPI()
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, same_site="lax")


def require_login(request: Request) -> None:
    if not request.session.get("authed"):
        raise HTTPException(status_code=401, detail="Not logged in")


LOGIN_PAGE = """
<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root {{
    --bg: #212121; --panel: #2a2a2a; --text: #ececec; --muted: #8e8ea0;
    --border: #3e3e3e; --accent: #5b8def;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    background: var(--bg); color: var(--text); margin: 0;
    display: flex; align-items: center; justify-content: center; height: 100vh;
  }}
  .card {{ width: 100%; max-width: 360px; padding: 32px; }}
  h2 {{ text-align: center; font-weight: 600; margin-bottom: 24px; }}
  input[type=password] {{
    width: 100%; padding: 12px 14px; font-size: 15px; border-radius: 10px;
    border: 1px solid var(--border); background: var(--panel); color: var(--text);
    outline: none;
  }}
  input[type=password]:focus {{ border-color: var(--accent); }}
  button {{
    width: 100%; margin-top: 12px; padding: 12px 14px; font-size: 15px;
    border: none; border-radius: 10px; background: var(--accent); color: white;
    font-weight: 600; cursor: pointer;
  }}
  button:hover {{ opacity: 0.9; }}
  p {{ color: #ff8080; text-align: center; }}
</style></head>
<body>
<div class="card">
  <h2>Jarvis</h2>
  <form method="post" action="/login">
    <input type="password" name="password" placeholder="Password" autofocus>
    <button type="submit">Enter</button>
  </form>
  {error}
</div>
</body></html>
"""

CHAT_PAGE = """
<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root {
    --bg: #212121; --panel: #2f2f2f; --text: #ececec; --muted: #8e8ea0;
    --border: #3e3e3e; --accent: #5b8def;
  }
  * { box-sizing: border-box; }
  html, body {
    height: 100%; margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    background: var(--bg); color: var(--text);
  }
  body { display: flex; flex-direction: column; }

  header {
    padding: 14px 20px; border-bottom: 1px solid var(--border);
    font-weight: 600; font-size: 15px; flex-shrink: 0;
  }

  #log {
    flex: 1; overflow-y: auto; padding: 16px 0;
  }

  .msg-row {
    display: flex; gap: 12px; padding: 14px 20px; max-width: 720px; margin: 0 auto;
  }
  .msg-jarvis { background: var(--panel); }
  .msg-avatar {
    flex-shrink: 0; width: 28px; height: 28px; border-radius: 50%;
    display: flex; align-items: center; justify-content: center;
    font-size: 13px; font-weight: 700; color: white;
  }
  .msg-user .msg-avatar { background: var(--accent); }
  .msg-jarvis .msg-avatar { background: #6e6e80; }
  .msg-content {
    flex: 1; white-space: pre-wrap; line-height: 1.5; font-size: 15px;
    padding-top: 4px;
  }
  .msg-divider {
    text-align: center; color: var(--muted); font-size: 12px;
    padding: 12px 20px; border-bottom: 1px solid var(--border); margin-bottom: 8px;
  }

  .speak {
    background: none; border: none; color: var(--muted); cursor: pointer;
    font-size: 14px; padding: 2px 6px; border-radius: 6px; margin-left: 4px;
  }
  .speak:hover { background: var(--border); }

  form#f {
    flex-shrink: 0; padding: 14px 20px 20px; border-top: 1px solid var(--border);
  }
  .input-bar {
    max-width: 720px; margin: 0 auto; display: flex; align-items: center; gap: 6px;
    background: var(--panel); border: 1px solid var(--border); border-radius: 24px;
    padding: 6px 8px;
  }
  #msg {
    flex: 1; background: none; border: none; outline: none; color: var(--text);
    font-size: 15px; padding: 8px 10px;
  }
  #msg::placeholder { color: var(--muted); }
  .icon-btn {
    background: none; border: none; color: var(--text); cursor: pointer;
    font-size: 17px; width: 36px; height: 36px; border-radius: 50%;
    display: flex; align-items: center; justify-content: center; flex-shrink: 0;
  }
  .icon-btn:hover { background: var(--border); }
  #live.active { background: #ff4d4d33; color: #ff6b6b; }
  .send-btn {
    background: var(--accent); border: none; color: white; cursor: pointer;
    width: 36px; height: 36px; border-radius: 50%; flex-shrink: 0;
    display: flex; align-items: center; justify-content: center; font-size: 15px;
  }
  .send-btn:hover { opacity: 0.9; }
</style></head>
<body>
<header>Jarvis</header>
<div id="log"></div>
<form id="f">
  <div class="input-bar">
    <input id="msg" placeholder="Message Jarvis..." autocomplete="off">
    <button type="button" id="mic" class="icon-btn" title="Push to talk">🎤</button>
    <button type="button" id="live" class="icon-btn" title="Go live">🔴</button>
    <button class="send-btn" title="Send">➤</button>
  </div>
</form>
<script>
const log = document.getElementById('log');
const form = document.getElementById('f');
const input = document.getElementById('msg');
const micBtn = document.getElementById('mic');
const liveBtn = document.getElementById('live');

function append(who, text) {
  const row = document.createElement('div');
  const isUser = who === 'you';
  row.className = 'msg-row ' + (isUser ? 'msg-user' : 'msg-jarvis');
  row.innerHTML =
    '<div class="msg-avatar">' + (isUser ? 'L' : 'J') + '</div>' +
    '<div class="msg-content"></div>';
  row.querySelector('.msg-content').textContent = text;
  log.appendChild(row);
  log.scrollTop = log.scrollHeight;
}

(async function loadHistory() {
  try {
    const res = await fetch('/api/history');
    if (!res.ok) return;  // e.g. not logged in yet — just show a blank log
    const data = await res.json();
    for (const turn of data.history) {
      append(turn.role === 'user' ? 'you' : 'jarvis', turn.text);
    }
    if (data.history.length) {
      const hr = document.createElement('div');
      hr.className = 'msg-divider';
      hr.textContent = '— earlier conversation above, new messages below —';
      log.appendChild(hr);
      log.scrollTop = log.scrollHeight;
    }
  } catch (e) {
    console.error('failed to load history:', e);
  }
})();

let currentAudio = null;
let interruptResolve = null;

async function playText(text) {
  const res = await fetch('/api/speak', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({text})
  });
  if (!res.ok) {
    let detail = 'speak request failed';
    try { detail = (await res.json()).detail || detail; } catch (e) {}
    throw new Error(detail);
  }
  const blob = await res.blob();
  const audio = new Audio(URL.createObjectURL(blob));
  currentAudio = audio;
  await new Promise((resolve, reject) => {
    interruptResolve = resolve;  // lets interruptSpeech() end this early
    audio.onended = () => { currentAudio = null; resolve(); };
    audio.onerror = () => { currentAudio = null; reject(new Error('audio playback failed')); };
    audio.play().catch(reject);
  });
}

// Called when the mic detects you talking WHILE Jarvis is speaking — stops
// playback immediately instead of waiting for it to finish. Real barge-in
// (like Gemini Live), not just muting the mic during playback.
function interruptSpeech() {
  if (currentAudio) {
    currentAudio.pause();
    currentAudio = null;
  }
  if (interruptResolve) {
    const r = interruptResolve;
    interruptResolve = null;
    r();
  }
}

let voiceMode = false;    // true when the current message was sent by voice, not typed
let liveSession = false;  // true while continuous "Go Live" mode is on
let recognition = null;
let isSpeaking = false;   // true while Jarvis's own reply is playing
let awaitingReply = false; // true from send until Jarvis's reply TEXT is done

// Called after a voice-originated reply finishes streaming. Plays it aloud.
// Recognition stays ACTIVE during playback (not paused) specifically so an
// interruption can be detected — see startRecognition()'s onresult handler.
async function autoPlayAndResume(text) {
  isSpeaking = true;
  awaitingReply = false;  // text is done; entering "speaking" phase now
  if (liveSession) startRecognition();  // ensure we're listening during playback
  try {
    await playText(text);
  } catch (err) {
    console.error('speak failed:', err);
    append('jarvis', '[voice playback error: ' + err.message + ']');
  }
  isSpeaking = false;
  if (liveSession) startRecognition();
}

form.addEventListener('submit', async (e) => {
  e.preventDefault();
  const text = input.value.trim();
  if (!text) return;
  append('you', text);
  input.value = '';

  const res = await fetch('/api/chat', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({message: text})
  });
  if (res.status === 401) { window.location = '/login'; return; }
  if (!res.ok || !res.body) {
    append('jarvis', '[error] request failed');
    awaitingReply = false;
    if (liveSession) startRecognition();
    return;
  }

  const jarvisLine = document.createElement('div');
  jarvisLine.className = 'msg-row msg-jarvis';
  jarvisLine.innerHTML =
    '<div class="msg-avatar">J</div>' +
    '<div class="msg-content"><span class="c"></span> <button class="speak" style="display:none">🔊</button></div>';
  log.appendChild(jarvisLine);
  const contentSpan = jarvisLine.querySelector('.c');
  const speakBtn = jarvisLine.querySelector('.speak');

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, {stream: true});

    const chunks = buffer.split('\\n\\n');
    buffer = chunks.pop();  // last piece may be incomplete, keep for next read

    for (const chunk of chunks) {
      if (!chunk.startsWith('data: ')) continue;
      const data = JSON.parse(chunk.slice(6));
      if (data.delta) {
        contentSpan.textContent += data.delta;
        log.scrollTop = log.scrollHeight;
      } else if (data.error) {
        contentSpan.textContent += '[error] ' + data.error;
      }
    }
  }

  if (contentSpan.textContent.trim()) {
    speakBtn.style.display = 'inline';
    speakBtn.addEventListener('click', async () => {
      speakBtn.disabled = true;
      speakBtn.textContent = '...';
      try {
        await playText(contentSpan.textContent);
      } catch (err) {
        console.error('speak failed:', err);
        speakBtn.textContent = '[failed]';
        append('jarvis', '[voice playback error: ' + err.message + ']');
        return;
      }
      speakBtn.disabled = false;
      speakBtn.textContent = '🔊';
    });
  }

  if (voiceMode) {
    voiceMode = false;
    await autoPlayAndResume(contentSpan.textContent);
  } else {
    awaitingReply = false;
  }
});

// --- Push-to-talk mic (manual, unchanged from before) ---
let mediaRecorder = null;
let audioChunks = [];
let recording = false;

micBtn.addEventListener('click', async () => {
  if (!recording) {
    let stream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({audio: true});
    } catch (err) {
      append('jarvis', '[error] microphone access denied or unavailable');
      return;
    }
    mediaRecorder = new MediaRecorder(stream);
    audioChunks = [];
    mediaRecorder.ondataavailable = (e) => audioChunks.push(e.data);
    mediaRecorder.onstop = async () => {
      stream.getTracks().forEach((t) => t.stop());
      const blob = new Blob(audioChunks, {type: mediaRecorder.mimeType});
      micBtn.disabled = true;
      micBtn.textContent = '...';
      try {
        const res = await fetch('/api/transcribe', {
          method: 'POST',
          headers: {'Content-Type': blob.type},
          body: blob
        });
        if (!res.ok) {
          let detail = 'transcription failed';
          try { detail = (await res.json()).detail || detail; } catch (e) {}
          throw new Error(detail);
        }
        const data = await res.json();
        input.value = data.text;
        voiceMode = true;
        awaitingReply = true;
        form.requestSubmit();
      } catch (err) {
        append('jarvis', '[error] ' + err.message);
      }
      micBtn.disabled = false;
      micBtn.textContent = '🎤';
    };
    mediaRecorder.start();
    recording = true;
    micBtn.textContent = '⏹️';
  } else {
    mediaRecorder.stop();
    recording = false;
  }
});

// --- Go Live: continuous hands-free listening using the browser's own
// speech recognition purely to detect utterance boundaries (when you start
// and stop talking). Chrome/Edge only — Firefox doesn't support this API. ---
function startRecognition() {
  // Only skip if not live, or mid-text-generation (before speaking starts) —
  // during isSpeaking we DO want to be listening, so we can catch an
  // interruption. Only awaitingReply-without-speaking blocks listening.
  if (!liveSession || (awaitingReply && !isSpeaking)) return;
  if (recognition) return;  // already listening, don't start a second instance

  const SpeechRecognition = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SpeechRecognition) {
    append('jarvis', '[error] this browser does not support live voice mode (try Chrome or Edge)');
    liveSession = false;
    liveBtn.textContent = '🔴';
    liveBtn.classList.remove('active');
    return;
  }

  recognition = new SpeechRecognition();
  recognition.continuous = true;
  recognition.interimResults = false;
  recognition.lang = 'en-US';

  recognition.onresult = (event) => {
    const result = event.results[event.results.length - 1];
    if (!result.isFinal) return;
    const transcript = result[0].transcript.trim();
    if (!transcript) return;

    if (isSpeaking) {
      // Barge-in: you started talking while Jarvis was still speaking.
      interruptSpeech();
      isSpeaking = false;
    }

    recognition.onend = null;  // this stop is intentional, don't auto-restart it
    const r = recognition;
    recognition = null;
    r.stop();

    input.value = transcript;
    voiceMode = true;
    awaitingReply = true;
    form.requestSubmit();
  };

  recognition.onerror = (event) => {
    if (event.error === 'no-speech' || event.error === 'aborted') return;  // benign
    console.error('recognition error:', event.error);
  };

  recognition.onend = () => {
    recognition = null;
    // Browsers stop "continuous" recognition periodically on their own;
    // restart automatically as long as we're still meant to be listening
    // (including while speaking, so interruption keeps working).
    if (liveSession && !(awaitingReply && !isSpeaking)) {
      startRecognition();
    }
  };

  try {
    recognition.start();
  } catch (e) {
    // already running — fine, ignore
  }
}

liveBtn.addEventListener('click', async () => {
  liveSession = !liveSession;
  if (liveSession) {
    liveBtn.textContent = '⏹';
    liveBtn.classList.add('active');
    micBtn.disabled = true;
    append('jarvis', '[live session started — just talk, no button presses needed]');
    startRecognition();
  } else {
    liveBtn.textContent = '🔴';
    liveBtn.classList.remove('active');
    micBtn.disabled = false;
    if (recognition) {
      recognition.onend = null;
      recognition.stop();
      recognition = null;
    }
    interruptSpeech();
    isSpeaking = false;
    awaitingReply = false;
    append('jarvis', '[live session stopped]');
  }
});
</script>
</body></html>
"""


@app.get("/login", response_class=HTMLResponse)
def login_page():
    return LOGIN_PAGE.format(error="")


@app.post("/login")
def login(request: Request, password: str = Form(...)):
    if password != APP_PASSWORD:
        return HTMLResponse(
            LOGIN_PAGE.format(error="<p style='color:red'>Wrong password</p>"),
            status_code=401,
        )
    request.session["authed"] = True
    return RedirectResponse("/", status_code=303)


@app.get("/", response_class=HTMLResponse)
def chat_page(request: Request):
    if not request.session.get("authed"):
        return RedirectResponse("/login")
    return CHAT_PAGE


@app.get("/outputs/{filename}")
def serve_output(filename: str, _: None = Depends(require_login)):
    safe_name = pathlib.Path(filename).name  # same traversal protection as write_file
    path = OUTPUT_DIR / safe_name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="file not found")
    return FileResponse(path)


@app.get("/api/history")
def api_history(_: None = Depends(require_login)):
    """Return past turns in a display-friendly form. Tool-call/tool-result
    plumbing is summarized rather than dumped raw — the person doesn't need
    to see tool_use JSON, just that a tool ran."""
    display = []
    for msg in history:
        role = msg["role"]
        content = msg["content"]
        if isinstance(content, str):
            if content.strip():
                display.append({"role": role, "text": content})
        elif isinstance(content, list):
            for block in content:
                btype = block.get("type")
                if btype == "text" and block.get("text", "").strip():
                    display.append({"role": role, "text": block["text"]})
                elif btype == "tool_use":
                    display.append({"role": role, "text": f"[used tool: {block.get('name')}]"})
                # tool_result blocks are raw JSON meant for the model, not
                # for display — intentionally skipped here.
    return {"history": display}


@app.post("/api/transcribe")
async def api_transcribe(request: Request, _: None = Depends(require_login)):
    audio_bytes = await request.body()
    if not audio_bytes:
        raise HTTPException(status_code=400, detail="empty audio")

    mime_type = request.headers.get("content-type", "audio/webm")
    try:
        text = stt_tools.transcribe_audio(audio_bytes, mime_type=mime_type)
    except Exception as e:
        import traceback
        print(f"[/api/transcribe error] {type(e).__name__}: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")
    return {"text": text}


@app.post("/api/speak")
def api_speak(payload: dict, _: None = Depends(require_login)):
    text = (payload or {}).get("text", "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="empty text")
    try:
        audio = tts_tools.synthesize_speech(text)
    except Exception as e:
        import traceback
        print(f"[/api/speak error] {type(e).__name__}: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}")
    return Response(content=audio, media_type="audio/wav")


@app.post("/api/chat")
def api_chat(payload: dict, _: None = Depends(require_login)):
    global pending_action

    message = (payload or {}).get("message", "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="empty message")

    def event_stream():
        global pending_action

        # Confirmation intercept: this is the approval gate. Regardless of
        # what the model does or doesn't say, sending/running only ever
        # happens here, and only when there IS a pending action AND the
        # user's message reads as a clear yes. No model call needed here,
        # so this branch just returns instantly as a single chunk.
        if pending_action and CONFIRM_RE.search(message):
            add_message("user", message)
            reply = execute_pending_action()
            add_message("assistant", reply)
            save_history(history)
            yield f"data: {json.dumps({'delta': reply})}\n\n"
            yield f"data: {json.dumps({'done': True})}\n\n"
            return

        add_message("user", message)

        # Tool-use loop, streamed: each turn streams its text live; if a
        # turn ends in tool_use, run the tool(s) and loop for another
        # (also streamed) turn. Loop ends once a turn ends in plain text.
        while True:
            full_text = ""
            try:
                with client.messages.stream(
                    model=MODEL, max_tokens=8192, system=get_system_prompt(), messages=history, tools=TOOLS
                ) as stream:
                    for text in stream.text_stream:
                        full_text += text
                        yield f"data: {json.dumps({'delta': text})}\n\n"
                    final_message = stream.get_final_message()
            except Exception as e:
                history.pop()  # drop the user turn we couldn't get a reply to
                save_history(history)
                yield f"data: {json.dumps({'error': str(e)})}\n\n"
                return

            if final_message.stop_reason == "max_tokens":
                # Ran out of room mid-generation (often mid-tool-call, e.g.
                # generating a large file) — surface this clearly instead of
                # silently completing with empty/truncated content.
                msg = (
                    "[ran out of room generating that response — it was cut "
                    "off mid-way. Try asking for something smaller/simpler, "
                    "or break the request into steps.]"
                )
                add_message("assistant", msg)
                save_history(history)
                yield f"data: {json.dumps({'delta': msg})}\n\n"
                yield f"data: {json.dumps({'done': True})}\n\n"
                return

            if final_message.stop_reason == "tool_use":
                assistant_content = [b.model_dump() for b in final_message.content]
                add_message("assistant", assistant_content)

                tool_results = []
                for block in final_message.content:
                    if block.type == "tool_use":
                        result = run_tool(block.name, block.input)
                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": block.id,
                                "content": json.dumps(result),
                            }
                        )
                add_message("user", tool_results)
                continue  # stream the next turn too

            add_message("assistant", full_text)
            break

        save_history(history)
        yield f"data: {json.dumps({'done': True})}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")
