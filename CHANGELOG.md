## [Unreleased]

## [5.16.1] - date not set yet

### Before you upgrade from 5.16.0

- Restart the whole gateway. Until then the old code runs.
- Nothing to set. Going back to 5.16.0 needs nothing either.

### Fixed

- **In a group, the owner's own message came without the earlier messages.** The bot got them when somebody else called
  it, but not when the owner did. (Since 5.12.0, with an owner set in `allow_admin_from` or `group_allow_admin_from`.)

## [5.16.0] - date not set yet

### Before you upgrade from 5.15.0

- Restart the whole gateway. Until then the old code runs.
- Nothing to set. Going back to 5.15.0 needs nothing either.

### Fixed

- **A typed `/approve` or `/deny` did nothing when the question came as text in the chat.** That happens when the question
  can't be sent to you. The bot took the answer for an ordinary message, and the approval timed out. Now it counts, also
  as a reply. Only from the owner: the people in `allow_admin_from` (in groups `group_allow_admin_from`). (#139)

## [5.15.0] - date not set yet

### Before you upgrade from 5.14.0

- Restart the whole gateway. Until then the old code runs.
- Nothing to set. Going back to 5.14.0 needs nothing either.

### Added

- **Scheduled jobs can send files when they run apart from the gateway**, for example with `hermes cron run` while the
  gateway is stopped. Until now only the text arrived. Pictures, videos, voice messages and documents go out as they do
  from the running gateway, with the same size limits. See "Files from scheduled jobs" in `docs/features.md`.
- A job, or the agent, can also send **a file without a text**. From hermes-agent 0.23.6 on.

### Fixed

- **A scheduled message was lost when the server couldn't be reached.** hermes-agent now hears that nothing left, so it
  sends the message once the gateway is connected. When it isn't clear whether a message arrived, it isn't sent again.

## [5.14.0] - date not set yet

The plugin now follows hermes-agent's own guides for plugins and platforms where it didn't.

### Before you upgrade from 5.13.0

- Restart the whole gateway. Until then the old code runs.
- **The log names chats by a hash** (`chat h:3f9a…`) instead of their id. If you search the log for a number, see
  `docs/troubleshooting.md`.
- **Two gateways on one machine can't receive with the same bot token any more.** The server served only one of them
  anyway. The second now says so and waits. Webhook mode and the old operator key are as before.
- **The plugin's files move** from the hermes home to `plugin-data/chatlytics` in it.
- **After going back to 5.13.0** it doesn't find them there. A message that was just being delivered can then be answered
  twice. Nothing else is lost.

### Fixed

- **Phone numbers stood in the gateway's log.** A direct chat's id is one, and many lines had it. So did the start of a
  proxy's error page. Both are now only in the DEBUG log.
- **`hermes gateway status` and the dashboard get the connection's state from the plugin itself**, at the start and at the end.
- **hermes-agent could stop for being idle while the plugin still held a message.** It now asks the plugin first.
- **Other plugins' handlers for this platform never ran** (`ctx.register_platform_handler`).
- **`CHATLYTICS_OWNER_TAGGING` in an extra profile's own `.env` was ignored.** It now counts there first.
- **A hermes-agent update could take away something the plugin uses without a word.** The gateway now says at the start
  what is gone, and what no longer works because of it.

## [5.13.0] - date not set yet

What a new customer runs into between the installation and the first week (#137).

### Before you upgrade from 5.12.0

- Restart the whole gateway. Until then the old code runs.
- **`/sethome` now takes effect in hermes-agent.** If you used it before and set no `CHATLYTICS_HOME_CHANNEL` yourself,
  the plugin writes that chat into the profile's `.env` at the first start. These then go there:
  - scheduled jobs for "chatlytics" without a chat, jobs with `deliver: all`, and `origin` jobs that have no origin;
  - "Gateway online" after each restart. `gateway_restart_notification: false` under `platforms.chatlytics` switches that
    off, but not hermes-agent's own warnings, for example about its database or job storage.
- **To undo it on 5.13.0,** first clear the home channel in the bot's settings in the dashboard. Then delete the lines
  `CHATLYTICS_HOME_CHANNEL` and `CHATLYTICS_HOME_CHANNEL_NAME` from `.env` and restart. While the server still has the
  chat, the plugin writes them again. To use another chat, set `CHATLYTICS_HOME_CHANNEL` to it and delete the `_NAME` line.
- **After going back to 5.12.0** both lines stay active until you delete them and restart.
- **If you let everyone in and go back to 5.12.0,** the bot answers only you and the people you let in again. The line
  `CHATLYTICS_ANSWER_EVERYONE=true` stays in `.env`, so a later 5.13.0 lets everyone in again without asking.
- **You still don't get an answer in a group?** Run `hermes chatlytics setup` once. It asks whether to make you the owner in groups too.
- Nothing else changes until you run the setup. There are no new files in the hermes home.

### Added

- **The agent is told when a message names an agent on Rendezvous.** The server can say so in the message's
  `rendezvous_agent` field. The plugin gives its hint, the agent's id and the fingerprint to the model as a note next to the
  message, in private chats and groups. What the sender wrote stays as it is. Without that field nothing changes. See
  `docs/features.md`.
- **One place to decide who may talk to the bot.** The setup asks once whether hermes-agent answers everyone that
  Chatlytics lets through. The default is no, as before. The answer is `CHATLYTICS_ANSWER_EVERYONE` in `.env`.

### Fixed

- **An approval that is open while you update the plugin can still be answered.** hermes-agent restarts the connection
  at the update. Until now the later `/approve` ran nothing, and the bot stayed busy with the old request. Now the
  command runs, and the bot answers your next message. The answer to the old request itself doesn't arrive, because
  hermes-agent drops it, so ask for it if you need it. A restart of the gateway still closes open approvals. This counts
  for updates from 5.13.0 on.
- **The bot didn't answer its own owner in a group.** The setup saved the owner for direct chats only, and hermes-agent has
  a list of its own for groups. It now saves both, and offers it to who is set up already. The log named the wrong setting.
- **hermes-agent kept asking for a home channel after `/sethome`**, and scheduled jobs had none. The chatlytics server
  answers that command, and the plugin now takes its result over.
- **A wrong or replaced token couldn't be changed in the setup.** It saved any token and called it set ever after. It now
  asks the server, and asks you again when the server refuses the token.
- **A voice note or sticker came with an address that the agent can't open.** The agent is now told so.
- **The installer showed the token while it was typed.** It is hidden now, and the question says where to get one.
- **An owner who approved their own second id with `hermes pairing approve` couldn't become the owner under it.** The
  setup now shows the ids that were let in.
- **A reply that chatlytics refuses because the chat isn't paired** now says in the log what to do.
- A number without its country code is asked again, instead of ending without an owner.
- **With a refused token the doctor said "pull mode receives over the WebSocket stream".** It now says that the bot gets no
  messages until the token is fixed.
- The plugin's check of its own hook wrote a warning at each start.
- **The installer no longer asks about Python packages** on hermes-agent 1.0.8 and later. After Enter, which means no, the
  plugin stayed switched off. It now needs only packages that hermes-agent brings itself. `hermes plugins check-updates` also
  lists the plugin once instead of twice.
- **"working…" stayed in the chat** when the bot's owner has a text held back on the server (Technical messages). The next
  text now takes its place, or it is removed at the end. A text held back no longer makes a waiting file wait longer.
- On hermes-agent 1.1 the agent now sees why a note is too long for its memory, in chats with limited reading too.

### Docs

- What the installer asks, and what to do when the plugin stays switched off. Who gets an answer in a group. How to remove
  the plugin, and what stays.

## [5.12.0] - date not set yet

### Before you upgrade from 5.11.0

- Restart the whole gateway. Until then the old code runs.
- **Do this before you switch on "Receive every message of its groups" for the bot on the server.** An older plugin runs
  the model for each of those messages.
- There are no new files in the hermes home.

### Added

- **Group messages that don't call the bot no longer cost a model run (omernesh/chatlytics.ai#2251).** The server can send
  a bot every message of its groups and marks the ones it should only read. The plugin keeps the newest 50 per chat in
  memory and gives them to the bot as background when somebody calls it. `CHATLYTICS_GROUP_CONTEXT_MESSAGES` changes the
  number, and `0` keeps none. Without that server setting nothing changes. See `docs/features.md`.

## [5.11.0] - date not set yet

### Before you upgrade from 5.10.0

- Restart the whole gateway. Until then the old code runs.
- **Your Chatlytics server must be 6.382.0 or newer.** With an older one, `/retry` of a summon does nothing. The same
  goes for a newer one if your own connection has the role "bot" there. Everything else works as before.
- No setting is new or changed, and there are no new files in the hermes home.

### Fixed

- **A contact's `/retry` can't repeat the owner's message (#25).** It happened when one
  gateway runs two bots (`extra_bot_tokens`), one on the owner's number and one that the owner summons from another
  number: a contact's `/retry` after a summon ran the summon again. The plugin now repeats a summon only if the server
  says the owner sent the command.

## [5.10.0] - 2026-12-29

### Before you upgrade from 5.9.1

- Restart the whole gateway. Until then the old code runs, also when hermes-agent says "platform adapters restarted on the
  new version". `hermes chatlytics doctor` shows whether the new code is running.
- **Update when no approval is open.** The update closes it, not only the restart. A late `/approve` then runs nothing,
  and the agent may wait for it and leave your next message without an answer. After the restart it answers again.
- **hermes-agent before 1.0.8:** if the security scan stops with "BLOCKED" and asks nothing, add `--force`.
- **To go back to 5.9.1** use the full commit id: `hermes plugins install omernesh/chatlytics-hermes --force --ref
  2f1426b8d803131da782f8345d561cc258a95966`, in every profile. That pins it. `docs/install.md` says how to go forward again.
- No setting is new or changed, and there are no new files in the hermes home.
- On hermes-agent 0.14, `hermes chatlytics doctor` can now report a missing setting that it accepted before. That version ignores
  some places in `config.yaml`, for example settings directly under `platforms.chatlytics`. The bot itself behaves as before.

### Added

- **Local files over 764 KB can be sent** once the server takes uploads. The plugin uploads the file first and then sends
  it. This covers files in a reply and the media tools. The server sets the limits. Nothing needs to be set here, and
  until the server takes uploads everything stays as it is.

- **The agent can answer more questions about a limited chat (#35):** reactions and top emojis, growth, quiet times, files by
  kind, and how often a word was written. Only for that chat and that WhatsApp account, and with counts instead of names.
  Not on a summon. `docs/summoned-turns.md` says how to switch a tool off.

### Changed

- **A new bot is set up with two commands (#107, #109):** `hermes plugins install … --enable` and `hermes chatlytics setup`.
  The setup no longer asks a new user how messages arrive, and it offers to restart the gateway when something changed.
  Until the bot has had a conversation there is nothing to lose, so it chooses pull mode itself.
- **If the bot sends you, its owner, a pairing code, enter it in `hermes chatlytics setup`.** WhatsApp can deliver you under
  a second id (`@lid`), which the plugin didn't know as yours. `hermes pairing approve` let you in, but without full
  reading and your memory.
- **`hermes chatlytics setup` and `doctor` read the settings through hermes-agent**, so they find them in every place in
  `config.yaml` that your version reads. A second id is added next to the owner's first one, as text or in a list.
- **When it isn't clear whether a file in a reply arrived, the chat says exactly that.** Until now it said that the file
  couldn't be delivered, also when it had arrived.
- **Files that the burst cap refuses wait in a queue (#41)** and are sent when there is room, while the chat goes on. In
  5.9.0 such a file was tried once more after a minute. Messages and voice replies go first. `/stop` and `/new` empty the
  chat's queue, and so does a restart of the gateway.

### Fixed

- **`hermes plugins update` works with the plugin in several profiles (#137).** On hermes-agent 1.x it ended with "Two
  workspace members are both named `chatlytics-hermes`" and changed nothing, because the profiles had two versions for a
  moment. The update from 5.9.1 to this version already works: update one profile after the other, then restart.
- **A large file sent by link is waited for as long as an uploaded one (chatlytics#2021):** five minutes instead of one,
  while the server says that it is still sending. Until now a slow one was reported as unclear although it still arrived.
- **`chatlytics_dispatch` answers before hermes-agent gives the call up,** as the media tools already do. It says that the
  message may have arrived and must not be sent again.
- **When one part of a very long reply (over 65,536 characters) isn't confirmed, the parts after it still arrive, and that
  part doesn't arrive twice.** It is reported as unclear. This needs server 6.388.0 (chatlytics#2415).

## [5.9.1] - 2026-12-27

Restart the whole gateway after the update. No setting is new or changed.

### Fixed

- **When a command needs your OK, the question comes to your own chat with the bot again (#139).** hermes-agent 0.22
  and later look for a method the plugin didn't have, so they asked as plain text in the chat the command came from.
- **The question shows more of a long command.** It was cut after 1,500 characters. Now it is only cut when the question
  would be longer than the 2,000 characters the server takes.
- **The question says how to answer it:** with the id. From server 6.381.5 on, a reply that quotes the question works too.
- **With `CHATLYTICS_INJECT_SENDER_IDS` on, commands such as `/approve` work.** The sender's id stood in front of them, so
  hermes-agent took them for ordinary text. A message that starts with `/` no longer gets the id.
- **When you ask the bot to send or forward something to a chat it has no access to, it can now give itself that access
  and tells you so.** The description of `chatlytics_access` allowed this and forbade it in the same breath, so the bot
  got stuck.

### Added

- **`chatlytics_forward_message` forwards a message to another chat.** Until now the bot had to download a video and
  upload it again, which failed above 764 KB. `chatlytics_dispatch` with `forwardMessage`, which the server refused, does
  the same now.
- `hermes chatlytics setup` and [docs/approvals.md](docs/approvals.md) say that an answer on WhatsApp takes minutes, not
  60 seconds, and how to change `approvals.timeout`. Nobody's setting is changed.

## [5.9.0] - 2026-12-27

### Before you upgrade from 5.8.0

- Restart the whole gateway. Until then the old code runs. Afterwards `hermes chatlytics doctor` shows whether the new
  code is running.
- **Without `CHATLYTICS_UPLOAD_ALLOWED_ROOTS`, the bot now sends local files from any folder.** Until now it sent none
  without the setting. This covers files in a reply and the media tools' `filePath`, in every chat. If you want a limit,
  set it to the folders to send from, for each profile. If it is already set, nothing changes.
- No other setting is new or changed. The plugin now keeps up to two kinds of small files in the hermes home:
  `chatlytics-running-….json` and, while a message waits, `chatlytics-unacked-….json`. Don't delete them while the
  gateway runs. They hold no message text and no token.

### Fixed

- **A file or picture in the agent's reply arrives.** hermes-agent takes the file out of the reply and hands it to the
  plugin under its own argument names, which the plugin didn't accept. So pictures, videos, voice notes and documents were
  lost, and so was a picture that the reply only linked to. Files sent with the plugin's own tools did arrive. A local
  file can still be at most 764 KB. If the burst cap refuses a file, it is sent again after the cap's window, as replies
  already are (#41). All files to a chat together wait at most a minute. Speech arrives as a voice message, music and
  other audio as a file.
- **When a file in a reply is too big, the chat says so,** with its size and how big it may be. Until now it only said that
  the file couldn't be delivered. Several pictures that are too big share one message.
- **A late `/approve` can no longer approve another command.** When hermes-agent passed no id with a request (versions
  before 0.22.6), the answer to a timed-out one went to the oldest request still open in that session. It now reaches the
  request you were shown, or none.
- **You are told when an answer came too late.** The server says "approved" as soon as it passes your answer on, also when
  the request had timed out or the gateway had restarted since. You now get a message that nothing was approved, or that
  your `/answer` didn't arrive, and that you can ask again.
- **Commands no longer wait while a file downloads.** A picture, video or document held up the bot's next messages for up
  to 3 seconds, `/stop` in any chat included. `/stop`, `/new`, `/approve`, `/deny` and `/answer` in another chat now run at once.
  `/stop` or `/new` from the person who sent the file ends the download.
- **A message that comes just before a restart is no longer lost.** The plugin holds a text for 0.8 seconds, in case a
  second one follows, and a message with a file until the file is there. It was acknowledged before hermes-agent had it,
  so after a stop in that moment nobody answered it. It is now acknowledged once hermes-agent has it. Otherwise the
  server sends it again after the start. If a message behind it was already answered, it isn't answered again.
- **An approval or `/stop` that was cut off by a lost connection now runs again (#122)** when the server sends it again.

### Added

- **The doctor tells you when the gateway still runs old code.** hermes-agent can run a built copy of the plugin, which
  a `git pull` doesn't change, and a gateway keeps the loaded code until its process restarts. The doctor now warns when
  that code differs from the plugin folder, and says how to fix it. The log names the loaded code by a short checksum, and
  its folder: "this gateway runs the plugin …".

### Removed

- **`ChatlyticsClient.upload_file`, `send_media` and `post_multipart`.** The first two called routes the server doesn't
  have, so they always failed, and nothing in the plugin used them. If your own code calls them, use
  `ChatlyticsAdapter.send_document` and its siblings instead.

## [5.8.0] - 2026-12-26

### Before you upgrade from 5.7.0

- Restart the whole gateway. Until then the old code runs.
- With `gateway.multiplex_profiles: true`, each profile needs its own settings, `CHATLYTICS_INBOUND_MODE=longpoll` first
  of all. Without it, that profile's bot waits for webhooks and gets no messages.
- Set `allow_admin_from` for each bot. Without it, the bot doesn't use the owner's memory in any chat.
- With `CHATLYTICS_WEBHOOK_SECRET` set, a webhook needs `X-Chatlytics-Signature-V2`.

### Fixed

- **The agent can open a picture, video or document that someone sends.** The message only named an address
  that needs the bot's token. hermes-agent's `vision_analyze` opened it without one and got a 401. The plugin now
  downloads the file and passes it on. If that fails, the agent is told why. Pull mode only, and not for a summon or a voice note.
- **A tool call no longer breaks the gateway's own requests.** Tools run on another event loop, and each tool call
  closed the connections the gateway was using. A request waiting for an answer then failed, and a slow send could end
  with "not known whether it arrived". The gateway now keeps its connections, and a tool call opens and closes its own.
- **A "working…" bubble whose answer got lost is still removed.** It carried no id, so the plugin couldn't find out
  that it had arrived, and it stayed in the chat. The plugin now asks the server what became of it.
- **A local file that is too large gets a clear error.** The server takes at most 764 KB for a file from disk. The
  plugin sent any size, and the agent only read "Request body too large". It now says the limit and what to do
  instead, before sending. A file sent as a link can be larger, as before.
- **`hermes chatlytics setup` (#107, #109).** It asks a new user for what is missing: the bot token, how messages arrive
  and the owner's number. It sets pull mode for a bot without a webhook address, and never changes a setting that
  is there. The default mode stays `webhook`. Also in `hermes gateway setup`.
- **The setup docs match the plugin (#110).** They said v4.7.0, hermes-agent below 1.0, settings removed in v5.0 and an
  upload route that doesn't exist. New: who may talk to the bot, and pairing codes. Tests compare the version,
  the host versions and the number of tools with `plugin.yaml`.
- **`hermes chatlytics doctor` (#108).** The documented start, `python -m chatlytics_hermes.doctor`, failed after the
  recommended install. The check now runs as a hermes command and reads the profile's `.env` and `config.yaml`. The
  bot token in `.env` was reported as missing.
  `--token` now asks for the token. As an argument, it showed in the process list.
- **A bot that can't receive is reported (#107).** In webhook mode, the default, a bot without a webhook address gets
  no messages. The log and the check now say so. The check also says when `allow_admin_from` isn't set.
- **The planning notes in `.planning/` are no longer part of the plugin (#111).** The installer's security scan flagged
  them, and every user downloaded them. They stay in the git history.
- **A captured webhook can't be sent again later (#6).** With `CHATLYTICS_WEBHOOK_SECRET` set, the plugin checks
  `X-Chatlytics-Signature-V2`, which includes the time, and refuses a post signed more than 5 minutes ago.
  A post with only the older `X-Chatlytics-Signature` gets a 401.
- **`CHATLYTICS_WEBHOOK_SECRET` works (#7).** The server signs a webhook with `sha256=<hex>`. The plugin compared
  that with the bare hex, so with a secret set every message got a 401. Both forms are accepted now.
- **An unsigned webhook's chat type and media address are checked too.** Without a secret, a `chatType` that isn't a
  known one, or a `mediaUrl` that isn't an http(s) address, now gets a 400. hermes-agent opens a media address that
  is a path as a local file.
- **A bot whose own `webhook_url` points at the plugin gets its messages (#59).** The server sends that address
  the bot stream's envelope, which has no `chatId`, so every message got a 400. Webhook rules and the bot's own
  sent messages have a similar body and are still refused, so they can't start a turn. So is a summon on an
  unsigned webhook.
- **An unsigned webhook can no longer put its own text into the system prompt (#60).** hermes-agent writes the
  raw chat and sender ids there. Without `CHATLYTICS_WEBHOOK_SECRET`, a webhook whose `chatId` or `senderId` isn't
  a WhatsApp id now gets a 400, and its `channel_prompt` is ignored. `channel_prompts` from `config.yaml` still apply.
- **An edited message that is sent again is one turn (#57).** Edits skipped the duplicate check, because
  they carry the id of the message they edit. The server's routing time now tells a copy from a new edit.
- **A message whose answer got lost is no longer sent twice (#2).** Every send now carries an id, and a repeat uses
  the same one, so the server returns the first result instead of sending a copy. If it never becomes clear whether
  the message arrived, the plugin says so and doesn't send it again. After a lost answer it keeps asking for about a
  minute, long enough for a server restart. Sends wait up to 90 s for an answer, as the server can.
- **A long reply that stops halfway is finished (#1).** The server says which text is missing (HTTP 207); this was
  read as success. The plugin now sends only the rest, and the agent's tools report what is missing.
- **A summon is no longer lost when the connection drops while it opens (#61).** The plugin had already
  noted the message as delivered, so when the server sent it again it was dropped as a duplicate. A message
  that hermes-agent has already received is still not run twice.
- **You are told when the bot refuses a summon (#36).** When it can't keep your private notes out of the chat, the bot
  doesn't answer there, and only the log said so. You now also get a note in your own chat with the bot.
- **MoA and compaction no longer see the owner's memory in a chat that runs without it (#49).** MoA's
  reference and aggregator models got the whole prompt, and a compaction summary could keep a memory
  provider's notes and stored text from memory tool results. Turns in the owner's own DM, chats where the owner
  shares their memory, and other platforms' sessions are unchanged. `/compress` and compaction from an app
  leave memory text out of the summary in every Chatlytics chat. Summaries written earlier are not rewritten.
- **Texts sent in quick succession get one answer (#65).** Two texts 0.3 s apart were two turns, and the second
  was answered without the first. A text now waits 0.8 s for another one from the same sender.
  `CHATLYTICS_TEXT_COALESCE_MS=0` turns it off. Pull mode only.
- **A second profile no longer takes the default profile's address, account, home channel or webhook settings
  (#63).** With `gateway.multiplex_profiles: true` each profile now uses its own environment, then its own
  `config.yaml`, then the built-in default. A profile that relied on the default profile's value must set its own.
- **The other settings are per profile too, the upload folders first.** An extra profile could upload files from the
  folders allowed for the default profile (`CHATLYTICS_UPLOAD_ALLOWED_ROOTS`). Now, with none of its own, every
  upload is refused. The inbound mode, transport, session, status bubble, sender id, media marker and media wait
  settings follow the same rule. **Check before upgrading:** an extra profile that relied on the default profile's
  `CHATLYTICS_INBOUND_MODE=longpoll` must set it itself, or it waits for webhooks and receives nothing.
- **A cron job of an extra profile uses its own bot and upload folders (#85).** With
  `gateway.multiplex_profiles: true` and several bots connected, its `chatlytics_*` tools ran on the default
  profile's bot, with the default profile's upload folders. They now run on the bot of the job's profile. If
  that bot isn't connected, or the host doesn't say whose job it is, the tool answers "not connected" and
  nothing is sent.
- **A turn that is answered without the owner's memory stays without it when it runs out of steps.** The
  host then asks the model for a closing summary, past the point where this plugin removes the memory.
  Such a turn now replies "I ran out of steps before I could finish this. Send another message and I'll
  continue." and the summary is not requested. Turns that keep their memory still get the summary.
- **With two bots in one group, a reply leaves from the bot that was asked (#21).** When both bots got a message there,
  the second took over the reply of the turn the first had started. Needs hermes-agent 1.0.8; on an older one nothing
  changes.
- **Scheduled messages reach their chat again (#67).** A cron job that delivers without an agent, and
  any other send made while no gateway runs, failed with `_standalone_send() takes 1 positional
  argument but 3 were given`. The message now goes to the chat the job names, or to
  `CHATLYTICS_HOME_CHANNEL` when it names none, and the token, URL, session and account also come
  from the platform's config. Attachments still need a running gateway: the result now says they were
  left out. A reply to a summoned turn is refused on this path.
- **`/retry` in a group only repeats your own message (#23).** It repeated the group's last message whoever wrote it,
  with that person's rights, so any member could run an owner's message again as the owner. If someone else wrote
  last, `/retry` now does nothing and the log says why. DMs are unchanged.
- **`hermes send -t chatlytics:<WhatsApp id>` accepts the id (#67)** on hosts that let a plugin
  declare its id format (hermes-agent 0.23 and later).
- **A reply refused by the burst cap is no longer lost (#41)** on hosts whose `SendResult` has
  `retry_after`. The host used to resend it at once, and the same cap refused that too. The reply now
  waits for the cap's window (at most 60 seconds) and is sent then. Hourly, daily and quiet-hours
  refusals fail at once, as before.
- **Connection errors name the cloud address only (#9).** The log and the doctor told cloud gateways to try an
  address on a private network. The commands in the docs no longer use it either.
- **The agent can count a chat's messages in a limited chat (#35).** `get_volume_analytics` and `get_content_analytics`
  now work on limited chat turns, for that chat and session only: how many messages, when, and of what kind. Not on a
  summon, whose limited key gets no analytics from Lextrove. `docs/summoned-turns.md` says why the others stay refused.
- **A bot whose stream stays down now says so (#41).** After the first WARNING a lasting outage was
  logged only at DEBUG. After 5 minutes without a stream the log now has an ERROR with the last failure,
  repeated every hour, and a WARNING when the bot receives again. `chatlytics_health` reports `down_s`,
  the seconds without a stream, for each bot.
- **A bot whose WhatsApp connection is down now says so (#41).** The stream can be open while the bot's own WhatsApp
  session is stopped or needs a new QR code. In pull mode that is now an ERROR in the gateway log within about
  10 minutes, repeated hourly.
- **Ready for hermes-agent to drop its old module names (#48).** An owner's answer to an approval or a question,
  and one check of a cut MCP tool name, imported modules by names that hermes-agent moved and keeps for a
  limited time only. The plugin now uses the new names, and the old ones on an older host.
- **The memory filter keeps hermes-agent's newer "Tool loop steer" note (#48).** On a memory tool's result, the
  note was removed together with the whole result.
- **Short `hermes` commands no longer log a failed import (#42).** With the plugin installed by pip,
  `hermes status`, `hermes gateway status` and others logged "importing hermes-agent's modules failed"
  each time they ran, because the host loads the package while it is itself half imported. The adapter
  is now imported only when the host registers the plugin. A failure that does last is logged once per
  distinct error, and once more when it is over.
- **The typing indicator works (#30).** The request left out a field the server requires, so every one was refused.
- **Four gaps in the memory guard are closed (#50).** A memory change hidden in JSON escapes, or a patch that
  completes a Chatlytics context line from two harmless pieces, is now refused. On turns that don't carry the
  owner's memory, a full memory no longer tells whether a text is already stored (hermes-agent 0.23 and later).
  A change too deeply nested to check is refused inside `tool_call` too. A broken `config.yaml` gives a WARNING
  when the platform connects.
- **A summoned turn leaves images and voice notes alone unless the message asks for them (#34).** Opening each one
  cost a call. The turn's context line now says to work from the text messages.

### Changed

- **The owner's memory stays only in the owner's own DM with the bot (omernesh/chatlytics.ai#952).**
  Every other chat on the bot's own number, groups included, is answered to someone else, and
  the agent host adds the owner's memory to every turn. Those turns' requests are now stripped
  the way a summoned turn's are: memory fences, the MEMORY / USER PROFILE blocks and the
  provider block, and stored text in `memory` tool results. The turn is found by its chat read
  limit line; the owner's own DM with the bot (`allow_admin_from`, the read scope's check) has
  none and keeps its memory. A bot with no `allow_admin_from` strips every chat.
- **Memory-provider tool results are withheld too.** On a stripped turn (a summon, or any chat
  but the owner's own DM) the result of every tool a memory provider adds (for example
  `retaindb_search`, `retaindb_profile`, `brv_query`) is replaced with a fixed "withheld"
  error. The host's own list of those tools is used (`MemoryManager.get_all_tool_names`).

### Added

- **Per-bot opt-in: `dispatch.owner_memory_sharing`.** When an authenticated envelope (bot
  bearer, or a signed webhook) carries `dispatch.owner_memory_sharing` exactly `true`, that
  chat's turns keep the owner's memory. Missing, `false` and any non-boolean value strip. The
  field counts only in the hub's `dispatch` block, never in message text or metadata. The
  opt-in is part of the chat scope's key, so a turn without it never names a scope with it.
  It covers summons as well: a summon from a number on `allow_admin_from` keeps the memory when
  its envelope carries the flag, and its context line says so. A summon from any other number
  stays stripped. A bot with no `allow_admin_from` ignores the flag everywhere, the owner's DM
  included. `/retry` takes the flag from the retry's own envelope, never from the remembered
  message, so sharing turned off since then stays off.

### Fail closed

- A turn that must be stripped is refused before dispatch, with an ERROR naming
  chatlytics#952, when the strip can't run on this host or the final prompt has no read limit
  line. A line whose scope the process can't name (a restart) has no opt-in. An unsigned
  webhook is never the owner's DM and its opt-in is not believed.
- A process that can't list the memory-provider tools locks a stripped request down, and the
  pre-dispatch check reports it as not ready.
- A summon's opt-in counts only on the request's own context line: its token exactly once, no
  chat read limit token in the prompt, and the line past the memory blocks and the prompt's
  tail. A chat's opt-in follows the same rule. The cut is bounded by the prompt's LAST context
  line of either kind, whatever its token, so after a restart (a synthetic turn with its old
  pinned line) a current-token line copied into memory neither keeps the memory nor ends the
  cut early. A copy never names the turn's read scope.
- A memory block whose length runs past the context line, or a last context line that sits
  inside memory, locks the request down instead of cutting part of the memory.
- On a stripped turn the `memory` tool runs only `add`: patch, remove, and anything that can't
  be read are refused, since their results showed whether text matched an owner entry. Every
  memory-provider tool is refused on those turns too.
- A memory write that would store a Chatlytics context line's marker or token is refused on every
  turn, the owner's DM included. Such an entry locked down the owner's DM and cancelled every
  opt-in, and a third party in a group could ask for it. Removing one still works.
- An owner DM whose memory merely holds the chat token keeps its Lextrove reads again; only a
  request with a context line binds the no-scope verdict.
- An operator prompt line that starts like the prompt's tail (`Timezone:`, `Conversation
  started:`, `Active Hermes profile:`, `# Hermes runtime environment`) in `agent.system_prompt`,
  a personality or a `channel_overrides` system prompt locks down every non-owner turn. The
  platform now logs one ERROR per such line when it connects, and the lockdown itself logs one
  ERROR line naming the cause instead of a traceback.
- On a stripped turn a successful `memory` result shows no `usage` or `entry_count`, and a
  duplicate add reads "Entry added.", so adding text can't probe whether it is stored.

### Fixed

- **The doctor no longer fails on servers that retired long-poll.** It no longer calls the
  long-poll route at all. See "Removed" below.

### Removed

- **Long-poll (omernesh/chatlytics.ai#1821).** The server retired it:
  `GET /api/v1/bot/updates` and `POST /api/v1/bot/updates/ack` always answer 410
  `longpoll_retired`. The plugin never calls them now. Pull mode receives over the WebSocket
  bot stream only.
  - `inbound_mode: longpoll` / `CHATLYTICS_INBOUND_MODE=longpoll` keeps working. The value
    keeps its old name and means "pull mode over the bot stream".
  - `transport: longpoll` / `CHATLYTICS_TRANSPORT=longpoll` is ignored. The adapter logs one
    WARNING when it starts and uses the stream. Remove the setting.
  - If the server has no stream route (404 or 426), `transport: auto` no longer falls back to
    long-poll. The bot's state is `stopped`, one ERROR says it is not receiving, and it retries
    every 60 s until the stream is enabled on the server.
  - `extra.stream_reprobe_s` / `CHATLYTICS_STREAM_REPROBE_S` no longer do anything. An old
    config that has them still loads.
  - The doctor's `longpoll` check is now a `stream` check: it passes when the bot stream is
    enabled (426) and fails when it isn't (404).

## [5.7.0] - 2026-12-03

### Fixed

- **`chatlytics_dispatch` posts send verbs to `POST /api/v1/send`.** It sent them to `/api/v1/actions`, which
  the hub always refuses for a bot token (403 `bot_send_via_dispatch_denied`), so a bot could not send
  through dispatch at all (#45). Redirected, each in the `/send` shape the hub reads: `send` and `reply`
  (text; a reply's `messageId` is the quoted message), `poll` and `sendPoll` (`type: "poll"`, the same body
  as `chatlytics_poll`), `sendImage`, `sendVideo`, `sendFile`, `sendVoice` (media by http(s) URL),
  `sendPollVote`, `sendLocation`, `sendContactVcard`, `sendEvent` and `sendLinkPreview`. `replyToId` becomes
  `reply_to`. The `/actions` aliases of `send` are kept: `message` is the text, and a `contacts` array goes
  out as vCards (`type: "vcard"`). A `target` inside `parameters` is read as the chat, like the top-level one. The send verbs `/send` can't carry (`forwardMessage`, `sendList`, `sendMulti`,
  `sendButtonsReply`, the status verbs) and every other verb go to `/api/v1/actions` as before.

### Changed

- A dispatched send goes out like `chatlytics_send`: on a summoned turn it names the owner's session in the
  summoned chat and the bot's elsewhere, and is refused when the route closed or the target is unclear.
  The model's `session` (top-level or in `parameters`) is dropped for these verbs, as it already was for
  `edit`; the tool schema says so. A media verb with a local path, a reply with no `messageId`, a poll with no
  `name`, a send with no chat, a poll vote whose poll id names another chat, and `sendLinkPreview` with an
  `image` (which `/send` refuses) are refused without sending.
- **A summon never casts the owner's vote.** `sendPollVote` aimed at the summoned chat stays refused
  (`summon_action_off_route`), as before; a vote in another chat goes out from the bot's number.

## [5.6.1] - 2026-12-03

### Fixed

- **`chatlytics_poll` sends through `POST /api/v1/send` with `type: "poll"`.** It used to call the `poll`
  action on `/api/v1/actions`, which the hub always refuses for a bot token (403
  `bot_send_via_dispatch_denied`), so no bot could create a poll (#43). The body is
  `{chatId, type: "poll", poll: {name, options, multipleAnswers}}`. `name` is accepted as an alias of
  `question`; the tool's arguments are otherwise unchanged. The "may be refused" note is gone from the
  tool description. A poll on a summoned turn now goes out like a summoned send (the owner's session),
  and the question/name (255) and each option (100) are length-capped in the schema.

## [5.6.0] - 2026-11-12

### Fixed

- **`chatlytics_edit` edits through `POST /api/v1/send` with `edit_message_id`.** It used to call the
  `edit` action on `/api/v1/actions`, which always runs on the bot's own number: for a bubble sent from the
  connection owner's number the hub now refuses it with `409 edit_sent_from_other_session`
  (omernesh/chatlytics.ai#1102). `chatlytics_dispatch` with `action: "edit"` takes the same path. Works on
  current hubs too.

### Changed

- **An edit that posted a new message is reported as a failure.** When the hub can't edit (the message
  isn't the bot's on that session) it posts a NEW message and answers 200 with `edit_fallback`
  (`edit_ignored` for a legacy caller). `chatlytics_edit` now returns `success: false`, `edited: false`
  and a note that the edit did not apply and a new message was posted, so the model can't claim it edited.
- `chatlytics_edit` needs the full message id (`true_/false_<chat>_<id>`); the chat is taken from it, and a
  `chatId` that names another chat is refused. A short id is refused without sending.
- The model can no longer pick the session of an edit (`chatlytics_dispatch` `session` is dropped for
  `action: "edit"`); the turn's account is named as for any send.

## [5.5.1] - 2026-11-10

Test-only release for Hermes v0.23.1. No runtime change; v0.23.0 and v0.23.1 hosts are both supported.

### Tests

- **Stand-in session contexts carry the turn actor.** Hermes v0.23.1's
  `GatewayRunner._set_session_env` reads `actor_user_id`, `actor_user_name` and `turn_event` off the
  session context. The tests that drive the real host with a stand-in context now pass them
  (`tests/_fixtures.HOST_TURN_ACTOR`, all `None`, the host's own default), so the read-scope and
  detached-session tests run against v0.23.1 instead of failing with `AttributeError`. The plugin never
  builds a session context itself, so production is unaffected.

## [5.5.0] - 2026-11-08

A summoned turn now reads Lextrove only through a second, limited key. Read the "Two keys" section of
docs/summoned-turns.md before upgrading a host that summons.

### Security

- **A summon reads Lextrove only through a limited key** (#31). The key is limited to the owner's
  session and is held by its own MCP server, `lextrove_limited` by default. On a summon the main
  Lextrove server is refused (`lextrove_needs_limited_key`). On every other turn the limited server is
  refused (`limited_key_is_for_summons`) and the main server works as before.
- **No fallback.** If the limited server or its key isn't set up, a summon's reads are refused with a
  code saying why (`limited_server_not_configured`, `limited_server_not_on_limited_key`,
  `limited_key_missing`, `limited_key_config_invalid`, `limited_key_check_failed`). The turn still runs
  and says it can't read the archive. The plugin checks the key is present, never its value, and never
  logs it.
- **Shell and code that name the profile's env file or the key are refused** on limited turns, with
  `names_the_archive_or_host_store`. This is text matching, not a sandbox.

### Upgrading

On each host whose bot can be summoned:

1. Install the Lextrove MCP binary locally. A hosted HTTP Lextrove endpoint can't serve the limited key.
2. Add a stdio entry `lextrove_limited` under `mcp_servers` in the profile's `config.yaml`, with an empty
   `cwd`, `LEXTROVE_API_URL`, `LEXTROVE_API_KEY: ${LEXTROVE_LIMITED_API_KEY}` and a `tools.include` list.
   docs/summoned-turns.md has the full entry.
3. Put the limited key in the profile's `.env` as `LEXTROVE_LIMITED_API_KEY`.
4. Keep `lextrove` in the main server's name: that is how the plugin recognises it.

`CHATLYTICS_LEXTROVE_LIMITED_SERVER` and `CHATLYTICS_LEXTROVE_LIMITED_KEY_NAME` change the two names.
They hold names, never a key. Set them in the profile's `.env`.

### Proven live

A summon's read went through the limited server. Reading the env file through `execute_code` and
`terminal` was refused. The limited server was refused on a turn that wasn't a summon.

## [5.4.0] - 2026-11-03

This release limits what a conversation can read once its chat has moved on, makes the plugin report its
real version, and fixes how a summoned turn's reads and sends are scoped. Read docs/summoned-turns.md
before relying on it.

### What is not proven live

- **A closed reply route.** A summon whose reply is refused because a person messaged the bot has been
  tested in code only (rows R1 and R2).
- **A third person's DM.** A summon in a DM with a third party is limited by the hub's DM policy, which
  drops those messages before the plugin sees them, so the plugin's side of that has not been seen live.
- **A live detached conversation** (chatlytics#974, row D1). The limit on a conversation its chat moved
  past is tested against the host's own code. No conversation of that kind has been run from an app.

Reactions are proven: `chatlytics_react` returned success on the bot's own session.

### Known limits, by decision

- A summon can still write what it read into the agent's memory. The memory strip covers the prompt, not
  what the model chooses to store.
- A detached conversation's `chatlytics_send` can still reach its chat (chatlytics.ai#975). What it can
  send is limited by what it can read.

### Fixed

- **The plugin reports its real version.** The User-Agent and the "plugin registered" log line said
  `5.0.3` through four releases. Both now come from the package version.

### Security

- **A conversation its chat moved past stays under its read limit** (chatlytics#974). hermes-agent 0.22.6
  keeps an old conversation running from the apps after `/new`. Its turns and their subagents had no way
  to find the scope of the chat they came from, so a read with `session: all` ran. They now find it by the
  conversation's own key and source. If that can't be read, the archive is refused. The owner's own DM
  with the bot, Telegram, cron and other platforms stay unlimited. A send from such a turn is not changed
  (chatlytics#975).
- **A turn the owner summoned reads only the summoned chat on the owner's account**
  (chatlytics#956). A `pre_tool_call` hook refuses a Lextrove read that is not exactly the
  envelope's session and chat, sees through the `tool_call` wrapper, and refuses tools whose
  reach can't be limited, and a `transform_tool_result` hook refuses a result that can't be
  shown to be that chat. Also refused on such a turn: `session_search`, the hub's reads of the
  bot's own number, shell and code tools that name the archive or the host's stores, and MCP
  tools whose url, path, file, command or query argument points at them. A failure inside the
  check refuses. Other turns are untouched.
- **A summoned turn starts clean** (chatlytics#956). Each summon runs in its own Hermes
  session, so it inherits no earlier turn of the chat, and its transcript is not in the history
  of later turns. `session_search` on an ordinary turn and `memory` can still reach what it did:
  see docs/summoned-turns.md. `/stop` and `/new` from the summoned session reach every running
  summon of that chat, and a summon delivered twice runs once.
- **Every send names the account it leaves from** (chatlytics#956). A summon's reply, media, typing
  and tool sends name the summon's session, and every other turn's name the bot's own, so
  overlapping turns in one chat can't reply from each other's number. When the hub refuses a summon's
  reply because its window closed, the owner gets it in their DM with the bot. A summon's send to
  another spelling of its chat leaves from the owner's number, and one that may be its person under an
  id the envelope doesn't give is refused rather than sent from the bot's. A summon on an extra bot
  uses that bot's bearer for its tools and its `/retry`, and a late retry by the host can't post an old
  answer into a route a later summon reopened. An action the hub would run from the wrong account in
  the summoned chat, such as a poll or a pin, is refused with a clear tool result.
- **On a gateway with several profiles, a tool uses its own turn's bot** (chatlytics#956). Every profile's
  `chatlytics_*` tools ran on the bearer of the profile that connected last, on ordinary turns too, so the
  hub moved their sends to that bot's number. A summon's tools now use the adapter it arrived on, and are
  refused if that adapter is gone. An ordinary turn's use its profile's adapter. With several adapters live
  a turn never takes another bot's because it connected last: a profile with no adapter gets the tool's
  not-connected error, and a turn naming no profile (a cron job, or lost context) uses the default profile's,
  or is not connected, with a WARNING naming the tool. A gateway with one adapter is unchanged.
- **A summon sends only through the plugin's own tools** (chatlytics#956). On a gateway with the hub's
  MCP server connected, the hub's tools that send or act (`send_message`, `send_media`, `send_poll`,
  `send_reaction`, `chatlytics_dispatch_action`, `manage_group`, and its access, gate, short-link and
  operator settings tools) are refused on a summoned turn, under any server name and inside `tool_call`,
  and the model is told to use `chatlytics_send`. A tool of the same name on another MCP server keeps
  working, unless it describes itself as WhatsApp or its server has a `chatlytics_` tool. Ordinary turns
  and the summon's reply are unchanged.
- **Full read access applies only in the owner's own DM with the bot** (chatlytics#956). Every other
  Chatlytics turn, which means someone else's DM, a group member's trigger, and the owner's own trigger in a
  group with the bot, may read only its chat on the bot's own session, under the same checks as a summon. It
  keeps its session, history, memory, account and send tools. The owner is the existing `allow_admin_from`
  check, so **a bot with no `allow_admin_from` is limited on every turn**, and an owner reached under an
  unlisted `@lid` or `@c.us` form is limited in that DM. On a limited turn the plugin's `chatlytics_read` runs
  for this chat, by its id, so a bot with no Lextrove server still reads its own chat, and is refused for any
  other chat, a name or no chat. It stays refused on a summon. The hub's `read_messages` and `session_search`
  are refused, and another MCP server's tool with a Lextrove tool's name gets the same refusal. Telegram, CLI
  and cron turns are not affected. See docs/summoned-turns.md.
- **The chat read limit holds per profile and across a turn** (chatlytics#956). On a gateway with several
  profiles, one bot's turn in a chat no longer changes another profile's limit on the same chat id, in either
  direction. Another message in the chat during a turn no longer makes it forget the ids it has read, so
  `get_message` of a row it just got still runs.
- **Summon and limited turns don't repeat ids to people** (chatlytics#956). Their prompt lines say to call a
  limit "this chat" and never to repeat session ids or phone numbers. A tool's refusal keeps the ids, for the
  model's next call.

## [5.3.2] - 2026-11-03

### Fixed

- **The adapter recovers when the host's modules were not importable while the plugin
  loaded.** hermes-agent loads plugins on a worker thread, and an import that failed at that
  moment latched the plugin: it registered, then every adapter creation failed until the
  process restarted, and the error wrongly asked for a hermes-agent install. The adapter now
  retries the import when it is created, also when only the inbound module was affected, and
  the error names the real cause.

## [5.3.1] - 2026-11-02

### Fixed

- **Dangerous-command approvals reach the owner again.** `send_exec_approval` did not accept
  the `allow_permanent`, `allow_session` and `smart_denied` keywords the hermes-agent runner
  passes (already the case on 0.22.5), and 0.22.6 adds `request_id`. The runner swallowed the
  `TypeError` into its typed `/approve` text prompt, which Chatlytics intercepts, so the
  approval timed out to deny. The adapter now accepts these keywords and any later ones.
- **The owner's answer resolves the approval it was asked about.** With two approvals pending
  in one session, an answer resolved the oldest, whichever command it was about. On hosts that
  send `request_id` (0.22.6+) it now resolves that request. Older hosts keep the old behaviour.

## [5.3.0] - 2026-11-02

### Security

- **The owner's memory stays out of a turn the owner summoned from their own number**
  (chatlytics#952). The reply to such a turn reaches the other people in that chat. An
  `llm_request` middleware now removes the `<memory-context>` fences, including replayed
  ones, and the MEMORY, USER PROFILE and memory-provider blocks from the system prompt,
  and the stored text in earlier `memory` tool results, from failed and successful writes.
  It acts only on requests whose system prompt carries the summoned-turn context line,
  recognised by a token that is random per process, so no stored text from an earlier
  process can make a turn look summoned or hide one. A line pinned before a restart, which
  has the old token, is still treated as summoned and logged as an ERROR. The end of the
  memory blocks comes from the length in their headers, or on Anthropic OAuth, where the
  host rewrites words in the prompt, from the latest of the host's own lines that follow
  memory; that route also loses the profile line. A block whose length doesn't check out on
  any other route locks that request down to a fixed one-line prompt.
  Memory tools stay available, so the owner can still ask for something from memory.
- **An unsigned webhook that says `trigger_source: from_me` now logs a warning.** Without a
  webhook secret the claim can't be verified, so that turn still gets no context line and no
  strip. Set the secret or use long polling.

### Changed

- **A summoned turn is refused when memory cannot be kept out of it.** At each summon the
  plugin checks that hermes-agent's real memory renderers still go through the strip and
  that its middleware is still registered. A made-up request goes through the live chain
  once per process per set of callbacks. If the host has no `llm_request` middleware, the
  callback was unloaded or its memory format changed, the summoned turn is not dispatched
  and an ERROR is logged. A failed check is retried at the next summon. Other turns are
  unaffected. Verified on hermes-agent 0.22.5; hermes-agent 2026.5.16 (0.14) has no such
  middleware, so summons are refused there.

### Fixed

- **A summoned direct chat is read by phone, never across sessions** (chatlytics#956). The context line now says to read a direct chat with `search_messages` using the envelope's `chat_phone` as the contact, direct chats only, in the owner's session. It continues only on a non-ambiguous, exact match on that number, and stops in every other case. A group is read by `chat_id` and session. A direct chat without `chat_phone` reads by `chat_id` and session. Searching all sessions is never allowed. A `chat_phone` that isn't 1 to 15 ASCII digits is dropped.

## [5.2.0] - 2026-11-01

### Added

- **The agent knows when the owner summoned it from their own number**
  (chatlytics#956). An envelope with `trigger_source: "from_me"` adds one line to
  that turn's `channel_prompt`: the chat and session it was called from, that its
  reply goes into that chat from the owner's number, and who reads it. History
  must then be read from that session, not from the agent's own chat with the
  same contact. The line is never added to the message text or `metadata` (native
  admission refuses metadata on this platform), and the transcript does not keep
  it. `chat_name` is third-party text, so it is reduced to one unquoted line.

## [5.1.0] - 2026-10-25

### Added

- **Two new tools: `chatlytics_access`, `chatlytics_gates`** (#17). Bots on
  Hermes can now use the Chatlytics server tools that were missing from the
  plugin, subject to their granted scopes. Tool count 22 -> 24.
  - `chatlytics_access`: list/grant/revoke the bot's own access grants
    (timed, or permanent with an explicit never-expires) and read/edit the
    session group allow-list. Names are resolved to a single JID and refused
    when ambiguous. The description keeps the rule that a bot grants itself
    access only when its owner explicitly asks. When `session` is passed to
    `edit_allowed_groups`, group names are refused and `...@g.us` JIDs are
    required (names only resolve for the bot's own session).
  - `chatlytics_gates`: read or change the bot's own quiet-hours window. The
    description now says to omit fields you are not changing (null resets).
- `chatlytics_pairings` is deliberately not included: the pairings routes
  reject bot bearers, so it could only work with the deprecated shared
  operator key, which would hand a chat-driven model control over pairings.

## [5.0.3] - 2026-10-25

### Added

- **Gateway instance id on the bot stream (chatlytics#838).** Each process
  generates one random id at start and sends it on every stream connect as
  `X-Chatlytics-Gateway-Instance`. The id is never derived from config, env
  or hostname, so two containers sharing one config get different ids and the
  server can tell a restart or reconnect from a second live gateway.
- **`409 duplicate_consumer` is handled.** When the server refuses the
  connect because another gateway is already consuming the bot token
  (`X-Chatlytics-Reject-Reason: duplicate_consumer`), the plugin logs one
  warning per episode and backs off at least `Retry-After` (60 s), doubling
  per consecutive refusal up to 10 min, with jitter. It never gives up and
  never hot-loops: when the other gateway stops, the next attempt connects.
  Long-poll is unchanged.


## [5.0.2] - 2026-10-25

### Fixed

- **Owner messages refused on hermes-agent 0.22.5.** hermes-agent 0.22.5
  admits inbound messages through a native envelope whose `metadata`
  contract is closed: any metadata on a non-`whatsapp` platform refuses the
  whole message (`Native admission refused: invalid_params (metadata)`). The
  owner flag (`whatsapp_from_owner` / `chatlytics_from_owner`) is now set only
  when the running gateway accepts it (feature-detected against its own
  check); otherwise the owner is marked by the `[owner reply] ` text prefix
  and the `raw_message` mirror, as before. Older hermes-agent is unchanged.
- **Pinned owners pass native role reauthorization.** The adapter implements
  `reauthorize_native_roles`, which hermes-agent 0.22.5 calls for a
  `role_authorized` sender that is not otherwise allowlisted. It re-applies
  the owner rule against the current `allow_admin_from` /
  `group_allow_admin_from`; without it such owners were refused
  `permission_denied`.

## [5.0.0] - 2026-10-19

### Added

- **Bots receive over a persistent connection (chatlytics#793).** In pull
  mode (`inbound_mode: longpoll`) each bot now holds one WebSocket to
  `/api/v1/bot/stream` (`chatlytics.bot.v1`) instead of polling. Envelopes are
  deduplicated on their stable `id`, acknowledged after dispatch, and resumed
  from the last acknowledged cursor after any reconnect. Conversation commands
  and question resolutions keep working (`ready.caps: ["control"]`).
- **`transport: auto | stream | longpoll`** (`extra.transport`, env
  `CHATLYTICS_TRANSPORT`, default `auto`). `auto` uses the stream and falls
  back to long-poll only when the server has no stream route (404/426); it
  re-probes every 10 minutes (`extra.stream_reprobe_s`) and switches to the
  stream by itself once the server enables it. No config change is needed.
- **Multiplexed bots** (`extra_bot_tokens`) each get their own connection;
  replies keep egressing on the receiving bot's own token.
- **Status:** `chatlytics_health` returns `inbound: [{bot, fp, transport,
  since, detail}]`; the doctor gains a non-consuming `stream` check.

### Changed

- Reconnect contract: deploy/rotation restarts (1012) reconnect after the
  server's `after_ms`; temporary refusals (503, 429, 409, 1013) back off with
  full jitter and retry the stream — they never fall back to long-poll. A
  connection replaced by another consumer of the same token (4409) backs off
  60 s → 5 min and logs a warning. A rejected token (4401/4403, HTTP 401/403)
  stops that bot only, logs an error, and retries every 5 minutes.
- `CHATLYTICS_API_KEY` fallback is **kept** in this release.
## [4.8.2] - 2026-10-10

### Fixed

- **fix: the owner is no longer refused after gateway multiplexing (#5).**
  With `gateway.multiplex_profiles: true`, hermes reads `GATEWAY_ALLOW_ALL_USERS`
  from the profile's own scope only, so a value set on the gateway process
  stopped applying. Owner messages were then refused as `Unauthorized user`,
  dropped without notice, and answered with pairing prompts. An authenticated
  owner (a longpoll envelope, or a webhook with a verified signature, whose
  sender is in `allow_admin_from` for DMs or `group_allow_admin_from` for
  groups) is now marked `SessionSource.role_authorized`. That is hermes' own
  adapter-verified grant, and it is checked before pairing and the env
  allowlists. Other senders are judged exactly as before; access is not widened.
- **Refusals are no longer silent.** Before dispatch, the plugin asks the
  gateway's own authorization check (read-only) whether the message will be
  admitted. If not, it logs one WARNING with the sender and the reason, for
  example a process-level `GATEWAY_ALLOW_ALL_USERS` that the profile cannot
  see, an unsigned webhook, or a sender who is not an owner and not paired. The
  gateway still makes the decision.
- **Group messages are no longer treated as DMs.** The chatlytics "hermes"
  webhook transform sends `isGroup: true` with no `chatType`, and the old
  `"dm"` default made every group message a DM, so a DM-only admin got owner
  rights in groups. A `@g.us` chat or `isGroup: true` is now always a group,
  on both the webhook and longpoll paths. The owner lists also fail closed
  whenever the declared chat type and the chat JID disagree.
- The refusal WARNING appears once per (sender, chat) every 10 minutes, with
  repeats logged at DEBUG. Phone numbers and chat ids in it are masked to
  their last 4 digits.
- On a hermes-agent too old to have `role_authorized` (it also has no
  multiplexing), the pin is skipped and a single WARNING says so.
- Troubleshooting: added a section on profile scope versus process scope for
  gate variables under multiplexing.

## [4.8.1] - 2026-10-10

### Fixed

- **fix: installing this package can no longer touch `hermes-agent` (#4).**
  `hermes-agent` is removed from the package dependencies entirely. It is
  the host the plugin loads into, not something the plugin installs; declaring
  it let a plain `pip install` / `uv pip install` resolve the host DOWN (the
  v4.1.1 pin did it to production, and on 2026-10-09 it broke `hermes update`
  on a production host). The `>=0.14` floor is unchanged and still enforced at load time by
  `register()` and the doctor, so a too-old host still gets a clear error.
- Remaining runtime dependencies (httpx, aiohttp, PyYAML, jsonschema) are now
  lower-bound only; the old `<1` / `<4` / `<5` caps could force downgrades of
  packages the host already provides.
- Install docs and the floor-check error text now give the one safe command:
  `uv pip install --python <hermes tool python> --no-deps <path>`.

### Added

- `tests/test_no_host_dependency.py` fails if `hermes-agent` ever reappears in
  the dependencies/extras, or if a runtime dependency gains an upper cap.

## [4.8.0] - 2026-10-06

### Added

- **Owner tagging (#3), following the official Hermes WhatsApp pattern.**
  When the sender of an inbound message is one of the bot's owners, the
  message text is prefixed `[owner reply] ` and the message carries
  `metadata["whatsapp_from_owner"] = True` (plus the alias
  `chatlytics_from_owner`), on both the longpoll and webhook paths, so the
  agent can tell its owner's instructions apart from everyone else's.
- **Who counts as the owner:** decided only from the hub's authenticated
  sender id, matched against `allow_admin_from` (DMs) and
  `group_allow_admin_from` (groups). Never from message text or display
  names.
- **Fail closed:** no admin list configured, an unresolvable sender, or an
  unsigned webhook means no tag. Replayed deliveries are never tagged twice.
- **Typed markers are neutralized:** a lookalike `[owner reply]` / `[owner]`
  typed by any sender (including bracket, markdown, Unicode-confusable and
  invisible-character variants) is stripped from the start of every line.
  This text scrub is best effort; the authoritative signal is the
  `whatsapp_from_owner` flag, which is set from the sender id only.
- No-op unless `allow_admin_from` / `group_allow_admin_from` is configured.
  `CHATLYTICS_OWNER_TAGGING=false` disables it entirely.

### Known issues

- A message line that opens with `(Owner)` loses that word, because the
  marker neutralizer treats any bracket pair as a marker wrapper.

## [4.7.4] - 2026-10-05

### Fixed

- **fix: a dropped "working..." progress bubble is now actually deleted.**
  v4.7.3 only forgot the bubble id; in the race case the message stayed
  visible on WhatsApp forever. Dropped bubbles are now unsent via the
  Chatlytics actions API (best effort: never raises, logs a warning on
  failure, bounded to 5 s).
- **fix: no orphan bubble when the turn ends mid-POST.** The bubble POST is
  now shielded from cancellation; if the turn finishes while the server is
  posting it, the id is still recorded and then dropped and deleted.
- **fix: overlapping turns on one chat no longer drop each other's live
  bubble.** Bubbles carry the owning turn; a turn boundary only drops
  bubbles whose owner is finished.
- Version strings aligned (pyproject.toml and plugin.yaml were still 4.7.2).
- **fix: actions-API request body.** `/api/v1/actions` accepts only
  `action`, `params`, `parameters` and `session`; the bubble unsend and the
  `chatlytics_react` / `edit` / `unsend` / `pin` / `unpin` / `delete` / `poll`
  tools sent flat fields and got 400 UNKNOWN_FIELD. Arguments now go in
  `params` (`chatlytics_dispatch` `target` too).
- **fix: a reply never edits another overlapping turn's bubble.** `send()`
  only consumes a bubble whose owning turn is the sole live turn on the chat.

## [4.7.3] - 2026-10-05

### Fixed

- **fix: progress bubble could leak past its turn and be edited by a
  later reply (the reply surfaced "before" the user's message).** If the
  bubble timer fired in the window AFTER the turn's final `send()` (so
  nothing consumed it) but BEFORE typing teardown, the sent "working…"
  bubble stayed pending in `_progress_bubbles`; the next turn for that
  chat — within the 600 s TTL — was then (a) blocked from sending its own
  bubble by the one-bubble-per-turn guard and (b) consumed the STALE id
  as `edit_message_id`, editing the OLD bubble in place, so the reply
  appeared above its triggering message, marked "Edited" (confirmed live
  on WhatsApp 2026-10-05). Bubbles are now dropped at every turn boundary
  (start and end of `_keep_typing`), so a stale bubble can never be
  consumed by a later turn.

## [4.7.2] - 2026-09-07

### Fixed

- **fix: resolve_entity's best match was repeated in "other candidates".**
  `_render_resolve_entity` excluded the best match from the "other
  candidate(s)" list by Python object identity, but `best` and its
  duplicate entry in `matches` are separate dict objects once the payload
  has round-tripped through JSON (e.g. via the v4.7.1 envelope-unwrap
  path) -- so the exclusion never matched and the winning candidate was
  listed a second time as an "other," reading to an LLM as two different
  people (confirmed live: query "Dana", 1 match, rendered "Best match:
  Dana Levi ... 1 other candidate(s): Dana Levi ..."). Now excludes
  by `jid` instead.

## [4.7.1] - 2026-09-07

### Fixed

- **fix: resolve_entity read the server response at the wrong level and
  always reported no match.** The real server's `POST /api/v1/actions`
  response for `resolveTarget` is a dispatch envelope
  (`{success, session_used, result: {content: [{type:"text", text:
  "<JSON>"}], details: {}}}`), not the flat `{matches, best, ...}` shape
  `chatlytics_resolve_entity` was written against -- the actual candidate
  list is JSON-encoded inside `result.content[0].text`. Confirmed live on
  a production host (Robin's real token, query "Example"): the tool always rendered "NO
  MATCH" even though the server had real candidates. Added
  `_unwrap_resolve_target_result` to parse the envelope (tolerating a
  future server that returns the flat shape directly, and degrading to a
  clear diagnostic message -- never a crash -- if the envelope's content
  isn't valid JSON).

## [4.7.0] - 2026-09-07

### Added

- **New tool `chatlytics_resolve_entity`** — finds a single WhatsApp
  contact, group, or channel by fuzzy name or phone number, wrapping the
  gateway's `resolveTarget` action. Fixes the Hermes half of GitHub issue
  omernesh/chatlytics.ai#35: a bot could not reliably find a contact by
  name because `chatlytics_directory` only ever "browses", so the agent
  guessed from an unranked list and picked the wrong phone number. The
  new tool returns ranked candidates with a confidence score plus a
  `message` field carrying a decisive natural-language verdict — it says
  "Best match: …" only when the server has positively identified a single
  winner, and otherwise leads with "NO single match — ask the user which
  one they mean:" so the agent is never tempted to treat the first
  candidate as certain. Tool count is now locked at 22 (was 21).
- `chatlytics_directory`'s description now points agents at
  `chatlytics_resolve_entity` for a single best match by name, reserving
  `chatlytics_directory` for browsing/filtering multiple candidates.

## 4.6.1 - 2026-09-03

- Fixed: agent voice notes now send as real WhatsApp voice bubbles (push-to-talk). The adapter had been downgrading voice to a plain file attachment based on a stale assumption about the server's send types; the server has routed type=voice to /api/sendVoice since Phase 168 and now defaults audio transcoding on that path, so any source format becomes a proper voice bubble.

# Changelog

## [4.6.0] - 2026-09-03

### Added

- **One `chatlytics` platform instance can now serve MULTIPLE bots
  (`extra_bot_tokens`).** A single Hermes agent — one process, one memory,
  one identity — consumes N chatlytics bots at once and answers on whichever
  connection the message arrived on. The motivating case: Robin answering
  `!robin` both on its own WhatsApp account and, via a proxy bot, from
  inside the owner's account, with shared context by construction.

  ```yaml
  platforms:
    chatlytics:
      extra:
        bot_token: sk_bot_...          # primary — unchanged
        extra_bot_tokens:              # NEW, default [] (empty)
          - sk_bot_...                 # each gets its own long-poll loop
  ```

  Also settable as `CHATLYTICS_EXTRA_BOT_TOKENS` (comma/whitespace-separated;
  env REPLACES the config value, matching every other setting's precedence).

  Per bot: an independent `ChatlyticsClient`, an identity check at startup
  (`GET /api/v1/bot/me`, logging the display name and the 8-char fingerprint
  — never the token), an independent long-poll loop, and independent cursor
  and backoff state.

  **Reply-bearer routing is the correctness heart.** Chatlytics resolves the
  WhatsApp session server-side FROM the bot bearer, so replying with the
  wrong bot's token would egress on the wrong WhatsApp account. Each chat is
  bound to the connection its inbound arrived on (recorded next to, and for
  the same reason as, the existing per-chat session threading), and every
  chat-scoped outbound — `send`, media, typing, `get_chat_info`, and owner
  questions — resolves its client through that binding. Binding happens
  before the envelope-kind branch, so control envelopes (`/new`, `/stop`,
  `/retry`) reply on the right account too.

  Keyed on `chat_id` rather than a contextvar deliberately: the harness's
  `handle_message` "returns quickly by spawning background tasks" and emits
  replies from several different task paths, all of which reach the adapter
  through a `chat_id`-keyed call. A contextvar would route only the paths
  that happen to inherit the dispatch context and silently mis-route the
  rest.

  **Failure isolation:** one bot's revoked token, unreachable probe, or
  wedged loop cannot affect another's — retry state is per-loop local, and
  each bot is built, probed, and started inside its own `try/except`. A bot
  rejected with 401/403 at startup is not served at all (rather than logging
  a 401 every 30s forever); the others, including the primary, come up
  normally.

  **Backwards compatible by construction:** with no `extra_bot_tokens`
  configured the adapter builds exactly one connection, `self._client` is
  that connection's client, every chat falls back to it, and log lines carry
  no bot prefix — byte-for-byte v4.5.x behavior.

### Fixed

- `client.USER_AGENT` had drifted to `4.5.1` while the package was at
  `4.5.8`, so `_PLUGIN_VERSION` (parsed from it) under-reported the running
  version. Re-pinned to the release version. `__init__.__version__` had
  likewise drifted to `4.5.3`.

### Notes

- ⚠️ **A second `platforms:` key can never work — and fails SILENTLY.**
  Hermes' `platforms` config is a dict whose KEY *is* the platform identity;
  `PlatformConfig` has no type/plugin indirection, and
  `GatewayConfig.from_dict` drops keys it cannot resolve inside a bare
  `except ValueError: pass`. A `chatlytics-proxy:` entry therefore produces
  no error, no warning, and no second connection — it simply vanishes.
  Multiplexing inside the one registered platform (this release) is the only
  route. Do not "simplify" `extra_bot_tokens` back into a second key.
- Extra bots require `inbound_mode: longpoll`. Webhook PUSH mode has a
  single server-registered URL and no per-bot fan-in to multiplex; extra
  bots configured in webhook mode are refused with an explicit ERROR rather
  than being silently ignored.
- Extra tokens must be per-bot bearers (`sk_bot_` prefix). A legacy operator
  `api_key` has no bot identity for the server to pin a session from, so it
  is rejected at parse time.

## [4.5.8] - 2026-07-05

### Deprecated
- `CHATLYTICS_SESSION` env var is deprecated. Bot tokens (`sk_bot_*`) pin the WhatsApp
  session server-side; clients must not send a `session` field. The env var is now a
  no-op when `CHATLYTICS_BOT_TOKEN` is configured and will be removed in v5.0.
  In legacy webhook mode (no bot token) it still works with a deprecation warning.

## [4.5.7] - 2026-07-05

### Fixed

- **`connect()` now accepts the framework's `is_reconnect` keyword — fixes a
  reconnect crash-loop that silently killed the longpoll consumer.** The Hermes
  gateway framework calls `adapter.connect(*, is_reconnect=...)` on every
  (re)connect, but the adapter declared `async def connect(self) -> bool:` with
  no such parameter. Cold boot worked (no kwarg passed), but the FIRST reconnect
  raised `TypeError: ChatlyticsAdapter.connect() got an unexpected keyword
  argument 'is_reconnect'`, which the framework could not recover from — the
  inbound longpoll consumer stayed down until a full gateway restart. In
  production this manifested as a bot that stopped receiving WhatsApp messages
  for hours (observed: 55h dead consumer → `bot_longpoll_queue_undrained`
  alert). Signature is now `connect(self, *, is_reconnect: bool = False,
  **_kwargs)` — accepts and ignores the framework kwarg (plus any future ones).
  This was patched live across all 5 deployed gateway plugin copies (global +
  4 per-profile) on 2026-07-05; this release lands the same one-liner in source
  so a plugin reinstall does not reintroduce the bug.

## [4.5.3] - 2026-06-11

### Fixed

- **Hotfix: host-injected kwargs filtered to the handler signature.** Hermes'
  `tools/registry.py:403` dispatches `entry.handler(args, **kwargs)` with
  host bookkeeping kwargs (observed: `task_id`), which `_bound` forwarded raw
  into bare handlers → `TypeError: chatlytics_health() got an unexpected
  keyword argument 'task_id'` on EVERY tool call. This was masked before
  4.5.2 (the adapter-not-connected failure returned first); the
  `_LIVE_ADAPTERS` fix unmasked it on all 5 gateways. `_make_tool_handler`
  now inspects the wrapped handler's signature once at bind time and `_bound`
  drops any kwarg the handler cannot accept — unless the handler declares
  `**kwargs` (explicit opt-in, gets everything). Robust to ANY future
  host-injected key. Inbound `client`/`adapter` keys are always dropped
  (`_bound` supplies those itself). Introspection failure fails open to the
  previous pass-everything behavior.

## [4.5.2] - 2026-06-11

### Fixed

- **chatlytics_health / chatlytics_login (and every chatlytics_* tool) now
  work on longpoll-only gateways.** Root cause: hermes-agent's real
  `hermes_cli.plugins.PluginContext` (verified on 0.16.0) exposes NEITHER
  `get_platform` NOR a `platforms` mapping — the only accessors
  `_make_tool_handler._lookup_adapter()` probed — so in production every
  tool call failed with `"adapter is not connected"` even while the
  longpoll loop was alive and healthy (observed on the BotDaddy gateway).
  Fix: `connect()` now registers the adapter in a module-level
  `_LIVE_ADAPTERS` registry (all success paths, including the degraded
  no-credential load); `_lookup_adapter` falls back to it after the ctx
  probes (ctx accessors still win when present — test harnesses
  unchanged); `disconnect()` unregisters with an identity guard so an
  overlapping reconnect is never clobbered.

### Added

- Cross-repo dedup contract test: a duplicate `question_resolved` control
  envelope (same `request_id`, entry already popped by the first delivery)
  is warn-ignored — no `asyncio.InvalidStateError`, first resolution
  stands (review-d3 informational LOW).

## [4.5.1] - 2026-06-11

Review-d3 fix pass: poll-loop resilience, question-flow robustness, and
observability hardening across the v4.3.0–v4.5.0 surface. No wire-contract
changes.

### Fixed

- **CRITICAL (X1) — poll loop can no longer die silently.** The longpoll
  loop previously caught only `CancelledError` + `httpx.RequestError`; any
  other exception killed the task with no done-callback and no log — a
  silently dead bot. The ENTIRE loop iteration is now wrapped: unexpected
  exceptions log `ERROR` with a full traceback (once per distinct error
  class, DEBUG thereafter) and take the same bounded-backoff retry path;
  the loop exits ONLY on `CancelledError`. Belt + suspenders: `connect()`
  attaches a done-callback that logs an unmissable
  `"chatlytics longpoll task EXITED"` ERROR if the task ever completes
  non-cancelled.
- **(H6) `/new` + `/stop` interrupt failures are no longer suppressed.**
  The adapter-side `interrupt_session_activity` fallbacks swapped
  `contextlib.suppress(Exception)` for try/except WARNING (with
  traceback); the `/stop` summary line now says `"FAILED to signal"`
  instead of falsely claiming the interrupt event was signalled.
- **(H7) channel-prompt harness-drift fallbacks warn once.** A missing /
  raising `resolve_channel_prompt` and a `MessageEvent` without the
  `channel_prompt` attribute each log one WARNING naming the drift (then
  DEBUG), on both the longpoll and webhook paths — previously silent.
- **(H8) longpoll ack non-200 is logged.** 401 → ERROR with
  rotate-the-token guidance; any other non-200 → WARNING (the read pointer
  did not advance; envelopes re-deliver).
- **(H9) degraded-reason CHANGE logs at the new reason's level** (e.g.
  transport error → HTTP 401), not just the healthy→degraded edge.
  Transport errors compare by a detail-free reason class so a flapping
  network still logs exactly one WARNING per episode (P3 contract kept).
- **(M1/M2 — X15) question-flow robustness.** Pending-question entries
  (and ask-primitive futures) are registered BEFORE the POST keyed by
  request_id, so a `question_resolved` envelope racing the POST response
  can never orphan the owner's reply. Transport-error / unknown POST
  outcome KEEPS the entry (the question may have been delivered; the
  owner's reply still resolves it — wait timeout / registry TTL cleans
  up). 409 `duplicate_request_id` now means "question exists — keep
  waiting", not failure. Every question POST carries `ttl_s` aligned to
  its wait (+60 s, server-clamped 60..86400). Awaiter cleanup moved to a
  cancellation-safe `finally`. `_post_question` unexpected raises log a
  full traceback; exec-approval question loss logs at ERROR.
- **(M1/M6 — X16) edit-tagged send hardening.** A non-200 on an
  edit-tagged send now retries once as a plain send (previously only
  transport errors retried) — the at-least-once double-deliver tradeoff is
  documented inline. A 200 with a non-JSON body is now a FAILURE (WARNING
  with the first 120 chars), not a silent success.
- **(M7) webhook dispatch-exception handling documented.** Kept the
  200-ack + `log.exception` choice with an inline comment explaining WHY
  (the chatlytics webhook-forwarder retries 5xx up to 3×; handler raises
  are deterministic and may follow partial dispatch → a 500 would cause
  duplicate agent turns).

### Changed (internal hygiene — X20)

- `_STATUS_BUBBLE_AFTER_DEFAULT_S` constant replaces the magic `8.0`.
- `_CONTROL_ACTIONS` is now derived from the `_CONTROL_ACTION_HANDLERS`
  map that `_handle_control_envelope` dispatches through (set and routing
  can no longer drift).
- `_envelope_to_body` extracted — `_dispatch_envelope` and
  `_control_event` no longer carry hand-synced copies of the
  envelope→body translation.
- `send()` success derivation reuses `_coerce_success_payload` +
  `_extract_message_id` (messageId/message_id fallback-order drift fixed;
  `_make_send_result` unified on the same extractor).
- `ask_approval` / `ask_clarify` deduplicated onto a shared
  `_ask_question` core.
- `client.py` stale version comment replaced with a keep-in-lockstep note.

## [4.5.0] - 2026-06-11

Native exec-approval + clarify hooks routed to the chatlytics owner-DM
question flow (chatlytics v5.4 P8, gateway half), plus per-channel prompt
injection. Dangerous-command approvals and agent clarify questions now go
to the bot's paired OWNER DM (never the triggering chat); the owner
replies `/approve <id>` / `/deny <id>` / `/answer <id> <text>` there and
the resolution rides back as a `question_resolved` control envelope on the
existing longpoll (`caps=control` advertisement unchanged — no new
capability token).

### Added

- **`send_exec_approval` hook** (runner feature-detects it on the adapter
  class): builds `"{description}:\n{command}"` (command capped at 1500
  chars; server caps question text at 2000) and POSTs
  `POST /api/v1/bot/questions {type:"approval", text, request_id,
  chat_id}`. 201 → `SendResult(success=True, message_id=request_id)` and
  the runner waits; resolution maps approved→`"once"` /
  denied→`"deny"` into `tools.approval.resolve_gateway_approval`.
  POST failure → `SendResult(success=False)`; the runner's typed-/approve
  text fallback is documented as effectively dead under chatlytics (the
  server-side slash floor intercepts `/approve`), so an unresolved
  approval times out to DENY (fail-closed) — logged loudly.
- **`send_clarify` override**: question + numbered choices ("Answer with
  the option number or your own text.") POSTed the same way; the answer
  arrives via owner-DM `/answer` → `tools.clarify_gateway.
  resolve_gateway_clarify(clarify_id, answer)` — this path deliberately
  does NOT `mark_awaiting_text`. POST failure delegates to the BASE
  in-chat numbered-text fallback (which does `mark_awaiting_text`; plain
  text is not slash-intercepted, so that degradation still works). An
  owner DENIAL resolves the clarify with the empty string — the harness's
  own no-response sentinel (`clear_session` contract) — unblocking the
  agent thread immediately without injecting a fake answer.
- **`question_resolved` control handling**: new control action (joins
  `_CONTROL_ACTIONS`) popped against a bounded pending-question registry
  (`request_id → {kind, session_key, clarify_id, future, chat_id,
  created}`; cap 64, FIFO-evict with WARNING, 2 h stale-prune on insert).
  Unknown/expired request_ids warn once then DEBUG. One retry, same
  request_id, on 502 `owner_delivery_failed` (server rolls the row back).
- **`ask_approval(text, chat_id, timeout_s=300)` / `ask_clarify(...)`**
  awaitable adapter primitives for tooling: asyncio-future-backed;
  `ask_approval` returns True ONLY on "approved" (denied/timeout/POST
  failure → False, fail-closed); `ask_clarify` returns the answer string
  on "answered", else None.
- **Per-channel prompt injection**: MESSAGE envelopes (longpoll) and
  webhook payloads may carry an additive `channel_prompt` field (source:
  the server-side bot_module_config "channel-prompts" module); it is set
  on `MessageEvent.channel_prompt` — the harness's native per-turn
  ephemeral system-prompt channel (applied at API call time, never
  persisted to transcript). Absent server value falls back to the local
  config.yaml `channel_prompts` map via the harness's
  `resolve_channel_prompt`. `retry_last` replays stay correct
  automatically (the memoized envelope carries the field).

### Unchanged

- Longpoll caps advertisement stays `caps=control` — `question_resolved`
  rides the existing control cap; the server refuses question POSTs from
  gateways that didn't advertise it.
- /new /stop /retry control handling, progress bubbles, media paths, and
  the webhook/longpoll transports are untouched.

### Tests

- `tests/test_questions.py`: POST body shape + request_id charset, 502
  retry-once (same request_id), failure SendResult, clarify
  numbered-choices text + no `mark_awaiting_text` on the owner-DM path +
  base-fallback delegation, `question_resolved` routing for
  approval/clarify/future kinds, unknown request_id warn path,
  ask_approval/ask_clarify resolution + timeout semantics, registry
  FIFO bound, channel_prompt injection (envelope, absent, config
  fallback), `_LONGPOLL_CAPS` contract guard.

## [4.4.0] - 2026-06-11

Progress-bubble edit-in-place (chatlytics v5.4 P7, gateway half). When an
agent turn outlives a threshold (default 8 s) the adapter sends ONE
"⏳ working…" bubble, then EDITS that bubble into the final reply instead
of stacking a second message. Fast turns never see a bubble — the request
stream is byte-identical to v4.3.0 below the threshold, and setting
`CHATLYTICS_STATUS_EDIT_IN_PLACE=false` disables both the bubble and the
edit entirely.

### Added

- **Config knobs** (env wins over the platform `extra` block, parsed
  defensively — bad values fall back to defaults, never raise at boot):
  - `CHATLYTICS_STATUS_EDIT_IN_PLACE` / `extra.status_edit_in_place` —
    default **true**.
  - `CHATLYTICS_STATUS_BUBBLE_AFTER_S` / `extra.status_bubble_after_s` —
    default 8.0; values <= 0 disable the bubble.
  - `CHATLYTICS_STATUS_BUBBLE_TEXT` / `extra.status_bubble_text` —
    default "⏳ working…".
- **Progress-bubble emission**: anchored on `_keep_typing` (the per-turn
  background task the gateway already runs) — a sibling timer waits the
  threshold on the SAME stop_event and POSTs `/api/v1/send` with
  `progress: true` (server suppresses reaction-feedback correlation for
  it) only if the turn is still running. Exactly ONE bubble per turn;
  bubble failures are DEBUG-only and never affect the turn (same
  philosophy as the typing heartbeat). The returned message id
  (`message_id` / legacy `messageId` / defensive `waha.id._serialized`
  digs) is memoized in a bounded per-chat LRU (cap 100, 10-minute
  staleness TTL).
- **Edit-in-place in `send()`**: a fresh pending bubble id is popped
  (consumed exactly once) and carried as `edit_message_id` so the server
  edits the bubble into the reply (bot-scoped, ownership-enforced
  server-side). The server falls back to a plain send internally on edit
  failure / unknown ownership — a 200 always means the text was
  delivered; `edited` / `edit_fallback` response fields are surfaced at
  DEBUG. Transport-level failure of the edit-tagged request retries ONCE
  as a plain send (never lose the reply over the decoration). Media
  sends do not participate; a pending bubble before a media reply is
  left behind as an acceptable residual.
- **Reserved-key hardening**: `edit_message_id` and `progress` joined
  `_RESERVED_BODY_KEYS` so caller metadata cannot inject them.

### Unchanged

- Flag false → no bubble, no edit, no new request fields (v4.3.0
  behavior). Webhook/longpoll inbound, control envelopes, media paths,
  and the v4.2.0/v4.3.0 surfaces are untouched.

### Tests

- `tests/test_status_edit.py`: fast-turn byte-identical path, slow-turn
  single bubble + edit consume, message-id parsing fallbacks, bubble
  failure isolation, edit-tagged transport retry, flag-off plain
  behavior, reserved-key rejection, LRU bound + staleness.

## [4.3.0] - 2026-06-11

Longpoll control envelopes (chatlytics v5.4 P6, gateway half). WhatsApp
users can drive /new /stop /retry conversation commands: the chatlytics
server intercepts them and emits `kind: "control"` envelopes over the
existing longpoll channel — but ONLY to gateways that advertise support,
so pre-4.3.0 gateways never see shapes they would mis-dispatch as text.

### Added

- **Capability negotiation (`caps=control`)**: every longpoll
  `GET /api/v1/bot/updates` now carries `caps=control` alongside the
  existing `cursor`/`timeout_ms` params. Server records it per-poll; no
  response handshake, ack unchanged. This is the ONLY change to the
  longpoll request shape — the v4.2.0 reconnect/backoff ladder and the
  healthy empty-batch path are untouched.
- **Control envelope handling** (`kind == "control"`, chat key =
  `entity_jid`; rides the same seq space and acks exactly like message
  envelopes):
  - `new_conversation` — resets the chat's hermes conversation via the
    gateway runner's own /new machinery (interrupt in-flight turn, clear
    queued work, evict the cached agent, rotate the session-store entry);
    falls back to `session_store.reset_session(session_key)` when the
    runner is unreachable, then to a logged no-op. The destructive-slash
    confirm gate is deliberately bypassed — the chatlytics server owns the
    user-facing command UX.
  - `stop` — real cancellation via the runner's
    `_interrupt_and_clear_session` (interrupts the live agent turn, drops
    pending/queued work); adapter-local fallback signals the per-session
    interrupt event + drops the pending slot and logs clearly what could
    NOT be cancelled.
  - `retry_last` — re-dispatches the chat's last user message through the
    normal inbound dispatch path. Backed by a new bounded per-chat
    last-message memo (LRU, max 128 chats, last message only) recorded on
    every normal message dispatch. No memo for the chat → log + ignore.
- **Forward-compat ignore**: unknown `kind` values and unknown control
  `action` values are logged (WARNING once per distinct value, DEBUG
  after) and IGNORED — never dispatched as message text to the agent.

### Unchanged

- Message envelopes (absent `kind` or `kind == "message"`) flow through
  the existing dispatch path byte-for-byte (plus the retry memo record).
  Webhook mode, ack/cursor semantics, and the v4.2.0 survivability
  surfaces are untouched.

### Tests

- `tests/test_control.py`: caps param on every poll, unchanged message
  dispatch + ack, control routing for all three actions (gateway runner
  path + fallbacks), retry memo recording/LRU bound/no-memo ignore,
  unknown kind/action ignored (and ack still advances), warn-once dedup.

## [4.2.0] - 2026-06-11

Plugin survivability (P3). Kills the "gateway boots with 2 platforms instead
of 3 and the bot goes silent for days" failure class from four sides: a
no-downgrade guard, unmissable boot logging, a `doctor` self-check CLI, and
longpoll reconnect resilience.

### Added

- **No-downgrade guard** (`diagnostics.check_hermes_agent_version`):
  `register()` compares the installed `hermes-agent` against the plugin floor
  (`>=0.14`, lockstep with the pyproject dep floor) and logs a clear ERROR —
  with the `--no-deps` reinstall fix — when the environment has a DOWNGRADED
  hermes-agent (the v4.1.1 `==0.14.0` pin once dragged production
  0.15.1 → 0.14.0 via a plain pip install). Never blocks an otherwise-working
  load; undeterminable versions never flag.
- **Doctor self-check CLI** (`python -m chatlytics_hermes.doctor`): PASS/FAIL
  per check — plugin dir present, token configured, hermes-agent floor,
  `GET /health` reachable, `GET /api/v1/bot/me` token valid (prints bot name),
  `GET /api/v1/bot/updates` longpoll reachable. Exits non-zero on any FAIL.
  Supports `--base-url` / `--token` / `--plugins-dir` overrides.
- **Boot-time loud failure + confirmation**: every partial load failure
  (missing token, unreachable base_url, health non-200, webhook bind failure,
  `register()` raise, token rejected) now emits ONE ERROR line prefixed
  `CHATLYTICS PLUGIN FAILED TO LOAD:` with the reason and the fix — a stable
  grep target. On success, `register()` logs one INFO confirmation and
  `connect()` logs `chatlytics platform registered, authenticated as <bot>`
  via a best-effort `GET /api/v1/bot/me` identity probe (never fails
  connect(); legacy servers / operator-api_key deployments load unchanged).
- **base_url symptom → fix mapping** (`diagnostics.map_connect_error`), used
  by connect(), the longpoll loop, and doctor: timeout → dead Tailscale-style
  IP (use LAN `http://chatlytics.lan:8050` on-prem or
  `https://node.chatlytics.ai`); connection refused → wrong host/port;
  401 → bad/rotated token (rotate via chatlytics admin); 502 → Cloudflare
  tunnel longpoll limit (switch to LAN base_url).

### Changed

- **Longpoll reconnect resilience**: connection refused/reset/timeout, non-200
  responses, AND the chatlytics v5.4 graceful-shutdown signal (empty 200 +
  `Connection: close` on server restart) are now treated as NORMAL retry
  events with a bounded jittered backoff ladder (1s → 2s → 5s → 15s → 30s cap,
  never gives up, reset on success). Logging is state-change-only: one WARNING
  on healthy→degraded (with the actionable `map_connect_error` hint), one INFO
  on recovery — per-attempt records are DEBUG, so a long outage cannot flood
  logs. Healthy path preserved byte-for-byte: a normal empty JSON batch still
  loops immediately without acking; 400 invalid_cursor still resets the cursor.
- `scripts/test.sh` rewritten for the split repo: docker path uses a
  disposable container; the host path no longer runs `pip install` at all
  (pytest `pythonpath=src` makes installs unnecessary), closing the
  plain-install-into-host-venv downgrade vector. README + BETA-INSTALL now
  document the `--no-deps` install rule for existing gateway venvs.

### Tests

- `tests/test_survivability.py` (+30): version-guard comparisons, backoff
  ladder/jitter bounds, error-mapping classifier, state-change logging
  (exactly one WARNING/INFO per transition), empty-200 graceful-shutdown
  handling, healthy-path no-backoff regression, boot identity probe (INFO /
  401-ERROR / 404-silent), register loud-failure, and respx-mocked doctor
  scenarios. Full suite: 169 passed.

## [4.1.5] - 2026-06-07

### Changed

- **Onboarding: `connect()` now tolerates a missing `CHATLYTICS_BOT_TOKEN`**
  (loads degraded + warns) instead of failing gateway boot; data tools return
  a get-a-token prompt (Web UI + CLI routes) on no-token use. Token'd
  deployments unchanged.

## [4.1.4] - 2026-06-06

### Changed

- **Ship as a Hermes user _directory plugin_.** Added a repo-root `__init__.py`
  shim so the repository root is loadable directly via
  `hermes plugins install omernesh/chatlytics-hermes` (clones the repo root into
  `$HERMES_HOME/plugins/chatlytics/`). Hermes imports the root `__init__.py` as
  `hermes_plugins.chatlytics` and calls `register(ctx)`; the shim prepends the
  bundled `src/` to `sys.path` and re-exports `register` + `__version__` from
  `chatlytics_hermes`. Because directory plugins live under
  `$HERMES_HOME/plugins/` (not the venv `site-packages`), the plugin now
  **survives hermes-agent updates** — `setup-hermes.sh`'s `rm -rf venv` no
  longer wipes it. The pip entry-point install is retained for back-compat.
  Pinned `[tool.setuptools]` `packages` / `package-dir` explicitly so the new
  root `__init__.py` does not trip setuptools flat-layout auto-discovery.
  No runtime / behavior change.

## [4.1.3] - 2026-06-06

### Fixed

- **Cron sender (`_standalone_send`) now prefers `CHATLYTICS_BOT_TOKEN`** over
  the legacy `CHATLYTICS_API_KEY`, mirroring `ChatlyticsAdapter`'s `_auth_token`
  precedence (HERMES-V2 / Phase 336). Closes the v4.1.2 MD-01 review finding:
  a token-only cron deployment (`sk_bot_*` set, `api_key` absent) previously
  no-sent silently — the env-config guard tripped on the missing `api_key` even
  with a valid bot token present, and the gateway's `/api/v1/send` rejects an
  empty Bearer. The credential guard + error message now name `BOT_TOKEN` first.
- Added `test_standalone_send_prefers_bot_token_over_api_key` and
  `test_standalone_send_bot_token_only`; isolated existing cron tests from a
  stray `CHATLYTICS_BOT_TOKEN` in the ambient env.

## [4.1.2] - 2026-06-06

Token-only onboarding. The minimal setup is now a single secret —
`CHATLYTICS_BOT_TOKEN`. The gateway URL defaults to
`https://node.chatlytics.ai`, so `CHATLYTICS_BASE_URL` is optional.

### Changed

- **`base_url` now defaults to `https://node.chatlytics.ai`** and is
  optional. Resolution: env `CHATLYTICS_BASE_URL` → config `extra.base_url`
  → DNS default. Applies to the adapter (`ChatlyticsAdapter.base_url`), the
  standalone cron send path (`_standalone_send`), and `ChatlyticsClient`
  (constructor `base_url` now defaults instead of raising on omission — only
  an explicitly-passed empty string still raises).
- **`CHATLYTICS_BASE_URL` removed from `required_env`** (adapter
  `register()`) and moved from `requires_env` to `optional_env` in
  `plugin.yaml`. `CHATLYTICS_BOT_TOKEN` is now the sole required field; the
  one-of auth requirement (BOT_TOKEN or API_KEY) stays enforced at
  `connect()` time.
- **`USER_AGENT`** bumped to `chatlytics-hermes/4.1.2`.

### Fixed

- **Dependency-pin downgrade landmine (critical).** `hermes-agent` pin
  widened from `>=0.14,<0.15` to `>=0.14,<1.0`. The old `<0.15` upper bound
  EXCLUDED the live 0.15.x host, so `pip install`-ing the adapter silently
  **downgraded** Hermes. The adapter imports and runs on 0.15.x; the
  `<0.15`-vs-`<1.0` regression is now guarded by a test in
  `tests/test_register.py`.

## [4.1.1] - 2026-05-29

### Fixed

- **Longpoll `transport error ()` after chatlytics restart.** The longpoll
  GET inherited the client-level `DEFAULT_TIMEOUT_SECONDS=30.0`, leaving only
  ~5s of margin over the server's 25s long-poll hold (`timeout_ms=25000`).
  Every empty poll that the server held the full 25s then occasionally tripped
  an httpx `ReadTimeout` — which stringifies to `()`, producing the
  `longpoll GET transport error (); backing off` log spam and stalling inbound
  pickup. `_poll_loop` now passes an explicit per-request
  `httpx.Timeout(connect=10, read=40, write=10, pool=10)` (read = hold + 15s)
  to the GET, and `ChatlyticsClient.get()`/`.post()` gained an optional
  `timeout` param (defaulting to `httpx.USE_CLIENT_DEFAULT`, so all other
  callers are unchanged). The hold is now a named constant
  `_LONGPOLL_TIMEOUT_MS` shared by the `timeout_ms` query param and the read
  window. The ack POST stays on the 30s default (fast call).

## [4.1.0] - 2026-05-29

v4.1 adds a **longpoll inbound consumer** so the plugin can PULL inbound
messages from chatlytics v4.0 instead of receiving webhook POSTs. This
restores inbound for deployments behind NAT / without a reachable webhook
URL (the bot's `webhook_url` is set to `null`; chatlytics queues envelopes
per-bot and the plugin drains them via long-poll).

### Added

- **Longpoll inbound consumer** (`CHATLYTICS_INBOUND_MODE=longpoll`).
  `ChatlyticsAdapter._poll_loop()` long-polls
  `GET /api/v1/bot/updates?cursor=<opaque>&timeout_ms=25000` and acks
  processed batches via `POST /api/v1/bot/updates/ack {cursor}`. The GET
  does NOT advance the per-bot read pointer — the consumer acks AFTER
  processing every non-empty batch, so an in-flight crash re-delivers
  unprocessed envelopes. Error discipline: exponential backoff (1s→30s)
  on transport/non-200, cursor reset on `400 invalid_cursor`, 30s backoff
  on `401 bot_token_required`; the loop never dies silently and exits
  cleanly on `disconnect()`.
- **`CHATLYTICS_INBOUND_MODE`** env var / `extra.inbound_mode` config key:
  `webhook` (default — existing aiohttp PUSH server, unchanged) or
  `longpoll` (v4.1 PULL transport). In `longpoll` mode `connect()` skips
  the webhook-server startup and spawns the poll task; `disconnect()`
  cancels it.
- **`ChatlyticsAdapter._dispatch_envelope()`** — translates an
  `InboundEnvelope` (`{bot_token, session_id, chat_type, entity_jid,
  sender_jid, text, dispatch, ts}`) into a webhook-shaped body, threads
  the WAHA session via `register_chat_session(entity_jid, session_id)`,
  and dispatches through the existing `normalize_payload` →
  `handle_message` path. `chat_type: "newsletter"` maps to Hermes
  `"channel"`.
- **4 new tests** (`tests/test_longpoll.py`) covering GET-with-cursor,
  envelope→MessageEvent translation + `handle_message` dispatch, ack with
  the returned cursor, `register_chat_session` population, the
  newsletter→channel mapping, `400 invalid_cursor` reset+recovery, and the
  no-ack-on-empty-batch contract.

### Changed

- **Carried-forward Hermes-compat fixes** from the production host's running tree so the
  plugin loads under the installed Hermes and tool dispatch works:
  - Entry point is the **bare module** `chatlytics = "chatlytics_hermes"`
    (NOT `chatlytics_hermes:register`) — the colon form made Hermes'
    `PluginManager` fail to import the plugin.
  - `_make_tool_handler._bound(args=None, **kwargs)` now merges the
    positional `args` dict that `tools.registry.dispatch` passes as
    `handler(args, **kwargs)` (fixes `TypeError: takes 0 positional
    arguments but 1 was given`).
- **Carried-forward P-19 session threading** (also from the production host): `/api/v1/send`
  now includes the WAHA `session` (resolved per-chat from inbound, falling
  back to `CHATLYTICS_SESSION` / `extra.session`); without it chatlytics
  returns `400 "chatId and session are required"`. Added
  `register_chat_session` / `_resolve_session_for_chat`, the inbound webhook
  now records the inbound `session`, and `send()` fails loudly with an
  operator-actionable error when no session can be resolved. `session` is
  now a reserved send-body key.

## [4.0.0] - 2026-05-28

v4.0 plugin release — aligns with chatlytics v4.0 **Multi-Bot Platform**.
Plugin now accepts per-bot bearer tokens (`CHATLYTICS_BOT_TOKEN`) as the
preferred auth mechanism. Legacy `CHATLYTICS_API_KEY` continues to work
as a fallback for one minor cycle so existing deployments migrate without
flag-day pressure.

### Added

- **`CHATLYTICS_BOT_TOKEN`** env var + `extra.bot_token` PlatformConfig
  field as the preferred auth credential (`sk_bot_<43-char-base64url>`
  per-bot bearer issued by `chatlytics bots create`). Resolution
  precedence (highest first): env `CHATLYTICS_BOT_TOKEN` →
  `extra.bot_token` → env `CHATLYTICS_API_KEY` (legacy) → `extra.api_key`.
- **`ChatlyticsAdapter.is_bot_token`** property — boolean predicate that
  reports `True` when the resolved auth token is a bot bearer (either
  because `bot_token` was the explicit source, or the resolved token
  carries the canonical `sk_bot_` prefix).
- **Fingerprint logging on `connect()`** — the adapter logs which
  auth-identity branch (`bot (fp=<8-char-sha256>)` vs
  `operator (legacy api_key, fp=...)`) the gateway connected with.
  Token plaintext NEVER appears in logs (INV-02 token-discipline
  parity with the chatlytics-side `tokenFingerprint` helper).
- **5 new tests** (`tests/test_bot_token.py`) covering the precedence
  matrix, env-vs-extra override semantics, the `api_key` back-compat
  fallback path with a Bearer-header assertion, and the
  `ChatlyticsConnectError` path when neither token is set.

### Changed

- **`USER_AGENT`** in `client.py` bumped from `chatlytics-hermes/2.0.0`
  to `chatlytics-hermes/4.0.0`. (Had been stuck at the v2.0 release
  string through v3.0.x — caught + corrected in this release.)
- **`plugin.yaml`** lists `CHATLYTICS_BOT_TOKEN` in `requires_env`;
  `CHATLYTICS_API_KEY` moved to `optional_env` with a `DEPRECATED in
  plugin v4.0` description prefix.
- **`ChatlyticsAdapter.connect()`** raises `ChatlyticsConnectError`
  with a clear message naming both env vars when no token is
  resolvable. The check happens at connect time (not __init__)
  so partial env loads during gateway registration don't crash
  adapter instantiation.
- **`tests/test_register.py`** version-pin assertions updated to
  `4.0.0` and required-env set updated to the new shape.

### Preserved

- **125/125 tests passing** (120 pre-existing + 5 new bot_token tests).
- **21 Hermes tools** — tool surface unchanged.
- **All v3.0.0 BREAKING changes** (HERMES-13 `get_chat_info` shape,
  HERMES-14 strict JID regex, HERMES-15 unified `send_*(resource=...)`)
  unchanged.
- **HI-01 default-deny upload allowlist** (`CHATLYTICS_UPLOAD_ALLOWED_ROOTS`)
  unchanged.
- **`BasePlatformAdapter` contract coverage** unchanged.

### Migration from 3.x

Existing `CHATLYTICS_API_KEY`-only deployments continue to work without
change — the plugin transparently falls back. To migrate to the
preferred bot-token path:

1. Provision a chatlytics v4.0 bot: `chatlytics bots create --display-name "<bot>"`.
2. Capture the `sk_bot_...` token (returned plaintext exactly ONCE on
   create — see chatlytics CLAUDE.md INV-02).
3. Set `CHATLYTICS_BOT_TOKEN=sk_bot_...` in the Hermes profile's `.env`
   (or `extra.bot_token` in the profile's `config.yaml`).
4. Restart the Hermes gateway. On connect, the adapter logs
   `"chatlytics adapter authenticated as bot (fp=<8char>)"` confirming
   the switch.
5. Once verified, remove `CHATLYTICS_API_KEY` from the profile's env.

The `CHATLYTICS_API_KEY` fallback is retained for one minor cycle
(through plugin v4.1) and slated for removal in plugin v5.0.

## [3.0.1] - 2026-05-18

Cosmetic release — no functional changes, no test changes, no API surface
changes. `pip install chatlytics-hermes==3.0.0` and `==3.0.1` are
behaviourally identical. The bump exists solely so the marketing-flair
description and README tagline land on the PyPI registry page (PyPI bakes
the description into the published artifact and refuses re-uploads of the
same version).

### Changed

- **Package description** (`pyproject.toml`) sharpened to
  "Production-grade WhatsApp for Hermes Agent — full upstream contract,
  21 tools, every media type, via the Chatlytics gateway"
- **README opening** rewritten with a bold superlative tagline, shields.io
  badges (PyPI version, Python compat, license), capability sweep, and
  "Why chatlytics-hermes?" section with bold-led bullets. Inspired by the
  positioning style of the deprecated `waha-openclaw-channel` npm package.

### Preserved (all from 3.0.0)

- 120/120 tests passing (unchanged)
- 21 Hermes tools (unchanged)
- `BasePlatformAdapter` contract coverage (unchanged)
- All Phase 13-18 breaking changes from 3.0.0 (unchanged)

## [3.0.0] - 2026-05-18 (BREAKING)

First public PyPI release of `chatlytics-hermes`. Closes every deferred
breaking-change item from the v2.1 backlog. Two breaking changes affect
the tool surface (`chatlytics_get_chat_info` return shape, strict JID
regex on `chatId` schemas); one breaking change affects the library API
only (adapter `send_*_file` methods collapsed into unified `send_*`).
Tool-surface count unchanged at 21 tools. v2.1 → 3.0 callers using only
the MCP tool surface need only the two tool-shape migrations; library
callers using `adapter.send_*_file` must additionally migrate to the
unified `send_*(resource=...)` form. See `### Breaking` subsections
below for migration guidance.

### Breaking

- **`get_chat_info` return shape** (HERMES-13): `ChatlyticsAdapter.get_chat_info`
  now returns `dict | None` (chat-found or legitimate-empty) and raises
  `ChatlyticsLookupError(code, message)` on transport/auth/server/validation
  errors. The v2.1 bare-`{}` return on errors is gone. Tool-layer callers
  use the new `chatlytics_get_chat_info` wrapper which returns
  `{success: bool, ...}` with error responses additionally including
  `_error: "<machine_code>"`. Codes: `transport_error`, `auth_error`,
  `server_error`, `validation_error`, `unknown_error`. **404 from the
  gateway for an unknown chatId is `validation_error`** (NOT a legitimate
  empty). Closes v2.1 deferred item 1.

- **Strict JID regex on `chatId` schemas** (HERMES-14): all 15
  chatId-bearing tool schemas in `chatlytics_hermes.tools` now enforce
  the WhatsApp JID format `<id>@<suffix>` where suffix is one of
  `c.us` (1:1), `g.us` (groups), `lid` (NOWEB linked-id), or
  `newsletter` (channels). The v2.1 permissive accept-set (which let
  bare phones and display names pass through) is gone. The regex
  matches the sibling JS bundle's canonical `looksLikeJid`:
  `/@(c\.us|g\.us|lid|newsletter)$/i`. Callers must pre-resolve
  names/phones to a JID via `chatlytics_search` before invoking any
  chatId-bearing tool. **`messageId` validation is unchanged** -- the
  JS canonical bundle does not regex-validate messageIds; the Python
  plugin matches. Closes v2.1 deferred item 2.

- **Library API: adapter `send_*` unified resource shape** (HERMES-15):
  `ChatlyticsAdapter.send_image_file` is **removed**. The unified
  `adapter.send_image(chat_id, resource: str | Path | bytes, ...)`
  auto-detects which branch to use:
  - `http://` / `https://` string -> `mediaUrl` passthrough (no upload)
  - `Path` object -> local file upload (allowlist-enforced)
  - `str` whose path exists -> local file upload (parity with `Path`)
  - `bytes` / `bytearray` -> raw upload
  - anything else -> `SendResult(success=False, error="Invalid resource: ...")`

  The other media methods (`send_animation`, `send_voice`, `send_video`,
  `send_document`) have their second positional parameter **renamed to
  `resource`** and their type hint broadened to
  `Union[str, Path, bytes, bytearray]`. **Tool surface unchanged** --
  `chatlytics_send_image` and the other four media tools keep their
  schemas and external behavior; the `_file` companion at the adapter
  layer is the only break. The `CHATLYTICS_UPLOAD_ALLOWED_ROOTS`
  default-deny allowlist (HI-01) is preserved on every file branch.

  Direct access to `adapter.send_image_file` raises a clear
  `AttributeError` pointing at `send_image` -- the base class's
  text-fallback default is explicitly blocked via `__getattribute__`
  to prevent silent degradation of v2.x photo sends to text bubbles.

  **Migration:** replace `adapter.send_image_file(chat_id, path, ...)`
  with `adapter.send_image(chat_id, Path(path), ...)` (or just
  `adapter.send_image(chat_id, path, ...)` -- the auto-detector
  handles existing string paths). Keyword-arg callers using
  `image_url=...` / `audio_path=...` / `video_path=...` /
  `animation_url=...` / `file_path=...` must switch to `resource=...`.
  Direct callers of the removed `send_image_file` symbol see an
  `AttributeError` on upgrade by design; this is a clean break with
  no deprecation wrapper per the operator's lifted-lock preference.
  Closes v2.1 deferred item 3.

### Added

- **`scripts/smoke.sh --cached` flag** (HERMES-16): caches the
  `hermes-agent` wheel between smoke runs via `pip download` to
  `.smoke-cache/` + `pip install --no-index --find-links=.smoke-cache/`.
  Falls back to network if cache miss or corruption. Non-breaking,
  opt-in via the new `--cached` flag (default behavior unchanged).
  Cache invalidates automatically when the pinned `hermes-agent` tag
  changes. Closes v2.1 deferred item 4.
- **`.planning/HERMES-API-AUDIT.md`** (HERMES-17): inventory of every
  `hermes.*` import in `chatlytics-hermes` and the 0.14 module/version
  it came from, plus the likely breaking surface for a future 0.15.
  Pure documentation; no code changes. Closes v2.1 deferred item 5
  (downgraded scope -- hermes 0.15 doesn't exist yet).

### Internal

- **Cosmetics sweep** (HERMES-18): closed six explicitly-deferred
  LOW/INFO nits from the v2.1 audit -- `_send_typing_once` docstring
  + `metadata` kwarg signature parity, `_RESERVED_BODY_KEYS` module
  constant lift-out, deliberate-redundancy comments above
  `minLength: 1` in `chatId`/`messageId` schemas, audit-doc whitespace
  + wording cleanup. **Zero behavior change** -- the 21-tool surface,
  the response shapes, and the request-layer semantics are identical
  to v2.1.x. Test count exactly preserved at 120/120.

### Migration from 2.x

If you call the MCP tool surface only:

1. **`chatlytics_get_chat_info`** -- callers checking
   `result.get("success") is False` to detect "chat not found" must
   now check `result.get("chat") is None` (success path). Error
   detection: `result.get("success") is False and result.get("_error")`
   surfaces the machine-readable code (`transport_error`, `auth_error`,
   `server_error`, `validation_error`, `unknown_error`).
2. **`chatId` validation** -- bare phone numbers and display names
   are now rejected at the schema layer. Resolve to a JID via
   `chatlytics_search` first, then pass the `@c.us`/`@g.us`/`@lid`/
   `@newsletter` JID to chatId-bearing tools.

If you call the Python adapter directly (library users):

3. **`adapter.send_image_file` / `send_animation_file` /
   `send_video_file` / `send_file_file`** -- removed. Use
   `adapter.send_image(chat_id, resource=...)` etc. The `resource`
   argument auto-detects URL vs local-path. `Path` objects,
   existing path strings, `bytes`, and `bytearray` are all accepted.
   The `CHATLYTICS_UPLOAD_ALLOWED_ROOTS` default-deny allowlist
   from v2.1 is preserved.

## [2.1.0] -- 2026-05-17

Tech-debt resolution + critical safety fixes carried over from the v2.0
milestone-wide reviews. **Additive, not breaking.** v2.1.0 is a drop-in
upgrade from v2.0.0 -- the 21-tool surface, the `BasePlatformAdapter`
contract, the `register(ctx)` entry point, and every public API signature
stay identical. Internal `_keep_typing` shape changed to match the
upstream base coroutine signature; in-plugin callers transparently use
the new `_typing_scope` async-cm helper, so no external migration is
required.

### Security

- **BL-01 (BLOCKER) fixed.** `_keep_typing` was an `@asynccontextmanager`
  in v2.0, but the upstream Hermes base calls it as
  `asyncio.create_task(self._keep_typing(chat_id, metadata=..., stop_event=...))`
  -- which would have crashed on the first production inbound message
  with a `TypeError` (async-cm return value is not awaitable; chatlytics
  also didn't accept the `metadata` kwarg). The fix rewrites the method
  as a plain coroutine matching the base signature
  `(self, chat_id, interval=30.0, metadata=None, stop_event=None)` and
  extracts a new `_typing_scope` async-cm helper for the in-plugin tool
  handler ergonomics. Hidden in v2.0 because `tests/test_inbound.py`
  replaced `handle_message` with a recorder and never exercised the
  base path.
- **HI-01 (HIGH) fixed.** Tool surface exposed an arbitrary local-file
  read primitive: the 5 media tools accepted `filePath` with zero
  validation, so a prompt-injected `chatlytics_send_file(filePath="/etc/passwd")`
  would have exfiltrated arbitrary host files to Chatlytics. v2.1.0
  introduces a new env-configured allowlist
  `CHATLYTICS_UPLOAD_ALLOWED_ROOTS` (OS-pathsep-separated absolute
  paths). When unset, local-file uploads are default-deny; every
  `filePath` value must resolve under a configured allowed root or the
  tool returns `{"success": False, "error": "..."}` without opening or
  uploading the file. URL-based uploads via `mediaUrl` are unaffected.
- **HI-03 (HIGH) fixed.** Two of six media overrides
  (`send_image`, `send_animation`) dropped `**kwargs` in v2.0, making
  the plugin brittle to upstream `BasePlatformAdapter` signature
  evolution (subsequent base-class kwargs would have been silently
  unsupported). v2.1.0 brings all six media overrides to a consistent
  shape with `**kwargs: Any` swallowed for forward-compat.

### Added

- `CHATLYTICS_UPLOAD_ALLOWED_ROOTS` env var -- OS-pathsep-separated
  absolute paths under which media tools may read local files (default
  deny when unset). See README "Security: filePath upload allowlist".
- `scripts/smoke.sh --fast` flag -- host-venv pytest only, no docker.
  ~10-20s vs ~60-90s for the full dockerized smoke. Opt-in; default
  behavior unchanged for release-gate use.
- `pip install --retries 3` on the dockerized smoke step -- transient
  GitHub outages no longer look like plugin bugs.
- `tests/test_live_loader.py` -- gateway-loader integration smoke
  asserting `register(ctx)` runs against a real `PluginContext`-shaped
  registry and all 21 tools land. Closes the test-harness gap that hid
  BL-01.
- `tests/test_concurrency.py` -- regression guard for the v2.0
  `_resolve_media_url` `asyncio.to_thread` fix; verifies concurrent
  media-tool calls don't serialize on file I/O.
- `tests/test_observability.py` -- caplog-based assertions on log
  levels, dropped-metadata WARNINGs, and api-key/Bearer-token absence
  from log records.
- `webhook_path` validation in `ChatlyticsAdapter.__init__` -- rejects
  empty, missing leading slash, contains `?` / `#`, or collides with
  the reserved `/health` route. Raises `ValueError` at construction
  (fail-fast, matches Hermes conventions).
- Conftest session-autouse `platform_registry` fixture is now
  teardown-clean: snapshots the registry at session start, restores at
  session end. Two pytest runs in succession produce identical results.
- `tests/_fixtures.py::FakePlatformConfig` -- single source of truth
  for the test fake; previously duplicated across 7 test files.

### Changed

- `send_typing` transport-error log level: WARNING -> DEBUG (log
  hygiene; users were seeing routine gateway flakiness at WARN). The
  WARNING level is reserved for truly unexpected states.
- `chatlytics_login` semantics: when the upstream API returns
  `{"success": True, "webhook_registered": False}`, the tool now
  returns `{"success": False, "error": "webhook_registered=false"}`
  -- aligns with the Chatlytics Claude Code MCP bundle's behavior so
  agents on either surface see consistent results.
- Success-shape coercion is now a single canonical helper used by
  `_make_send_result`, `_standalone_send`, and `tools._ok` (MD-01
  cross-phase consistency dedup). Identical observable behavior across
  all three call sites.

### Fixed

- Silent `ctx.get_platform("chatlytics")` failures inside
  `_make_tool_handler` now emit a DEBUG log so operators can diagnose
  toolset misconfiguration without attaching a debugger.
- `send()` reserved-name metadata keys (e.g. caller passing `chatId`
  or `text` in `**extras`) now emit a WARNING per dropped key instead
  of silently discarding.
- `plugin.yaml` `optional_env` descriptions no longer leak internal
  phase identifiers (`(HERMES-03)`, `(HERMES-04)` stripped). Closes
  PR-review **MED-04** -- end users in `hermes config` UI now see
  feature-oriented descriptions instead of milestone metadata.
- Conftest cross-test pollution: re-running the suite twice in a row
  no longer leaves a dirty platform registry between runs.

### Docs

- README has a `## What's new in v2.1` section near the top calling
  out the security fixes and the upgrade recommendation.
- README "Tool catalog" clarifies the `chatlytics_actions` (GET
  gateway action catalog) vs `chatlytics_dispatch` (POST generic
  action invocation) semantic split (closes 05-MED-01 docs).
- README has a `## Known issues` section documenting that
  `filename` for URL-path documents may or may not be honored by the
  Chatlytics gateway (closes 04-LOW-02 docs; tracks upstream).

### Test infra

- Conftest teardown contract added (closes 02-MED-02).
- `_FakePlatformConfig` consolidated into `tests/_fixtures.py`
  (closes PR-review cross-cutting fixture-duplication nit).
- 88 tests total (was 65 in v2.0): +12 live-loader, +5 path-traversal
  negatives, +3 concurrency, +7 observability, -4 retired duplicates.

### Internal

- Log hygiene sweep across `adapter.py`, `client.py`, `tools.py`,
  `inbound.py` -- no api_key or full phone numbers surface in any log
  record (verified by `tests/test_observability.py::test_no_api_key_in_any_log_record`).
- Documented loader contract findings in
  `src/chatlytics_hermes/__init__.py` docstring (Phase 7).
- `_typing_scope` async-cm extracted so in-plugin tool handlers keep
  `async with self._typing_scope(chat_id):` ergonomics while the
  base-callable `_keep_typing` matches the upstream coroutine
  contract.

**Recommended for all users.** v2.0.0 has known BLOCKER + HIGH
security issues fixed in this release.

## 2.0.0 (2026-05-17) -- BREAKING

Full rebuild of `chatlytics-hermes` as a first-class Hermes Agent plugin
against `hermes-agent==0.14` (tag `v2026.5.16`). v1.x was a standalone
duck-typed shim that never published to PyPI; v2.0 is a clean break with
no migration burden (no users to migrate).

### Removed

- `ChatlyticsAdapter` standalone class (duck-typed shim flavor).
- Flask-based inbound webhook server / Flask background thread.
- All v1.x duck-typed surface (custom `connect`/`disconnect` signatures,
  `start_webhook_server`, `on_message` decorator).
- `flask` runtime dependency.
- Phase-169 "vendor into the production Hermes monorepo" guidance from the README
  -- v2.0 IS the in-Hermes-plugin pattern.

### Added

- `BasePlatformAdapter` subclass (`src/chatlytics_hermes/adapter.py`) that
  fits the canonical Hermes v0.14 plugin contract.
- `register(ctx)` entry point exposed at
  `[project.entry-points."hermes_agent.plugins"]`
  (`chatlytics = "chatlytics_hermes:register"`) for auto-discovery.
- aiohttp inbound webhook server started inside `connect()` and stopped
  inside `disconnect()` -- same event loop as outbound sends.
- HMAC-SHA256 `X-Chatlytics-Signature` verification on inbound webhooks
  (env: `CHATLYTICS_WEBHOOK_SECRET`).
- Six media handlers: `send_image`, `send_voice`, `send_video`,
  `send_document`, `send_animation`, `send_image_file`.
- `_keep_typing` 30 s async-contextmanager heartbeat for long-running
  tool handlers; fires immediately on enter and re-fires every 30 s.
- Cron-delivery hook: `standalone_sender_fn` +
  `cron_deliver_env_var="CHATLYTICS_HOME_CHANNEL"` for unattended
  notification delivery from Hermes cron jobs.
- **21 Hermes tools** registered via `ctx.register_tool(...)` under the
  `chatlytics` toolset:
  - 10 messaging (`send`, `reply`, `react`, `edit`, `unsend`, `pin`,
    `unpin`, `read`, `delete`, `poll`)
  - 5 media (`send_image`, `send_voice`, `send_video`, `send_file`,
    `send_animation`)
  - 3 directory/search (`directory`, `search`, `actions`)
  - 3 sessions/health (`health`, `login`, `dispatch`)
- Every tool schema is JSON Schema Draft 2020-12 + validated under
  `jsonschema.Draft202012Validator` at test time.
- `aiohttp>=3.9,<4` and `jsonschema>=4,<5` runtime dependencies.
- `plugin.yaml` manifest with `requires_env` / `optional_env` blocks for
  the Hermes config UI.
- `scripts/smoke.sh` -- dockerized clean-room verification script.
- 45 tests (5 register + 8 outbound + 9 inbound + 8 media + 3 cron +
  11 tools + 1 concurrency regression).

### Changed

- Minimum `hermes-agent` is now `>=0.14,<0.15` (was `>=0.11`).
- `httpx>=0.27,<1` (was unpinned).
- Package version bumped to `2.0.0`.
- Local-file branch of `_resolve_media_url` now reads via
  `asyncio.to_thread` (fixes 04-REVIEW MED-02 / surfaced in 05-REVIEW
  MED-02) so concurrent media-tool invocations no longer stall the
  event loop on multi-MB file reads.

### Migration

**None.** v1.x was never published to PyPI; there are no installed users
to migrate. Anyone on a pre-2.0 git install should rebuild against the
v2.0 plugin contract from scratch.

## 1.1.0 (2026-04-27)

- Verified compatible with `hermes-agent==0.11.0` (tag `v2026.4.23`).
- Removed bogus `[project.entry-points."hermes.adapters"]` block from
  `pyproject.toml` — Hermes's plugin entry-point group is `hermes_agent.plugins`
  and is meant for tools/hooks/commands, not platform adapters; platform
  adapters are hardcoded in `gateway/run.py:_create_adapter()` per
  `gateway/platforms/ADDING_A_PLATFORM.md`.
- Stripped the `from hermes_agent import Agent / Agent(platform=adapter)`
  README snippet — that API does not exist in upstream Hermes. README now
  documents the standalone-shim use case and points at phase 169 for the
  in-monorepo vendor pattern.
- Stashed unmerged WIP test files (`tests/test_actions.py`,
  `tests/test_in_reply_to.py`, `tests/test_inbound.py`) into
  `.wip-stash/` — they imported symbols that never landed
  (`LAST_INBOUND_MAX_ENTRIES`, `MESSAGE_DEDUP_MAX_ENTRIES`,
  `_default_session`, `webhook_secret` ctor param, `send_image`,
  `send_voice`) and broke `pytest` collection. Baseline test count back to
  the 12 that actually run against the shipped adapter.

## 1.0.0 (2026-04-20)

- Initial release
- Hermes Agent platform adapter for Chatlytics WhatsApp gateway
- Async HTTP client (httpx) for outbound messaging
- Flask webhook server for inbound messages
- Send messages, typing indicators, and chat info queries
- Bearer token authentication
