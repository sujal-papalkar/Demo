import { APP_NAME } from "../config";
import type { Conversation, Health, Me } from "../types";
import { Icon } from "./Icon";

interface Props {
  conversations: Conversation[];
  activeId: string | null;
  me: Me | null;
  health: Health | null;
  connectionError: string | null;
  open: boolean;
  onNew: () => void;
  onSelect: (id: string) => void;
  onDelete: (id: string) => void;
  onIdentity?: () => void;
}

function scopeLabel(me: Me): string {
  if (me.clinic_ids === null && me.hospital_ids === null) return "All clinics";
  const parts: string[] = [];
  if (me.clinic_ids?.length) parts.push(`Clinic ${me.clinic_ids.join(", ")}`);
  if (me.hospital_ids?.length) parts.push(`Hospital ${me.hospital_ids.join(", ")}`);
  return parts.length ? parts.join(" · ") : "No data access";
}

export function Sidebar(p: Props) {
  return (
    <aside className={`sidebar ${p.open ? "open" : ""}`}>
      <div className="brand">
        <span className="brand-mark"><Icon name="db" size={16} /></span>
        <span>{APP_NAME}</span>
      </div>
      <button type="button" className="btn btn-primary new-chat" onClick={p.onNew}>
        <Icon name="plus" size={16} /> New chat
      </button>

      <nav className="conversations" aria-label="Conversations">
        {p.conversations.length === 0 && <div className="muted small pad">No conversations yet</div>}
        {p.conversations.map((c) => (
          <div key={c.id} className={`conv ${c.id === p.activeId ? "active" : ""}`}>
            <button type="button" className="conv-title" onClick={() => p.onSelect(c.id)} title={c.title}>
              <Icon name="chat" size={14} /> <span>{c.title}</span>
            </button>
            <button type="button" className="conv-del" aria-label={`Delete ${c.title}`} onClick={() => p.onDelete(c.id)}>
              <Icon name="trash" size={14} />
            </button>
          </div>
        ))}
      </nav>

      <div className="sidebar-foot">
        {p.connectionError ? (
          <div className="status-line err"><span className="dot" /> {p.connectionError}</div>
        ) : p.health ? (
          <div className="status-line">
            <span className={`dot ${p.health.execution ? "ok" : "warn"}`} />
            {p.health.execution ? `Connected · ${p.health.tables} tables` : "No database connection (SQL only)"}
          </div>
        ) : null}
        {p.me && (
          <div className="identity">
            <Icon name="user" size={14} />
            <div>
              <div>{p.me.user_id}{p.me.roles.length > 0 && <span className="muted"> · {p.me.roles.join(", ")}</span>}</div>
              <div className="muted small">{scopeLabel(p.me)}{p.me.can_see_pii ? " · PII visible" : ""}</div>
            </div>
          </div>
        )}
        {p.onIdentity && (
          <button type="button" className="btn btn-ghost btn-sm" onClick={p.onIdentity}>
            <Icon name="settings" size={14} /> Dev identity
          </button>
        )}
      </div>
    </aside>
  );
}
