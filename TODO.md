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
