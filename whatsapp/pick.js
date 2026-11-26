// Choose the chats Jarvis may see (and, if sending is on, write to).
// The bridge must be running and linked. Usage:
//   node pick.js            list every chat with a number, then choose
//   node pick.js mum work   only list chats whose name contains one of these words
// Your choice replaces allowlist.json. Keep it to the 3-4 chats you need.

import fs from 'node:fs'
import path from 'node:path'
import readline from 'node:readline/promises'
import { fileURLToPath } from 'node:url'

const DIR = path.dirname(fileURLToPath(import.meta.url))
const TOKEN = fs.readFileSync(path.join(DIR, '.token'), 'utf8').trim()
const PORT = Number(process.env.WA_BRIDGE_PORT || 8765)
const ALLOWLIST = path.join(DIR, 'allowlist.json')

const res = await fetch(`http://127.0.0.1:${PORT}/chats`, { headers: { authorization: `Bearer ${TOKEN}` } })
  .catch(() => { console.error('The bridge is not running: start it first (node bridge.js)'); process.exit(1) })
const chats = await res.json()
const words = process.argv.slice(2).map(w => w.toLowerCase())
const shown = chats.filter(c => !words.length || words.some(w => (c.name || '').toLowerCase().includes(w) || c.id.includes(w)))
if (!shown.length) {
  console.log(chats.length ? 'No chat matches those words.' : 'No chats seen yet: wait a minute after linking, then try again.')
  process.exit(1)
}
shown.forEach((c, i) => console.log(`${String(i + 1).padStart(3)}  ${c.group ? '[group] ' : ''}${c.name || '(no name)'}  ${c.id}`))

const rl = readline.createInterface({ input: process.stdin, output: process.stdout })
const answer = await rl.question('\nNumbers of the chats to allow (e.g. 2 5 9), at most 4: ')
const picked = [...new Set(answer.split(/[\s,]+/).filter(Boolean).map(Number))]
if (!picked.length || picked.some(n => !Number.isInteger(n) || n < 1 || n > shown.length)) {
  console.log('Nothing changed: give the numbers from the list.'); process.exit(1)
}
if (picked.length > 4) { console.log('Nothing changed: at most 4 chats.'); process.exit(1) }
const entries = []
for (const n of picked) {
  const c = shown[n - 1]
  const name = (await rl.question(`Short name for "${c.name || c.id}" (Enter keeps it): `)).trim() || c.name || c.id
  entries.push({ name, ids: [c.id, c.alt].filter(Boolean) })
}
rl.close()
fs.writeFileSync(ALLOWLIST, JSON.stringify(entries, null, 2) + '\n', { mode: 0o600 })
console.log(`\nAllowed: ${entries.map(e => e.name).join(', ')}. Every other chat stays invisible to Jarvis.`)
console.log('Messages from these chats are kept from now on (plus any recent ones WhatsApp syncs).')
