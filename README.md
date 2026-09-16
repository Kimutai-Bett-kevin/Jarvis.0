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

Single-user assumption: conversation history is one in-memory list, not
per-session. It resets on server restart — persistent memory is a later step.

### Setup on your Kali box

```bash
cd jarvis
pip install -r requirements.txt --break-system-packages

export JARVIS_PASSWORD=pick-something-only-you-know
export JARVIS_SESSION_SECRET=$(openssl rand -hex 32)
export ANTHROPIC_API_KEY=your_real_key

uvicorn server:app --host 0.0.0.0 --port 8000
```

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

## Roadmap (ahead, not built yet)

- Step 3: second model (Gemini or GPT) + basic side-by-side compare
- Step 4: reconciliation logic when models agree/disagree
- Step 5: scale to a configurable list of N models
- Step 6: voice in/out (Gemini voice)
- Step 7: first real tool + execution gated on model agreement
- Step 8: persistent memory (currently resets on restart)
- Step 9 (optional, once Step 2 is proven): permanent Cloudflare tunnel
  with a fixed URL, instead of the changing quick-tunnel link

Each step only gets built after the previous one is tested and confirmed.
