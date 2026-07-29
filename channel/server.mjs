#!/usr/bin/env node
/**
 * barney-channel - a Claude Code channel server that turns a phone into a
 * two-way voice interface for a sandboxed agent.
 *
 * Three things make it more than a chat bridge:
 *
 *   1. `reply` BLOCKS. A tool call holds Claude until it returns, and the
 *      return value lands in its context. So reply speaks, then keeps
 *      listening, and hands back whatever you say next -- including words you
 *      talk over it with. That's barge-in the protocol otherwise can't do:
 *      channel notifications only queue until the current turn ends.
 *
 *   2. "stop" never reaches Claude. Channel messages can't interrupt a running
 *      turn, so the word is intercepted here and translated into an ESC
 *      keystroke on the tmux pane -- the same thing you'd press at the keyboard.
 *
 *   3. Progress speaks without Claude's help. While Claude is blocked inside a
 *      ten-minute test run it cannot say a word, so hooks POST to /progress and
 *      a heartbeat fires on silence. Neither needs the model to remember.
 */
import { createServer } from 'node:http'
import { execFile } from 'node:child_process'
import { readFileSync, appendFileSync } from 'node:fs'
import { randomBytes } from 'node:crypto'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { WebSocketServer } from 'ws'
import { Server } from '@modelcontextprotocol/sdk/server/index.js'
import { StdioServerTransport } from '@modelcontextprotocol/sdk/server/stdio.js'
import {
  ListToolsRequestSchema,
  CallToolRequestSchema,
} from '@modelcontextprotocol/sdk/types.js'

const HERE = dirname(fileURLToPath(import.meta.url))
const PORT = Number(process.env.BARNEY_CHANNEL_PORT || 8790)
const TMUX_PANE = process.env.BARNEY_TMUX_PANE || 'voice'
// The tunnel puts this on the public internet, and behind it sits an agent
// running with permissions skipped. An ungated channel is a prompt-injection
// vector -- every request must carry the token.
const TOKEN = process.env.BARNEY_TOKEN || randomBytes(8).toString('hex')

const DIAG_LOG = process.env.BARNEY_DIAG_LOG || '/tmp/barney-phone.log'

const HEARTBEAT_SILENCE_MS = 90_000  // "still working" after this much quiet
const PROGRESS_THROTTLE_MS = 8_000   // on-screen only, so it can be chattier
const REPLY_TIMEOUT_MS = 600_000     // give up waiting for a human after 10 min
// A barge-in is a bare interjection - "stop", "wait wait", "hold on". It must be
// the WHOLE utterance (repeats and trailing punctuation allowed), or every
// sentence that merely opens with "wait" / "hold on" gets swallowed as a stop
// and never reaches Claude. That bug ate "wait, why did you say stopped?" and
// answered it with another "Stopped.", trapping the call in a loop.
const STOP_RE = /^\s*((stop|wait|cancel|hold on|shut up|never ?mind)[\s.,!?]*)+$/i

const log = (...a) => console.error('[barney-channel]', ...a)

// ---------------------------------------------------------------- state
// A Set, not a single socket: holding one meant a second connection silently
// stole the call, and the first device went dead without being told. Now every
// connected client sees and hears everything, and any of them can answer.
const phones = new Set()
let waitingForUser = null     // resolver for an in-flight `reply` call
let workingSince = null       // when Claude last started doing work
let lastSpokeAt = 0
let lastProgressAt = 0

// What Claude is doing right now, mirrored to the phone's status bar. 'idle'
// means it's your turn (Claude stopped or asked a question); 'working' means a
// task is in flight, with `detail` naming the latest step. The phone can't see
// the terminal, so this is its only window into whether Claude is busy or hung.
let claudeState = 'idle'
let claudeDetail = ''

const connected = () => [...phones].some((p) => p.readyState === 1)
const broadcast = (payload) => {
  const data = JSON.stringify(payload)
  for (const p of phones) if (p.readyState === 1) p.send(data)
}

// Telegram lives in Anthropic's official channel plugin
// (telegram@claude-plugins-official), NOT here. A hand-rolled poller was written
// and then removed: two getUpdates consumers on one bot token fight, and
// Telegram answers the loser with a 409. One owner of the bot, and it isn't us.

// Two ways to reach the phone. `speak` is Claude actually talking to you and
// comes out of the speaker. `note` is machinery reporting itself -- hook output,
// status -- and only appears on screen. Dressing those up as speech made the
// phone read tool names aloud like a robot dictating a changelog.
const speak = (text) => {
  lastSpokeAt = Date.now()
  broadcast({ type: 'speak', text })
}

const note = (text) => broadcast({ type: 'note', text })

// Push Claude's activity to the phone's status bar. Coalesced: broadcasting the
// same state twice is harmless but pointless, so skip no-op updates.
const setStatus = (state, detail = '') => {
  if (state === claudeState && detail === claudeDetail) return
  claudeState = state
  claudeDetail = detail
  broadcast({ type: 'status', state, detail })
}

// ---------------------------------------------------------------- MCP
const mcp = new Server(
  { name: 'barney', version: '0.1.0' },
  {
    capabilities: { experimental: { 'claude/channel': {} }, tools: {} },
    instructions: [
      'You are on a voice call. The user speaks; their words arrive as',
      '<channel source="barney"> events and you are read aloud by a phone.',
      'Your words reach them ONLY through these two tools:',
      '',
      '  say(text) - speak, then keep working immediately. Does NOT wait.',
      '               Use for narration: "give me a minute", "reading the',
      '               server now", "done, next I will...". This is your default.',
      '',
      '  ask(text) - speak, then WAIT for the user\'s answer and return it.',
      '               Use ONLY when you need a response before you can continue,',
      '               like a yes/no or a choice. It blocks until they reply.',
      '',
      'Critical: if you are about to do work, use `say`, never `ask`. `ask`',
      'freezes you until the user talks -- saying "give me a minute" with `ask`',
      'means you wait forever instead of doing the minute of work.',
      '',
      'End a turn by either asking a question with `ask`, or giving your result',
      'with `say` and stopping. When you stop after a `say`, you go idle and the',
      'user\'s next words start a fresh turn -- so you do not need to `ask` just',
      'to keep the conversation open. Never end a turn silently; the user hears',
      'nothing and will not know it is their turn.',
      '',
      'Write for the ear: short sentences, no markdown, no file paths read out',
      'character by character. Summarize instead of enumerating. Lead with the',
      'answer.',
    ].join('\n'),
  },
)

mcp.setRequestHandler(ListToolsRequestSchema, async () => ({
  tools: [
    {
      name: 'say',
      description:
        'Speak to the user and immediately continue working. Does not wait. Use ' +
        'for narration and progress, and for your final result before ending a turn.',
      inputSchema: {
        type: 'object',
        properties: { text: { type: 'string', description: 'What to say out loud' } },
        required: ['text'],
      },
    },
    {
      name: 'ask',
      description:
        'Speak to the user and WAIT for their reply, which is returned to you. Use ' +
        'only when you need an answer before continuing. Blocks until they respond.',
      inputSchema: {
        type: 'object',
        properties: { text: { type: 'string', description: 'What to ask out loud' } },
        required: ['text'],
      },
    },
  ],
}))

mcp.setRequestHandler(CallToolRequestSchema, async (req) => {
  const { text } = req.params.arguments || {}

  // say: fire-and-forget. Speaking must never block work -- that was the
  // deadlock: "give me a minute" spoken through a blocking tool froze the turn
  // waiting for the user, who was waiting for the minute of work that never ran.
  if (req.params.name === 'say') {
    speak(text)
    return { content: [{ type: 'text', text: '(spoken - keep going)' }] }
  }

  if (req.params.name !== 'ask') throw new Error(`unknown tool: ${req.params.name}`)

  // ask: block until the user answers. Only correct when Claude genuinely needs
  // a reply to proceed.
  speak(text)
  workingSince = null
  setStatus('idle')   // Claude asked a question; the ball is in your court
  if (!connected()) {
    return { content: [{ type: 'text', text: '(phone not connected - spoke into the void)' }] }
  }
  const heard = await new Promise((resolve) => {
    waitingForUser = resolve
    setTimeout(() => {
      if (waitingForUser === resolve) { waitingForUser = null; resolve(null) }
    }, REPLY_TIMEOUT_MS)
  })
  if (heard === null) {
    return { content: [{ type: 'text', text: '(no response - the user went quiet. End your turn.)' }] }
  }
  workingSince = Date.now()
  return { content: [{ type: 'text', text: heard }] }
})

// ---------------------------------------------------------------- inbound
function interrupt() {
  // Channel messages can't cancel a running turn, but ESC can.
  execFile('tmux', ['send-keys', '-t', TMUX_PANE, 'Escape'], (err) => {
    if (err) log('interrupt failed:', err.message)
  })
}

async function onUtterance(text, via = 'voice') {
  const clean = String(text || '').trim()
  if (!clean) return
  log(`heard (${via}):`, clean)

  // Telegram is a separate device from the phone, so echo what you typed onto
  // the phone's screen -- otherwise the conversation there has holes in it where
  // your half should be.
  if (via === 'telegram') broadcast({ type: 'you', text: clean })

  // If a `reply` is blocked waiting, this is the answer to it - even "stop",
  // since Claude isn't doing anything while it waits for us.
  if (waitingForUser) {
    const resolve = waitingForUser
    waitingForUser = null
    setStatus('working', 'thinking…')   // your answer unblocks Claude
    resolve(clean)
    return
  }

  // Nothing is waiting, so Claude is either idle or mid-turn. A bare "stop" only
  // needs the ESC hard-interrupt when Claude is actually tied up in a foreground
  // task it can't hear you over. When it's idle -- typically because it delegated
  // the work to a background worker and went back to listening -- let the word
  // through as a normal turn instead, so Claude can decide what to actually stop
  // (kill a worker via TaskStop, say) rather than firing a useless keystroke at
  // an idle prompt. "stop" with nothing running just gets a spoken "nothing to
  // stop", which beats the old phantom "Stopped."
  if (STOP_RE.test(clean) && claudeState === 'working') {
    interrupt()
    workingSince = null
    setStatus('idle')
    speak('Stopped.')
    return
  }

  // Idle: push the utterance in as a channel event to start a new turn.
  workingSince = Date.now()
  setStatus('working', 'thinking…')
  await mcp.notification({
    method: 'notifications/claude/channel',
    params: { content: clean, meta: { via } },
  })
}

// ---------------------------------------------------------------- heartbeat
// Claude is blocked inside long tool calls and cannot speak. This can.
setInterval(() => {
  if (!workingSince || !connected()) return
  const quietFor = Date.now() - Math.max(workingSince, lastSpokeAt)
  if (quietFor > HEARTBEAT_SILENCE_MS) speak('Still working on it.')
}, 15_000)

// ---------------------------------------------------------------- http + ws
const app = createServer((req, res) => {
  const url = new URL(req.url, `http://${req.headers.host}`)

  if (url.pathname === '/progress' && req.method === 'POST') {
    if (url.searchParams.get('token') !== TOKEN) { res.writeHead(403).end('forbidden'); return }
    let body = ''
    req.on('data', (c) => { body += c })
    req.on('end', () => {
      const now = Date.now()
      const line = body.trim()
      if (line) {
        // Status refreshes every time (it's the live "what's it doing" readout);
        // the spoken/scrolled note stays throttled so it doesn't get chatty.
        setStatus('working', line.slice(0, 80))
        if (now - lastProgressAt > PROGRESS_THROTTLE_MS) {
          lastProgressAt = now
          note(line.slice(0, 200))   // shown, not spoken
        }
      }
      res.writeHead(200).end('ok')
    })
    return
  }

  // Claude finished its turn -- a Stop hook pings this so the phone can flip the
  // status bar back to 'idle'. The phone otherwise has no way to know a task
  // ended, only that it started.
  if (url.pathname === '/status' && req.method === 'POST') {
    if (url.searchParams.get('token') !== TOKEN) { res.writeHead(403).end('forbidden'); return }
    let body = ''
    req.on('data', (c) => { body += c })
    req.on('end', () => {
      workingSince = null
      setStatus(url.searchParams.get('state') || 'idle', '')
      res.writeHead(200).end('ok')
    })
    return
  }


  // Proxy to the loopback-only Kokoro service. The channel is the single front
  // door: Kokoro never faces the network, and this route carries the token gate.
  if (url.pathname === '/tts') {
    if (url.searchParams.get('token') !== TOKEN) { res.writeHead(403).end('forbidden'); return }
    const upstream = new URL('http://127.0.0.1:8791/tts')
    upstream.searchParams.set('text', url.searchParams.get('text') || '')
    if (url.searchParams.get('voice')) upstream.searchParams.set('voice', url.searchParams.get('voice'))
    fetch(upstream)
      .then(async (r) => {
        if (!r.ok) { res.writeHead(502).end('tts failed'); return }
        res.writeHead(200, { 'Content-Type': 'audio/wav', 'Cache-Control': 'no-store' })
        res.end(Buffer.from(await r.arrayBuffer()))
      })
      // The phone falls back to its own speechSynthesis if this errors, so a
      // dead Kokoro degrades the voice rather than silencing Barney.
      .catch((e) => { log('tts unavailable:', e.message); res.writeHead(503).end('tts down') })
    return
  }

  // Speech IN. The phone records audio with getUserMedia+MediaRecorder and POSTs
  // it here; we proxy to loopback-only Whisper and return the transcript text.
  if (url.pathname === '/stt' && req.method === 'POST') {
    if (url.searchParams.get('token') !== TOKEN) { res.writeHead(403).end('forbidden'); return }
    const chunks = []
    req.on('data', (c) => chunks.push(c))
    req.on('end', () => {
      fetch('http://127.0.0.1:8792/stt', {
        method: 'POST',
        headers: { 'Content-Type': 'application/octet-stream' },
        body: Buffer.concat(chunks),
      })
        .then(async (r) => {
          const text = await r.text()
          if (!r.ok) { log('stt failed:', r.status, text); res.writeHead(502).end('stt failed'); return }
          res.writeHead(200, { 'Content-Type': 'text/plain; charset=utf-8', 'Cache-Control': 'no-store' })
          res.end(text)
        })
        .catch((e) => { log('stt unavailable:', e.message); res.writeHead(503).end('stt down') })
    })
    return
  }

  if (url.pathname === '/' || url.pathname === '/index.html') {
    if (url.searchParams.get('token') !== TOKEN) { res.writeHead(403).end('forbidden'); return }
    // no-store, or Safari serves a cached page and silently ignores the fix you
    // just shipped. The app is read off disk on every request precisely so a
    // reload picks up edits -- caching defeats the entire point, and cost us
    // several debugging rounds spent testing a build that wasn't running.
    res.writeHead(200, {
      'Content-Type': 'text/html; charset=utf-8',
      'Cache-Control': 'no-store, must-revalidate',
    })
    res.end(readFileSync(join(HERE, 'app.html'), 'utf8').replace('__TOKEN__', TOKEN))
    return
  }

  res.writeHead(404).end('not found')
})

const wss = new WebSocketServer({ noServer: true })
app.on('upgrade', (req, socket, head) => {
  const url = new URL(req.url, `http://${req.headers.host}`)
  if (url.searchParams.get('token') !== TOKEN) { socket.destroy(); return }
  wss.handleUpgrade(req, socket, head, (ws) => {
    phones.add(ws)
    log(`phone connected (${phones.size} total)`)
    // A page that just loaded knows nothing -- hand it the current status so its
    // bar is right immediately instead of after the next transition.
    try { ws.send(JSON.stringify({ type: 'status', state: claudeState, detail: claudeDetail })) } catch {}
    ws.on('message', (raw) => {
      let msg
      try { msg = JSON.parse(raw) } catch { return }
      if (msg.type === 'utterance') onUtterance(msg.text)
      // The phone's audio path reports itself here. Claude can read this file;
      // it cannot read the user's screen, and asking him to recite it over a
      // voice call was costing whole minutes per round trip.
      if (msg.type === 'diag') {
        const line = `${new Date().toISOString()} ${String(msg.text).slice(0, 300)}\n`
        log('phone:', msg.text)
        try { appendFileSync(DIAG_LOG, line) } catch {}
      }
    })
    ws.on('close', () => { phones.delete(ws); log(`phone disconnected (${phones.size} left)`) })
  })
})

// Health checks (`claude mcp list`) and second sessions spawn extra instances
// of this server. Only one can own the port; the rest must stay alive as
// MCP-only processes instead of crashing the handshake with EADDRINUSE.
app.on('error', (err) => {
  if (err.code === 'EADDRINUSE') log(`port ${PORT} taken - running MCP-only (another instance owns the phone)`)
  else log('http error:', err.message)
})
app.listen(PORT, '0.0.0.0', () => {   // 0.0.0.0, not loopback: Docker forwards
  log(`listening on :${PORT}`)        // published ports to eth0, never to lo
  log(`token: ${TOKEN}`)
})

await mcp.connect(new StdioServerTransport())
log('MCP channel connected')
