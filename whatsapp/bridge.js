// Jarvis WhatsApp bridge: links to Logan's WhatsApp as a linked device (like
// WhatsApp Web) and exposes ONLY an allow-list of 3-4 chats to Jarvis.
//
// Risk-reduction rules, all enforced here (Jarvis cannot get around them):
//   - Messages from chats that are not on allowlist.json are dropped on
//     arrival: never stored, never passed on. The only thing ever listed
//     about other chats is their name and id, through /chats, so you can pick.
//   - Sending is OFF until settings.json says send_enabled: true, only goes
//     to allowed chats, and is capped per day (max_sends_per_day). Jarvis
//     only asks for a send after you confirm it in Jarvis.
//   - No auto-replies, no read receipts, never shown as "online", no full
//     history download: it behaves like a quiet WhatsApp Web tab.
//   - The HTTP API listens on 127.0.0.1 only and needs the token in .token.
//
// First run (links the device): node bridge.js  -> scan the QR with your
// phone: WhatsApp > Settings > Linked devices > Link a device.
// No QR? Use a pairing code instead (your number with country code, digits only):
//   WA_PAIR_PHONE=2547XXXXXXXX node bridge.js
// then on the phone: Linked devices > Link a device > "Link with phone number
// instead", and type the 8-character code printed here.
// Unlink any time from that same screen on your phone.

import fs from 'node:fs'
import http from 'node:http'
import path from 'node:path'
import crypto from 'node:crypto'
import { fileURLToPath } from 'node:url'
import makeWASocket, {
  Browsers, DisconnectReason, fetchLatestBaileysVersion, isJidGroup, jidNormalizedUser, useMultiFileAuthState,
} from '@whiskeysockets/baileys'
import qrcode from 'qrcode-terminal'

const DIR = path.dirname(fileURLToPath(import.meta.url))
const STATE = path.join(DIR, 'state')
const AUTH = path.join(STATE, 'auth')          // the link itself: as good as your phone; never share
const STORE = path.join(STATE, 'messages')     // one JSON file per ALLOWED chat
const ALLOWLIST = path.join(DIR, 'allowlist.json')
const SETTINGS = path.join(DIR, 'settings.json')
const TOKEN_FILE = path.join(DIR, '.token')
const SENDS = path.join(STATE, 'sends.json')
const PORT = Number(process.env.WA_BRIDGE_PORT || 8765)
const PAIR_PHONE = (process.env.WA_PAIR_PHONE || '').replace(/\D/g, '')
const KEEP = 500                                // messages kept per allowed chat
const MAX_TEXT = 2000

fs.mkdirSync(STORE, { recursive: true, mode: 0o700 })
fs.chmodSync(STATE, 0o700)
if (!fs.existsSync(TOKEN_FILE)) fs.writeFileSync(TOKEN_FILE, crypto.randomBytes(32).toString('hex'), { mode: 0o600 })
const TOKEN = fs.readFileSync(TOKEN_FILE, 'utf8').trim()

const readJson = (file, fallback) => { try { return JSON.parse(fs.readFileSync(file, 'utf8')) } catch { return fallback } }
const writeJson = (file, value) => {
  const tmp = file + '.tmp'
  fs.writeFileSync(tmp, JSON.stringify(value, null, 2), { mode: 0o600 })
  fs.renameSync(tmp, file)
}
const log = (...a) => console.log(new Date().toISOString(), ...a)

// ---- allow-list -------------------------------------------------------------------------
// [{ "name": "Mum", "ids": ["2547...@s.whatsapp.net", "1234...@lid"] }]  (ids are learnt as they appear)

const allowlist = () => readJson(ALLOWLIST, [])
const settings = () => ({ send_enabled: false, max_sends_per_day: 20, ...readJson(SETTINGS, {}) })

function allowedEntry (...ids) {
  const wanted = ids.filter(Boolean).map(jidNormalizedUser)
  return allowlist().find(e => e.ids.some(id => wanted.includes(id))) || null
}

// LID <-> phone-number pairs seen so far, so an allowed chat is recognised under either id
const alias = new Map()
function learn (a, b) {
  if (!a || !b) return
  a = jidNormalizedUser(a); b = jidNormalizedUser(b)
  alias.set(a, b); alias.set(b, a)
  const list = allowlist()
  let changed = false
  for (const e of list) {
    for (const [x, y] of [[a, b], [b, a]]) {
      if (e.ids.includes(x) && !e.ids.includes(y)) { e.ids.push(y); changed = true }
    }
  }
  if (changed) writeJson(ALLOWLIST, list)
}

// ---- chat directory (names only, for picking) ------------------------------------------------

const names = new Map() // jid -> name
function remember (id, name) {
  if (!id || id === 'status@broadcast') return
  id = jidNormalizedUser(id)
  if (name || !names.has(id)) names.set(id, name || names.get(id) || '')
}

// ---- message store (allowed chats only) -----------------------------------------------------

const storeFile = entry => path.join(STORE, crypto.createHash('sha1').update(entry.name).digest('hex').slice(0, 16) + '.json')

function text (m) {
  const msg = m.message || {}
  const inner = msg.ephemeralMessage?.message || msg.viewOnceMessage?.message || msg
  return inner.conversation || inner.extendedTextMessage?.text || inner.imageMessage?.caption && `[photo] ${inner.imageMessage.caption}` ||
    inner.videoMessage?.caption && `[video] ${inner.videoMessage.caption}` ||
    (inner.imageMessage && '[photo]') || (inner.videoMessage && '[video]') || (inner.audioMessage && '[voice note]') ||
    (inner.documentMessage && `[document] ${inner.documentMessage.fileName || ''}`.trim()) ||
    (inner.stickerMessage && '[sticker]') || (inner.locationMessage && '[location]') ||
    (inner.contactMessage && `[contact] ${inner.contactMessage.displayName || ''}`.trim()) || null
}

function keep (m) {
  const k = m.key || {}
  if (k.remoteJidAlt) learn(k.remoteJid, k.remoteJidAlt)
  if (k.participantAlt) learn(k.participant, k.participantAlt)
  const entry = allowedEntry(k.remoteJid, k.remoteJidAlt)
  if (!entry) return // not an allowed chat: dropped here, never stored or passed on
  const body = text(m)
  if (!body) return
  const ts = Number(m.messageTimestamp?.low ?? m.messageTimestamp ?? 0)
  const row = {
    id: k.id, ts, time: new Date(ts * 1000).toISOString(), from_me: Boolean(k.fromMe),
    sender: k.fromMe ? 'me' : (m.pushName || names.get(jidNormalizedUser(k.participantAlt || k.participant || k.remoteJid)) || 'them'),
    text: body.slice(0, 4000),
  }
  const file = storeFile(entry)
  const rows = readJson(file, [])
  if (rows.some(r => r.id === row.id)) return
  rows.push(row)
  rows.sort((a, b) => a.ts - b.ts)
  writeJson(file, rows.slice(-KEEP))
}

// ---- sending (guarded) ----------------------------------------------------------------------

function sentToday () {
  const day = new Date().toISOString().slice(0, 10)
  const s = readJson(SENDS, {})
  return { day, count: s[day] || 0, all: s }
}

async function send (chat, body) {
  const st = settings()
  if (!st.send_enabled) throw httpError(403, 'sending is switched off (settings.json: send_enabled)')
  const entry = allowlist().find(e => e.name.toLowerCase() === String(chat).toLowerCase()) || allowedEntry(chat)
  if (!entry) throw httpError(403, `"${chat}" is not an allowed chat`)
  if (typeof body !== 'string' || !body.trim()) throw httpError(400, 'empty message')
  if (body.length > MAX_TEXT) throw httpError(400, `message longer than ${MAX_TEXT} characters`)
  const { day, count, all } = sentToday()
  if (count >= st.max_sends_per_day) throw httpError(429, `daily cap of ${st.max_sends_per_day} messages reached`)
  if (!sock || !connected) throw httpError(503, 'WhatsApp is not connected')
  const to = entry.ids.find(id => isJidGroup(id)) || entry.ids.find(id => id.endsWith('@s.whatsapp.net')) || entry.ids[0]
  const sent = await sock.sendMessage(to, { text: body })
  all[day] = count + 1
  for (const d of Object.keys(all)) if (d < day) delete all[d]
  writeJson(SENDS, all)
  if (sent) keep(sent)
  log(`sent a message to an allowed chat (${count + 1}/${st.max_sends_per_day} today)`)
  return { ok: true, chat: entry.name, sent_today: count + 1 }
}

// ---- WhatsApp connection -------------------------------------------------------------------------

let sock = null
let connected = false
let lastQr = null
let stopping = false
let pairingRequested = false

async function connect () {
  const { state, saveCreds } = await useMultiFileAuthState(AUTH)
  fs.chmodSync(AUTH, 0o700) // the link credentials: readable by nobody else
  const { version } = await fetchLatestBaileysVersion()
  sock = makeWASocket({
    version,
    auth: state,
    browser: Browsers.ubuntu('Chrome'),
    markOnlineOnConnect: false,           // never appear "online", never steal phone notifications
    syncFullHistory: false,               // no years-long history download
    shouldIgnoreJid: jid => jid === 'status@broadcast',
    logger: (await import('pino')).default({ level: 'silent' }),
  })
  sock.ev.on('creds.update', saveCreds)
  sock.ev.on('connection.update', ({ connection, lastDisconnect, qr }) => {
    if (qr && PAIR_PHONE) {
      lastQr = qr
      if (!pairingRequested) {
        pairingRequested = true
        sock.requestPairingCode(PAIR_PHONE).then(code => {
          log(`PAIRING CODE: ${code.slice(0, 4)}-${code.slice(4)}`)
          log('on your phone: WhatsApp > Linked devices > Link a device > "Link with phone number instead", type the code')
        }).catch(e => log('could not get a pairing code:', e.message))
      }
    } else if (qr) {
      lastQr = qr
      log('scan this QR with your phone: WhatsApp > Settings > Linked devices > Link a device')
      log('(QR too big? stop with Ctrl+C and run:  WA_PAIR_PHONE=<your number with country code> node bridge.js)')
      qrcode.generate(qr, { small: true })
    }
    if (connection === 'open') { connected = true; lastQr = null; log('connected') }
    if (connection === 'close') {
      connected = false
      const code = lastDisconnect?.error?.output?.statusCode
      if (code === DisconnectReason.loggedOut) {
        log('this device was unlinked from the phone: removing the saved link. Run again to re-link.')
        fs.rmSync(AUTH, { recursive: true, force: true })
        process.exit(2)
      }
      if (!stopping) { log(`connection closed (${code ?? 'unknown'}), reconnecting in 10 s`); setTimeout(connect, 10_000) }
    }
  })
  sock.ev.on('messaging-history.set', ({ chats, contacts, messages, lidPnMappings }) => {
    for (const m of lidPnMappings || []) learn(m.lid, m.pn)
    for (const c of contacts || []) { remember(c.id, c.name || c.notify); if (c.lid && c.phoneNumber) learn(c.lid, c.phoneNumber) }
    for (const c of chats || []) remember(c.id, c.name)
    for (const m of messages || []) keep(m)
  })
  sock.ev.on('lid-mapping.update', m => learn(m.lid, m.pn))
  sock.ev.on('contacts.upsert', cs => cs.forEach(c => { remember(c.id, c.name || c.notify); if (c.lid && c.phoneNumber) learn(c.lid, c.phoneNumber) }))
  sock.ev.on('chats.upsert', cs => cs.forEach(c => remember(c.id, c.name)))
  sock.ev.on('groups.upsert', gs => gs.forEach(g => remember(g.id, g.subject)))
  sock.ev.on('messages.upsert', ({ messages }) => {
    for (const m of messages) {
      const k = m.key || {}
      const who = k.participant || k.remoteJid
      if (!k.fromMe && m.pushName && !names.get(jidNormalizedUser(who))) remember(who, m.pushName)
      keep(m)
    }
  })
}

// ---- local HTTP API ---------------------------------------------------------------------------------

function httpError (status, message) { return Object.assign(new Error(message), { status }) }

const routes = {
  'GET /status': () => ({ connected, needs_qr: Boolean(lastQr), allowed: allowlist().map(e => e.name), ...settings(), sent_today: sentToday().count }),
  'GET /chats': () => [...names].map(([id, name]) => ({ id, alt: alias.get(id) || null, name, group: Boolean(isJidGroup(id)) }))
    .filter(c => !c.id.endsWith('@newsletter')).sort((a, b) => (a.name || '~').localeCompare(b.name || '~')),
  'GET /messages': q => {
    const list = allowlist()
    const pick = q.get('chat') ? list.filter(e => e.name.toLowerCase().includes(q.get('chat').toLowerCase())) : list
    if (!pick.length) throw httpError(404, `no allowed chat matches "${q.get('chat')}" (allowed: ${list.map(e => e.name).join(', ') || 'none'})`)
    const limit = Math.min(Number(q.get('limit') || 20), 200)
    return pick.map(e => ({ chat: e.name, messages: readJson(storeFile(e), []).slice(-limit) }))
  },
  'POST /send': (_, body) => send(body.chat, body.text),
}

http.createServer(async (req, res) => {
  const reply = (status, value) => { res.writeHead(status, { 'content-type': 'application/json' }); res.end(JSON.stringify(value)) }
  const given = Buffer.from(String(req.headers.authorization || '').replace(/^Bearer /, ''))
  const want = Buffer.from(TOKEN)
  if (given.length !== want.length || !crypto.timingSafeEqual(given, want)) return reply(401, { error: 'unauthorised' })
  const url = new URL(req.url, 'http://localhost')
  const route = routes[`${req.method} ${url.pathname}`]
  if (!route) return reply(404, { error: 'no such endpoint' })
  let raw = ''
  for await (const chunk of req) { raw += chunk; if (raw.length > 20_000) return reply(413, { error: 'too large' }) }
  try {
    reply(200, await route(url.searchParams, raw ? JSON.parse(raw) : {}))
  } catch (e) {
    reply(e.status || 500, { error: e.message })
  }
}).listen(PORT, '127.0.0.1', () => log(`bridge API on 127.0.0.1:${PORT}`))

for (const sig of ['SIGINT', 'SIGTERM']) process.on(sig, () => { stopping = true; log('stopping'); sock?.end?.(); process.exit(0) })
connect().catch(e => { log('failed to start:', e.message); process.exit(1) })
