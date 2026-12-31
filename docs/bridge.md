# Relay on Harness Bridge

How `relay-bridge` and `relay-shim` use [Harness Bridge](https://github.com/t-hem/harness-bridge), a session binding
that each harness adapter offers in the same form. The README describes what this means in use (Delivery).

- **`relay-bridge`**, a small per-host Relay process (systemd user unit, like
  `relay-switchboard-sync`), using the Python client `harness_bridge`:
  - every few seconds, `list_bindings()` from the local registry; for each new binding: `hello`
    (role subscriber, client "relay"), `snapshot`, `subscribe`;
  - events become the reports Relay's server already takes: `conversation.changed` (and the first
    snapshot with a conversation) → `POST /v1/sessions/start` (harness = adapterId, session_id =
    conversationId, source from the reason, cwd, model, profile); `turn.started` /
    `turn.completed` / `turn.failed` → `POST /v1/sessions/turn`; `session.ended` →
    `POST /v1/sessions/end` with `hadActivity`;
  - wakes: long-polls `POST /v1/sessions/wait` per conversation and hands each wake to the binding
    with `deliver` (mode immediate, conversationId set, idempotency key from the wake's message
    IDs);
  - context: `inject_context("relay.identity", ..., "everyTurn")` and
    `inject_context("relay.inbox", notice, "nextAction")` (falls back to nextTurn without the
    capability), re-set after every attach and conversation change.
  - Because it reads local sockets, it works on hosts without Switchboard.
- **relay-shim** finds its session through `HARNESS_BRIDGE_SOCKET` + `whoami` (peer-credential
  checked) and registers with the conversation it names.
  Without a binding it is matched by process ancestry.
- Relay's own hooks and Pi extension are the fallback for a session without a binding.
