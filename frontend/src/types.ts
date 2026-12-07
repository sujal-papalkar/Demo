export type Status = "ok" | "clarify" | "unanswerable" | "error";

/** Mirrors backend ChatResponse.to_dict() plus session_id. */
export interface ChatResponse {
  status: Status;
  question: string;
  standalone_question: string;
  answer: string;
  sql: string | null;
  columns: string[];
  rows: unknown[][];
  row_count: number;
  truncated: boolean;
  assumptions: string[];
  warnings: string[];
  clarifying_question: string | null;
  options: string[];
  tables: string[];
  attempts: number;
  cached: boolean;
  timings_ms: Record<string, number>;
  usage: Record<string, unknown>;
  error: string | null;
  session_id: string;
  request_id: string;
  checks?: string[];
  understood?: { intent?: string; requested_output?: string; search_terms?: string[] };
}

export interface Me {
  user_id: string;
  roles: string[];
  clinic_ids: number[] | null;
  hospital_ids: number[] | null;
  can_see_pii: boolean;
  execution: boolean;
}

export interface Health {
  ok: boolean;
  catalog_version: string | null;
  tables: number;
  execution: boolean;
}

export type Message =
  | { id: string; role: "user"; text: string; at: number }
  | { id: string; role: "assistant"; at: number; response: ChatResponse }
  | { id: string; role: "assistant"; at: number; failure: string; retryOf: string };

export interface Conversation {
  id: string;            // also the backend session id
  title: string;
  createdAt: number;
  messages: Message[];
}

/** Local-development identity, sent as headers only by the dev build. */
export interface DevIdentity {
  userId: string;
  roles: string;
  clinicIds: string;
  hospitalIds: string;
}
