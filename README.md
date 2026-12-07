# Rasayu NL2SQL

Ask questions about the Rasayu PostgreSQL database in plain English. The service writes safe,
read-only SQL, runs it within the caller's data scope, and explains the result.

```
rasayu-nl2sql/
├── backend/    Python service: schema catalog, retrieval, LLM SQL generation (OpenAI by default), validation,
│               read-only execution, FastAPI, tests and golden-set evaluation
│               → see backend/README.md
└── frontend/   React + TypeScript chat UI (Vite)
                → see frontend/README.md
```

## Quick start (local)

Backend (terminal 1):

```powershell
cd backend
```

```powershell
python -m venv .venv
```

```powershell
.\.venv\Scripts\Activate.ps1
```

```powershell
pip install -r requirements.txt
```

(The `.venv` already exists in this copy with everything installed, so you only need the activate step.
If PowerShell blocks the script, run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.)

Fill in `OPENAI_API_KEY` and `NL2SQL_DATABASE__DSN` in `backend/.env` (already created, with a random
`NL2SQL_GATEWAY_TOKEN`; the template is `backend/.env.example`). Then:

```powershell
python -m nl2sql serve --port 8000
```

Frontend (terminal 2):

```powershell
cd frontend
```

```powershell
npm install
```

`frontend/.env.local` already exists with the same gateway token as `backend/.env`. If you change
the token, change it in both files. Then:

```powershell
npm run dev
```

Open http://localhost:5180.

Without `NL2SQL_DATABASE__DSN` the backend still starts and generates validated SQL, but returns no
rows. The UI then shows "SQL preview only".
