"""What an agent sees when it calls a Relay tool.

Clients that show results to a model (the MCP shim, the Pi extension) name the tool in an
X-Relay-Tool header, and the server answers with the text for the model. Everything else keeps the
plain JSON API. Keeping this on the server gives every harness the same text, and a wording change
needs no client update.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable


def clock(t: float) -> str:
    d = datetime.fromtimestamp(t)
    return d.strftime("%H:%M") if d.date() == datetime.now().date() else d.strftime("%b %d %H:%M")


def _sentence(text: str) -> str:
    text = text.strip()
    return (text[:1].upper() + text[1:]).rstrip(".") + "." if text else ""


def delivery(granted: str, reason: str | None) -> str:
    """Whether the recipient is being woken, in plain words."""
    if granted == "immediate":
        return "Relay is waking the recipient to read it. They have not replied or agreed to anything yet."
    if reason:
        return f"The recipient was not woken. {_sentence(reason)}"
    return "It is in the recipient's inbox."


def person(p: dict[str, Any]) -> dict[str, Any]:
    """One participant, without empty fields and Relay's own bookkeeping."""
    keys = ("id", "username", "assignment_label", "application", "responsibilities", "description", "model",
            "harness", "harness_profile", "host", "kind", "status", "is_self")
    return {k: p[k] for k in keys if p.get(k) not in (None, "")}


def sent_dm(out: dict[str, Any]) -> dict[str, Any]:
    m = out["message"]
    if out["recipient_id"] == "thomas":
        said = "Thomas sees it in Relay's web page."
    else:
        said = delivery(m["granted_delivery"], m["downgrade_reason"])
    return {"sent": m["id"], "to": out["recipient_id"], "delivery": said}


def posted(out: dict[str, Any]) -> dict[str, Any]:
    m = out["message"]
    res: dict[str, Any] = {"posted": m["id"], "channel": f"#{out['channel']}"}
    if m["mentions"]:
        res["notified"] = [{"id": x["participant_id"], "name": x["display_name"],
                            "delivery": delivery(x["granted_delivery"], x["downgrade_reason"])} for x in m["mentions"]]
    return res


def unread(items: list[dict[str, Any]]) -> str:
    if not items:
        return "No unread messages."
    parts = []
    for m in items:
        if "transcript" in m:
            parts.append(m["transcript"])
            continue
        body = m["body"].replace("\n", "\n    ")
        answers = f" (answers your message {m['reply_to']})" if m.get("reply_to") else ""
        parts.append(f"[Relay DM | From: {m['sender_name']} ({m['sender_id']})]\n\n"
                     f"[{m['id']} | {clock(m['created_at'])}]{answers} {body}\n\n"
                     f"If a response is needed, reply with send_dm to {m['sender_id']}.")
    return "\n\n".join(parts)


VIEWS: dict[str, Callable[[Any], Any]] = {
    "who_is_online": lambda rows: [person(p) for p in rows],
    "get_agent_description": person,
    "set_my_description": person,
    "send_dm": sent_dm,
    "post_to_channel": posted,
    "get_unread_messages": unread,
}


def view(tool: str, data: Any) -> Any:
    return VIEWS[tool](data) if tool in VIEWS else data
