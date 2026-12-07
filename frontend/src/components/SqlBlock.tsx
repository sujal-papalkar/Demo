import { Fragment, type ReactNode } from "react";
import { CopyButton } from "./CopyButton";

const KEYWORDS = new Set(
  ("select from where join left right inner outer full cross on and or not in is null as group by order having " +
   "limit offset with distinct case when then else end union all intersect except asc desc between like ilike " +
   "exists any count sum avg min max coalesce cast over partition filter true false interval date_trunc extract " +
   "nulls first last").split(" "),
);

// Tokenise for highlighting; output is React text nodes (never innerHTML).
function highlight(sql: string): ReactNode[] {
  const re = /('(?:[^']|'')*')|("(?:[^"])*")|(--[^\n]*)|(\b\d+(?:\.\d+)?\b)|(\b[A-Za-z_][A-Za-z0-9_]*\b)/g;
  const out: ReactNode[] = [];
  let last = 0;
  let m: RegExpExecArray | null;
  let i = 0;
  while ((m = re.exec(sql))) {
    if (m.index > last) out.push(<Fragment key={i++}>{sql.slice(last, m.index)}</Fragment>);
    const [tok] = m;
    const cls = m[1] ? "tok-str" : m[2] ? "tok-ident" : m[3] ? "tok-com" : m[4] ? "tok-num"
      : KEYWORDS.has(tok.toLowerCase()) ? "tok-kw" : "";
    out.push(cls ? <span key={i++} className={cls}>{tok}</span> : <Fragment key={i++}>{tok}</Fragment>);
    last = m.index + tok.length;
  }
  if (last < sql.length) out.push(<Fragment key={i++}>{sql.slice(last)}</Fragment>);
  return out;
}

export function SqlBlock({ sql }: { sql: string }) {
  return (
    <div className="sql">
      <div className="sql-head">
        <span>SQL</span>
        <CopyButton text={sql} />
      </div>
      <pre><code>{highlight(sql)}</code></pre>
    </div>
  );
}
