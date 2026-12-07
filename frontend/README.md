# NL2SQL frontend

React + TypeScript + Vite chat UI for the NL2SQL backend in `../backend`. It has no UI-library
dependencies: React and plain CSS only.

## What it does
- Chat with follow-ups. Each conversation maps to one backend session, so "only female ones" works.
- Answers in four shapes: **ok** (text or a big number, plus a sortable result table and CSV export),
  **clarify** (option chips you click to answer), **unanswerable** (info callout), **error** (with a
  technical detail panel and Retry).
- Shows the assumptions and data-quality warnings the backend returns, the validated SQL (highlighted,
  copyable), the tables used and per-stage timings. It also badges cached and self-corrected answers.
- Shows the signed-in user and their data scope (`GET /v1/me`), plus the service status (`GET /health`).
- Supports light and dark mode, phone layouts, keyboard use and reduced motion.
- Privacy: conversations are kept in `sessionStorage` (cleared when the tab closes), capped at 20
  conversations and 200 stored rows per answer. Deleting a chat also clears the backend's session memory.

## Run it locally

```powershell
npm install
```

```powershell
Copy-Item .env.example .env.local
```

Set `NL2SQL_GATEWAY_TOKEN` in `.env.local` to the same value the backend uses. Then start the backend
(see `../backend/README.md`) and the dev server:

```powershell
npm run dev
```

Open http://localhost:5180. The Vite dev server proxies `/api/*` to the backend and adds the gateway
token on the server side, so the token never reaches the browser. The **Dev identity** button (dev
build only) sets the user id, roles and clinic or hospital ids the backend should assume. Use it to
test admin, doctor, PII and fail-closed scopes.

## Production

```powershell
npm run build
```

Serve `dist/` as static files behind the **same gateway** as the API, with `/api/*` routed to the
backend (`VITE_API_BASE` changes that path at build time). The gateway authenticates the user, drops any
`X-User-*` / `X-Gateway-Token` headers coming from the browser, and sets them itself. The production
build never sends identity headers. If the UI must run on a different origin, add it to
`api.cors_origins` in `backend/config/settings.yaml`. To hide SQL from end users, set `api.expose_sql: false`.

## Customising
- `src/config.ts`: app name, empty-state suggestions, table page size.
- `src/styles.css`: theme colours (CSS variables at the top, light and dark).
