# chatlytics-hermes

> **The most comprehensive WhatsApp integration for Hermes Agent.**

Production-grade messaging through the [Chatlytics](https://chatlytics.ai)
gateway -- text, all six media types (image, voice, video, document, animation,
sticker), reactions, groups, channels, contacts, polls, labels, presence,
profile. **25 Hermes tools, the full upstream `BasePlatformAdapter` contract,
end-to-end async.**

[![PyPI](https://img.shields.io/pypi/v/chatlytics-hermes.svg)](https://pypi.org/project/chatlytics-hermes/) [![Python](https://img.shields.io/pypi/pyversions/chatlytics-hermes.svg)](https://pypi.org/project/chatlytics-hermes/) [![License](https://img.shields.io/pypi/l/chatlytics-hermes.svg)](LICENSE)

A first-class platform plugin for [Hermes Agent](https://github.com/NousResearch/hermes-agent).
One install hands your agent a fully-stocked WhatsApp toolbox -- a
`BasePlatformAdapter` subclass implementing all required methods plus all six
media variants, 25 Hermes tools auto-registered through `ctx.register_tool()`,
a self-reconnecting inbound bot stream (or an aiohttp webhook server living
*inside* `connect()`), native exec-approval / clarify routing to the bot
owner's DM, and a cron-delivery hook for scheduled sends.

## Status

**Stable v5.16.1.** Requires `hermes-agent>=0.14` (tested on 0.14.0, 0.23.1, 1.0.8 and 1.1.1) and Python 3.10+.

Releases ship from this GitHub repo via the Hermes **directory-plugin**
channel (see [Install](#install)). PyPI hosts the 3.x line only.

## Documentation

| Page | Contents |
|------|----------|
| [docs/install.md](docs/install.md) | Directory-plugin install (the durable channel), per-profile installs, updating, the no-downgrade rule, the `.bak`-shadow-load gotcha |
| [docs/configuration.md](docs/configuration.md) | Every env var / `extra` config key, auth precedence, inbound modes, progress-bubble knobs, upload allowlist |
| [docs/features.md](docs/features.md) | Inbound bot stream, control envelopes (`/new` `/stop` `/retry`), per-channel prompts, progress-bubble edit-in-place |
| [docs/approvals.md](docs/approvals.md) | Owner-DM exec approvals + clarify questions (`send_exec_approval`, `send_clarify`, `ask_approval`, `ask_clarify`) |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Doctor CLI, "adapter is not connected", `task_id` TypeError, silent-bot diagnosis, symptom → fix table |

## Why chatlytics-hermes?

- **Full surface, not a stub** -- every Chatlytics REST action exposed as a
  Hermes tool. 25 tools covering send (text + 6 media), read, search,
  entity resolution, directory, sessions, presence, profile, actions
  enumeration, health, dispatch.
- **Survives the host** -- installs as a Hermes *directory plugin* under
  `$HERMES_HOME/plugins/`, so a hermes-agent update (`setup-hermes.sh`'s
  `rm -rf venv`) cannot wipe it. A no-downgrade guard at `register()` time
  catches venvs where a careless install dragged hermes-agent backwards.
- **Survives the network** -- the inbound bot stream reconnects through
  chatlytics restarts with a bounded jittered backoff ladder (1s → 30s cap,
  never gives up). Gateways auto-recover; no manual restart needed.
- **Conversation-command native** -- WhatsApp users can type `/new`, `/stop`,
  `/retry`; the chatlytics server turns them into `control` envelopes the
  plugin executes against the live Hermes runner (reset conversation, cancel
  the in-flight turn, replay the last message).
- **Fail-closed approvals** -- dangerous-command approvals and clarify
  questions route to the bot owner's WhatsApp DM; an unanswered approval
  times out to DENY.
- **Production-grade safety** -- optional `CHATLYTICS_UPLOAD_ALLOWED_ROOTS`
  limit on the folders files are sent from, strict JID validation at the schema
  layer, machine-readable `_error` sentinels on every failure mode, token
  fingerprints (never plaintext) in logs.
- **Async-native** -- `httpx` for all outbound calls, inbound on the same
  event loop as outbound (no leaked threads), `_keep_typing` 30s heartbeat,
  retry-with-backoff baked into the gateway client.

## Install

**Recommended: directory plugin** (survives hermes-agent updates):

1. Create a bot at https://app.chatlytics.ai → Bots → Create Bot (or `chatlytics bots create`) and copy its token. It is
   shown only once.
2. Install the plugin. The installer asks for the token and saves it in the profile's `.env`:

   ```bash
   hermes plugins install omernesh/chatlytics-hermes --enable
   ```

   It asks one more thing. The security scan lists what it found in the plugin's files, says "BLOCKED", and then asks
   `Install anyway? [y/N]`. Enter means no, and then nothing is installed.

   If the security scan stops with "BLOCKED" and asks nothing, add `--force`: hermes-agent before 1.0.8 can fail to ask.

   hermes-agent before 1.0.8 may also ask whether it may prepare Python packages. After a no, the plugin stays switched off
   until you run `hermes plugins enable chatlytics`.

3. Set it up. This asks for your number, checks the connection and offers to restart the gateway:

   ```bash
   hermes chatlytics setup
   ```

Now write to the bot in WhatsApp. If you get a pairing code instead of an answer, run the setup again and enter it.
Other people who write to the bot get such a code too, and in a group it doesn't answer them until you let them in: see
[Who may talk to the bot](docs/install.md#who-may-talk-to-the-bot).

The setup also sets `CHATLYTICS_INBOUND_MODE=longpoll`: without it a new bot gets no messages.

`--ref <40-char-commit-sha>` pins an exact commit; a pinned
plugin is not moved by `update`. An explicit `owner/repo` install bypasses the
Hermes catalog and is flagged unreviewed; the installer runs a security scan
and asks consent for the dependencies and capabilities the plugin declares.

Update:

```bash
hermes plugins check-updates          # read-only
hermes plugins update chatlytics
hermes plugins update --yes          # no terminal (scripts, cron): --yes applies to the nameless update
```

Then always restart the gateway, whatever hermes-agent says about reloaded plugins: `hermes gateway restart`.
If the security scan stops without asking, add `--force` here too.

Remove it: see [Removing the plugin](docs/install.md#7-removing-the-plugin).

Full instructions — including per-profile installs, updating with
`hermes plugins update` / `check-updates`, `--ref` pinning, the `--python ... --no-deps` rule for pip installs into an existing
gateway venv, and the **never-leave-`.bak`-dirs-inside-`plugins/`** gotcha —
live in [docs/install.md](docs/install.md).

### ⚠️ Install rule: ALWAYS `--no-deps` (pip installs into an EXISTING gateway venv)

`hermes-agent` is the host this plugin runs inside, so since v4.8.1 it is **not
a declared dependency** of the package at all (issue #4): no resolver can act
on it. A plain `pip install` of older releases once **silently downgraded a
production hermes-agent 0.15.1 -> 0.14.0** (v4.1.1 pinned
`hermes-agent==0.14.0`) and on 2026-10-09 a non-isolated install broke
`hermes update` on a production host. The remaining dependencies are lower-bound only, but
`--no-deps` is still the rule: the host already provides httpx and aiohttp, and the only thing that should ever change in that env is this
package. Target the hermes tool's own interpreter explicitly:

```bash
uv pip install --python <hermes tool python> --no-deps /path/to/chatlytics-hermes
<hermes tool python> -m chatlytics_hermes.doctor  # verify nothing broke
```

(`<hermes tool python>` is the venv python the gateway runs on, e.g.
`~/.hermes/tools/<runtime>/bin/python`. Without `--python`, uv installs into
whatever env it happens to find.)

The plugin also self-defends: `register()` compares the installed
hermes-agent against its floor (`>=0.14`) at load time and logs an ERROR
(with the fix) when the environment is too old or has been downgraded; it
never blocks an otherwise-working load.

## What the plugin sends, and where

It talks to one server: Chatlytics, at `CHATLYTICS_BASE_URL` (default `https://node.chatlytics.ai`). It sends the bot's
token, the bot's answers, files and reactions with the id of their chat, "typing", approval questions, and what the
agent asks through the `chatlytics_*` tools. If the agent sends a link to a file, the server gets the link. The plugin has
no usage statistics and no other address. Your model provider gets what hermes-agent sends it, as with every platform.

## Self-check (doctor)

When the bot goes silent — classic symptom: the gateway boots with
"2 platforms" instead of 3 — run the doctor:

```bash
hermes chatlytics doctor
hermes -p <profile> chatlytics doctor   # another profile
```

No such command? Then the plugin didn't load: see [docs/troubleshooting.md](docs/troubleshooting.md).

It prints `PASS`/`FAIL` per check and exits non-zero on any failure. `WARN` lines name a setting to look at:

| Check         | What it verifies                                                              |
| ------------- | ----------------------------------------------------------------------------- |
| `plugin-dir`  | directory-plugin install present (`$HERMES_HOME/plugins/chatlytics/__init__.py`) |
| `config`      | auth token present (`CHATLYTICS_BOT_TOKEN`, legacy `CHATLYTICS_API_KEY`)       |
| `hermes-agent`| installed hermes-agent meets the plugin floor (no-downgrade guard)             |
| `health`      | base_url reachable — `GET /health`                                             |
| `bot-me`      | token valid — `GET /api/v1/bot/me` (prints the bot name)                       |
| `stream`      | the bot stream is enabled on the server (probe of `/api/v1/bot/stream`)        |

Every partial load failure also emits one ERROR line prefixed
`CHATLYTICS PLUGIN FAILED TO LOAD:` — a stable grep target in the gateway
log. Symptom → fix mappings (timeout / refused / 401 / 502) are in
[docs/troubleshooting.md](docs/troubleshooting.md).

## Configuration

The only required setting is an auth token. Set `CHATLYTICS_BOT_TOKEN`
(your `sk_bot_...` per-bot bearer — **preferred**) and every other variable
has a sane default. The legacy operator `CHATLYTICS_API_KEY` still works as
a fallback, but is deprecated.

Resolution precedence (highest first): env `CHATLYTICS_BOT_TOKEN` →
config `extra.bot_token` → env `CHATLYTICS_API_KEY` → `extra.api_key`.

Quick reference (full table + per-profile YAML examples in
[docs/configuration.md](docs/configuration.md)):

| Variable | Required | Description |
| -------- | -------- | ----------- |
| `CHATLYTICS_BOT_TOKEN` | yes\* | Per-bot bearer (`sk_bot_...`). **Preferred auth.** |
| `CHATLYTICS_API_KEY` | yes\* | Legacy operator bearer. Deprecated fallback. |
| `CHATLYTICS_BASE_URL` | no | Gateway base URL. Default `https://node.chatlytics.ai`. Change it only if you host the gateway yourself. |
| `CHATLYTICS_INBOUND_MODE` | no | `webhook` (default) or `longpoll` (pull mode over the bot stream — use behind NAT; the value keeps its old name). |
| `CHATLYTICS_SESSION` | no | **Deprecated (v4.5.8).** Legacy webhook mode only; no-op when `CHATLYTICS_BOT_TOKEN` is set. |
| `CHATLYTICS_EXTRA_BOT_TOKENS` | no | **v4.6.0.** Additional `sk_bot_...` bearers this one platform instance also serves, comma-separated (config: `extra.extra_bot_tokens`, a YAML list). Requires pull mode (`longpoll` inbound mode). |
| `CHATLYTICS_STATUS_EDIT_IN_PLACE` | no | Progress-bubble edit-in-place (default `true`). |
| `CHATLYTICS_UPLOAD_ALLOWED_ROOTS` | no | Folders local files may be sent from. Unset: any folder. |
| `CHATLYTICS_OWNER_TAGGING` | no | Owner tagging (default on when `allow_admin_from` / `group_allow_admin_from` is set); `false` disables. |

\* One of `CHATLYTICS_BOT_TOKEN` / `CHATLYTICS_API_KEY`. Since v4.1.5 a
token-less gateway still boots (degraded): data tools return a
get-a-token prompt instead of failing the whole platform load.
`CHATLYTICS_SESSION` is deprecated as of v4.5.8.

### Serving several bots from one agent (v4.6.0)

One Hermes agent can consume several chatlytics bots at once — same process,
same memory, same identity — replying on whichever connection each message
arrived on:

```yaml
platforms:
  chatlytics:
    extra:
      bot_token: sk_bot_...        # primary
      extra_bot_tokens:            # each gets its own bot stream
        - sk_bot_...               # e.g. a proxy bot on another account
      inbound_mode: longpoll       # required for extra bots
```

Each bot keeps its own bearer, cursor, and backoff, so one bot's outage
cannot silence another. Replies are routed by the bot the message came in
on — chatlytics pins the WhatsApp session from the bearer, so this is what
keeps a reply from egressing on the wrong account.

> ⚠️ **Do not try to add a second `platforms:` entry instead.** Hermes keys
> `platforms` by platform identity, and `GatewayConfig.from_dict` discards
> keys it cannot resolve inside a bare `except ValueError: pass`. A
> `chatlytics-proxy:` key produces no error, no warning, and no second
> connection — it silently disappears.

## Feature highlights (v4.2 → v4.5)

See [docs/features.md](docs/features.md) for the full behavior contracts.

- **Inbound bot stream (v5.0.0)** — pull mode holds one WebSocket per bot and
  reconnects by itself with jittered backoff. If the server has no stream route,
  the bot is `stopped`, one ERROR says so, and it retries every 60 s.
- **Control envelopes (v4.3.0)** — every stream connection advertises the
  `control` capability; the server then delivers `/new` `/stop` `/retry` typed by
  WhatsApp users as `kind:"control"` envelopes (`new_conversation`, `stop`,
  `retry_last`). Unknown kinds/actions are warn-once ignored, never
  dispatched as message text.
- **Progress-bubble edit-in-place (v4.4.0)** — agent turns slower than 8s
  (configurable) send ONE "⏳ working…" bubble flagged `progress: true`, then
  the final reply carries `edit_message_id` so the server edits the bubble
  in place instead of stacking a second message. Default ON; flag off for
  byte-identical v4.3.0 behavior.
- **Owner-DM approvals + clarify (v4.5.0)** — `send_exec_approval` /
  `send_clarify` POST to `/api/v1/bot/questions`; the owner replies
  `/approve <id>` / `/deny <id>` / `/answer <id> <text>` in their DM and the
  resolution rides back as a `question_resolved` control envelope. Unresolved
  approvals time out to DENY (fail-closed). Awaitable `ask_approval` /
  `ask_clarify` primitives are exposed for tooling.
  See [docs/approvals.md](docs/approvals.md).
- **Per-channel prompts (v4.5.0)** — inbound envelopes (stream AND webhook)
  may carry an additive `channel_prompt` field, applied per-turn via
  `MessageEvent.channel_prompt` (never persisted to transcript); falls back
  to the local `channel_prompts` config map.
- **Owner tagging (#3)**: messages from the gateway's own admins
  (`allow_admin_from` in DMs, `group_allow_admin_from` in groups) reach the
  agent prefixed `[owner reply] ` with `metadata["whatsapp_from_owner"]`, the
  same contract as the official Hermes WhatsApp integration. Decided in code
  from the hub-delivered sender id (never the text); typed lookalike markers
  are stripped from everyone. See
  [docs/configuration.md](docs/configuration.md#owner-tagging).
- **Summoned from the owner's own number (v5.2.0)**: an envelope with
  `trigger_source: "from_me"` adds one line to that turn's `channel_prompt` with
  the chat, the session and who reads the reply. It is not added to the message
  text or `metadata`, and it is not stored in the transcript.
- **The owner's memory stays out of a summoned turn (v5.3.0)**: the reply reaches
  the other people in that chat, so the memory fences and the memory blocks of the
  system prompt are removed from that turn's requests. Memory tools stay available:
  the model can look something up when the owner's message asks for it. Summons are
  refused, with an ERROR in the log, on a hermes-agent without `llm_request`
  middleware, after that middleware is unloaded, or with a memory format this plugin
  does not recognise. Verified on hermes-agent 0.22.5 and 0.23.1. Other chats: see the
  chatlytics#952 bullet below.
- **A summoned turn reads only its own chat, and starts clean (chatlytics#956)**: see
  [docs/summoned-turns.md](docs/summoned-turns.md). Enforced in code on the tool call and
  on its result, against the values in the envelope. Refused reads are logged as
  `chatlytics#956: summon read refused tool=... reason=... scope=... turn=...`. Summons
  are refused on a host that can't run the hooks.
- **Full read access only in the owner's own DM with the bot (chatlytics#956)**: every other
  Chatlytics turn reads only its chat on the bot's own session, and keeps its session, history
  and sends. The owner is `allow_admin_from`, so a bot without one is limited on every
  turn, and an owner reached under both `@c.us` and `@lid` must list both. See
  [The chat read scope](docs/summoned-turns.md#the-chat-read-scope).
- **The owner's memory stays only in the owner's own DM with the bot (chatlytics#952)**:
  every other chat on the bot's own number, groups included, is answered to someone else,
  so its requests lose the memory fences, the memory blocks and stored text in `memory`
  tool results, as a summoned turn does. The owner check is the read scope's
  (`allow_admin_from`), so a bot without one strips every chat, the owner's DM too. The
  owner can opt a bot in: an authenticated envelope (bot bearer or signed webhook) with
  `dispatch.owner_memory_sharing` exactly `true` keeps the memory. Anything else (missing,
  `false`, a string, a number, or the field anywhere outside `dispatch`) strips. The opt-in
  also covers a summon from a number on `allow_admin_from`; a summon from any other number
  stays stripped. With no `allow_admin_from` the flag is ignored everywhere. `/retry` takes the
  flag from the retry, never from the remembered message. On a stripped turn the results of a
  memory provider's own tools (`retaindb_search`, `brv_query`, ...) are withheld too. A turn that
  must be stripped is refused, with an ERROR naming chatlytics#952, on a host that can't
  strip memory or when its prompt lost its read limit line. MoA's reference and
  aggregator calls get the same stripped prompt, and a compaction summary of such a chat leaves out a
  memory provider's notes and stored text from memory tool results. So does one made by
  `/compress` or from an app, in the owner's own DM too: nothing there says whose chat it is. Not covered: a summary written
  before this version, and a context engine plugin that replaces hermes-agent's own compressor.
  A turn without memory that runs out of steps replies with a fixed sentence instead of the host's
  summary, which skips it too.
- **Tools work everywhere (v4.5.2/v4.5.3)** — a module-level live-adapter
  registry fixed "adapter is not connected" on hermes 0.16 pull-mode
  gateways, and host-injected kwargs (e.g. `task_id`) are now filtered to
  each handler's signature. If you see either symptom, you are on an older
  plugin — update. See [docs/troubleshooting.md](docs/troubleshooting.md).

## Usage

Once installed and enabled, `chatlytics` is auto-registered as a Hermes
platform plugin. Start the gateway as usual:

```bash
hermes gateway restart   # as a service; without one: hermes gateway run
```

Send a text message from an agent toolset:

```python
result = await ctx.tools.chatlytics_send(
    chatId="120363100000000000@g.us",
    text="Hello from Hermes",
)
# -> {"success": True, "messageId": "..."}
```

## Tool catalog

25 tools are registered under the `chatlytics` toolset, grouped by
function. Full JSON schemas live in
[`src/chatlytics_hermes/tools.py`](src/chatlytics_hermes/tools.py).

**Looking up a contact, group or channel by name or phone? Use
`chatlytics_resolve_entity` first** (see Directory / search below) — it
returns ranked candidates with a confidence score and only ever names a
single winner when the match is unambiguous, so the agent asks the user
instead of guessing when it isn't sure.

### Messaging (11)

`chatlytics_send`, `chatlytics_reply`, `chatlytics_react`, `chatlytics_edit`,
`chatlytics_forward_message`, `chatlytics_unsend`, `chatlytics_pin`,
`chatlytics_unpin`, `chatlytics_read`, `chatlytics_delete`, `chatlytics_poll`.

### Media (5)

`chatlytics_send_image`, `chatlytics_send_voice`, `chatlytics_send_video`,
`chatlytics_send_file`, `chatlytics_send_animation`. Each accepts either a
remote `mediaUrl` or a local `filePath`; local files are sent inside the
request itself. `CHATLYTICS_UPLOAD_ALLOWED_ROOTS` can limit the folders
they may come from.

### Directory / search (4)

`chatlytics_resolve_entity`, `chatlytics_directory`, `chatlytics_search`,
`chatlytics_actions`.

`chatlytics_resolve_entity` is the preferred way to find a single contact,
group, or channel by fuzzy name or phone number before sending -- it wraps
the gateway's `resolveTarget` action and returns ranked candidates plus a
`message` field with a decisive natural-language verdict: "Best match: …"
only when the server is confident about one candidate, otherwise "NO
single match -- ask the user which one they mean:" followed by the ranked
list. Use `chatlytics_directory`'s `search` param instead when you want to
browse several candidates rather than resolve to one.

`chatlytics_actions` is read-only -- it issues a **GET** against the
gateway's action catalog and returns the list of dispatchable actions
with their schemas. Use it when an agent needs to discover what actions
are available before invoking one.

### Sessions / health (3)

`chatlytics_health`, `chatlytics_login`, `chatlytics_dispatch`.
`chatlytics_dispatch` is the **POST** counterpart to `chatlytics_actions`
-- it invokes a generic gateway action by name with arbitrary payload.
Use the actions tool to discover, the dispatch tool to invoke.

Every tool returns `{"success": bool, ...}`. On non-2xx responses or
transport errors the result is `{"success": False, "error": "...", ...}`
with the original status code and parsed body preserved. `chatId`-bearing
tools enforce strict JID validation (`@c.us` / `@g.us` / `@lid` /
`@newsletter`) — resolve names/phones via `chatlytics_search` first.

## Migration notes

- **3.x → 4.x:** `CHATLYTICS_BOT_TOKEN` becomes the preferred auth;
  `CHATLYTICS_API_KEY` keeps working as a deprecated fallback. Full
  5-step checklist in [CHANGELOG.md](CHANGELOG.md) `## [4.0.0]`.
- **2.x → 3.x:** `chatlytics_get_chat_info` return shape, strict JID regex on
  `chatId` schemas, and the adapter-level `send_*_file` → `send_*(resource=...)`
  collapse. See [CHANGELOG.md](CHANGELOG.md) `## [3.0.0]`.

## Development

```bash
git clone https://github.com/omernesh/chatlytics-hermes.git
cd chatlytics-hermes
pip install "hermes-agent @ git+https://github.com/NousResearch/hermes-agent.git@v2026.5.16"
pip install -e ".[dev]"
pytest tests/
bash scripts/smoke.sh   # dockerized clean-room verification
```

`scripts/smoke.sh` runs the package against a fresh `python:3.13-slim`
container -- it installs hermes-agent + this plugin in a clean Python
environment, asserts the `chatlytics` entry point is discoverable, then runs
the full test suite. Use this to validate a release before tagging. Pass
`--cached` to cache the `hermes-agent` wheel between runs at `.smoke-cache/`,
or `--fast` for host-venv pytest only. `scripts/test.sh` runs the suite
without any `pip install` (pytest `pythonpath=src`), so it can never
downgrade a host venv.

## Architecture notes

A few intentional design decisions, surfaced here so they don't surprise
contributors:

- **Inbound transport lives inside `connect()`.** In webhook mode the aiohttp
  server starts when `adapter.connect()` is called and stops on
  `disconnect()`; in pull mode `connect()` spawns the stream task instead.
  Either way inbound handling runs on the same event loop as outbound sends —
  deterministic ordering, no cross-thread state, no leaked threads on plugin
  reload.
- **Outbound transport is `httpx.AsyncClient`** with a 30 s default timeout
  The client is created at `connect()` and torn down at
  `disconnect()`.
- **Tool handlers resolve the adapter at call time**, through
  `ctx.get_platform` / `ctx.platforms` when the host exposes them, falling
  back to the module-level `_LIVE_ADAPTERS` registry that `connect()`
  populates (v4.5.2 — real hermes 0.16 `PluginContext`s expose neither
  accessor). Host-injected dispatch kwargs are filtered to each handler's
  signature at bind time (v4.5.3).
- **`_keep_typing` matches the upstream coroutine signature**
  `(self, chat_id, interval=30.0, metadata=None, stop_event=None)`; the
  in-plugin async-cm ergonomics live in `_typing_scope(chat_id)`. The same
  `stop_event` anchors the progress-bubble timer (v4.4.0), so the bubble
  machinery adds no new per-turn task lifecycle.
- **Local media files are read off the event loop** (`asyncio.to_thread`),
  so concurrent media-tool calls don't stall the loop on multi-MB reads.
- **Token discipline (INV-02):** token plaintext never appears in logs; the
  adapter logs an 8-char SHA-256 fingerprint matching the chatlytics-side
  `tokenFingerprint` shape.

## Known issues

- **`filename` for URL-path documents may not be honored by the gateway.**
  `chatlytics_send_file` accepts a `filename` parameter that the
  Chatlytics gateway is expected to surface as the saved filename on the
  recipient end. For local-path uploads the filename is set when the
  bytes are POSTed to the gateway's upload endpoint, so it always takes
  effect. For URL-path documents (where the plugin only forwards a
  `mediaUrl`), it is not yet confirmed that the gateway re-sets the
  filename downstream. If you rely on filename control, prefer the
  local-path mode.
- **A pending progress bubble before a media reply is left behind** as an
  acceptable residual — media sends do not participate in edit-in-place.

## License

MIT. See [LICENSE](LICENSE).
