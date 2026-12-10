import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, ApiError, setDevIdentity } from "./api";
import { AssistantMessage } from "./components/AssistantMessage";
import { Composer } from "./components/Composer";
import { DevIdentityDialog } from "./components/DevIdentityDialog";
import { EmptyState } from "./components/EmptyState";
import { Icon } from "./components/Icon";
import { Sidebar } from "./components/Sidebar";
import { uid } from "./format";
import { loadConversations, loadDevIdentity, saveConversations, saveDevIdentity } from "./storage";
import type { ChatResponse, Conversation, DevIdentity, Health, Me, Message } from "./types";

const IS_DEV = import.meta.env.DEV;

/** What the user sees while a stage runs (from the streaming API). */
const STEP_LABELS: Record<string, string> = {
  rewrite: "Understanding the question…",
  retrieve: "Finding the relevant tables…",
  select: "Choosing the tables…",
  generate: "Writing the query…",
  validate: "Checking the query…",
  execute: "Running the query…",
  verify: "Checking the result…",
  answer: "Writing the summary…",
};

interface Pending {
  convId: string;
  started: number;
  step?: string;            // current stage, when the stream reports it
  retried?: boolean;        // a query was already run once: a new "generate" is a correction
  partial?: ChatResponse;   // the table, shown while the summary is written
}

function stepLabel(p: Pending, elapsed: number): string {
  let label: string;
  if (!p.step) {             // no stream (older backend): time-based hints
    label = elapsed < 3 ? "Finding the relevant tables…" : elapsed < 10 ? "Writing and checking the query…" : "Still working…";
  } else if (p.step === "generate" && p.retried) {
    label = "Improving the query…";
  } else {
    label = STEP_LABELS[p.step] ?? "Working…";
  }
  return elapsed >= 10 ? `${label} (${elapsed}s)` : label;
}

export default function App() {
  const [conversations, setConversations] = useState<Conversation[]>(loadConversations);
  const [activeId, setActiveId] = useState<string | null>(() => loadConversations()[0]?.id ?? null);
  const [pending, setPending] = useState<Pending | null>(null);
  const [elapsed, setElapsed] = useState(0);
  const [me, setMe] = useState<Me | null>(null);
  const [health, setHealth] = useState<Health | null>(null);
  const [connectionError, setConnectionError] = useState<string | null>(null);
  const [devId, setDevId] = useState<DevIdentity>(loadDevIdentity);
  const [showIdentity, setShowIdentity] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const abortRef = useRef<AbortController | null>(null);
  const endRef = useRef<HTMLDivElement>(null);

  const active = useMemo(() => conversations.find((c) => c.id === activeId) ?? null, [conversations, activeId]);

  useEffect(() => saveConversations(conversations), [conversations]);

  // identity + service status
  useEffect(() => {
    if (IS_DEV) setDevIdentity(devId);
    let cancelled = false;
    (async () => {
      try {
        const h = await api.health();
        if (!cancelled) { setHealth(h); setConnectionError(null); }
      } catch (e) {
        if (!cancelled) setConnectionError(e instanceof ApiError ? "Service unreachable" : String(e));
      }
      try {
        const m = await api.me();
        if (!cancelled) setMe(m);
      } catch (e) {
        if (!cancelled) {
          setMe(null);
          if (e instanceof ApiError && e.status === 401) setConnectionError("Not signed in");
        }
      }
    })();
    return () => { cancelled = true; };
  }, [devId]);

  // New answers scroll to their top (so the answer text is read first); everything else to the end.
  useEffect(() => {
    const last = active?.messages[active.messages.length - 1];
    if (last?.role === "assistant" && !pending) {
      document.getElementById(`m-${last.id}`)?.scrollIntoView({ behavior: "smooth", block: "start" });
    } else {
      endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
    }
  }, [active?.messages.length, pending]);

  useEffect(() => {
    if (!pending) return;
    const t = setInterval(() => setElapsed(Math.floor((Date.now() - pending.started) / 1000)), 500);
    return () => { clearInterval(t); setElapsed(0); };
  }, [pending]);

  const append = useCallback((convId: string, msg: Message) => {
    setConversations((list) => list.map((c) => (c.id === convId ? { ...c, messages: [...c.messages, msg] } : c)));
  }, []);

  const send = useCallback(async (text: string) => {
    if (pending) return;
    let convId = activeId;
    if (!convId || !conversations.some((c) => c.id === convId)) {
      convId = uid();
      const title = text.length > 48 ? text.slice(0, 47) + "…" : text;
      setConversations((list) => [{ id: convId!, title, createdAt: Date.now(), messages: [] }, ...list]);
      setActiveId(convId);
    }
    const id = convId;
    append(id, { id: uid(), role: "user", text, at: Date.now() });
    const controller = new AbortController();
    abortRef.current = controller;
    setPending({ convId: id, started: Date.now() });
    try {
      const response = await api.chatStream(text, id, {
        onStep: (step) => setPending((p) => p && {
          ...p, step, retried: p.retried || ["execute", "verify"].includes(p.step ?? ""),
        }),
        onResult: (partial) => setPending((p) => p && { ...p, partial }),
      }, controller.signal);
      append(id, { id: uid(), role: "assistant", at: Date.now(), response });
    } catch (e) {
      if ((e as Error).name === "AbortError") {
        append(id, { id: uid(), role: "assistant", at: Date.now(), failure: "Stopped waiting for this answer.", retryOf: text });
      } else {
        append(id, { id: uid(), role: "assistant", at: Date.now(), failure: (e as Error).message, retryOf: text });
      }
    } finally {
      abortRef.current = null;
      setPending(null);
    }
  }, [pending, activeId, conversations, append]);

  const remove = useCallback((id: string) => {
    api.resetSession(id).catch(() => undefined);       // server-side memory; best effort
    setConversations((list) => list.filter((c) => c.id !== id));
    setActiveId((cur) => (cur === id ? null : cur));
  }, []);

  const busyHere = pending?.convId === activeId && activeId !== null;

  return (
    <div className="app">
      <Sidebar
        conversations={conversations}
        activeId={activeId}
        me={me}
        health={health}
        connectionError={connectionError}
        open={sidebarOpen}
        onNew={() => { setActiveId(null); setSidebarOpen(false); }}
        onSelect={(id) => { setActiveId(id); setSidebarOpen(false); }}
        onDelete={remove}
        onIdentity={IS_DEV ? () => setShowIdentity(true) : undefined}
      />
      {sidebarOpen && <div className="scrim" onClick={() => setSidebarOpen(false)} />}

      <main className="main">
        <header className="topbar">
          <button type="button" className="btn btn-icon btn-ghost menu" aria-label="Open conversations"
                  onClick={() => setSidebarOpen(true)}>
            <Icon name="menu" size={18} />
          </button>
          <div className="topbar-title">{active?.title ?? "New chat"}</div>
          {health && !health.execution && <span className="badge warn">SQL preview only</span>}
        </header>

        <div className="thread" aria-live="polite">
          {!active || active.messages.length === 0 ? (
            <EmptyState onPick={send} />
          ) : (
            <div className="messages">
              {active.messages.map((m) =>
                m.role === "user" ? (
                  <div key={m.id} id={`m-${m.id}`} className="bubble user">{m.text}</div>
                ) : "response" in m ? (
                  <AssistantMessage key={m.id} id={`m-${m.id}`} r={m.response} onPick={send} disabled={!!pending} />
                ) : (
                  <div key={m.id} id={`m-${m.id}`} className="bubble assistant status-error">
                    <div className="callout callout-error">
                      <Icon name="alert" size={16} />
                      <div>{m.failure}</div>
                    </div>
                    <div className="meta">
                      <span className="spacer" />
                      <button type="button" className="btn btn-ghost btn-sm" disabled={!!pending}
                              onClick={() => send(m.retryOf)}>
                        <Icon name="refresh" size={14} /> Retry
                      </button>
                    </div>
                  </div>
                ),
              )}
              {busyHere && pending?.partial && (
                <AssistantMessage r={pending.partial} onPick={send} disabled summaryPending />
              )}
              {busyHere && !pending?.partial && (
                <div className="bubble assistant thinking" role="status">
                  <span className="dots"><i /><i /><i /></span>
                  <span className="muted">{stepLabel(pending!, elapsed)}</span>
                </div>
              )}
              <div ref={endRef} />
            </div>
          )}
        </div>

        <div className="composer-wrap">
          <Composer onSend={send} onStop={() => abortRef.current?.abort()} pending={!!pending}
                    autoFocusKey={activeId ?? "new"} />
          <div className="disclaimer muted small">Answers are generated from live data and can be wrong. Check the SQL
            and assumptions before acting on a result.</div>
        </div>
      </main>

      {showIdentity && (
        <DevIdentityDialog
          value={devId}
          onClose={() => setShowIdentity(false)}
          onSave={(v) => { saveDevIdentity(v); setDevId(v); }}
        />
      )}
    </div>
  );
}
