# Hands-free mode

Design analysis. Nothing here is built yet.

**Goal:** talk to Barney without pressing anything. He replies when spoken to,
sits idle otherwise. Talking over him cuts him off. A cough while he is running
a ten-minute build does *not*.

---

## 1. What exists today

Three mechanisms, all in `channel/server.mjs` and `channel/app.html`:

- **Push-to-talk.** The phone holds `webkitSpeechRecognition` open only while
  your finger is on the button. On release, the accumulated transcript is sent
  as one `utterance` over the WebSocket. Nothing is ever sent while the button
  is up, so ambient noise is structurally impossible.
- **Barge-in.** `startRec()` calls `hush()` first, which pauses the `<audio>`
  element. Pressing the button is the interrupt signal. It is explicit and
  unambiguous.
- **Stop.** `STOP_RE` matches an utterance against a word list and sends `Escape`
  to the tmux pane. Channel messages cannot cancel a running turn; a keystroke
  can.

Every one of those three depends on the button. Removing the button removes the
only thing that distinguishes *speech aimed at Barney* from *sound in the room*.
That is the whole problem, and it is bigger than it first looks.

---

## 2. What actually breaks

You named one problem. There are four, and the one nobody expects is the one
that will make the first prototype unusable.

### 2.1 Endpointing - when did the user stop talking?

The finger lift was the end-of-utterance signal. Without it we need silence
detection: N milliseconds of quiet after speech ends. Too short and it cuts you
off mid-sentence when you pause for breath. Too long and every reply feels
sluggish. Roughly 700–1000ms is the usual landing zone, and it should probably be
adaptive - longer while you are clearly mid-thought, shorter after a short
utterance like "yes".

This one is well-understood and solvable. It just needs tuning.

### 2.0 Audio routing - the biggest risk, learned the hard way ⚠️

*Added after this bit the push-to-talk app, live, for an hour.*

On iOS the audio session category decides **where sound comes out**, and the two
things we need are in different categories:

| `navigator.audioSession.type` | Speaker | Mic |
|---|---|---|
| `'playback'` | ✅ loud speaker | ❌ **starves the recognizer** - it starts, hears nothing, returns no transcript |
| `'play-and-record'` | ❌ **routes to the call/earpiece route, inaudible** | ✅ alive |

There is no documented web API for `overrideOutputAudioPort(.speaker)`, the
native call you would reach for here. WebKit's source claims it adds
`DefaultToSpeaker` under `play-and-record`; **empirically, on Safari 26.5 / iOS
26, it does not come out of the speaker.** We verified this end to end: Web Audio
reported `ctx=running`, decoded a 4.2s buffer, played it, and fired
`playback ended` - and the user heard nothing, from the speaker *or* the earpiece.

**Push-to-talk dodges this because it is half-duplex.** You speak, then Barney
speaks, never both - so the app can flip the session per mode: `'playback'` to
speak, `'play-and-record'` to listen. That is the fix now shipped in `app.html`.

**Hands-free cannot dodge it.** Barge-in means speaker and mic live *at the same
time*, which is exactly the combination with no known-good category. So:

> **The number one risk in this design is audio routing, not echo cancellation.**
> If `play-and-record` cannot be made to come out of the loud speaker on iOS,
> hands-free on this phone is dead in the water regardless of how well the echo
> canceller works.

Things to try, in order, and none of them are confirmed:
1. Does routing through a **`MediaStreamTrack` + `<audio srcObject>`** (the same
   loopback-PeerConnection path §2.2 wants for AEC) also fix the *routing*? It is
   the WebRTC path, which is the one path Apple genuinely designed for
   simultaneous speaker + mic - a video call comes out of the loud speaker. This
   is the most promising lead by far, and it is the *same change* the echo fix
   needs, so one experiment tests both.
2. Failing that: is there any way to force the speaker route from the web?
   (`setSinkId` is unsupported on iOS.)
3. Failing that: hands-free means wearing headphones, which sidesteps routing
   *and* echo entirely - and may honestly be the pragmatic answer.

Fold this into the phase-1 spike (§6): it is now testing two things, and the
routing question is the one that can kill the project.

### 2.1 The recognizer suspends Web Audio ⚠️⚠️

*The single most important thing we learned, and it lands squarely on hands-free.*

**Starting iOS speech recognition interrupts the page's `AudioContext`.** The
recognizer is a system service; when it takes the microphone it takes the audio
session, and Web Audio is suspended underneath it. And a suspended context can
only be revived **from inside a user gesture**.

Barney's replies arrive on a WebSocket. That is not a gesture. So `resume()` does
not fail - it *never returns*. Every reply after the first died in a silent,
eternal hang. This is the bug that ate an afternoon, and it is worth being very
clear that none of the obvious mitigations work:

- Waking it on `pointerup` **does not work** - the recognizer releases the audio
  session *after* the finger lifts, so the interruption lands once the gesture
  has already expired.
- Rebuilding the context **does not work** - a context constructed outside a
  gesture is born suspended and can never be resumed.
- Raising the timeout does not work. It is wedged, not slow.

**The fix for push-to-talk:** don't use Web Audio at all. An `<audio>` element
carries its own unlock permanently, survives the recognizer taking the mic, and
needs no running context. That is what ships now.

**What this means for hands-free - and it is bad.** Hands-free runs the
recognizer *continuously*. If the recognizer permanently holds the audio session,
then Web Audio is permanently suspended, and the `<audio>`-element escape hatch is
the only output path that works. But §2.2's echo fix requires playing TTS as a
`MediaStreamTrack` - which is neither Web Audio *nor* a plain `<audio src>`, and
whose behaviour under a continuously-held recognizer session is **completely
unknown**.

So the phase-1 spike now has to answer three things at once, on a real iPhone,
with the recognizer running continuously:

1. Does audio still come out of the loud speaker? (routing - §2.0)
2. Is our own TTS cancelled from the recognizer's input? (echo - §2.2)
3. **Does the output path survive at all**, or does the permanently-held
   recognizer session suspend it the way it suspends Web Audio?

If the answer to (3) is bad, the browser-recognizer strategy collapses and we
fall back to `getUserMedia` + our own STT - which, notably, has *none* of these
problems, because it never invokes the system recognizer that causes them.

That fallback is looking considerably more attractive than it did this morning.

### Debugging lesson, worth keeping

This took an hour because the failure was **silent** - no error, no event, and
the only observer was a human being asked to read his screen aloud over a voice
call. Two things ended it immediately:

- **The audio path narrates every step**, so the last line printed is the line
  that hung. (A hang, not a throw, was the actual failure mode when
  `decodeAudioData`'s promise form never settled.)
- **Diagnostics report back over the socket**, so Claude reads them directly
  instead of using the user as a serial console.

Both are now in `app.html`. Keep them.

### 2.2 Self-hearing - Barney transcribing his own voice

An always-on mic with the speaker playing Kokoro output will hear Kokoro. The
recognizer transcribes Barney's own words and sends them back as an utterance.
Barney answers his own sentence, which is spoken, heard, and transcribed again.
It also poisons barge-in: if "user spoke while Barney was speaking" means "cut
Barney off", then Barney's own voice cuts Barney off.

The obvious fix is acoustic echo cancellation, and the obvious way to get it is
to capture the mic with `getUserMedia({audio:{echoCancellation:true}})`. That is
what ChatGPT voice, Claude voice, LiveKit and Pipecat all do - WebRTC capture,
AEC for free.

The catch is that `webkitSpeechRecognition` gives you no `MediaStream` and no
constraints, so at first glance you cannot apply AEC to it, and the whole thing
collapses into "rip out the browser recognizer, do STT ourselves." **That
conclusion is wrong, and it took reading the WebKit source to find out why.**

#### What is actually going on inside WebKit

*(Inference from current WebKit `main`. Strong, but nobody has published a test - 
see the spike in §6.)*

1. `SpeechRecognitionCaptureSource.cpp` builds the recognizer's mic input through
   **the same audio capture factory `getUserMedia` uses**. It is not a private
   audio path.
2. On Apple platforms that yields a `CoreAudioCaptureSource`, whose capture unit
   defaults to `m_enableEchoCancellation { true }` and is instantiated as
   `kAudioUnitSubType_VoiceProcessingIO` - the OS voice-processing unit.
3. Any active audio capture forces the audio session to `PlayAndRecord` +
   `VideoChat` mode.

So: **AEC is already switched on for `webkitSpeechRecognition` on iOS.** It has
been the whole time. That is not the problem.

The problem is the **echo reference signal** - the copy of "what the speaker is
playing" that the canceller needs in order to subtract it. In WebKit, exactly one
thing gets registered as the speaker-samples producer for that voice-processing
unit: **`MediaStreamTrack` playback** (the WebRTC remote-audio renderer). Plain
`<audio src=...>` playback, Web Audio, and `speechSynthesis` are *not* wired into
the AEC reference.

And plain `<audio src="/tts?...">` is exactly how `app.html` plays Kokoro today.

> **The canceller is running. We are just not telling it what to cancel.**

#### The fix: play TTS as a MediaStreamTrack

Loop Kokoro's audio through an `RTCPeerConnection` connected to itself, and play
the resulting track via `<audio srcObject=...>`. It is a well-known trick
(reference implementation: `github.com/nguyenvulebinh/browser-aec`) and it puts
our TTS on the one playback path WebKit deliberately registers as the echo
reference.

That means **we can keep `webkitSpeechRecognition`.** No container STT, no
Whisper, no added transcription latency, interim results preserved. The change is
confined to how the phone *plays* audio, not how it *listens*.

#### And the volume problem has a documented fix too

Holding a live mic open on iOS is what historically dropped playback to the
earpiece ([WebKit bug 218012]). The sanctioned fix is the **AudioSession API**,
shipped in Safari 16.4+:

```js
navigator.audioSession.type = 'play-and-record'
```

Per the WebKit source that maps to `AVAudioSessionCategoryPlayAndRecord` +
`VideoChat` mode + **`DefaultToSpeaker`** - loud speaker output *and*
voice-processing AEC, which is precisely the combination we want. Set it once, up
front, and never switch it back to `'playback'` during TTS, or we lose the
capture configuration barge-in depends on.

#### Keep the text filter anyway

The server knows what it just sent to be spoken, so a transcript that
substantially overlaps it can be dropped for free. On iOS we have zero API-level
control over the recognizer's input, so a software backstop is mandatory
insurance, not belt-and-braces.

#### The platform table

This is the part that decides everything. Researched against WebKit and Chromium
source, MDN compat data, and chromestatus (July 2026).

| Platform | Web Speech works? | Own TTS cancelled? | Path |
|---|---|---|---|
| **Safari iOS** | yes | no - AEC runs, but `<audio>` isn't in the reference | **loopback-PC trick** |
| Chrome iOS | **no - not at all** | n/a | must use Safari |
| Chrome Android | yes, but `continuous` is broken | **no, and unfixably** | abandon Web Speech |
| Chrome desktop | yes | no | `start(audioTrack)`, shipped M135 |

Three things fall out of that:

- **On an iPhone, Safari is not a preference, it is the only option.** The Web
  Speech API is unavailable in *every* non-Safari browser on iOS - Chrome, Edge,
  Firefox are all WKWebView shells, and Apple never exposed the recognizer to
  them ([WebKit bug 225298], closed RESOLVED/LATER in 2021, still broken). No
  browser has shipped an alternative engine on iOS, DMA notwithstanding. So the
  target is Safari on iOS, full stop.
- **Chrome on Android could never work this way anyway.** Chromium doesn't even
  capture the mic for Web Speech there - it hands the job to Google's separate
  speech-services app, which records with `VOICE_RECOGNITION`, a preset the
  Android CDD explicitly exempts from echo cancellation. There is no reference
  signal and nowhere to put one. (Moot for us, but it confirms that "keep the
  browser recognizer" is an iOS-Safari-only strategy, not a portable one.)
- **Chrome desktop is the easy case.** `SpeechRecognition.start(audioTrack)` - 
  handing the recognizer an AEC'd `getUserMedia` track directly - is in the W3C
  spec and shipped in **Chrome 135 desktop**. One line, no loopback hack. Also
  Chrome-wide echo cancellation (M110+) already puts `<audio>` playback in the
  AEC reference on desktop, so the loopback trick is unnecessary there. Same
  story for on-device recognition (`processLocally`, Chrome 139): desktop only.

So if Barney ever needs to run somewhere other than Safari-on-iPhone, the
portable answer is the one every production voice agent (LiveKit, Pipecat,
ChatGPT web) has already converged on: **`getUserMedia` + your own STT**, with
the loopback shim applied only on WebKit. Worth knowing that the browser-STT plan
below is a *deliberate optimisation for one platform*, not a general solution - 
and that the fallback, if it fails, is a well-trodden road.
- Known iOS bug: recognition can silently die when a media element play/pause
  happens concurrently ([web-speech-api#96]). Our TTS playback *is* concurrent - 
  budget for recognizer restarts. Moving playback off `<audio src>` and onto a
  MediaStream may well sidestep this too.
- The audio session type is load-bearing and easy to get wrong. `'playback'` is
  **output-only and starves the microphone** - recognition starts, hears nothing,
  and returns no transcript, silently. `'play-and-record'` is the one that keeps
  the loud speaker *and* the mic. We got this wrong once already, live.
- AEC needs a couple of seconds to converge after capture starts. Do not trust
  the first transcripts of a session.
- Never open a `getUserMedia` track with `echoCancellation:false` while the
  recognizer is live - WebKit shares one voice-processing unit, and a rogue
  EC-off track can drag the shared unit's state.

### 2.3 Noise vs. address - your problem

With the mic always open, everything is an utterance: the TV, someone else in
the room, you talking to yourself, half of a phone call, a cough. Today `STOP_RE`
is a regex over an utterance that *by construction* was aimed at Barney. In
hands-free that guarantee is gone, and a regex over unfiltered room audio will
absolutely fire `Escape` into a long-running build because someone on the TV said
"wait".

### 2.4 Interrupt semantics - stop is not the only thing you can mean

Right now a heard utterance has two possible fates: it resolves a blocked `ask`,
or it matches `STOP_RE` and kills the turn, or it becomes a channel notification.
Hands-free needs a richer taxonomy, because *most* of what you say while Barney
is working should not stop him:

| You say (while he's working)      | What should happen                     |
|-----------------------------------|----------------------------------------|
| "stop" / "no, that's wrong"       | ESC the turn. You want him to stop.    |
| "also check the tests"            | **Queue it.** Do not interrupt.        |
| "what are you doing right now?"   | Answer - *without touching the agent*. |
| (TV, cough, someone else)         | Drop silently.                         |

Note the second row is nearly free: channel notifications already queue until the
current turn ends. Steering without interrupting is behaviour we get for nothing.
The third row is the interesting one - see §5.

---

## 3. The gatekeeper, and where it must live

Your instinct - "a separate listening agent that doesn't always interrupt the
main agent" - is right. But there is a hard constraint on *what* it can be:

> **It cannot be a Claude Code subagent.**

Subagents (the `Agent` tool) run *inside* the main agent's turn. They are a
child of the thing we need to be independent of. If the main agent is blocked
inside a ten-minute test run, it is not calling any tools, which means it cannot
be running a listener. The listener has to be alive precisely when the main agent
is not.

The gatekeeper therefore has to be **an out-of-process triage step inside
`server.mjs`** - the one component that is always awake, already sees every
utterance, already knows what Barney last said, and already receives progress
hook output. It is exactly the right place; it just needs to get smarter than a
regex.

Concretely: for each incoming utterance, `server.mjs` makes a short Claude
Haiku API call - not through Claude Code, straight to the Anthropic API - and
gets back a verdict. Small prompt, small output, sub-second, effectively free at
this volume.

**Input to the gatekeeper:**
- the transcript
- what state Barney is in (idle / working / speaking / blocked in `ask`)
- what he is currently doing (recent `/progress` hook lines already flow in)
- the last thing he said out loud (for echo detection)
- the last few turns of conversation, for "is this even addressed to me"

**Output:** one of `drop` · `interrupt` · `queue` · `answer` · `wake`, plus for
`answer` a sentence to speak.

---

## 4. Proposed architecture

The headline: **transcription stays in the browser.** No container STT, no
Whisper, no round trip. All the audio changes are on the phone, and they are
small.

```
  PHONE                                    CONTAINER
  ┌────────────────────────────────┐       ┌──────────────────────────────┐
  │ audioSession = play-and-record │       │  server.mjs                  │
  │                                │       │   ┌──────────────┐           │
  │ webkitSpeechRecognition ───────┼──────►│   │  gatekeeper  │◄── Haiku  │
  │   (continuous, AEC'd)  text    │  (WS) │   │   (triage)   │           │
  │                                │       │   └─┬───┬────┬───┘           │
  │ getUserMedia ──► VAD ──► duck  │       │  drop  queue  interrupt      │
  │   (barge-in trigger)           │       │        │      │              │
  │                                │       │    channel  tmux ESC         │
  │ Kokoro ─► RTCPeerConnection ───┼───────┤    notif    │                │
  │   loopback ─► <audio srcObject>│ speak │        ▼     ▼               │
  │        ▲                       │       │     ┌────────────┐           │
  │        └── AEC reference ──────┼───────┼─────│ Claude Code│           │
  │            (this is the fix)   │       │     └────────────┘           │
  └────────────────────────────────┘       │        Kokoro (TTS)          │
                                           └──────────────────────────────┘
```

### The four phone-side changes

1. **`navigator.audioSession.type = 'play-and-record'`**, set once at startup.
   Keeps the speaker loud while the mic is live.
2. **Play Kokoro through a loopback `RTCPeerConnection`** instead of
   `<audio src>`, so the voice-processing unit knows what to cancel. This is the
   whole ballgame - see §2.2.
3. **Recognition goes continuous and always-on**, with the existing
   restart-on-`onend` loop. The button becomes optional.
4. **A `getUserMedia` stream purely for VAD** - not for transcription. It gives
   an energy signal the instant you start speaking, which is what lets us duck
   the speaker *before* any words have come back from the recognizer. It also
   pins the audio session deterministically.

The server is unchanged except for the gatekeeper.

### Barge-in: duck first, cut second

Do not hard-stop the TTS the instant the VAD twitches - a cough would chop him
off mid-sentence. Instead:

1. VAD detects speech energy → **duck** the TTS volume to ~20% immediately
   (phone-local, zero latency).
2. If it turns out to be a cough (energy stops inside ~300ms, no transcript) →
   restore volume. He carries on. You barely notice.
3. If it is real speech → **hush** and send the transcript to the gatekeeper.

The volume duck also *helps the AEC* - less speaker output means a cleaner mic
signal for the words you are actually saying.

---

## 5. The triage table

What the gatekeeper does depends on what Barney is doing. The states already
half-exist in `server.mjs` (`workingSince`, `waitingForUser`).

| State                     | Utterance         | Action                                              |
|---------------------------|-------------------|-----------------------------------------------------|
| **Idle**                  | noise / not for him | drop                                              |
|                           | anything else     | `wake` - channel notification, starts a turn        |
| **Speaking** (TTS playing)| echo of himself   | drop (and never let it cut him off)                 |
|                           | real speech       | hush + treat as a new turn / interrupt              |
| **Working** (turn running)| noise             | drop                                                |
|                           | stop intent       | `interrupt` → tmux ESC                              |
|                           | steering / additive | `queue` → channel notification (queues naturally) |
|                           | status question   | `answer` - gatekeeper speaks, agent never wakes ✨  |
| **Blocked in `ask`**      | noise             | drop (a cough must not count as an answer)          |
|                           | speech            | resolve the promise                                 |

### The asymmetry that should drive every threshold

**Wrongly interrupting is expensive. Wrongly ignoring is cheap.**

If Barney ignores you, you repeat yourself and lose two seconds. If Barney ESCs a
ten-minute build because the TV said "hold on", you lose ten minutes and your
work is in an unknown state. So the gatekeeper must be **heavily biased against
interrupting**: require an explicit stop word *or* a high-confidence,
clearly-addressed stop intent. When uncertain - queue, do not interrupt.

There is also a nice escape hatch for noisy rooms: an optional **wake-word mode**
where, while he is *working*, only utterances prefixed with "Barney" can
interrupt. Idle conversation stays free-form. Worth having as a config toggle
rather than a hardcoded rule.

### The bonus feature (`answer`)

That ✨ row is the part I did not expect to find and I think it is the best thing
in this design. Because the gatekeeper is a separate process holding the progress
stream, it can answer "what are you doing?" **while the main agent is blocked
inside a tool call**, from the hook output it already receives. Today that is
impossible: a blocked agent cannot speak, which is the entire reason the
heartbeat ("Still working on it.") exists. The gatekeeper can replace that canned
line with a real answer - and it never costs a main-agent turn.

---

## 6. Phasing

1. **The A/B spike.** One page on the phone. Continuous `webkitSpeechRecognition`
   running, `audioSession` pinned to `play-and-record`, and the same Kokoro clip
   played two ways: once via `<audio src>`, once via a loopback
   `RTCPeerConnection` track. Watch what the recognizer transcribes in each case.

   If the `<audio>` case transcribes Barney and the loopback case does not, the
   entire §2.2 theory is confirmed and hands-free is mostly a matter of wiring.
   If *both* transcribe him, the theory is wrong and we fall back to container
   STT. **This one test decides the architecture.** A couple of hours.
2. **Always-on listening.** Continuous recognition, VAD-driven duck-then-cut
   barge-in, transcript echo filter, keep `STOP_RE` as the gate. Button becomes
   optional. It will be annoying in a noisy room - that is the point, it proves
   §2.3 is real.
3. **The gatekeeper.** Haiku triage in `server.mjs`, the table in §5.
4. **`answer` mode.** Retire the canned heartbeat.

Everything now hangs off phase 1. If it comes back the way the WebKit source says
it should, this is a much smaller project than it looked an hour ago - three
audio-plumbing changes on the phone and a classifier on the server, with the
latency profile completely unchanged. Phase 3 is the one you asked about, and it
is the easiest of the lot: the hard part was never the classifier, it was getting
a clean, correctly-attributed audio signal to classify.

---

## 7. Open questions

- **Does iOS voice-processing cancel page audio that is *not* a MediaStreamTrack?**
  The one empirical question nobody has answered publicly, and the entire design
  turns on it. Everything in the WebKit source says only the MediaStreamTrack
  renderer is registered as the echo reference; whether the iOS hardware AEC
  happens to cancel the rest of the session's output anyway is undocumented.
  Phase 1 answers it.
- **Screen must stay on.** iOS suspends mic capture when the screen locks or the
  browser backgrounds. Hands-free means the phone is awake, and warm, and
  draining. Is that acceptable, or does it need to survive a lock?
- **Battery.** Continuous recognition plus a live capture stream is much heavier
  than the current button. Worth measuring on a real session.
- **Recognizer stability under always-on.** The restart-on-`onend` hack exists
  because iOS kills recognition sessions on a timer; running it permanently makes
  that a permanent fight, and [web-speech-api#96] says concurrent media playback
  can silently kill it outright. This is the main thing that could make the
  browser-STT path lose on reliability even if it wins on latency.
- **Whose voice is it?** None of this distinguishes *you* from another person in
  the room. Speaker verification is a much bigger lift; I would not attempt it,
  but it is worth knowing it is a gap.
- **Gatekeeper latency budget.** A Haiku call is a few hundred milliseconds. On
  the *interrupt* path that delay is added to how long Barney keeps talking over
  you. Mitigation: run the cheap regex first and let an explicit "stop" bypass
  the LLM entirely, use the LLM only for the ambiguous middle.
- **Does the gatekeeper need the main agent's context** to judge relevance well,
  or is progress output plus recent conversation enough? I suspect enough, but
  this is the thing most likely to be wrong.
