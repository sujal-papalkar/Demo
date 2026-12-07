import { useMemo, useState } from "react";
import { TABLE_PAGE_SIZE } from "../config";
import { download, formatCell, isNumeric } from "../format";
import { tablePdf } from "../pdf";
import { Icon } from "./Icon";

interface Props {
  columns: string[];
  rows: unknown[][];
  truncated: boolean;
  rowCount: number;
  filename: string;
  title?: string;          // heading of the downloaded PDF (the question)
}

export function ResultTable({ columns, rows, truncated, rowCount, filename, title }: Props) {
  const [limit, setLimit] = useState(TABLE_PAGE_SIZE);
  const [sort, setSort] = useState<{ col: number; dir: 1 | -1 } | null>(null);

  // a column is numeric when every non-null value is numeric
  const numeric = useMemo(
    () => columns.map((_, c) => rows.some((r) => r[c] != null) && rows.every((r) => r[c] == null || isNumeric(r[c]))),
    [columns, rows],
  );

  const sorted = useMemo(() => {
    if (!sort) return rows;
    const { col, dir } = sort;
    return [...rows].sort((a, b) => {
      const x = a[col], y = b[col];
      if (x == null) return 1;
      if (y == null) return -1;
      if (numeric[col]) return (Number(x) - Number(y)) * dir;
      return String(x).localeCompare(String(y), undefined, { numeric: true }) * dir;
    });
  }, [rows, sort, numeric]);

  const shown = sorted.slice(0, limit);

  const downloadPdf = () => {
    const rowsLabel = `${rowCount.toLocaleString()} row${rowCount === 1 ? "" : "s"}`
      + (truncated ? " (limit reached, more rows exist)" : "");
    download(`${filename}.pdf`, tablePdf({
      title: title || "Query result",
      subtitle: `${rowsLabel} - downloaded ${new Date().toLocaleString()}`,
      columns, rows: sorted, numeric,
    }));
  };

  return (
    <div className="result">
      <div className="result-head">
        <span className="muted">
          <Icon name="table" size={14} /> {rowCount.toLocaleString()} row{rowCount === 1 ? "" : "s"}
          {truncated && " (limit reached, more rows exist)"}
        </span>
        <button type="button" className="btn btn-ghost btn-sm"
                onClick={downloadPdf} title="Download this table as a PDF">
          <Icon name="download" size={14} /> PDF
        </button>
      </div>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              {columns.map((c, i) => (
                <th key={i} className={numeric[i] ? "num" : ""} aria-sort={
                  sort?.col === i ? (sort.dir === 1 ? "ascending" : "descending") : "none"}>
                  <button type="button" onClick={() =>
                    setSort((s) => (s?.col === i ? (s.dir === 1 ? { col: i, dir: -1 } : null) : { col: i, dir: 1 }))}>
                    {c}
                    <span className="sort-ind">{sort?.col === i ? (sort.dir === 1 ? "▲" : "▼") : ""}</span>
                  </button>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {shown.map((r, ri) => (
              <tr key={ri}>
                {r.map((v, ci) => (
                  <td key={ci} className={numeric[ci] ? "num" : ""}>
                    {v === null || v === undefined ? <span className="null">null</span> : formatCell(v)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {sorted.length > limit && (
        <button type="button" className="btn btn-ghost btn-sm show-more"
                onClick={() => setLimit((l) => l + TABLE_PAGE_SIZE * 4)}>
          Show more ({(sorted.length - limit).toLocaleString()} hidden)
        </button>
      )}
    </div>
  );
}
