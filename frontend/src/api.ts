import type { ChatResponse, DevIdentity, Health, Me } from "./types";

const BASE = (import.meta.env.VITE_API_BASE as string | undefined)?.replace(/\/$/, "") || "/api";
/** "include" when the API is on another origin and checks the main app's login cookie (auth.mode: session). */
const CREDENTIALS = ((import.meta.env.VITE_API_CREDENTIALS as string | undefined) || "same-origin") as RequestCredentials;

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

let devIdentity: DevIdentity | null = null;

/** Dev builds only: identity headers the backend would normally get from the gateway. */
export function setDevIdentity(id: DevIdentity | null) {
  devIdentity = import.meta.env.DEV ? id : null;
}

function headers(): HeadersInit {
  const h: Record<string, string> = { "Content-Type": "application/json" };
  if (devIdentity) {
    h["X-User-Id"] = devIdentity.userId || "dev";
    if (devIdentity.roles.trim()) h["X-User-Roles"] = devIdentity.roles;
    if (devIdentity.clinicIds.trim()) h["X-Clinic-Ids"] = devIdentity.clinicIds;
    if (devIdentity.hospitalIds.trim()) h["X-Hospital-Ids"] = devIdentity.hospitalIds;
  }
  return h;
}

async function call<T>(method: string, path: string, body?: unknown, signal?: AbortSignal): Promise<T> {
  let res: Response;
  try {
    res = await fetch(`${BASE}${path}`, {
      method,
      headers: headers(),
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: CREDENTIALS,
      signal,
    });
  } catch (e) {
    if ((e as Error).name === "AbortError") throw e;
    throw new ApiError(0, "Cannot reach the assistant service. Check your connection and try again.");
  }
  if (!res.ok) throw await toApiError(res);
  return (await res.json()) as T;
}

async function toApiError(res: Response): Promise<ApiError> {
  let detail = res.statusText;
  try {
    const j = await res.json();
    detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail ?? j);
  } catch {
    /* not JSON */
  }
  const msg =
    res.status === 401 ? "You are not signed in, or your session has expired." :
    res.status === 403 ? "You do not have access to the assistant." :
    res.status === 422 ? "The question could not be sent (it may be too short or too long)." :
    res.status >= 500 ? "The assistant service had a problem. Please try again." :
    detail;
  return new ApiError(res.status, msg);
}

export interface StreamHandlers {
  /** A pipeline stage started (rewrite, retrieve, select, generate, validate, execute, verify, answer). */
  onStep?: (step: string) => void;
  /** The result table is ready; the written summary (answer) is still empty. */
  onResult?: (partial: ChatResponse) => void;
}

/** POST /v1/chat/stream: the same final answer as /v1/chat, with progress and the table early.
 *  Falls back to /v1/chat when the backend has no stream endpoint (older version). */
async function chatStream(question: string, sessionId: string, h: StreamHandlers,
                          signal?: AbortSignal): Promise<ChatResponse> {
  const body = { question, session_id: sessionId };
  let res: Response;
  try {
    res = await fetch(`${BASE}/v1/chat/stream`, {
      method: "POST", headers: headers(), body: JSON.stringify(body), credentials: CREDENTIALS, signal,
    });
  } catch (e) {
    if ((e as Error).name === "AbortError") throw e;
    throw new ApiError(0, "Cannot reach the assistant service. Check your connection and try again.");
  }
  if (res.status === 404 || res.status === 405 || (res.ok && !res.body)) {
    return call<ChatResponse>("POST", "/v1/chat", body, signal);
  }
  if (!res.ok) throw await toApiError(res);

  const reader = res.body!.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  let finished = false;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (value) buf += decoder.decode(value, { stream: true });
      let nl: number;
      while ((nl = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, nl).trim();
        buf = buf.slice(nl + 1);
        if (!line) continue;
        let ev: { type: string; step?: string; data?: ChatResponse; message?: string };
        try {
          ev = JSON.parse(line);
        } catch {
          continue;
        }
        if (ev.type === "step" && ev.step) h.onStep?.(ev.step);
        else if (ev.type === "result" && ev.data) h.onResult?.(ev.data);
        else if (ev.type === "done" && ev.data) {
          finished = true;               // the server closes the stream itself
          return ev.data;
        }
        else if (ev.type === "error") {
          throw new ApiError(500, ev.message || "The assistant service had a problem. Please try again.");
        }
      }
      if (done) break;
    }
  } catch (e) {
    if (e instanceof ApiError || (e as Error).name === "AbortError") throw e;
    throw new ApiError(0, "The answer was interrupted. Please try again.");
  } finally {
    if (!finished) reader.cancel().catch(() => undefined);
  }
  throw new ApiError(0, "The answer was interrupted. Please try again.");
}

export const api = {
  chat: (question: string, sessionId: string, signal?: AbortSignal) =>
    call<ChatResponse>("POST", "/v1/chat", { question, session_id: sessionId }, signal),
  chatStream,
  resetSession: (sessionId: string) =>
    call<{ ok: boolean }>("DELETE", `/v1/sessions/${encodeURIComponent(sessionId)}`),
  feedback: (requestId: string, rating: "up" | "down", comment?: string) =>
    call<{ ok: boolean }>("POST", "/v1/feedback", { request_id: requestId, rating, comment: comment || null }),
  me: () => call<Me>("GET", "/v1/me"),
  health: () => call<Health>("GET", "/health"),
};
