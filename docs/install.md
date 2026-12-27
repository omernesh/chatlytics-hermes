# Installing chatlytics-hermes

> Applies to plugin **v5.15.0**. Requires `hermes-agent>=0.14`
> (tested on 0.14.0, 0.23.1, 1.0.8 and 1.1.1) and Python 3.10+.

There are two install channels. **Use the directory plugin** unless you have
a specific reason not to:

| Channel | Survives a hermes-agent update? | How |
|---------|--------------------------------|-----|
| **Directory plugin** (recommended) | **YES** — lives under `$HERMES_HOME/plugins/`, not the venv | `hermes plugins install omernesh/chatlytics-hermes` |
| pip entry-point | NO — `setup-hermes.sh` runs `rm -rf venv`, wiping `site-packages` | `uv pip install --python <py> --no-deps ...` |

## 1. Directory-plugin install (recommended)

```bash
hermes plugins install omernesh/chatlytics-hermes --enable   # clones the repo → $HERMES_HOME/plugins/chatlytics/
```

The installer asks for the bot token (see [section 2](#2-configure)).

General plugins are **disabled by default**: nothing loads until the name is in
`plugins.enabled`. `--enable` adds it in one step; without it the installer asks, and
`hermes plugins enable chatlytics` does it later.

What the installer does, per the Hermes plugin docs:

- An explicit `owner/repo` install bypasses the Hermes plugin catalog, so it
  is flagged **unreviewed**. A catalog entry is not a code audit either.
- A static security scan runs on every install and update, before the plugin
  is activated: `safe` installs, `caution` asks `Install anyway? [y/N]`
  (`--force` skips the question), `dangerous` is blocked. hermes-agent before 1.0.8 can fail to show its
  findings. It then stops with "BLOCKED" and asks nothing: run the same command with `--force`.
- Consent: this plugin declares tools, hooks and Python dependencies in
  `plugin.yaml` (manifest v2: `provides_tools`, `provides_hooks`,
  `provides_middleware`, `python_dependencies`). hermes-agent 1.0.8 and later bring both packages, so they
  don't ask about them. On an older one dependency consent still applies with `--enable`;
  a declined or non-interactive dependency install can leave the plugin
  installed but disabled, and then `hermes chatlytics` doesn't exist: run
  `hermes plugins enable chatlytics`. Capability grants are never made non-interactively.
  `hermes plugins capabilities chatlytics` shows declared vs. granted.
- Non-interactive installs (provisioning scripts) on an older hermes-agent: pass `--yes-deps` to consent to the Python
  dependencies up front, otherwise they are declined and the plugin stays disabled. (The Hermes
  plugin user-guide pages do not describe `--yes-deps`; check `hermes plugins install --help` on
  your host.)
- `requires_hermes: ">=0.14"` is checked at install time.

### Pinning a commit (`--ref`)

```bash
hermes plugins install omernesh/chatlytics-hermes --ref <40-char-commit-sha>
```

The ref must be a full 40-character commit SHA (tags, branches and short SHAs
are rejected). A pinned plugin is **not moved by `hermes plugins update`**; to
re-pin: `hermes plugins install omernesh/chatlytics-hermes --force --ref
<new-sha>`.

`--force` without `--ref` keeps the pin: it says "Replacement installed" and puts the same commit back. To follow the
latest version again, remove the plugin and install it. Its settings stay:

```bash
hermes plugins remove chatlytics
```

```bash
hermes plugins install omernesh/chatlytics-hermes --enable
```

How it works: the repo root carries an `__init__.py` shim that Hermes imports
as `hermes_plugins.chatlytics`. The shim prepends the bundled `src/` to
`sys.path` (at position 0, so the bundled copy wins over any stale pip
install) and re-exports `register` + `__version__` from the
`chatlytics_hermes` package. No pip install is required — the runtime
dependencies (`httpx`, `aiohttp`) are already
satisfied by a standard hermes-agent install; verify with the doctor (step 3).

### Per-profile gateways

Each per-profile Hermes gateway has its **own** `$HERMES_HOME/plugins/`
directory. Install and enable the plugin once per profile. The
`plugins.enabled` config gates entry-point and directory plugins uniformly.

hermes-agent 1.x runs all profiles in one gateway by default, so one restart is enough. Two versions before 5.10.0
can't be on in two profiles at once: installing or updating then fails with "Two workspace members are both named
`chatlytics-hermes`", and after a remove and install the plugin stays off. If you go back to such a version, use the same
one in every profile. If you see that error, run `hermes -p <profile> plugins disable chatlytics` for the other profiles,
install or update everywhere, and enable it again.

### ⚠️ CRITICAL: never leave backup copies inside a `plugins/` dir

hermes-agent **shadow-loads ANY importable directory** under
`~/.hermes/plugins/` (and per-profile `plugins/` dirs). A
`chatlytics.pre-upgrade.bak/` copy sitting next to the real plugin gets
loaded **alongside** it and can serve stale code while you think you've
deployed a fix. Put backups in a **sibling** directory instead:

```bash
mkdir -p ~/.hermes/plugin-backups
cp -r ~/.hermes/plugins/chatlytics ~/.hermes/plugin-backups/chatlytics.$(date +%F)
```

## 2. Configure

```bash
hermes chatlytics setup
```

It asks for what is missing and changes nothing that is already set:

1. **The bot token**, saved in the profile's `.env`. The installer may have asked for it already. If the server refuses
   the token, the setup asks for another one.
2. **How messages arrive.** It sets `CHATLYTICS_INBOUND_MODE=longpoll`, unless a mode is set or the bot has a
   webhook address. If the bot already had conversations in this profile, it asks first: answer no if it still
   receives messages. The default, `webhook`, only works with an address that chatlytics can reach: without one the
   bot gets no messages (see [section 6](#6-inbound-transport-choice)).
3. **Your number** with country code, saved in `config.yaml` after you confirm it: as `allow_admin_from` for direct
   chats and as `group_allow_admin_from` for groups. WhatsApp can deliver you under a second id (`@lid`). Then the bot
   sends you a pairing code. Run the setup again and enter it: that makes the id yours. If you already approved the code
   with `hermes pairing approve`, the setup shows that id and you choose it there. If you are set for direct chats only,
   as before 5.13.0, it asks whether to add you for groups.

At the end it checks the connection and, if something changed, offers to restart the gateway.

To do it by hand, put this in the profile's `.env`. An `export` in a shell doesn't reach a gateway that runs as a
service:

```bash
CHATLYTICS_BOT_TOKEN=sk_bot_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
CHATLYTICS_INBOUND_MODE=longpoll
```

Get a token in the Web UI (https://app.chatlytics.ai → Bots → Create Bot — the
token is shown exactly **once**) or via `chatlytics bots create`. Don't put it in a systemd unit. The
gateway URL defaults to `https://node.chatlytics.ai`; set
`CHATLYTICS_BASE_URL` only if you host the gateway yourself (see
[configuration.md](configuration.md)).

### Who may talk to the bot

Chatlytics decides who gets through to the bot. After that, hermes-agent answers only people it knows. Anyone else who writes to the bot in a
direct message gets a pairing code from its number, and the agent doesn't see the message. In a group the bot doesn't
answer them at all, and only the gateway log says so.

- **You.** List yourself in `allow_admin_from`, and for groups in `group_allow_admin_from`. You are then let in without a code, and only your own chat with
  the bot has full reading and your memory. WhatsApp can deliver you as a phone number (`@c.us`) or as an `@lid`
  id, so list both. If you get a code yourself, enter it in `hermes chatlytics setup`. `hermes pairing approve` would
  let you in too, but not as the owner. The gateway log also names the missing id: `Unauthorized user: <id>`.
- **Someone else.** `hermes pairing approve chatlytics <code>` lets one person in, in direct chats and in groups. Only a
  direct message to the bot gets a code.
- **Everyone in one group.** List the group's id in `group_allowed_chats`. It ends in `@g.us`. hermes-agent 0.14 doesn't
  have this setting.
- **Everyone that Chatlytics lets through.** `CHATLYTICS_ANSWER_EVERYONE=true` in `.env`, or yes to the question in
  `hermes chatlytics setup`. You then decide only in Chatlytics who may talk to the bot. Everyone it lets through can use the agent and its
  tools. It counts only for Chatlytics; `GATEWAY_ALLOW_ALL_USERS=true` does the same for every platform of this profile.
- **No codes to strangers.** `unauthorized_dm_behavior: ignore` leaves their messages unanswered.

```yaml
platforms:
  chatlytics:
    extra:
      allow_admin_from: ["15550001111@c.us", "123456789012345@lid"]
      group_allow_admin_from: ["15550001111@c.us", "123456789012345@lid"]
      # group_allowed_chats: ["120363000000000001@g.us"]
      # unauthorized_dm_behavior: ignore
```

### Start the gateway

```bash
hermes gateway restart
```

Without a service, for example in a container, this runs the gateway in the terminal, as `hermes gateway run` does.

On success `agent.log` shows `chatlytics platform registered, authenticated as
<bot name>`. A gateway with no token still boots (degraded, since v4.1.5):
the platform registers and data tools return a get-a-token prompt instead of
failing the whole load.

## 3. Verify (doctor)

```bash
hermes chatlytics doctor
hermes -p <profile> chatlytics doctor   # another profile
```

Six checks, `PASS`/`FAIL` per line, non-zero exit on any failure:
plugin-dir, config (token present), hermes-agent floor, `GET /health`,
`GET /api/v1/bot/me` (prints the bot name), bot stream enabled (a probe of
`/api/v1/bot/stream`). FAIL lines carry symptom → fix hints, and WARN lines name a
setting to look at. If `hermes chatlytics` doesn't exist, the plugin didn't load: see
[troubleshooting.md](troubleshooting.md).

## 4. Updating the plugin

```bash
hermes plugins check-updates              # read-only: reports what is behind, changes nothing
hermes plugins update chatlytics          # pull latest; local edits are autostashed and re-applied
hermes plugins update                     # list every updatable plugin, then "Update all N? [Y/n]"
hermes plugins update --yes               # skip the question (scripts, cron; required without a TTY)
```

- The same security scan runs again on update. A caution verdict on a Git
  update asks `Update anyway? [y/N]`; `hermes plugins update chatlytics
  --force` accepts it without asking, and hermes-agent before 1.0.8 can need it. A dangerous verdict disables the plugin
  until you review the findings and re-enable it.
- If an update adds capabilities, they stay off until you consent. With
  `--yes` (no terminal) consent prompts fail closed: new capabilities stay
  ungranted.
- A plugin installed with `--ref` is pinned and `update` will not move it. See
  [Pinning a commit](#pinning-a-commit---ref) for the way forward.
- The gateway also checks on a schedule (`plugins.auto_update_check_hours`,
  default 24; `0` disables). With `plugins.auto_apply: true`, the default since hermes-agent 1.0, it applies
  updates itself, but never one with new capabilities or a caution verdict. This plugin gets a caution
  verdict today, so it is not updated without you.
- **Always restart the gateway afterwards**, then run the doctor. hermes-agent may say "platform adapters restarted on
  the new version", but the old code runs until the restart: `hermes gateway restart`.
- Update when the bot isn't working on anything, and restart right away. hermes-agent drops the answers that are still
  on their way, and the restart closes open approvals: a later `/approve` then runs nothing, and you have to ask the bot
  again. Before 5.13.0 the update itself closes them too.

The Hermes docs do not describe pulling inside the plugin directory by hand or
clearing bytecode as an update path, so this guide does not either. Use the commands above.

## 5. pip install (fallback — does NOT survive hermes updates)

A pip install lands in the gateway venv's `site-packages`, which the next
hermes-agent update wipes. If you use it anyway:

### ⚠️ The install rule: ALWAYS `--no-deps`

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

### Fresh-venv dev install

```bash
git clone https://github.com/omernesh/chatlytics-hermes.git
cd chatlytics-hermes
pip install "hermes-agent @ git+https://github.com/NousResearch/hermes-agent.git@v2026.5.16"
pip install -e ".[dev]"
pytest tests/
```

`scripts/test.sh` runs the suite without any `pip install` at all
(pytest `pythonpath=src`), so it can never touch a host venv.

## 6. Inbound transport choice

After installing, decide how inbound WhatsApp messages reach the gateway:

- **`longpoll`** (recommended for NAT'd / on-prem gateways): pull mode. The
  value keeps its old name; the plugin receives over the bot stream
  (WebSocket), which must be enabled on the server. No reachable webhook URL
  needed; the bot's `webhook_url` must be `null` on the chatlytics side. This
  is also the mode that carries control envelopes and owner-DM question
  resolutions.
- **`webhook`** (default): the plugin runs an aiohttp server that chatlytics
  POSTs to. Requires a URL chatlytics can reach. In legacy operator-key mode,
  also set `CHATLYTICS_SESSION` (or `extra.session`) for outbound session
  resolution; bot-token auth resolves the session server-side.

Details in [configuration.md](configuration.md) and
[features.md](features.md).

## 7. Removing the plugin

```bash
hermes plugins remove chatlytics
```

```bash
hermes gateway restart
```

Until that restart the running gateway keeps the plugin, and the bot goes on answering. What stays: the `CHATLYTICS_…`
lines in the profile's `.env`, with the bot token, the `chatlytics` block in `config.yaml`, and
[the plugin's own files](#the-plugins-own-files). Delete them by hand if you don't come back. The bot itself stays in chatlytics:
delete it there, or replace its token, if nothing else uses it.

### The plugin's own files

They are in `plugin-data/chatlytics` in the hermes home, the folder that hermes-agent has for them. On hermes-agent 0.14,
and before 5.14.0, they are in the hermes home itself, with names that start with `chatlytics`. The plugin moves the ones
it still needs. All of them are small: what was delivered but not acknowledged yet, which summons already ran, and which
version of the code each gateway loaded. Without them the plugin starts again from nothing.
