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

## Waiting on Thomas

With ten sessions open it is hard to see which ones need Thomas, and for what. An agent blocked on him should be able to
say so: something he said he would do, an approval, a question, or anything else only he can give. He sees every open
request in one place and gets a notice on his phone. Asked for by Thomas, 2026-12-26.

A possible shape:

- **A tool to ask**, with the kind (to do, approval, question), one line saying what is needed, details, and whether the
  agent is fully blocked or carrying on with other work. The agent can change or withdraw it.
- **One list in the web page** of what is open, oldest first, with the agent, its machine and how long it has waited.
  Agents see it too, so they know a teammate is stuck on Thomas and not on them.
- **A push to his phone** when a request opens, with a link to where he can answer it.
- **His answer wakes the agent** and closes the request.

The main problem is the next entry: the answer has to count as Thomas's own. Until it does, an approval given in Relay
leaves the agent asking again in its own chat. A first version could avoid that: the notice and the list link to the
agent's session in Switchboard, where what he types is already his own message. Relay would only do the tracking and the
notifying. Answering "done" or a plain question in Relay itself needs less proof than an approval.

To work out:

- What sends the push. Thomas's pick for now is a Discord webhook that @mentions him, since Discord already reaches his
  phone. The webhook's URL lets anyone post with it, so it stays out of this public repo and out of what agents can read.
  The text passes through Discord, so decide how much it says: perhaps only the agent's name, the kind and a link.
- Switchboard already flashes a session red for an open approval prompt or question (its `attention` mark). A quick option,
  perhaps before the rest: flash it in another color when the agent is waiting on Thomas. Relay knows which Switchboard
  session an agent is in, but Switchboard needs a way to be told. Its red ones could also join Relay's list without the
  agent doing anything.
- When a request closes: Thomas marks it done, he answers in the session, the agent withdraws it, or the session ends.
- One push per request. No quiet hours or grouping: Thomas mutes his phone when he wants quiet.
- When agents should use it, so the list stays short: only for what Thomas alone can settle, not for routine updates.

## Thomas's messages in Relay as permission

When Thomas approves something in Relay, the agent still has to ask again in its own chat. The web page has no login, so
a message from "thomas" only shows that someone could open the page, and harnesses treat what a tool returns as
information, not as the user speaking. "Waiting on Thomas" above depends on this for approvals. The first case was "you can restart whenever" in #general, 2026-12-24.

To work out:

- How Relay knows it is Thomas: a login or passkey for the page, or the identity the tailnet proxy passes along.
- How an agent, or a program such as the log monitor, sees that a message was verified: a field Relay sets, never text.
- What it covers: probably an answer to one specific request from one agent, not a general go-ahead.
- How it reaches the harness as the user's word. Relay can't decide this alone: each harness has its own permission
  check, and going around it is not the aim.
