import { useState } from "react";
import { api } from "../api";
import { ms } from "../format";
import type { ChatResponse } from "../types";
import { Icon } from "./Icon";
import { ResultTable } from "./ResultTable";
import { SqlBlock } from "./SqlBlock";

interface Props {
  id?: string;
  r: ChatResponse;
  onPick: (option: string) => void;
  disabled: boolean;
  /** The table arrived early (streaming); the written summary is still being produced. */
  summaryPending?: boolean;
}

const STAGES = ["rewrite", "retrieve", "select", "generate", "validate", "execute", "answer"];

type Rating = "up" | "down";

/** Thumbs up/down on an answer (POST /v1/feedback). Thumbs-down asks for an optional comment. */
function Feedback({ requestId }: { requestId: string }) {
  const [sent, setSent] = useState<Rating | null>(null);
  const [asking, setAsking] = useState(false);
  const [comment, setComment] = useState("");
  const [error, setError] = useState<string | null>(null);

  async function send(rating: Rating, text?: string) {
    setError(null);
    try {
      await api.feedback(requestId, rating, text);
      setSent(rating);
      setAsking(false);
    } catch (e) {
      setError((e as Error).message || "Feedback could not be sent.");
    }
  }

  if (sent) return <span className="muted feedback-done">{sent === "up" ? "Thanks!" : "Thanks, we'll review it."}</span>;
  return (
    <span className="feedback">
      <button type="button" className="btn btn-ghost btn-sm" title="Good answer" aria-label="Good answer"
              onClick={() => send("up")}><Icon name="up" size={14} /></button>
      <button type="button" className="btn btn-ghost btn-sm" title="Wrong or unhelpful answer"
              aria-label="Wrong or unhelpful answer" aria-pressed={asking}
              onClick={() => setAsking((v) => !v)}><Icon name="down" size={14} /></button>
      {asking && (
        <form className="feedback-form" onSubmit={(e) => { e.preventDefault(); send("down", comment.trim()); }}>
          <input className="feedback-input" value={comment} maxLength={1000} autoFocus
                 placeholder="What was wrong? (optional)" onChange={(e) => setComment(e.target.value)} />
          <button type="submit" className="btn btn-sm">Send</button>
        </form>
      )}
      {error && <span className="feedback-error">{error}</span>}
    </span>
  );
}

export function AssistantMessage({ id, r, onPick, disabled, summaryPending }: Props) {
  const [showSql, setShowSql] = useState(false);
  const [showDetails, setShowDetails] = useState(false);
  const scalar = r.rows.length === 1 && r.columns.length === 1;
  const hasTable = r.status === "ok" && r.columns.length > 0 && r.rows.length > 0 && !scalar;
  const rephrased = r.standalone_question && r.standalone_question.trim() !== r.question.trim();

  return (
    <div id={id} className={`bubble assistant status-${r.status}`}>
      {rephrased && (
        <div className="interpreted"><span className="muted">Interpreted as</span> “{r.standalone_question}”</div>
      )}

      {r.status === "error" && (
        <div className="callout callout-error"><Icon name="alert" size={16} /><div>{r.answer || r.error}</div></div>
      )}
      {r.status === "unanswerable" && (
        <div className="callout callout-info"><Icon name="info" size={16} /><div>{r.answer}</div></div>
      )}
      {r.status === "clarify" && (
        <>
          <p className="answer">{r.clarifying_question || r.answer}</p>
          {r.options.length > 0 && (
            <div className="chips">
              {r.options.map((o) => (
                <button key={o} type="button" className="chip" disabled={disabled} onClick={() => onPick(o)}>{o}</button>
              ))}
            </div>
          )}
        </>
      )}
      {r.status === "ok" && (
        scalar
          ? <div className="stat"><div className="stat-label">{r.columns[0]}</div>
              <div className="stat-value">{String(r.rows[0][0] ?? "null")}</div></div>
          : summaryPending && !r.answer
            ? <p className="answer muted summary-pending" role="status">
                <span className="dots"><i /><i /><i /></span> Writing the summary…</p>
            : <p className="answer">{r.answer}</p>
      )}

      {r.assumptions.length > 0 && (
        <div className="notes">
          <div className="notes-title">Assumptions</div>
          <ul>{r.assumptions.map((a, i) => <li key={i}>{a}</li>)}</ul>
        </div>
      )}
      {r.warnings.length > 0 && (
        <div className="notes notes-warn">
          <div className="notes-title"><Icon name="alert" size={13} /> Check the data</div>
          <ul>{r.warnings.map((w, i) => <li key={i}>{w}</li>)}</ul>
        </div>
      )}

      {hasTable && (
        <ResultTable columns={r.columns} rows={r.rows} truncated={r.truncated} rowCount={r.row_count || r.rows.length}
                     filename={`result-${new Date().toLocaleDateString("en-CA")}`}
                     title={r.standalone_question || r.question} />
      )}

      {showSql && r.sql && <SqlBlock sql={r.sql} />}

      {showDetails && (
        <div className="details">
          {r.status === "error" && r.error && (
            <div><span className="muted">Technical detail</span><pre className="error-detail">{r.error}</pre></div>
          )}
          {r.tables.length > 0 && (
            <div><span className="muted">Tables</span>
              <div className="chips small">{r.tables.map((t) => <code key={t} className="chip static">{t}</code>)}</div>
            </div>
          )}
          <div className="timings">
            {typeof r.usage.total_tokens === "number" && (
              <span><span className="muted">tokens</span> {r.usage.total_tokens.toLocaleString()}
                {typeof r.usage.cache_read_tokens === "number" && r.usage.cache_read_tokens > 0 &&
                  <span className="muted"> ({r.usage.cache_read_tokens.toLocaleString()} cached)</span>}</span>
            )}
            {typeof r.usage.cost_usd === "number" && (
              <span><span className="muted">cost</span> ${r.usage.cost_usd < 0.01 ? r.usage.cost_usd.toFixed(5) : r.usage.cost_usd.toFixed(3)}</span>
            )}
            {r.request_id && <span><span className="muted">request</span> <code>{r.request_id}</code></span>}
          </div>
          <div className="timings">
            {STAGES.filter((s) => r.timings_ms[s] !== undefined).map((s) => (
              <span key={s}><span className="muted">{s}</span> {ms(r.timings_ms[s])}</span>
            ))}
          </div>
        </div>
      )}

      <div className="meta">
        {r.cached && <span className="badge"><Icon name="bolt" size={12} /> cached</span>}
        {r.attempts > 1 && <span className="badge" title="The query was corrected automatically">self-corrected</span>}
        {r.timings_ms.total !== undefined && <span className="muted">{ms(r.timings_ms.total)}</span>}
        <span className="spacer" />
        {r.request_id && (r.status === "ok" || r.status === "unanswerable") && <Feedback requestId={r.request_id} />}
        {r.sql && (
          <button type="button" className="btn btn-ghost btn-sm" aria-pressed={showSql} onClick={() => setShowSql((v) => !v)}>
            <Icon name="code" size={14} /> {showSql ? "Hide SQL" : "SQL"}
          </button>
        )}
        <button type="button" className="btn btn-ghost btn-sm" aria-pressed={showDetails}
                onClick={() => setShowDetails((v) => !v)}>
          <Icon name="info" size={14} /> Details
        </button>
      </div>
    </div>
  );
}
