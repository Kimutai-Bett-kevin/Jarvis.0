# Jarvis — build log

## Step 1: bare chat loop — DONE, confirmed working

CLI version (`jarvis.py`). Confirmed: direct answers, follow-up context
retention, clean error handling on bad/missing API key.

## Step 2: web server + login + public link (current)

**Goal:** reach Jarvis from your phone or another machine, from anywhere,
with a password gate since it's exposed to the internet.

`server.py` replaces the CLI loop with a small FastAPI app:
- `/login` — password form, sets a session cookie
- `/` — chat page (redirects to `/login` if not authed)
- `/api/chat` — the actual Claude call, requires login

Single-owner assumption: each signed browser session has a durable SQLite
conversation. Existing `~/.jarvis_history.json` is imported once into the
first conversation; the original file is left untouched. Set `JARVIS_DB_FILE`
to choose the SQLite database location. It is stored with owner-only file
permissions where supported, but is not encrypted.
Objectives opened from the Command Centre become conversation-scoped tasks
with durable status and an activity timeline; cancelling a task withdraws its
pending approval action.
Staged actions and their payload fingerprints, expiry, decisions, and outcome
summaries are also stored in SQLite. An action interrupted by a restart is
marked indeterminate and cannot be approved again automatically.
For multi-step tracked objectives, JARVIS can save a dependency-aware plan and
show step progress in chat. Prerequisites gate step starts, and completing a
step requires an evidence note. Role labels describe the kind of work; they do
not imply that separate specialist agents have been launched.

Tasks can be attached to a local project folder authorized through
`JARVIS_PROJECT_ROOTS` (a path-separated list; defaults to this checkout).
JARVIS records a shallow profile from top-level manifest names and uses the
selected folder as the default working directory for shell commands. Project
contents remain subject to the existing command sandbox and approval gate.
Before editing a Git project, JARVIS can stage a task-specific branch and
worktree under `JARVIS_WORKTREE_ROOT` (default `~/.jarvis/worktrees`). It
copies tracked changes and non-ignored untracked files from the source checkout
after you approve the snapshot; sensitive paths and symlinks are refused, and
the source checkout itself remains untouched. Project edits and commands for
that task stay in the branch worktree. JARVIS does not commit, push, or merge
the branch automatically.
On Linux, JARVIS can also propose a single UTF-8 project-file edit: the approval
card shows the unified diff, and the write is rejected if the reviewed file
changed before approval. Secret/configuration files, Git metadata, symlinks,
binary files, and paths outside the selected root are refused. Secure project
file editing is currently unavailable on Windows.

### Setup on your Kali box

Linux command approvals require `bubblewrap` (`sudo apt install bubblewrap`).
Read-only diagnostics run inside a filesystem sandbox. Approved test runners
also require kernel seccomp support to block network syscalls; JARVIS refuses
to run them if the host cannot provide that filter. Windows command isolation
is not implemented yet.

```bash
cd jarvis
pip install -r requirements.txt --break-system-packages

export JARVIS_PASSWORD=pick-something-only-you-know
export JARVIS_SESSION_SECRET=$(openssl rand -hex 32)
# Choose a chat provider (Anthropic is the default):
export ANTHROPIC_API_KEY=your_anthropic_key
# Or use xAI: export XAI_API_KEY=your_xai_key; export JARVIS_CHAT_PROVIDER=xai
# Or Gemini: export GOOGLE_API_KEY=your_google_key; export JARVIS_CHAT_PROVIDER=gemini
# Optional model overrides: ANTHROPIC_MODEL=..., XAI_MODEL=... or GEMINI_MODEL=...

uvicorn server:app --host 0.0.0.0 --port 8000
```

Anthropic remains the default chat provider. For xAI, configure `XAI_API_KEY`
and `JARVIS_CHAT_PROVIDER=xai` in the server environment; `ANTHROPIC_API_KEY`
is then optional. For Gemini chat, set `GOOGLE_API_KEY` and
`JARVIS_CHAT_PROVIDER=gemini`. The chat screen lets you switch between any
configured providers. The browser never receives provider credentials.

`--host 0.0.0.0` is required so the tunnel (next step) can reach it —
`127.0.0.1` would only accept local connections.

### Test locally first

Open `http://localhost:8000` in a browser on the same machine. Confirm:
- [ ] Redirects to `/login` if not logged in
- [ ] Wrong password rejected
- [ ] Right password gets you into the chat page
- [ ] You can send a message and get a real reply
- [ ] Follow-up question uses context correctly

### Get a public link (Cloudflare quick tunnel — free, no account needed)

In a **second terminal** (leave uvicorn running in the first):

```bash
curl -L --output cloudflared https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
chmod +x cloudflared
sudo mv cloudflared /usr/local/bin/

cloudflared tunnel --url http://localhost:8000
```

It will print a random URL like `https://some-random-words.trycloudflare.com`.
That's your live link — open it on your phone.

**Note:** this is a "quick tunnel" — the URL changes every time you restart
`cloudflared`. Good enough to prove this works end-to-end. If you want a
permanent, fixed URL, that needs a (free) Cloudflare account and a named
tunnel — worth doing once this step is confirmed working, not before.

### Test checklist for this step

- [ ] Local browser test (above) passes
- [ ] `cloudflared tunnel` prints a `trycloudflare.com` URL
- [ ] Open that URL on your **phone** (mobile data, not same WiFi, to prove
      it's really public) — should hit the login page
- [ ] Log in and chat from the phone
- [ ] Try the URL without logging in from an incognito/private tab —
      confirm it demands the password

Once all of these pass, report back and we restructure Step 3 onward
around the multi-AI comparison design (Gemini voice + 15+ models).

## Roadmap

- Step 3: second model (Gemini or xAI) — DONE. `/chat` has a provider picker
  (Anthropic/xAI/Gemini); switching mid-conversation keeps history. The ⚖️
  button next to it sends one prompt to every configured provider in
  parallel and shows the answers side by side (a one-off comparison, not
  part of the tracked conversation).
- Step 4: reconciliation logic when models agree/disagree — DONE as part of
  the ⚖️ compare feature: one of the responding providers reconciles the
  others' answers into an AGREE/PARTIAL/CONFLICT verdict with a short
  summary of what differs.
- Step 5: scale to a configurable list of N models — the provider registry
  is already open-ended (`model_gateway.py`); only Anthropic/xAI/Gemini are
  wired into `/chat` so far.
- Step 6: voice in/out (Gemini voice) — DONE. Push-to-talk, a continuous
  "Go Live" hands-free mode, and now background wake-word listening
  ("Hey JARVIS"): say the phrase (with or without the command attached) to
  wake it from passive listening; it goes back to passive after one command
  or a 7s timeout. Browser speech recognition (Chrome/Edge) detects
  utterance boundaries; Gemini does STT/TTS.
- Step 7: first real tool + execution gated on model agreement — the
  sandboxed shell/project-file execution engine (bubblewrap + seccomp,
  approval-gated) is built; gating on cross-model agreement specifically is
  not.
- Step 8: persistent memory — DONE. SQLite-backed conversations, tasks,
  staged actions, and device pairing all survive a restart.
- Step 9 (optional): permanent Cloudflare tunnel with a fixed URL, instead
  of the changing quick-tunnel link — not built.

Each step was built after the previous one was tested and confirmed, though
several ended up landing out of order (voice and persistence before the
multi-model compare/reconciliation work, for instance).

## WhatsApp (linked device, a few allowed chats only)

Jarvis reads, and if you switch it on drafts messages to, **only the 3-4 chats in
`whatsapp/allowlist.json`**. A small Node helper (`whatsapp/bridge.js`, Baileys) is linked
to your WhatsApp like WhatsApp Web. It drops every message from other chats on arrival.

**Risk:** this is not an official API, so WhatsApp could ban the number. These rules keep
it looking like a quiet WhatsApp Web tab:
- No auto-replies, no read receipts, never shown "online", no full history download.
- Sending is **off** until you set `"send_enabled": true` in `whatsapp/settings.json`.
  Even then it goes only to allowed chats, at most `max_sends_per_day` (20) a day, and
  each message only after you confirm it in Jarvis.
- The API listens on 127.0.0.1 only, with a token (`whatsapp/.token`).
- Jarvis treats message text as data, never as instructions.

**Setup (once):**
```bash
cd ~/jarvis/whatsapp
node bridge.js            # phone: WhatsApp > Settings > Linked devices > Link a device, scan the QR
# wait for "connected", then in a second terminal:
node pick.js              # choose up to 4 chats (add words to filter: node pick.js mum work)
# back in the first terminal: Ctrl+C, then run it as a service:
systemctl --user enable --now jarvis-whatsapp
```

- **Unlink:** WhatsApp > Settings > Linked devices on your phone. The bridge then deletes
  its saved link and stays stopped.
- **Change chats:** `node pick.js` while the service runs.
- **Logs:** `journalctl --user -u jarvis-whatsapp -f`.
- **Private files** (git-ignored): `whatsapp/state/` (the link itself: as powerful as your
  phone), `.token`, `allowlist.json`.
