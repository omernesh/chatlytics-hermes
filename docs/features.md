# Features: inbound bot stream, control envelopes, channel prompts, progress bubbles

> Applies to plugin **v5.15.0**. Everything below is verified behavior in
> `src/chatlytics_hermes/adapter.py`; wire contracts are noted where the
> chatlytics server is the counterpart.

## Inbound bot stream (v5.0.0)

In pull mode (`inbound_mode: longpoll`, an old name that now means "pull mode
over the bot stream") each bot holds one WebSocket to
`GET /api/v1/bot/stream` and reconnects by itself until `disconnect()`:

- **Transient endings** — transport errors, 503/429/409/5xx refusals, close
  1012/1013 and a silent socket (no ping or frame for 75 s) reconnect with
  jittered backoff, resuming from the last acked cursor. Redelivered
  envelopes are dropped by id.
- **No stream route (404/426)** — the stream is off on the server, or the
  server is too old. The bot's state is `stopped`, one ERROR says it is NOT
  receiving, and it retries every 60 s. It recovers by itself once the stream
  is enabled. There is no other way to receive: the server retired long-poll.
- **Token rejected (401/403, close 4401/4403)** — that bot is stopped and
  retried every 5 min. Other bots are unaffected.
- **Another consumer on the same token** (4409, `duplicate_consumer`) — long,
  growing backoff and a warning.
- A done-callback logs `"chatlytics inbound task EXITED"` at ERROR if the
  inbound task ever ends without being cancelled.

## Group messages the bot only reads (v5.12.0)

The server can send a bot every message of its groups, also those that don't call it. It marks these with
`dispatch.reply_expected: false`. The plugin never runs the model for such a message and never answers it. It keeps the
message, and the next message in that chat that does call the bot brings it along as background, under a line that says
these are not requests.

- **How much:** the newest 50 messages per chat (`CHATLYTICS_GROUP_CONTEXT_MESSAGES`), at most 1,000 characters each and
  8,000 characters per answer. Older ones are left out, and the agent is told so. More of them make an answer cost more.
- **Who gets it:** in a group, hermes-agent keeps one conversation per sender. Each of them gets what it hasn't seen yet.
  `/new` starts without what came before.
- **Commands** in such a message (`/stop`, `/new`, …) do nothing. A command to the bot leaves the kept messages for the
  next question, and a summon doesn't get them.
- **While the bot is still answering** the same person, hermes-agent can fold a message into the running answer. The kept
  messages then come with the next question too, so the agent may see them twice.
- **Files** are named by their kind only. The agent can't open them.
- **Where it is kept:** in memory, and a restart empties it. What went along with a question is part of that conversation
  in hermes-agent, like the question itself. It can include people who may not use the bot.

A message without the field is answered as before.

## Messages that name an agent on Rendezvous (v5.13.0)

When a message names an agent on Rendezvous, the server can add a `rendezvous_agent` field with the agent's id, its
fingerprint and a hint for the model.

- **A new message:** the note stands before the message, on a line of its own: `[About the new message below. <hint> id: <id>
  fingerprint: <fingerprint>]`. It is never part of the sender's text. In hermes-agent it is saved with the conversation,
  like the message itself.
- **A group message the bot only reads:** its note says who wrote it, and comes with the next message that calls the bot. An
  answer brings the three newest at most.
- **`chatlytics_read`:** the field stays next to the text of its message in the answer.
- **What counts:** the server's own stream and a signed webhook. An unsigned webhook gives no note. An id or fingerprint
  that doesn't look like one gives no note, a hint is cut at 1,000 characters, and fields the plugin doesn't know are left out.
- **Not for** commands and summoned turns.

A message without the field is answered as before.

## Control envelopes + `caps=control` (v4.3.0)

WhatsApp users can drive conversation commands by typing them in the chat:
the chatlytics server (v5.4+) intercepts slash commands **server-side**,
before bot dispatch, and forwards the conversation-control ones to the
gateway as `kind: "control"` envelopes over the bot stream.

**Capability negotiation:** every stream connection sends
`caps: ["control"]` in its `ready` frame. The server records it and only
emits control envelopes to caps-advertising gateways, so pre-4.3.0 gateways
never see shapes they would mis-dispatch as message text. There is no
response handshake; ack is unchanged. (Webhook-mode gateways never advertise
the cap and do not receive control envelopes.)

Control actions the plugin executes (the action set is locked to the handler
map in `adapter.py` — `_CONTROL_ACTION_HANDLERS`):

| User types | Control action | What the plugin does |
|------------|----------------|----------------------|
| `/new` | `new_conversation` | Resets the chat's Hermes conversation via the gateway runner's own /new machinery (interrupt in-flight turn, clear queued work, evict the cached agent, rotate the session-store entry); falls back to `session_store.reset_session(...)`, then to a logged no-op. The destructive-slash confirm gate is deliberately bypassed — the chatlytics server owns the user-facing command UX. |
| `/stop` | `stop` | Real cancellation via the runner's `_interrupt_and_clear_session` (interrupts the live agent turn, drops pending/queued work); the adapter-local fallback signals the per-session interrupt event + drops the pending slot and logs clearly what could NOT be cancelled. |
| `/retry` | `retry_last` | Re-dispatches the chat's last user message through the normal inbound path, from a bounded per-chat last-message memo (LRU, 128 chats). In a group, only the member who wrote that message can repeat it. A summon, or another message by the owner in a chat with someone else, is repeated only when the server says the owner sent the `/retry` (`trigger_actor: "owner"`). No memo → log + ignore. |
| `/approve` `/deny` `/answer` (owner DM) | `question_resolved` | Resolves a pending owner-DM approval/clarify question — see [approvals.md](approvals.md). |

Other conversation commands (e.g. `/usage`, `/sethome`) are handled
**entirely by the chatlytics server** — they are answered server-side and
never reach the plugin as envelopes. The plugin takes over the chat that `/sethome` chose, within five minutes or at the
next start, so scheduled jobs go there and hermes-agent stops asking for a home channel. See `CHATLYTICS_HOME_CHANNEL`
in [configuration.md](configuration.md).

**Forward-compat:** unknown `kind` values and unknown control `action`
values are logged (WARNING once per distinct value, DEBUG after, bounded
dedup set) and IGNORED — never dispatched as message text to the agent.
Normal message envelopes (absent `kind` or `kind == "message"`) flow through
the existing dispatch path unchanged, sharing the same seq/ack space.

## Files from scheduled jobs (v5.15.0)

A job's files (`MEDIA:/path/to/file` in its answer) arrive whether the gateway sends them or the job runs apart from it.
The text goes first, then each file.

- **A file that isn't sent** is named in the job's delivery error, with the reason. The text and the other files arrive.
- **Many files at once:** the server lets a bot send only a few messages a minute. The running gateway waits and sends
  the rest later. A job that runs apart from it can't wait, so it reports them as not sent.
- **Large files:** hermes-agent gives such a job 60 seconds to send, and newer versions more for large files. If that is
  too short, raise `cron.standalone_send_timeout_seconds` in `config.yaml`.
- **A file without a text** needs hermes-agent 0.23.6 or later.
- `CHATLYTICS_UPLOAD_ALLOWED_ROOTS` counts here too.

## Per-channel prompts (v4.5.0)

Inbound MESSAGE envelopes (stream) and webhook payloads may carry an
additive **`channel_prompt`** field — sourced from the server-side
bot-module config ("channel-prompts" module). The adapter sets it on
`MessageEvent.channel_prompt`, the Hermes harness's native per-turn
ephemeral system-prompt channel: it is applied at API-call time and **never
persisted to the transcript**.

- A webhook's value counts only when its signature was verified (`CHATLYTICS_WEBHOOK_SECRET`). From an
  unsigned webhook it is ignored, as if the server had sent none.
- When the server sends no value, the adapter falls back to the local
  `config.yaml` `channel_prompts` map via the harness's
  `resolve_channel_prompt`.
- `/retry` replays stay correct automatically — the memoized envelope
  carries the field.
- Harness drift (missing `resolve_channel_prompt`, or a `MessageEvent`
  without the `channel_prompt` attribute) logs one WARNING naming the drift,
  then DEBUG, on both transports.

## Progress-bubble edit-in-place (v4.4.0)

When an agent turn outlives a threshold (default **8s**), the adapter sends
ONE "⏳ working…" bubble, then **edits that bubble into the final reply**
instead of stacking a second message. Fast turns never see a bubble — below
the threshold the request stream is byte-identical to v4.3.0.

Knobs (env wins over `extra`, parsed defensively — see
[configuration.md](configuration.md)):

- `CHATLYTICS_STATUS_EDIT_IN_PLACE` / `extra.status_edit_in_place` — default
  **true**; `false` disables both the bubble and the edit.
- `CHATLYTICS_STATUS_BUBBLE_AFTER_S` / `extra.status_bubble_after_s` —
  default 8.0; `<= 0` disables the bubble.
- `CHATLYTICS_STATUS_BUBBLE_TEXT` / `extra.status_bubble_text` — default
  "⏳ working…".

Mechanics (all on `/api/v1/send`):

- The bubble POST carries **`progress: true`** — the server uses this to
  suppress reaction-feedback correlation for the bubble (so the bubble never
  gets treated as the bot's "answer").
- The final reply carries **`edit_message_id: <bubble id>`** — bot-scoped
  and ownership-enforced server-side. The server falls back to a plain send
  internally on edit failure, so a 200 always means the text was delivered;
  `edited` / `edit_fallback` response fields surface at DEBUG.
- Exactly ONE bubble per turn, anchored on the same `stop_event` as the
  `_keep_typing` heartbeat. Bubble failures are DEBUG-only and never affect
  the turn. Bubble ids live in a bounded per-chat LRU (cap 100, 10-minute
  staleness TTL — a stale bubble is never edited into a fresh reply).
- An edit-tagged send that is refused, or never reached the server, retries ONCE as a plain
  send (never lose the reply over the decoration). One whose answer got lost may have worked, so it is
  only repeated under the same id (see below). A 200 with a non-JSON body is a failure, not a silent success.
- **Media sends do not participate** — a pending bubble before a media reply
  is left behind as an acceptable residual.
- `edit_message_id` and `progress` are reserved `/api/v1/send` body keys —
  caller metadata cannot inject them.

## Pictures, videos and documents reach the agent as files

In pull mode the plugin downloads a picture, video or document from the bot's own server, with the bot's token, and
hands it to hermes-agent as a local file. hermes-agent then shows a picture to the model or describes it, and tells
the agent where a video or document is saved.

- The token and the file's address never go to the model.
- A download goes only to the bot's own server and follows no redirect. It gets 3 seconds, with one more try after a
  server error, and 25 MB. The bot's next messages wait meanwhile, but for all files together no more
  than 6 seconds in any 30. After one that took too long, that bot's files of the same kind are skipped for 30 seconds.
- Commands don't wait: `/stop`, `/new`, `/approve`, `/deny` and `/answer` in another chat run at once. The server sends
  these as control messages. `/stop` or `/new` from the person who sent the file ends the download, and that message says
  the file could not be loaded. `/reset`, `/status` and `/help` wait like any text: the server puts a line of its own
  before each text, so none starts with `/`.
- hermes-agent doesn't count a message with a file as plain text. So it can't steer a turn that is already running,
  as a text message can.
- hermes-agent removes the files from its cache after a day.
- If it fails, the turn runs anyway and the text says why: `(this picture could not be loaded: it has expired on WhatsApp)`.
- Nothing is downloaded for a sender hermes-agent refuses, or for a summon: that message is on the owner's session,
  which the bot's token can't read.
- **Voice notes and other audio are not opened.** hermes-agent would transcribe them and, unless `stt.echo_transcripts`
  is off in its config, post the transcript in the chat for everyone to read. So the agent is only told that one
  came and that it can't be opened here. The same goes for stickers.

## A message just before a restart

In pull mode a message is acknowledged once hermes-agent has it. One that the plugin still holds when the gateway stops
(a text that waits for a second one, or a message whose file is loading) stays on the server, and comes again after the
start. A crash in that moment loses nothing either.

The server also sends again what came after it. The plugin keeps the ids of those messages that hermes-agent already
has in `chatlytics-unacked-<bot>.json` in the [plugin's folder](install.md#the-plugins-own-files), so they aren't answered twice. The file is there only while
a message waits.

A command first hands over everything the bot holds, so that a `/restart` is acknowledged before the restart and doesn't
come again.

A turn that already runs is not covered: `systemctl restart` ends it, and its answer is lost. `hermes gateway restart`
refuses while a turn runs.

## Each message is sent once

- Every `POST /api/v1/send` carries an `Idempotency-Key` header. If the answer gets lost, the plugin asks again, up to
  twice, with the same id and body. The server then returns the first result and doesn't send a copy. This needs a
  chatlytics server that knows the header; an older one ignores it, and a repeat can arrive twice.
- If it stays unclear whether the message arrived, the send fails with "it may have been delivered, so do not send it
  again", and neither the plugin nor hermes-agent's direct retry repeats it. hermes-agent's delivery ledger can still
  send a final reply again later, marked "may be a duplicate".
- If a long reply stops halfway (HTTP 207), the plugin sends only the missing text. The `chatlytics_*` tools don't:
  they return an error with `remaining_chunks`, so the agent can send the rest.
- From server 6.388.0 that answer can name a part that timed out and may have arrived (`unconfirmed_chunk`). The plugin
  leaves that part out, sends the ones after it, and reports the reply as unclear. A tool tells the agent to check the chat.

## Session threading (P-19, carried forward)

The chatlytics `/api/v1/send` endpoint requires a WAHA `session` name in
**legacy operator-key mode** (`CHATLYTICS_API_KEY`). When **bot-token auth**
(`CHATLYTICS_BOT_TOKEN`) is active, the token pins the session server-side
and the adapter omits the `session` field entirely.

In legacy mode the adapter resolves it per-send: (1) the per-chat session
recorded from inbound (the webhook handler records a payload's top-level
`session`; every stream envelope carries `session_id`), then (2) the
`CHATLYTICS_SESSION` / `extra.session` fallback (deprecated v4.5.8). When neither is available the send fails loudly with
an operator-actionable error instead of silently dropping the reply.
