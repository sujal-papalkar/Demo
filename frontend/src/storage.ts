import type { Conversation, DevIdentity, Message } from "./types";

// Conversations hold patient-level query results, so they live in sessionStorage
// (cleared when the tab closes), are capped in number, and keep only a slice of each result.
const KEY = "rasayu.nl2sql.conversations.v1";
const DEV_KEY = "rasayu.nl2sql.devIdentity.v1";
const MAX_CONVERSATIONS = 20;
const MAX_STORED_ROWS = 200;

function slim(m: Message): Message {
  if (m.role === "assistant" && "response" in m && m.response.rows.length > MAX_STORED_ROWS) {
    return { ...m, response: { ...m.response, rows: m.response.rows.slice(0, MAX_STORED_ROWS) } };
  }
  return m;
}

export function loadConversations(): Conversation[] {
  try {
    const raw = sessionStorage.getItem(KEY);
    return raw ? (JSON.parse(raw) as Conversation[]) : [];
  } catch {
    return [];
  }
}

export function saveConversations(list: Conversation[]) {
  const trimmed = list.slice(0, MAX_CONVERSATIONS).map((c) => ({ ...c, messages: c.messages.map(slim) }));
  try {
    sessionStorage.setItem(KEY, JSON.stringify(trimmed));
  } catch {
    /* quota exceeded: keep in memory only */
  }
}

export const DEFAULT_DEV_IDENTITY: DevIdentity = { userId: "dev-user", roles: "admin", clinicIds: "", hospitalIds: "" };

export function loadDevIdentity(): DevIdentity {
  try {
    const raw = localStorage.getItem(DEV_KEY);
    return raw ? { ...DEFAULT_DEV_IDENTITY, ...JSON.parse(raw) } : DEFAULT_DEV_IDENTITY;
  } catch {
    return DEFAULT_DEV_IDENTITY;
  }
}

export function saveDevIdentity(id: DevIdentity) {
  localStorage.setItem(DEV_KEY, JSON.stringify(id));
}
