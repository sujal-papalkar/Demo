import { APP_NAME, SUGGESTIONS } from "../config";
import { Icon } from "./Icon";

export function EmptyState({ onPick }: { onPick: (q: string) => void }) {
  return (
    <div className="empty">
      <div className="empty-mark"><Icon name="db" size={26} /></div>
      <h1>{APP_NAME}</h1>
      <p className="muted">Ask a question in plain English. Answers come straight from the database, with the SQL
        available for review. Data is read-only and limited to what your account can access.</p>
      <div className="suggestions">
        {SUGGESTIONS.map((s) => (
          <button key={s.question} type="button" className="suggestion" onClick={() => onPick(s.question)}>
            <span className="suggestion-title">{s.title}</span>
            <span>{s.question}</span>
          </button>
        ))}
      </div>
    </div>
  );
}
