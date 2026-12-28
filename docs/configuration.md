# Configuration

> Applies to plugin **v5.16.1**.

Configure the plugin via environment variables (preferred — set them in the
gateway profile's `.env` / service environment) or the platform `extra`
block in the profile's `config.yaml`. **For every setting, the env var wins
over the `extra` key.**

## Auth

The only required setting is an auth token. Resolution precedence (highest
first):

1. env `CHATLYTICS_BOT_TOKEN`
2. `extra.bot_token`
3. env `CHATLYTICS_API_KEY` (legacy)
4. `extra.api_key` (legacy)

- **`CHATLYTICS_BOT_TOKEN`** (`sk_bot_...`) is the **preferred** auth: a
  per-bot bearer issued once on bot creation (Web UI: app.chatlytics.ai →
  Bots → Create Bot, or `chatlytics bots create`). The chatlytics server
  resolves it to the BOT identity and enforces the bot's `permission_scope`
  server-side.
- **`CHATLYTICS_API_KEY`** is the legacy operator/admin bearer. It still
  works as a fallback, but is deprecated. The
  doctor and the connect log both tell you which path was taken
  (`authenticated as bot (fp=<8-char>)` vs `operator (legacy api_key,
  fp=...)`). Token plaintext never appears in logs — only an 8-char SHA-256
  fingerprint.
- **No token at all** (since v4.1.5): the gateway still boots. The platform
  registers in a degraded no-credential state; every data tool returns a
  get-a-token prompt, while `chatlytics_health` / `chatlytics_login` are
  exempt so they can still report the degraded state.

## Environment variables

With `gateway.multiplex_profiles: true` every profile has its own settings: its own `.env`, then its own
`config.yaml`, then the default. An extra profile never uses the default profile's values.
Its cron jobs use its own bot too. There are two exceptions. While only one Chatlytics bot is connected,
every profile's `chatlytics_*` tools run on that bot, with its settings. And a profile without its own
`CHATLYTICS_OWNER_TAGGING` uses the one in the gateway's environment.

| Variable | Required | Description |
| -------- | -------- | ----------- |
| `CHATLYTICS_BOT_TOKEN` | yes\* | Per-bot bearer (`sk_bot_...`). **Preferred auth.** |
| `CHATLYTICS_API_KEY` | yes\* | Legacy operator bearer. Fallback when `CHATLYTICS_BOT_TOKEN` is unset. Deprecated. |
| `CHATLYTICS_BASE_URL` | no | Chatlytics gateway base URL. Default `https://node.chatlytics.ai`. Override to self-host or target a non-default node. If you host the gateway yourself, use its local address, e.g. `http://chatlytics.lan:8050`. |
| `CHATLYTICS_INBOUND_MODE` | no | `webhook` (default — aiohttp PUSH server) or `longpoll` (pull mode over the bot stream; the value keeps its old name). |
| `CHATLYTICS_TRANSPORT` | no | Pull-mode transport. `auto` (default) and `stream` both mean the WebSocket bot stream. Config: `extra.transport`. An old `longpoll` value is ignored with one WARNING: the server retired long-poll. Remove it. |
| `CHATLYTICS_SESSION` | no | **Deprecated (v4.5.8).** Default WAHA session name (e.g. `1a2b3c4d_mybot`) used for outbound `/api/v1/send` in **legacy webhook mode only** (no `CHATLYTICS_BOT_TOKEN`). A no-op when bot-token auth is active — bot tokens pin the session server-side. |
| `CHATLYTICS_ACCOUNT_ID` | no | Default session/account ID for outbound sends. |
| `CHATLYTICS_HOME_CHANNEL` | no | Default chat_id for cron / notification delivery. `/sethome` in WhatsApp sets it too, together with `CHATLYTICS_HOME_CHANNEL_NAME`. One that you set yourself stays until `/sethome` moves from one chat to another while the gateway runs. The first `/sethome` doesn't replace it: delete both lines and restart to use that chat. A home channel in `config.yaml` is removed there. To have none, clear the home channel in the bot's settings in the dashboard first, then delete both lines and restart; while the server has a chat, the plugin writes them again. hermes-agent also writes "Gateway online" there after a restart; `gateway_restart_notification: false` under `platforms.chatlytics` switches that off, but not its warnings about its own database or job storage. |
| `CHATLYTICS_ANSWER_EVERYONE` | no | `true`: hermes-agent answers everyone that Chatlytics lets through, on this platform only. Default: only the owner and the people you let in. `hermes chatlytics setup` asks once. See [Who may talk to the bot](install.md#who-may-talk-to-the-bot). |
| `CHATLYTICS_WEBHOOK_HOST` | no | Webhook bind host (default `0.0.0.0`). Webhook mode only. |
| `CHATLYTICS_WEBHOOK_PORT` | no | Webhook listener port (default `8765`). Webhook mode only. |
| `CHATLYTICS_WEBHOOK_PATH` | no | Webhook route (default `/webhook`). Validated at boot — must start with `/`, no `?`/`#`/control chars, must not collide with `/health`. |
| `CHATLYTICS_WEBHOOK_SECRET` | no | HMAC-SHA256 shared secret for `X-Chatlytics-Signature-V2` verification. Webhook mode only. |
| `CHATLYTICS_STATUS_EDIT_IN_PLACE` | no | Progress-bubble edit-in-place (default **`true`**). `false` disables both the bubble and the edit (v4.3.0 behavior). |
| `CHATLYTICS_TEXT_COALESCE_MS` | no | Default `800`. A text waits this many milliseconds for another one. Texts that the same sender sends in quick succession reach the agent as **one** turn, so the agent answers once. Each new text starts the wait again, for at most 5 seconds in all. Commands never wait. `0` turns this off; the maximum is `5000`. Pull mode only. `extra.text_coalesce_ms` equivalent. |
| `CHATLYTICS_GROUP_CONTEXT_MESSAGES` | no | Default `50`. How many group messages that did not call the bot are kept per chat as background for its next answer. `0` keeps none; the maximum is `200`. `extra.group_context_messages` equivalent. See [Group messages the bot only reads](features.md#group-messages-the-bot-only-reads-v5120). |
| `CHATLYTICS_STATUS_BUBBLE_AFTER_S` | no | Seconds an agent turn must run before the "working…" bubble fires (default `8`). Values `<= 0` disable the bubble. |
| `CHATLYTICS_STATUS_BUBBLE_TEXT` | no | Text of the progress bubble (default `⏳ working…`). |
| `CHATLYTICS_UPLOAD_ALLOWED_ROOTS` | no | OS-pathsep-separated absolute paths of the folders that local files may be sent from. Unset: any folder. See below. |
| `CHATLYTICS_INJECT_SENDER_IDS` | no | When truthy (`1`/`true`/`yes`/`on`), prefixes every inbound message's text with the sender's platform id — `[15550001111@c.us] hello` — so agent sessions can identify WHO is speaking (display names are absent/spoofable on WhatsApp; the envelope `sender_jid` is the platform truth). A message that starts with `/` gets no id, because hermes-agent would no longer see the command. Pull mode only. Per-profile opt-in; `extra.inject_sender_ids` equivalent. |
| `CHATLYTICS_INJECT_MEDIA_MARKERS` | no | When truthy, appends `[media: document \| id: <message_id>]` to inbound messages that carry media (`has_media` on the envelope), so agent sessions know a file arrived even though the envelope carries no media URL. Pull mode only. Per-profile opt-in; `extra.inject_media_markers` equivalent. |
| `CHATLYTICS_MEDIA_COALESCE_MS` | no | Default `1500`. A media message is held this many milliseconds. If the same sender then sends text in the same chat, the two reach the agent as **one** turn, so the agent answers once. Media with no follow-up goes alone when the time is up. `0` turns this off; the maximum is `10000`. Pull mode only. `extra.media_coalesce_ms` equivalent. |
| `CHATLYTICS_OWNER_TAGGING` | no | Owner tagging (default **on** whenever `allow_admin_from` or `group_allow_admin_from` is configured). `0`/`false`/`no`/`off` disables; `extra.owner_tagging` equivalent. See [Owner tagging](#owner-tagging). |
| `CHATLYTICS_LEXTROVE_LIMITED_SERVER` | no | The MCP server a summon reads through (default `lextrove_limited`). See [Two keys](summoned-turns.md#two-keys). A name that can't be one refuses a summon's reads rather than falling back. |
| `CHATLYTICS_LEXTROVE_LIMITED_KEY_NAME` | no | The NAME of the variable holding that server's session-limited key, not the key (default `LEXTROVE_LIMITED_API_KEY`). The same on a bad name. |

\* One of `CHATLYTICS_BOT_TOKEN` / `CHATLYTICS_API_KEY` must be set for the
plugin to do anything useful.

All knobs are parsed defensively — a typo'd value falls back to the default
and never raises at gateway boot.

## YAML config (`extra` block)

Every env var has an `extra` equivalent (env wins):

```yaml
platforms:
  chatlytics:
    enabled: true
    extra:
      # bot_token is the preferred auth; base_url is optional and defaults
      # to https://node.chatlytics.ai when omitted.
      bot_token: ${CHATLYTICS_BOT_TOKEN}
      # base_url: http://chatlytics.lan:8050    # only if you host the gateway yourself
      # inbound_mode: longpoll                 # default: webhook
      # session: 1a2b3c4d_mybot                # WAHA session fallback (legacy mode only; deprecated)
      account_id: 1a2b3c4d_mybot
      webhook_port: 8765
      home_channel: "120363100000000000@g.us"
      # status_edit_in_place: true
      # status_bubble_after_s: 8
      # status_bubble_text: "⏳ working…"
      # upload_allowed_roots: "/var/lib/chatlytics/uploads"
```

## Inbound modes

### `webhook` (default)

The plugin runs an aiohttp server inside `connect()` (same event loop as
outbound — no threads) that chatlytics POSTs inbound messages to. Configure
the bot/session's webhook URL on the chatlytics side to point at
`http://<gateway-host>:<CHATLYTICS_WEBHOOK_PORT><CHATLYTICS_WEBHOOK_PATH>`.
Set `CHATLYTICS_WEBHOOK_SECRET` to the secret the webhook is signed with, and a post without a valid
`X-Chatlytics-Signature-V2`, or signed more than 5 minutes ago, gets a 401 (so keep this host's clock right).
The older `X-Chatlytics-Signature` alone isn't enough: it has no time in it. Without the secret anyone who can reach the port can post, so the ids must be
WhatsApp ids, the chat type a known one and a media address http(s), or the post gets a 400.
Requires the gateway host to be reachable from chatlytics.

The server posts one of two bodies there, and the plugin reads both:

- The bot's own `webhook_url`: the bot stream's envelope. It has the session, edits, the channel prompt and
  summons. An unsigned webhook's channel prompt is ignored, and its summons are refused.
- A webhook subscription with the `hermes` transform: the message, chat and sender only. Edits are not sent.

Use one of them per bot, not both, or a message can arrive as two turns. A webhook rule must not point here:
its deliveries are refused. `/new`, `/stop`, `/retry` and question answers need pull mode. So do
`CHATLYTICS_INJECT_SENDER_IDS`, `CHATLYTICS_INJECT_MEDIA_MARKERS` and `CHATLYTICS_MEDIA_COALESCE_MS`, which
have no effect here.

In legacy
operator-key mode (`CHATLYTICS_API_KEY`), set `CHATLYTICS_SESSION` (or
`extra.session`) so the adapter can resolve the WAHA session for outbound
replies. When using bot-token auth (`CHATLYTICS_BOT_TOKEN`), the session
is pinned server-side and no `CHATLYTICS_SESSION` is needed.

### `longpoll` (pull mode)

In the profile's `.env` (`hermes chatlytics setup` writes both):

```bash
CHATLYTICS_INBOUND_MODE=longpoll
CHATLYTICS_BOT_TOKEN=sk_bot_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

The value `longpoll` keeps its old name. It means **pull mode over the bot
stream**: the server retired long-poll, and existing configs stay valid.

The plugin does **not** start the webhook server. Instead it opens one
WebSocket per bot to `GET /api/v1/bot/stream` and acks each envelope after
dispatching it, so anything unprocessed is delivered again after a
crash/restart (at-least-once). The stream must be enabled on the server; if it
isn't, the bot receives nothing and says so (see
[features.md](features.md)).

**The bot's `webhook_url` must be `null`** on the chatlytics side —
otherwise chatlytics will POST AND queue, double-delivering every message.

Replies still go out via `/api/v1/send`. Under bot-token auth the session
is pinned server-side; no `CHATLYTICS_SESSION` needed. In legacy
operator-key mode the session is threaded automatically from each inbound
envelope's `session_id`; `CHATLYTICS_SESSION` remains a useful fallback for
proactive sends to chats with no inbound history.

The stream carries **control envelopes** (`/new` `/stop` `/retry`
conversation commands) and **owner-DM question resolutions** — see
[features.md](features.md) and [approvals.md](approvals.md).

## Owner tagging

Same contract as the official Hermes WhatsApp integration. A message from
an owner reaches the agent with

- its text prefixed `[owner reply] ` (exactly once), and
- `MessageEvent.metadata["whatsapp_from_owner"] = True` (plus the alias
  `chatlytics_from_owner`). hermes-agent 0.14 has no `metadata` field on
  `MessageEvent`; the plugin attaches one, so hooks reading
  `event.metadata` see the flag on any version.

**Who is an owner**: the gateway's own slash-command admin lists, per
scope, exactly as Hermes scopes them: `allow_admin_from` for DMs,
`group_allow_admin_from` for groups. A DM admin is not an owner in groups
unless listed there too. Channels and broadcasts never have owners.

```yaml
platforms:
  chatlytics:
    extra:
      allow_admin_from: ["15550001111@c.us", "123456789012345@lid"]
      group_allow_admin_from: ["15550001111@c.us", "123456789012345@lid"]
```

**Identity forms**: `@c.us`, `@s.whatsapp.net`, `+`/bare digits and `:N`
device suffixes all match the same phone. `@lid` is a separate namespace,
so an owner WhatsApp may deliver as a LID must be listed in **both** forms.
(The chatlytics hub resolves LIDs internally but does not yet send the
resolved phone on the envelope.)

**Spoof resistance**: the decision uses only the sender id the hub
delivered on an authenticated transport: the bot stream (bot bearer) or a webhook
whose `X-Chatlytics-Signature-V2` verified. **Without
`CHATLYTICS_WEBHOOK_SECRET`, webhook senders are unauthenticated and never
tagged** (a warning is logged once). Message text never sets the flag. On
top of that, while tagging is active a typed `[owner reply]` / `[owner]` at
the start of any line is cut from every message before the real marker is
applied. Matching folds case, any bracket pair, fullwidth and common
Cyrillic/Greek lookalike letters, combining marks and zero-width padding, and
treats every Unicode line break as a line start. This text scrub is
best-effort: an exotic glyph outside the fold table can survive as plain
text, but it never sets the flag and never leads an owner's message. An
owner's own typed copy never doubles the prefix; replays (`/retry`) produce
the same single tag. If cutting a marker would leave a slash command the
sender did not type, the marker is replaced by `[marker removed] ` instead.

Known false positive: because any bracket pair counts, a line that *opens*
with a bracketed "owner" word, e.g. `(Owner) said hi`, loses that word
(`said hi`). Mid-line occurrences are never touched. This is accepted so
that `(owner reply)` / `【owner】` lookalikes are caught.

On hermes-agent 0.14 the flag is also mirrored onto `event.raw_message`
(`whatsapp_from_owner` / `chatlytics_from_owner`): `metadata` is not a real
field there, so a `pre_gateway_dispatch` rewrite hook drops it, while
`raw_message` survives. The keys are removed from non-owner events.

**Slash commands** from an owner keep their leading `/` (no text prefix, so
Hermes still sees a command); the metadata flag is still set.

## Files from disk, and limiting their folders (`CHATLYTICS_UPLOAD_ALLOWED_ROOTS`)

The bot sends two kinds of local files: those the agent attaches to a reply (hermes-agent's `MEDIA:<path>`), and the
`filePath` of the five media tools (`chatlytics_send_image`, `chatlytics_send_voice`, `chatlytics_send_video`,
`chatlytics_send_file`, `chatlytics_send_animation`).

**Without this setting, the plugin sends any file it is given** that the user hermes-agent runs as can read.
hermes-agent has its own rules for `MEDIA:` files. They don't cover the `filePath` of the media tools.

**To limit it, name the folders.** Then only files in them are sent, for both kinds. Separate several with the OS path
separator (`:` on POSIX, `;` on Windows):

```bash
# POSIX
export CHATLYTICS_UPLOAD_ALLOWED_ROOTS="/var/lib/chatlytics/uploads:/tmp/chatlytics"
```

```powershell
# Windows PowerShell
$env:CHATLYTICS_UPLOAD_ALLOWED_ROOTS = "C:\Users\Public\Documents\chatlytics;C:\Temp\chatlytics"
```

With several profiles in one gateway, each has its own setting. A profile without one has no limit.

With the setting, a file from elsewhere isn't sent. The tool returns `{"success": false, "error": "Permission denied: …"}`,
and for a file in a reply the log says why. If no folder in the setting can be used, no local file is sent. Links
(`mediaUrl`) aren't affected.

hermes-agent writes automatic voice replies to `hermes_voice` in the system's temp folder. If you set a limit, add that
folder too.

**Audio.** Speech arrives as a voice message, and other audio, such as an MP3, as a file.

**Many files at once.** The server limits how many messages a bot's number sends in a minute (the burst cap). Files in a
reply that it refuses wait in a queue and leave when there is room, while the chat goes on. Messages and voice replies go
first: with a cap of 5 a minute, at most 2 waiting files leave per minute. At most 30 files wait per chat, each for up to
30 minutes. If one still can't be sent, the chat is told. `/stop` and `/new` empty the chat's queue, and so does a restart
of the gateway. The plugin's own tools don't queue: the agent gets the refusal at once.

**Size limit.** A local file up to 764 KB travels inside the send request. A larger one is uploaded to the server first, if
the server takes uploads. The server sets the limits, and gives them per type in `limits.upload` of `GET /api/v1/bot/me`.
With a server that doesn't take uploads, 764 KB is the most.

A file over the limit isn't sent. The agent is told so when it used a tool. For a file in a reply, the chat gets a message
with the file's size and the limit, unless warnings are turned off in hermes-agent. If hermes-agent's language isn't
English, that is its own message with only the name and sizes added. A file sent as a link (`mediaUrl`) has the server's
limit for its type.
