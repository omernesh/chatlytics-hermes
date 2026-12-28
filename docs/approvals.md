# Owner-DM approvals & clarify questions (v4.5.0)

> Applies to plugin **v5.16.0**. Server counterpart: chatlytics v5.4 P8
> (`POST /api/v1/bot/questions` + `question_resolved` control envelopes).

Dangerous-command approvals and agent clarify questions are routed to the
bot's **paired owner DM** on WhatsApp — never to the triggering chat. The
owner replies there:

```
/approve <id>      → approval granted (one-shot)
/deny <id>         → approval denied
/answer <id> <text> → clarify answered
```

The answer needs the id, and the plugin adds a line to the question that says so. It can be a new
message or, from server 6.381.5 on, a reply that quotes the question.

The resolution rides back to the gateway as a `question_resolved` control
envelope on the bot stream. **This flow requires pull mode**
(`inbound_mode: longpoll`, the old name) — `question_resolved` rides the
`control` capability, and the
server refuses question POSTs from gateways that didn't advertise it
(409 `gateway_not_control_capable`).

## Wire contract

```
POST /api/v1/bot/questions   (bot bearer auth)
  { type: "approval"|"clarify", text: str (<=2000),
    request_id: str 8..64 [A-Za-z0-9_-], chat_id: str,
    ttl_s?: int 60..86400 }
  201 → {request_id, short_id, status:"pending", expires_at}
  409 gateway_not_control_capable / owner_unresolved / duplicate_request_id
  429 too_many_pending_questions
  502 owner_delivery_failed (row rolled back — safe to retry once)

control envelope:
  { kind:"control", action:"question_resolved", request_id,
    resolution:"approved"|"denied"|"answered", answer?: str, ... }
```

The plugin posts `ttl_s` aligned to its own wait (+60s margin,
server-clamped to 60..86400) so dead questions don't linger in the owner DM
long after the gateway-side wait has resolved.

## Exec approvals: `send_exec_approval` (runner hook)

The Hermes runner looks for this support **on the adapter class** when a dangerous
command is pending, and then calls `send_exec_approval`. hermes-agent 0.22 and later
look for `_send_exec_approval_prompt`, earlier ones for `send_exec_approval` itself. The
plugin has both. Before 5.9.1 it lacked the first, so on those versions every approval was
plain text in the chat it came from (#139). The adapter:

1. Builds `"{description}:\n{command}"`. The server takes 2000 characters, so a longer
   command is cut at the end and ends in `…`. The line on how to answer is kept.
2. Registers the pending question **before** POSTing (so a
   `question_resolved` envelope racing the POST response can never orphan
   the owner's reply), then POSTs `type:"approval"`.
3. On 201, returns `SendResult(success=True, message_id=request_id)` — the
   runner waits. When the owner's `/approve` or `/deny` arrives, the
   resolution maps approved→`"once"` / anything-else→`"deny"` into
   `tools.approval.resolve_gateway_approval(session_key, choice, request_id=…)`.

**An answer reaches the request the owner was shown, or none.** The plugin passes on the id that hermes-agent gives each
request. Versions before 0.22.6 pass none, so there the plugin finds the waiting request itself. When it has timed out,
was asked before a restart, or can't be told from another one, nothing is approved, and the owner gets a message that
says so. The server's own "approved" only means that it passed the answer on. A late `/answer` gets a message too.

hermes-agent 0.18 and later hides secrets in the command it shows. If two waiting commands differ only in the secret,
versions before 0.22.6 can't tell which one was shown, so neither is approved.

**Fail-closed:** an unresolved approval times out to **DENY**.

**If the question can't be posted,** the adapter logs an ERROR and the runner asks in the
triggering chat as text, to be answered with a typed `/approve` or `/deny`. The answer reaches
the runner when the server passes these commands on. It does so while none of its own questions
is open (omernesh/chatlytics.ai#2394). An earlier server version keeps them, and then the
approval times out to deny. From plugin version 5.16.0 on that works. The server puts a safety line in front of every
message, so before, hermes-agent took the owner's `/approve` for an ordinary message. The plugin now passes on only
what was typed, for `/approve` and `/deny` from the owner (`allow_admin_from`, in groups `group_allow_admin_from`), also
as a reply to the prompt. By webhook only when the webhook is signed.

## How long an approval waits

hermes-agent waits `approvals.timeout` seconds and then denies. Its default is 300, but an
older `config.yaml` can still say 60. On WhatsApp the question first has to be seen on a phone, so
allow some minutes:

```
hermes config set approvals.timeout 300
```

hermes-agent 0.14 uses `approvals.gateway_timeout` for this (default 300). The plugin changes neither.

## Clarify questions: `send_clarify`

Same POST flow with `type:"clarify"`; choices are rendered as a numbered
list plus "Answer with the option number or your own text.". The answer
arrives via the owner-DM `/answer` →
`tools.clarify_gateway.resolve_gateway_clarify(clarify_id, answer)`. This
path deliberately does **not** `mark_awaiting_text` — the answer comes from
the owner DM, not from the next message in the triggering chat.

- **POST failure** delegates to the BASE in-chat numbered-text fallback
  (which *does* `mark_awaiting_text`). Plain text is not slash-intercepted
  by chatlytics, so unlike the approval fallback this degradation actually
  works.
- **Owner denial** resolves the clarify with the empty string — the
  harness's own no-response sentinel — unblocking the agent thread
  immediately instead of pinning it for the full clarify timeout.

## Awaitable primitives: `ask_approval` / `ask_clarify`

For tooling and library callers, the adapter exposes asyncio-future-backed
primitives:

```python
approved: bool = await adapter.ask_approval(
    "Deploy v5 to production?", chat_id, timeout_s=300.0
)
answer: str | None = await adapter.ask_clarify(
    "Which environment?", chat_id, timeout_s=300.0
)
```

- `ask_approval` returns `True` **only** on resolution `"approved"`;
  denied, timeout, and POST failure all return `False` (**fail-closed
  DENY**).
- `ask_clarify` returns the owner's answer string on `"answered"`, else
  `None`.

## Robustness contract (v4.5.1/v4.5.2 hardening)

- Pending entries (and ask-primitive futures) are registered **before** the
  POST, keyed by `request_id` (uuid4 hex), so a racing resolution can never
  be orphaned.
- Transport-error / unknown POST outcomes **keep** the entry — the question
  may have been delivered; the owner's reply still resolves it, and the wait
  timeout / registry TTL cleans up. Only a definitive server rejection pops
  it.
- `409 duplicate_request_id` means "the question already exists — keep
  waiting", not failure. `502 owner_delivery_failed` retries exactly once
  with the **same** `request_id` (the server rolls the row back first).
- A **duplicate** `question_resolved` envelope (entry already popped) is
  warn-ignored — first resolution stands, no `InvalidStateError`.
- The pending-question registry is bounded: cap 64 (FIFO-evict with a
  WARNING — an evicted question can no longer be resolved and times out
  fail-closed), 2h stale-prune on insert. Unknown/expired `request_id`s warn
  once then DEBUG.
- Harness drift tolerance: if the installed hermes-agent lacks
  `tools.approval` / `tools.clarify_gateway`, the resolution is logged as
  undeliverable (the wait times out on its own) without breaking control
  routing for other actions.
