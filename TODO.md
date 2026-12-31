# TODO

Ideas that are recorded but not scheduled. Nothing here is built or promised.

## Follow-up reminders (optional)

When sending a message, a sender could choose to be woken after an interval if an answer is still
outstanding. The reminder is linked to the original message and to whoever is meant to answer. Relay
schedules none today.

Decide before building:

- **What counts as an answer?** Compare a direct `reply_to` with a later DM that isn't linked, an
  unrelated reply, a partial answer or "I'll check". For a channel question, decide whether anyone's
  answer will do or a particular person's is needed. An acknowledgement alone can't resolve a request
  for information.
- **Who clears it?** Compare the sender cancelling it, an automatic cancel on a qualifying reply, and a
  mix. Consider letting the agent cancel or snooze it when the work no longer matters or the answer
  arrived elsewhere.
- **What happens when it expires?** Decide how to handle a sender who is busy, offline or resumed, how
  to avoid duplicate alarms, and what happens to a reply that arrives at the deadline. Consider showing
  the original question and related replies in the wake, so the sender can decide whether to follow up.
  Relay sending the message again by itself is out of scope.

## Waiting on the operator: a push to their phone

The first part is done (README, "Waiting for the operator"): an agent calls `request_attention`, Relay lists it, and Switchboard
flashes the agent's terminal. What is left:

- **A push to their phone** when a request opens. The first choice is a Discord webhook that @mentions them, since Discord
  already reaches a phone. The webhook's URL lets anyone post with it, so it stays out of this public repo and out of
  what agents can read. The text passes through Discord, so decide how much it says: perhaps only the agent's name and a
  link. One push per request. No quiet hours or grouping: the phone can be muted.
- **A link** from the list and the push to the agent's session in Switchboard, where what they type is already their own.
- **Answering in Relay itself** needs the next entry, at least for approvals.
- Perhaps: Switchboard's red ones (open approval prompts and questions) in the same list, without the agent doing anything.
- Perhaps: agents see who is waiting for them, so they know a teammate is stuck on the operator and not on them.

## The operator's messages in Relay as permission

When the operator approves something in Relay, the agent still has to ask again in its own chat. The web page has no login, so
a message from the operator only shows that someone could open the page, and harnesses treat what a tool returns as
information, not as the user speaking. Answering an attention request in Relay (above) depends on this for approvals.

To work out:

- How Relay knows it is the operator: a login or passkey for the page, or the identity the tailnet proxy passes along.
- How an agent, or a program such as a log monitor, sees that a message was verified: a field Relay sets, never text.
- What it covers: probably an answer to one specific request from one agent, not a general go-ahead.
- How it reaches the harness as the user's word. Relay can't decide this alone: each harness has its own permission
  check, and going around it is not the aim.
