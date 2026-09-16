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
import os
import re
import subprocess
import sys

try:
    import anthropic
    from fastapi import FastAPI, Request, Depends, HTTPException, Form
    from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, StreamingResponse, Response
    from starlette.middleware.sessions import SessionMiddleware
except ImportError:
    print("Missing dependencies. Run:")
    print("  pip install anthropic fastapi 'uvicorn[standard]' itsdangerous --break-system-packages")
    sys.exit(1)

import email_tools
import tts_tools
import stt_tools

MODEL = os.environ.get("JARVIS_MODEL", "claude-sonnet-5")
SYSTEM_PROMPT = (
    "You are Jarvis, Logan's personal AI workmate. Be direct and concise.\n\n"
    "Email tools:\n"
    "- read_recent_emails: reads real emails immediately.\n"
    "- send_email: this only DRAFTS an email. It is never sent until the "
    "user explicitly confirms afterward (e.g. 'yes', 'send it').\n\n"
    "Shell tool:\n"
    "- run_shell_command: this only STAGES a command on Logan's Kali machine. "
    "It is never actually run until the user explicitly confirms afterward. "
    "Always show the user the exact command before they confirm.\n\n"
    "Only one action (email or command) can be pending confirmation at a time. "
    "Never tell the user an email was sent or a command was run unless the "
    "system has told you it actually happened — do not assume or claim an "
    "action occurred that you have not been confirmed to have completed."
)

TOOLS = [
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

CONFIRM_RE = re.compile(r"\b(yes|yep|yeah|send it|confirm|go ahead|do it)\b", re.I)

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
import pathlib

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
<!doctype html><html><body style="font-family:sans-serif;max-width:400px;margin:80px auto">
<h2>Jarvis login</h2>
<form method="post" action="/login">
  <input type="password" name="password" placeholder="password" style="width:100%;padding:8px;font-size:16px">
  <button type="submit" style="margin-top:10px;padding:8px 16px;font-size:16px">Enter</button>
</form>
{error}
</body></html>
"""

CHAT_PAGE = """
<!doctype html><html><body style="font-family:sans-serif;max-width:600px;margin:20px auto;padding:0 10px">
<h2>Jarvis</h2>
<div id="log" style="border:1px solid #ccc;padding:10px;height:60vh;overflow-y:auto;white-space:pre-wrap"></div>
<form id="f" style="display:flex;gap:8px;margin-top:10px">
  <input id="msg" style="flex:1;padding:8px;font-size:16px" placeholder="type a message" autocomplete="off">
  <button type="button" id="mic" style="padding:8px 16px;font-size:16px">🎤</button>
  <button type="button" id="live" style="padding:8px 16px;font-size:16px">🔴 Go Live</button>
  <button style="padding:8px 16px;font-size:16px">Send</button>
</form>
<script>
const log = document.getElementById('log');
const form = document.getElementById('f');
const input = document.getElementById('msg');
const micBtn = document.getElementById('mic');
const liveBtn = document.getElementById('live');

function append(who, text) {
  const p = document.createElement('div');
  p.style.margin = '8px 0';
  p.innerHTML = '<b>' + who + ':</b> ' + text;
  log.appendChild(p);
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
      hr.style.cssText = 'border-top:1px solid #ccc;margin:10px 0;padding-top:6px;color:#888;font-size:12px';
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
  jarvisLine.style.margin = '8px 0';
  jarvisLine.innerHTML = '<b>jarvis:</b> <span class="c"></span> <button class="speak" style="display:none">🔊</button>';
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
    liveBtn.textContent = '🔴 Go Live';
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
    liveBtn.textContent = '⏹ Stop Live';
    micBtn.disabled = true;
    append('jarvis', '[live session started — just talk, no button presses needed]');
    startRecognition();
  } else {
    liveBtn.textContent = '🔴 Go Live';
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
                    model=MODEL, max_tokens=1024, system=SYSTEM_PROMPT, messages=history, tools=TOOLS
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
