import type { ChatResponse, DevIdentity, Health, Me } from "./types";

const BASE = (import.meta.env.VITE_API_BASE as string | undefined)?.replace(/\/$/, "") || "/api";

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
      credentials: "same-origin",
      signal,
    });
  } catch (e) {
    if ((e as Error).name === "AbortError") throw e;
    throw new ApiError(0, "Cannot reach the assistant service. Check your connection and try again.");
  }
  if (!res.ok) {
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
    throw new ApiError(res.status, msg);
  }
  return (await res.json()) as T;
}

export const api = {
  chat: (question: string, sessionId: string, signal?: AbortSignal) =>
    call<ChatResponse>("POST", "/v1/chat", { question, session_id: sessionId }, signal),
  resetSession: (sessionId: string) =>
    call<{ ok: boolean }>("DELETE", `/v1/sessions/${encodeURIComponent(sessionId)}`),
  feedback: (requestId: string, rating: "up" | "down", comment?: string) =>
    call<{ ok: boolean }>("POST", "/v1/feedback", { request_id: requestId, rating, comment: comment || null }),
  me: () => call<Me>("GET", "/v1/me"),
  health: () => call<Health>("GET", "/health"),
};
