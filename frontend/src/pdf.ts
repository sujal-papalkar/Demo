/**
 * Minimal PDF writer for result tables: no dependencies, A4 landscape, built-in Helvetica.
 * Long cell text wraps (up to MAX_LINES lines, then "..."); the header row repeats on every page.
 * Characters outside the PDF's standard (WinAnsi) character set are printed as "?".
 */
import { formatCell } from "./format";

const PAGE_W = 842, PAGE_H = 595, MARGIN = 36;      // A4 landscape, points
const FS = 8, LINE = 10, PAD = 3, MAX_LINES = 4;     // body font size, line height, cell padding

// Helvetica glyph widths (1/1000 em) for ASCII 32..126, from the standard font metrics
const W = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278, 556, 556, 556, 556,
  556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556, 1015, 667, 667, 722, 722, 667, 611, 778, 722, 278,
  500, 667, 556, 833, 722, 778, 667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
  333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556, 556, 556, 333, 500, 278, 556,
  500, 722, 500, 500, 500, 334, 260, 334, 584];

// Unicode -> WinAnsi codes for common punctuation outside Latin-1
const WIN: Record<string, number> = {
  "€": 0x80, "‚": 0x82, "„": 0x84, "…": 0x85, "‘": 0x91, "’": 0x92, "“": 0x93, "”": 0x94,
  "•": 0x95, "–": 0x96, "—": 0x97, "™": 0x99,
};

function toWin(s: string): string {
  let out = "";
  for (const ch of s.replace(/[\r\n\t]+/g, " ")) {
    const c = ch.codePointAt(0)!;
    if ((c >= 32 && c <= 126) || (c >= 0xa0 && c <= 0xff)) out += ch;
    else if (WIN[ch]) out += String.fromCharCode(WIN[ch]);
    else {
      const plain = ch.normalize("NFD").replace(/[̀-ͯ]/g, "");   // é -> e when needed
      out += plain.length === 1 && plain.charCodeAt(0) < 127 ? plain : "?";
    }
  }
  return out;
}

function width(s: string, size: number, bold = false): number {
  let w = 0;
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    w += c >= 32 && c <= 126 ? W[c - 32] : 556;
  }
  return (w * size * (bold ? 1.08 : 1)) / 1000;
}

/** Split text into lines that fit `maxW`; at most `max` lines, the last ending in "..." if cut. */
function wrap(s: string, maxW: number, size: number, max: number, bold = false): string[] {
  const lines: string[] = [];
  let cur = "";
  const words = s.split(" ");
  for (let wi = 0; wi < words.length; wi++) {
    let word = words[wi];
    while (width(word, size, bold) > maxW) {          // a single word longer than the cell
      let n = word.length;
      while (n > 1 && width(word.slice(0, n), size, bold) > maxW) n--;
      if (cur) { lines.push(cur); cur = ""; }
      lines.push(word.slice(0, n));
      word = word.slice(n);
    }
    const next = cur ? `${cur} ${word}` : word;
    if (width(next, size, bold) <= maxW) cur = next;
    else { lines.push(cur); cur = word; }
  }
  if (cur || !lines.length) lines.push(cur);
  if (lines.length > max) {
    let last = lines[max - 1];
    while (last && width(last + "...", size, bold) > maxW) last = last.slice(0, -1);
    return [...lines.slice(0, max - 1), last + "..."];
  }
  return lines;
}

const esc = (s: string) => s.replace(/\\/g, "\\\\").replace(/\(/g, "\\(").replace(/\)/g, "\\)");
const num = (n: number) => (Math.round(n * 100) / 100).toString();

function text(x: number, y: number, s: string, size: number, bold = false): string {
  return `BT /${bold ? "F2" : "F1"} ${size} Tf ${num(x)} ${num(y)} Td (${esc(s)}) Tj ET\n`;
}

export interface PdfTable {
  title: string;           // e.g. the user's question
  subtitle?: string;       // e.g. "12 rows - 2026-12-07"
  columns: string[];
  rows: unknown[][];
  numeric?: boolean[];     // right-align these columns
}

export function tablePdf({ title, subtitle, columns, rows, numeric = [] }: PdfTable): Blob {
  const usable = PAGE_W - 2 * MARGIN;
  const head = columns.map((c) => toWin(c));
  const body = rows.map((r) => columns.map((_, i) => toWin(formatCell(r[i]))));

  // column widths: proportional to the longest text (capped), at least a minimum
  const want = head.map((h, i) => {
    let w = width(h, FS, true);
    for (const r of body.slice(0, 500)) w = Math.max(w, width(r[i], FS));
    return Math.min(Math.max(w + 2 * PAD, 40), 260);
  });
  const total = want.reduce((a, b) => a + b, 0);
  const colW = want.map((w) => (w * usable) / total);
  const colX = colW.map((_, i) => MARGIN + colW.slice(0, i).reduce((a, b) => a + b, 0));

  const pages: string[] = [];
  let ops = "", y = 0;
  const cell = (lines: string[], i: number, top: number, bold: boolean) => {
    lines.forEach((ln, k) => {
      const tw = width(ln, FS, bold);
      const x = numeric[i] && !bold ? colX[i] + colW[i] - PAD - tw : colX[i] + PAD;
      ops += text(x, top - PAD - FS - k * LINE + 1, ln, FS, bold);
    });
  };
  const headLines = head.map((h, i) => wrap(h, colW[i] - 2 * PAD, FS, 2, true));
  const headH = Math.max(...headLines.map((l) => l.length)) * LINE + 2 * PAD;
  const drawHeader = () => {
    ops += `0.93 0.94 0.96 rg ${num(MARGIN)} ${num(y - headH)} ${num(usable)} ${num(headH)} re f 0 g\n`;
    headLines.forEach((l, i) => cell(l, i, y, true));
    y -= headH;
    ops += `0.6 G 0.5 w ${num(MARGIN)} ${num(y)} m ${num(MARGIN + usable)} ${num(y)} l S 0 G\n`;
  };
  const newPage = (first: boolean) => {
    if (ops) pages.push(ops);
    ops = "";
    y = PAGE_H - MARGIN;
    if (first) {
      for (const ln of wrap(toWin(title), usable, 13, 3, true)) { ops += text(MARGIN, y - 13, ln, 13, true); y -= 17; }
      if (subtitle) { ops += `0.4 g\n${text(MARGIN, y - 10, toWin(subtitle), 9)}0 g\n`; y -= 16; }
      y -= 6;
    }
    drawHeader();
  };

  newPage(true);
  if (!body.length) { ops += text(MARGIN + PAD, y - 14, "No rows.", FS); }
  body.forEach((r, ri) => {
    const lines = r.map((v, i) => wrap(v, colW[i] - 2 * PAD, FS, MAX_LINES));
    const h = Math.max(...lines.map((l) => l.length)) * LINE + 2 * PAD;
    if (y - h < MARGIN + 14) newPage(false);
    if (ri % 2 === 1) ops += `0.98 0.98 0.99 rg ${num(MARGIN)} ${num(y - h)} ${num(usable)} ${num(h)} re f 0 g\n`;
    lines.forEach((l, i) => cell(l, i, y, false));
    y -= h;
    ops += `0.85 G 0.3 w ${num(MARGIN)} ${num(y)} m ${num(MARGIN + usable)} ${num(y)} l S 0 G\n`;
  });
  pages.push(ops);

  // page numbers
  const n = pages.length;
  const content = pages.map((p, i) => {
    const label = `Page ${i + 1} of ${n}`;
    return p + `0.5 g\n${text(PAGE_W - MARGIN - width(label, 8), MARGIN - 18, label, 8)}0 g\n`;
  });

  // ---- assemble the file: catalog, pages, fonts, one content stream per page
  const objs: string[] = [];
  const add = (s: string) => { objs.push(s); return objs.length; };
  const catalog = add("");                       // filled in below
  const pagesObj = add("");
  const f1 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>");
  const f2 = add("<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>");
  const kids: number[] = [];
  for (const c of content) {
    const stream = add(`<< /Length ${c.length} >>\nstream\n${c}endstream`);
    kids.push(add(`<< /Type /Page /Parent ${pagesObj} 0 R /MediaBox [0 0 ${PAGE_W} ${PAGE_H}] ` +
      `/Resources << /Font << /F1 ${f1} 0 R /F2 ${f2} 0 R >> >> /Contents ${stream} 0 R >>`));
  }
  objs[catalog - 1] = `<< /Type /Catalog /Pages ${pagesObj} 0 R >>`;
  objs[pagesObj - 1] = `<< /Type /Pages /Kids [${kids.map((k) => `${k} 0 R`).join(" ")}] /Count ${kids.length} >>`;

  let pdf = "%PDF-1.4\n%\xe2\xe3\xcf\xd3\n";
  const offsets: number[] = [];
  objs.forEach((o, i) => { offsets.push(pdf.length); pdf += `${i + 1} 0 obj\n${o}\nendobj\n`; });
  const xref = pdf.length;
  pdf += `xref\n0 ${objs.length + 1}\n0000000000 65535 f \n`
    + offsets.map((o) => `${String(o).padStart(10, "0")} 00000 n \n`).join("")
    + `trailer\n<< /Size ${objs.length + 1} /Root ${catalog} 0 R >>\nstartxref\n${xref}\n%%EOF\n`;

  // every character is one byte (WinAnsi), so string length = byte length
  const bytes = new Uint8Array(pdf.length);
  for (let i = 0; i < pdf.length; i++) bytes[i] = pdf.charCodeAt(i) & 0xff;
  return new Blob([bytes], { type: "application/pdf" });
}
