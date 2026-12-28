# Troubleshooting

> Applies to plugin **v5.14.0**.

## First move: run the doctor

```bash
hermes chatlytics doctor
hermes -p <profile> chatlytics doctor   # another profile
```

It reads the token and settings of the profile, as the gateway does. If the plugin doesn't load, there is no
`hermes chatlytics`. Then run it with the Python that hermes-agent uses:

```bash
PYTHONPATH=~/.hermes/plugins/chatlytics/src <hermes python> -m chatlytics_hermes.doctor
```

`<hermes python>` is usually in the first line of the `hermes` program: `head -1 "$(command -v hermes)"`.

Six checks, `PASS`/`FAIL` per line, exits non-zero on any failure:

| Check | What it verifies |
|-------|------------------|
| `plugin-dir` | directory-plugin install present (`$HERMES_HOME/plugins/chatlytics/__init__.py`); warns if only a pip install is found (pip installs don't survive hermes updates) |
| `config` | auth token present (`CHATLYTICS_BOT_TOKEN` preferred; warns on legacy api_key shape) |
| `hermes-agent` | installed hermes-agent meets the plugin floor (no-downgrade guard) |
| `health` | base_url reachable — `GET /health` |
| `bot-me` | token valid — `GET /api/v1/bot/me` (prints the bot name) |
| `stream` | the bot stream is enabled on the server: a probe of `/api/v1/bot/stream` answers 426. A 404 fails, because the bot cannot receive. The probe doesn't use the token, so the line refers to `bot-me` when that failed |

A `WARN` line isn't a failure: `inbound` means the bot probably gets no messages (webhook mode without a
webhook address), `owner` means `allow_admin_from` isn't set, and
`code` means the gateway runs other code than the plugin folder has. An `INFO — groups` line says that you are the owner
in direct chats only.

### Did my update arrive?

The version doesn't prove it. hermes-agent can run a built copy of the plugin, under
`~/.hermes/installs/…/plugin-sources/`, which a `git pull` in the plugin folder doesn't change. And a running gateway keeps
the code it loaded until its process restarts, also after a plugin reload. The doctor compares the two:

```
PASS — code: the running gateway has the code of the plugin folder: 1a2b3c4d5e6f (v5.13.0) from /…/chatlytics_hermes
```

On `WARN — code`, do what the line says. The gateway log names the loaded code too, when the bot connects:

```
chatlytics: this gateway runs the plugin v5.13.0, code 1a2b3c4d5e6f from /…/chatlytics_hermes
```

Go by this line, not by `chatlytics plugin registered`: each `hermes` command loads the plugin and writes that one, with
its own code, into the same log.

The checksum covers the plugin's `.py` files, so the same commit has the same one on every machine. A gateway that runs
5.8.0 or older doesn't write it down. The doctor says so.

Second move: grep the gateway log for the stable load-failure prefix —
every partial load failure emits exactly one line:

```
CHATLYTICS PLUGIN FAILED TO LOAD: <reason + fix>
```

## Connection symptom → fix map

The adapter and the doctor both classify connect
failures through the same mapper (`diagnostics.map_connect_error`):

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| connect **timeout** | dead Tailscale-style IP in `CHATLYTICS_BASE_URL` (TCP half-connects, HTTP hangs) | use `https://node.chatlytics.ai`, or your own gateway's address if you host it yourself |
| **connection refused** | wrong host/port | fix `CHATLYTICS_BASE_URL` |
| **401** | bad/rotated token | rotate via the chatlytics admin; update `CHATLYTICS_BOT_TOKEN` |
| **502** | the proxy or tunnel in front of the gateway can't reach it | check the chatlytics service; on-prem, use the LAN base_url |

## Specific failures

### Every tool call returns `"adapter is not connected"` (but the bot receives messages)

Plugin **< 4.5.2** on hermes-agent 0.16+. The real
`hermes_cli.plugins.PluginContext` exposes neither `get_platform` nor a
`platforms` mapping — the only accessors older tool wrappers probed — so
every `chatlytics_*` tool failed even while the inbound loop was alive.
**Fix:** update to >= 4.5.2 (`hermes plugins update chatlytics`, then restart the
gateway). v4.5.2 adds a module-level
`_LIVE_ADAPTERS` registry that `connect()` populates and the tool wrapper
falls back to.

### `TypeError: chatlytics_health() got an unexpected keyword argument 'task_id'`

Plugin **4.5.2** exactly (and masked-latent before that). Hermes' tool
registry dispatches `entry.handler(args, **kwargs)` with host bookkeeping
kwargs (observed: `task_id`), which the wrapper forwarded raw into bare
handlers. **Fix:** update to >= 4.5.3 — the wrapper now inspects each
handler's signature once at bind time and drops any kwarg the handler
cannot accept (handlers declaring `**kwargs` opt in to everything). Robust
to any future host-injected key.

### Gateway boots with "2 platforms" instead of 3 / bot silent

The classic load-failure class. Run the doctor; grep for
`CHATLYTICS PLUGIN FAILED TO LOAD:`. Common causes: missing token (the
gateway still boots since v4.1.5 — data tools return a get-a-token prompt),
unreachable base_url, plugin dir missing after a botched update, or the
plugin was pip-installed and a hermes-agent update wiped the venv
(reinstall as a directory plugin — see [install.md](install.md)).

### `hermes chatlytics` says "is not a `hermes` command"

The plugin is installed but not switched on, for example because the installer's question about Python packages was
answered with no. Run `hermes plugins enable chatlytics`, then `hermes chatlytics setup`.

### The bot answers in direct chats but not in a group

Look in the gateway log for the group's messages:

- `will be REFUSED by the gateway's authorization`: hermes-agent doesn't know the sender in groups. For you, run
  `hermes chatlytics setup`. For others, see [Who may talk to the bot](install.md#who-may-talk-to-the-bot).
- `bot_unpaired`: chatlytics doesn't let the bot write in this chat. The line says how to change that.
- Nothing at all: chatlytics didn't send the message to the bot. Check there when the bot is triggered in that group.

### Messages refused as `Unauthorized user` / pairing prompts after enabling multiplexing

With `gateway.multiplex_profiles: true`, hermes reads gate variables such as
`GATEWAY_ALLOW_ALL_USERS` from each **profile's own `.env`** only. A value set
on the systemd unit (process env) no longer applies, so senders it used to
admit are refused and DMs get pairing codes (#5). Put the variable in the
profile's `.env`, list the sender in `allow_admin_from`, or approve the
pairing code. Since v4.8.2 an owner listed in `allow_admin_from` /
`group_allow_admin_from` is always admitted (authenticated bot stream, or a
signed webhook), and every refused message is logged at WARNING with
`will be REFUSED by the gateway's authorization: <reason>`.

### hermes-agent got DOWNGRADED after installing the plugin

A plain `pip install` of plugin v4.1.1 (pinned `hermes-agent==0.14.0`) once
dragged a production 0.15.1 down to 0.14.0. Since v4.8.1 the package no longer declares `hermes-agent` at all (#4), but `register()` still logs an ERROR (with the fix) whenever it detects a too-old hermes-agent. **Rule:** always `uv pip install --python <hermes tool python> --no-deps <path>` into an existing gateway venv, then run the doctor. To recover, reinstall the correct hermes-agent, then install the plugin with the same `--no-deps` command.

### Stale code keeps running after an update

Two known causes:

1. **The gateway was not restarted** after `hermes plugins update`: restart it
   for every profile using this plugins dir.
2. **A backup copy inside `plugins/`** — hermes shadow-loads ANY importable
   directory under `~/.hermes/plugins/` (and per-profile `plugins/` dirs).
   A `chatlytics.bak/` next to the real plugin gets loaded alongside it and
   serves stale code. Move backups to a sibling dir such as
   `~/.hermes/plugin-backups/`. See [install.md](install.md).

### Every message is delivered twice (pull mode)

The bot's `webhook_url` is still set on the chatlytics side, so the server
POSTs AND queues. Set the bot to queue-only (`webhook_url: null`) when using
`CHATLYTICS_INBOUND_MODE=longpoll`.

### `/new` `/stop` `/retry` typed in WhatsApp do nothing

- Plugin < 4.3.0 doesn't advertise `caps=control`, so the server withholds
  control envelopes entirely — update the plugin.
- Webhook inbound mode never receives control envelopes (they ride the
  bot stream) — switch to `CHATLYTICS_INBOUND_MODE=longpoll`.
- A chatlytics server older than v5.4 has no conversation-command floor.

### Approval/clarify questions fail with 409 `gateway_not_control_capable`

The server refuses `POST /api/v1/bot/questions` from gateways that didn't
advertise the `control` capability. The gateway must run pull mode
(`inbound_mode: longpoll`) on plugin >= 4.3.0 (the question flow itself needs >= 4.5.0).
See [approvals.md](approvals.md).

### Replies fail with 400 `"chatId and session are required"`

This only occurs in **legacy operator-key mode** (`CHATLYTICS_API_KEY`).
The outbound send couldn't resolve a WAHA session for the chat. In webhook
mode set `extra.session` (or `CHATLYTICS_SESSION`, deprecated v4.5.8); in
pull mode the session resolves automatically from each inbound
envelope — for proactive sends to chats with no inbound history, set the
fallback too. When using bot-token auth (`CHATLYTICS_BOT_TOKEN`) the
session is pinned server-side and this error should not occur.

### The webhook answers 400 `'senderId' is not a WhatsApp id`

Without `CHATLYTICS_WEBHOOK_SECRET`, `chatId` and `senderId` must be WhatsApp ids such as `15551234567@c.us`,
`123456789012345@lid` or `120363000000000000@g.us`. The host writes both into the system prompt, so anything else
is refused. Your own test posts need real-looking ids too. In the same way a `chatType` must be `dm`, `group`,
`channel`, `thread`, `newsletter` or `broadcast`, and a `mediaUrl` an http(s) address.

### A local file isn't sent: "Permission denied: Refusing upload outside CHATLYTICS_UPLOAD_ALLOWED_ROOTS"

That setting limits the folders files are sent from, and the file is in none of them. Add its folder, or remove the
setting to send from any folder. See [configuration.md](configuration.md). Up to 5.8.0, an unset
`CHATLYTICS_UPLOAD_ALLOWED_ROOTS` refused every local file ("Local file uploads are disabled").

### The bot receives nothing: `server has no stream route (HTTP 404)`

The bot stream is off on the chatlytics server (404), or the server is too old
(426). Enable the stream on the server. The bot retries every 60 s and recovers
by itself; no gateway restart is needed.

### `the WhatsApp connection of bot fp=… is DOWN`

The plugin reaches the chatlytics server, but the bot's own WhatsApp session is stopped, failed or waiting for a QR
code. Start or link it again in chatlytics; the gateway needs no restart. In pull mode the plugin asks the server
every 5 minutes, logs the error after two such answers in a row and then once an hour, and says when the connection
is up again. A paused session raises no error.

### `transport 'longpoll' is ignored` at startup

The server retired long-poll. Remove `CHATLYTICS_TRANSPORT` /
`extra.transport`. Leave `inbound_mode: longpoll` as it is: it means pull mode.

### `Chatlytics bot token is still held by another process`, or `already in use`

Two gateways on this machine receive with the same bot token. The server serves one of them, so the second waits and tries
again by itself. Just after a restart that is the old process, and it passes. If it stays, stop the other gateway, or give
each its own bot.

### `this hermes-agent has no … any more`

hermes-agent was updated and dropped something that the plugin uses. The bot goes on, without what the line names. Update
the plugin: `hermes plugins update chatlytics`, then restart the gateway.

### A line says `chat h:3f9a…` instead of a number

That is a hash of the chat's id, so that a log you share holds no phone numbers. To see which chat it is, set
`logging.level: DEBUG` in `config.yaml`, restart, and look for `h:3f9a… in the log is`.

### Stream reconnect messages during a chatlytics restart

Expected and self-healing: the bot reconnects with jittered backoff.
**Do not restart the gateway.**

### `hermes plugins validate` fails on "no core override"

Known, and on purpose (#64). It doesn't stop the plugin from loading.

`memory_strip.py` replaces seven hermes-agent functions, so that the owner's memory stays out of chats with other
people. Three kinds of model call never pass through the plugin's `llm_request` middleware: the summary when a turn
runs out of steps, MoA's models, and compaction. Six of the replacements cover those. The seventh,
`MemoryManager.add_provider`, only notes which memory tools exist. hermes-agent 0.23.1 and 1.0.8 have no hook that can
change those calls (`pre_auxiliary_call` only watches), and their validator has no way to declare an exception. DO NOT remove these replacements to make the check pass: the owner's
memory would reach those calls again. They can go once hermes-agent's middleware covers all three.

### WhatsApp-side errors

| Symptom | Cause | Fix |
|---------|-------|-----|
| `Bot cannot initiate conversations with this contact` | WhatsApp's 24h session window — the contact hasn't messaged first | The recipient must message you first. WhatsApp policy, not a plugin limit. |
| `Session is paused (operator_stopped)` | Someone ran `/kill` against the session | `/unkill` from the same WhatsApp account (TOTP or kill-password required). |
