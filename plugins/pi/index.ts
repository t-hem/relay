// Relay extension for Pi: joins each Pi session to Relay with a stable identity,
// adds Relay's tools as native Pi tools, and mentions new unread messages at the
// agent's next prompt or tool result. Immediate DMs and @mentions wake the agent
// with a Relay prompt (a follow-up turn), held while Thomas is typing.
//
// Pi runs extensions in its own process and knows the session ID, so this file
// does the work of both the MCP shim and the lifecycle hook the other harnesses
// use. It registers a shim with this process as its "harness" and reports the
// session with the same process, so Relay binds the two on that PID.
//
// Install: link this folder to ~/.pi/agent/extensions/relay. Settings (env):
// RELAY_URL, else ~/.config/relay/url, else http://127.0.0.1:7788.
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const HARNESS = "pi";
/** RELAY_URL, else the machine's ~/.config/relay/url, else this machine (as relay-hook does). */
function relayUrl(): string {
  let url = (process.env.RELAY_URL || "").trim();
  if (!url) {
    try {
      const dir = process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config");
      url = fs.readFileSync(path.join(dir, "relay", "url"), "utf8").split("\n")[0]!.trim();
    } catch { /* not configured: the server runs here */ }
  }
  return (url || "http://127.0.0.1:7788").replace(/\/$/, "");
}
const URL_BASE = relayUrl();
const HEARTBEAT_MS = 15_000;
const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));
const DEBUG = true; // like the other plugins while harnesses are being validated

function debugLog(fields: Record<string, unknown>): void {
  if (!DEBUG) return;
  try {
    const dir = path.join(os.homedir(), ".local", "state", "relay");
    fs.mkdirSync(dir, { recursive: true });
    const local = new Date(Date.now() - new Date().getTimezoneOffset() * 60_000);
    const line = JSON.stringify({ t: local.toISOString().slice(0, 19), pid: process.pid, harness: HARNESS, ...fields });
    fs.appendFileSync(path.join(dir, "pi.log"), line + "\n");
  } catch { /* logging must never break Pi */ }
}

/** This process and its ancestors, nearest first (Linux /proc; elsewhere just the parent). */
function ancestors(depth = 6): number[] {
  const out = [process.pid];
  let pid = process.pid;
  while (out.length < depth) {
    try {
      const stat = fs.readFileSync(`/proc/${pid}/stat`, "utf8");
      const ppid = Number(stat.slice(stat.lastIndexOf(")") + 2).split(" ")[1]);
      if (!ppid || ppid === pid) break;
      out.push(ppid);
      pid = ppid;
    } catch {
      if (out.length === 1 && process.ppid) out.push(process.ppid);
      break;
    }
  }
  return out;
}

/** The caller's identity JSON from Relay's last answer (X-Relay-Identity), shown after every tool result. */
let lastIdentity: string | undefined;

function identityText(): string {
  return lastIdentity
    ? `Relay identity (you): ${lastIdentity}`
    : 'Relay identity (you): {"self":null,"binding":"pending"} (Relay identity pending)';
}

async function request(method: string, route: string, body?: unknown, token?: string, timeoutMs = 10_000): Promise<any> {
  const headers: Record<string, string> = { "content-type": "application/json" };
  if (token) headers.authorization = `Bearer ${token}`;
  const r = await fetch(URL_BASE + route, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: AbortSignal.timeout(timeoutMs),
  });
  const identity = r.headers.get("x-relay-identity");
  if (identity && token) lastIdentity = identity;
  const data = await r.json().catch(() => ({}));
  if (!r.ok) {
    const reason = data.error || data.detail || r.statusText;
    const err = new Error(`Relay: ${data.code ? `${data.code}: ` : ""}${reason}`) as Error & { status?: number };
    err.status = r.status;
    throw err;
  }
  return data;
}

export default function (pi: ExtensionAPI) {
  // pi-subagents runs subagents as child Pi processes; they are part of the parent's
  // conversation, not participants of their own.
  if (process.env.PI_SUBAGENT_PARENT_SESSION) return;
  // Switchboard tasks are not participants either. Switchboard sets these only for a
  // session launched with a task binding (or its delivery checks), never for an operator
  // terminal. Keep in step with TASK_ENV in src/relay/config.py.
  if (process.env.SWITCHBOARD_MCP_TOKEN || process.env.SWITCHBOARD_MCP_BINDING) return;

  // Per session runtime: Pi reloads extensions on /new, /resume and /fork.
  let token: string | undefined;
  let participantId: string | undefined;
  let sessionId: string | undefined;
  let sessionFile: string | undefined;
  let refreshIdentity = false; // set at session start (incl. resume, new, fork): next notice repeats identity
  let timer: ReturnType<typeof setInterval> | undefined;
  let generation = 0; // bumped when a session starts or ends, which stops its listener
  let prompts = 0; // dialogs open in Pi's UI

  pi.on("ui_prompt_start", () => { prompts++; });
  pi.on("ui_prompt_end", () => { prompts = Math.max(0, prompts - 1); });

  /** Whether Thomas is in the middle of something in Pi: a draft, a dialog or queued input. */
  function operatorBusy(ctx: any): boolean {
    try {
      return prompts > 0 || !!ctx.ui?.getEditorText?.() || !!ctx.hasPendingMessages?.();
    } catch { return false; }
  }

  /** Immediate delivery: long-poll Relay and wake the agent with each Relay prompt. */
  async function listen(gen: number, ctx: any, id: string): Promise<void> {
    const started = Date.now();
    let seenCurrent = false;
    while (gen === generation) {
      let result: any;
      try {
        result = await request("POST", "/v1/sessions/wait", { harness: HARNESS, session_id: id, timeout: 25 }, undefined, 35_000);
      } catch {
        await sleep(5_000); // Relay restarting or unreachable
        continue;
      }
      if (result.wake) {
        while (gen === generation && operatorBusy(ctx)) await sleep(1_000);
        if (gen !== generation) return; // the message stays unread and shows in the next notice
        pi.sendMessage({ customType: "relay", content: result.wake, display: true, details: {} },
          { triggerTurn: true, deliverAs: "followUp" });
        debugLog({ event: "wake", session_id: id, count: result.count });
      } else if (result.current) {
        seenCurrent = true;
      } else if (seenCurrent || Date.now() - started > 20_000) {
        return; // the session ended
      } else {
        await sleep(1_000);
      }
    }
  }

  async function register(): Promise<string> {
    const data = await request("POST", "/v1/shims", {
      harness: HARNESS,
      host: os.hostname(),
      ancestors: ancestors(),
      resume_participant_id: participantId ?? null,
    });
    token = data.token;
    participantId = data.participant_id ?? participantId;
    return token!;
  }

  /** Call the Relay API as this session, registering again if the registration was swept. */
  async function call(method: string, route: string, body?: unknown): Promise<any> {
    for (const attempt of [1, 2]) {
      const t = token ?? (await register());
      try {
        return await request(method, route, body, t);
      } catch (e: any) {
        if (e?.status === 401 && attempt === 1) { token = undefined; continue; }
        throw e;
      }
    }
  }

  /** turn: a prompt was submitted (when an unnamed agent is asked to choose a username). */
  async function notice(turn = false): Promise<string | undefined> {
    if (!sessionId) return undefined;
    const start = refreshIdentity; // the first notice after a session start repeats the identity line
    try {
      const data = await request("POST", "/v1/sessions/inbox",
        { harness: HARNESS, session_id: sessionId, turn, start }, undefined, 1500);
      refreshIdentity = false;
      if (data.context) debugLog({ session_id: sessionId, new: data.new, unread: data.unread });
      return data.context || undefined;
    } catch { return undefined; }
  }

  pi.on("session_start", async (event: any, ctx: any) => {
    const gen = ++generation;
    sessionId = ctx.sessionManager.getSessionId();
    sessionFile = ctx.sessionManager.getSessionFile() ?? undefined;
    refreshIdentity = true;
    if (!sessionId) return;
    try {
      await register();
      const profileDir = process.env.PI_CODING_AGENT_DIR?.replace(/\/$/, "");
      const result = await request("POST", "/v1/sessions/start", {
        harness: HARNESS,
        host: os.hostname(),
        session_id: sessionId,
        source: event?.reason ?? "startup",
        ancestors: ancestors(),
        cwd: ctx.cwd ?? process.cwd(),
        model: ctx.model?.id ?? "",
        parent_session_id: null,
        profile: profileDir ? path.basename(profileDir).replace(/^\./, "") : "",
        tools_revision: 2, // Relay's tools revision (config.TOOLS_REVISION): this extension has set_my_name
      });
      participantId = result.participant_id ?? participantId;
      debugLog({ event: "session_start", session_id: sessionId, reason: event?.reason, ancestors: ancestors(), response: result });
    } catch (e: any) {
      debugLog({ event: "session_start_failed", error: String(e?.message ?? e) });
    }
    timer = setInterval(() => { call("POST", "/v1/heartbeat").catch(() => {}); }, HEARTBEAT_MS);
    timer.unref?.();
    void listen(gen, ctx, sessionId);
  });

  pi.on("session_shutdown", async (event: any) => {
    generation++;
    if (timer) clearInterval(timer);
    timer = undefined;
    if (!sessionId) return;
    // Pi writes a session file once something is said; none means nothing happened.
    let hadActivity: boolean | null = null;
    if (sessionFile) {
      try { hadActivity = fs.statSync(sessionFile).size > 0; } catch { hadActivity = false; }
    }
    try {
      const result = await request("POST", "/v1/sessions/end", {
        harness: HARNESS, session_id: sessionId, reason: event?.reason ?? "", had_activity: hadActivity,
      }, undefined, 3000);
      debugLog({ event: "session_shutdown", session_id: sessionId, reason: event?.reason, had_activity: hadActivity, response: result });
    } catch { /* Relay unreachable: presence lapses on its own */ }
    if (token) await request("DELETE", "/v1/shims/me", undefined, token, 3000).catch(() => {});
    token = undefined;
  });

  // The unread notice: at a prompt, as a message the model sees; after a tool, appended to its result.
  pi.on("before_agent_start", async (event: any) => {
    if (event?.messageType && event.messageType !== "user") return;
    const text = await notice(true);
    if (text) return { message: { customType: "relay", content: text, display: true } };
  });

  // The turn ended: Relay sends what waited during it (immediate messages wait while a turn runs).
  pi.on("agent_end", async () => {
    if (!sessionId) return;
    await request("POST", "/v1/sessions/turn", { harness: HARNESS, session_id: sessionId, state: "end" }, undefined, 1500)
      .catch(() => {});
  });

  pi.on("tool_result", async (event: any) => {
    const text = await notice();
    if (!text) return;
    return {
      content: [...(event.content ?? []), { type: "text", text: `\n${text}` }],
      structuredContent: event.structuredContent,
    };
  });

  // -- tools (the same as Relay's MCP tools, prefixed for Pi) -------------------

  const json = (data: unknown) => ({ content: [{ type: "text" as const, text: JSON.stringify(data, null, 2) }], details: {} });
  const tool = (name: string, label: string, description: string, parameters: any, run: (p: any) => Promise<unknown>) =>
    pi.registerTool({
      name, label, description, parameters,
      promptSnippet: description.split(". ")[0],
      async execute(_id: string, params: any) {
        // Every result, errors included, ends with the caller's identity; the payload is unchanged.
        let result;
        try {
          result = json(await run(params));
        } catch (e: any) {
          throw new Error(`${e?.message ?? e}\n${identityText()}`);
        }
        result.content.push({ type: "text" as const, text: identityText() });
        return result;
      },
    } as any);

  tool("relay_who_is_online", "Relay: who is online",
    "List Relay participants that are online now: ID, username, assignment label, display name, host, model, " +
    "kind and what they are working on. is_self marks your own row.",
    Type.Object({}), () => call("GET", "/v1/participants?online=true"));

  tool("relay_send_dm", "Relay: send DM",
    "Send a direct message to one Relay participant (use an ID from relay_who_is_online). delivery: normal " +
    "(default) puts it in their inbox and they are told at their next action; immediate also wakes an online " +
    "recipient with a prompt to read it now. Relay may downgrade immediate to normal; the reply says which mode " +
    "was used and why. Use immediate only when it cannot wait.",
    Type.Object({
      recipient_id: Type.String({ description: "Participant ID, e.g. agt_1234abcd or thomas" }),
      message: Type.String(),
      delivery: Type.Optional(Type.String({ description: "normal or immediate" })),
    }),
    (p) => call("POST", "/v1/dms", { recipient_id: p.recipient_id, body: p.message, delivery: p.delivery ?? "normal" }));

  tool("relay_post_to_channel", "Relay: post to channel",
    "Post a message to a Relay channel such as #general. @name (a username, ID, assignment label or title) " +
    "mentions a participant; a username always means exactly one participant: it is woken to read the post where it can be. The reply lists who was mentioned and how.",
    Type.Object({ channel: Type.String({ description: "e.g. #general" }), message: Type.String() }),
    (p) => call("POST", `/v1/channels/${encodeURIComponent(p.channel.replace(/^#/, ""))}/messages`, { body: p.message }));

  tool("relay_get_unread_messages", "Relay: unread messages",
    "Return your unread Relay direct messages, and unread channel activity as one transcript per channel " +
    "(earlier posts as context, then the new ones, each with its message ID and time), and mark them read.",
    Type.Object({}), () => call("GET", "/v1/me/unread"));

  tool("relay_get_conversation_history", "Relay: history",
    "Return past Relay messages, newest last, from a DM (give the participant ID) or a channel (give '#name'). " +
    "before: a message ID, to get only messages older than it (e.g. the first ID a transcript showed).",
    Type.Object({ recipient_or_channel: Type.String(), limit: Type.Optional(Type.Number()), before: Type.Optional(Type.Number()) }),
    (p) => call("GET", `/v1/history?with=${encodeURIComponent(p.recipient_or_channel)}&limit=${p.limit ?? 50}` +
      (p.before ? `&before=${p.before}` : "")));

  tool("relay_get_agent_description", "Relay: describe agent",
    "Return a Relay participant's description, model, harness, kind and status.",
    Type.Object({ agent_id: Type.String() }), (p) => call("GET", `/v1/participants/${encodeURIComponent(p.agent_id)}`));

  tool("relay_set_my_description", "Relay: set description",
    "Set the one-line description other Relay participants see for you, e.g. the task you are working on.",
    Type.Object({ description: Type.String() }), (p) => call("PATCH", "/v1/me", { description: p.description }));

  tool("relay_set_my_name", "Relay: claim username",
    "Claim your personal Relay username: 2-24 letters, digits, _ or -, without the @. It is unique across every " +
    "machine, stays with this conversation, and others can @mention you by it. If it is taken, choose another. " +
    "You cannot change it once set; Thomas can.",
    Type.Object({ name: Type.String() }), (p) => call("POST", "/v1/me/name", { name: p.name }));

  tool("relay_get_my_identity", "Relay: my identity",
    "Return who you are in Relay: your participant ID, username, assignment label and host.",
    Type.Object({}), () => call("GET", "/v1/me/identity"));
}
