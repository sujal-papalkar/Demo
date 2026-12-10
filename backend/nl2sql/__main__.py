"""Command line.

  python -m nl2sql build-catalog [--pgerd FILE]      # from live DB (default) or ERD export
  python -m nl2sql build-concepts                     # concept draft from the saved catalog (no DB)
  python -m nl2sql inspect "question"                 # show retrieved schema context (no LLM)
  python -m nl2sql ask "question" [--dry-run]         # full pipeline; --dry-run skips execution
  python -m nl2sql chat [--dry-run]                   # interactive multi-turn session
  python -m nl2sql eval gold-check|retrieval|e2e [--dry-run]
  python -m nl2sql eval harvest [--days 30]           # real questions from the logs -> eval/candidates.yaml
  python -m nl2sql eval promote                       # reviewed drafts -> eval/golden.yaml
  python -m nl2sql eval compare [OLD.json NEW.json] [--kind e2e]   # what got better / worse
  python -m nl2sql examples review|approve           # thumbs-up answers -> reviewed few-shot examples
  python -m nl2sql serve [--port 8000]
  python -m nl2sql usage [--days 7] [--by day|user_id|model|status|error_kind] [--csv usage.csv]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys

from .config import load_settings


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="nl2sql")
    ap.add_argument("--config", default=None)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build-catalog"); b.add_argument("--pgerd")
    sub.add_parser("build-concepts", help="write config/concepts.generated.yaml from data/catalog.json")
    sub.add_parser("check-schema", help="exit 1 when the database schema changed since build-catalog")
    i = sub.add_parser("inspect"); i.add_argument("question")
    a = sub.add_parser("ask"); a.add_argument("question"); a.add_argument("--dry-run", action="store_true")
    a.add_argument("--clinics", default=None, help="comma-separated clinic ids to scope as")
    c = sub.add_parser("chat"); c.add_argument("--dry-run", action="store_true")
    e = sub.add_parser("eval")
    e.add_argument("mode", choices=["gold-check", "retrieval", "e2e", "harvest", "promote", "compare"])
    e.add_argument("paths", nargs="*", help="compare: OLD.json NEW.json (default: the two latest --kind reports)")
    e.add_argument("--golden", default="eval/golden.yaml"); e.add_argument("--dry-run", action="store_true")
    e.add_argument("--candidates", default="eval/candidates.yaml")
    e.add_argument("--days", type=int, default=None, help="harvest: only the last N days")
    e.add_argument("--kind", default="e2e", choices=["e2e", "retrieval", "gold-check"])
    x = sub.add_parser("examples", help="few-shot examples from thumbs-up feedback")
    x.add_argument("mode", choices=["review", "approve"])
    x.add_argument("--candidates", default="eval/example_candidates.yaml")
    x.add_argument("--days", type=int, default=None)
    s = sub.add_parser("serve"); s.add_argument("--port", type=int, default=8000); s.add_argument("--host", default="127.0.0.1")
    u = sub.add_parser("usage", help="summarise logs/usage-*.jsonl (tokens, cost, latency)")
    u.add_argument("--days", type=int, default=None, help="only the last N days")
    u.add_argument("--by", choices=["day", "user_id", "model", "status", "error_kind"], default="day")
    u.add_argument("--csv", default=None, help="also export the matching records to this CSV file")
    args = ap.parse_args(argv)
    settings = load_settings(args.config)
    from .observability import setup_logging
    log_dir = setup_logging(settings)

    if args.cmd == "build-catalog":
        from .catalog.store import build_catalog, save_catalog
        from collections import Counter
        cat = build_catalog(settings, pgerd=args.pgerd)
        save_catalog(cat, settings.path(settings.metadata.catalog_path))
        roles = Counter(t.role.value for t in cat)
        edges = Counter(fk.role.value for _, fk in cat.all_foreign_keys())
        print(f"catalog {cat.version}: {len(cat)} tables {dict(roles)}; edges {dict(edges)}; "
              f"inferred {sum(fk.inferred for _, fk in cat.all_foreign_keys())}")
        args.cmd = "build-concepts"

    if args.cmd == "check-schema":
        import psycopg
        from .catalog.store import load_catalog, schema_signature
        with psycopg.connect(settings.database.dsn) as conn:
            conn.read_only = True
            live = schema_signature(lambda q: conn.execute(q).fetchall(), settings.database.schemas)
        built = load_catalog(settings).schema_signature
        same = live == built
        print("catalog matches the database schema" if same else
              f"schema changed (catalog {built or 'unknown'}, database {live}): run `python -m nl2sql build-catalog`")
        return 0 if same else 1

    if args.cmd == "build-concepts":
        from collections import Counter
        from .catalog.concepts import build_concepts, save_generated
        from .catalog.store import load_catalog
        concepts = build_concepts(load_catalog(settings), settings.concepts)
        save_generated(concepts, settings.path(settings.concepts.generated_path))
        print(f"concepts: {dict(Counter(c.kind for c in concepts))} -> {settings.concepts.generated_path} "
              f"(edit {settings.concepts.path} to change them)")
        return 0

    if args.cmd == "inspect":
        from .catalog.store import load_catalog
        from .factory import build_retriever
        cat = load_catalog(settings)
        r = build_retriever(settings, cat)
        cands, hits, ex = r.candidates(args.question)
        print("CANDIDATES:")
        for x in cands[:15]:
            print(f"  {x.score:.4f} {x.fqn} {x.evidence}")
        ctx = r.build_context(args.question, r.default_seeds(cands), hits, ex)
        print("\nCONTEXT (~%d tokens):\n" % (len(ctx.render()) // 4) + ctx.render())
        return 0

    if args.cmd == "serve":
        import uvicorn
        # log_config=None: uvicorn's own and access logs go through our handlers into logs/app.log
        uvicorn.run("nl2sql.api.app:app", host=args.host, port=args.port, log_config=None)
        return 0

    if args.cmd == "usage":
        import datetime as dt
        from pathlib import Path
        from .observability import export_csv, read_usage, summarize
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=args.days)) if args.days else None
        rows = read_usage(log_dir, since)
        if not rows:
            print(f"no usage records in {log_dir}")
            return 0
        print(json.dumps(summarize(rows, args.by), indent=2))
        if args.csv:
            n = export_csv(rows, Path(args.csv))
            print(f"exported {n} records to {args.csv}")
        return 0

    from .factory import build_pipeline
    from .safety.policy import UserContext

    if args.cmd == "examples":
        from .evaluation import examples_review as er
        ex_path = settings.path(settings.metadata.examples_path)
        if args.mode == "review":
            out = er.review(log_dir, ex_path, settings.path(args.candidates), args.days)
            print(json.dumps(out, indent=2))
            if out["new_candidates"]:
                print(f"review {args.candidates}, then run: python -m nl2sql examples approve")
        else:
            from .catalog.store import load_catalog
            from .evaluation.runner import ADMIN
            from .safety.validator import SQLValidator
            cat = load_catalog(settings)
            v = SQLValidator(cat, settings.security, settings.database.schemas, settings.database.default_search_path)
            print(json.dumps(er.approve(settings.path(args.candidates), ex_path, v, ADMIN), indent=2))
        return 0

    if args.cmd == "eval" and args.mode in ("harvest", "promote", "compare"):
        from pathlib import Path
        from .evaluation import harvest as hv
        if args.mode == "harvest":
            out = hv.harvest(log_dir, settings.path(args.golden), settings.path(args.candidates), args.days)
            print(json.dumps(out, indent=2))
            if out["new_drafts"]:
                print(f"review the drafts in {args.candidates}, then run: python -m nl2sql eval promote")
        elif args.mode == "promote":
            from .catalog.store import load_catalog
            from .evaluation.runner import ADMIN
            from .safety.validator import SQLValidator
            cat = load_catalog(settings)
            v = SQLValidator(cat, settings.security, settings.database.schemas, settings.database.default_search_path)
            print(json.dumps(hv.promote(settings.path(args.candidates), settings.path(args.golden), v, ADMIN),
                             indent=2))
        else:
            paths = [Path(p) for p in args.paths] or hv.latest_reports(settings.path("eval/reports"), args.kind)
            if len(paths) != 2:
                print("need two reports: pass OLD.json NEW.json, or run the eval twice first")
                return 1
            print(json.dumps(hv.compare(paths[0], paths[1]), indent=2))
        return 0

    if args.cmd == "eval":
        from .evaluation import runner
        cases = runner.load_cases(args.golden)
        if args.mode == "gold-check":
            from .catalog.store import load_catalog
            from .safety.validator import SQLValidator
            cat = load_catalog(settings)
            rep = runner.gold_check(cases, SQLValidator(cat, settings.security, settings.database.schemas,
                                                        settings.database.default_search_path))
        elif args.mode == "retrieval":
            from .catalog.store import load_catalog
            from .factory import build_retriever
            cat = load_catalog(settings)
            rep = runner.retrieval_eval(cases, build_retriever(settings, cat))
        else:
            pipe = build_pipeline(settings, execute=not args.dry_run)
            rep = runner.e2e_eval(cases, pipe)
        path = runner.write_report(args.mode, rep, "eval/reports")
        print(json.dumps({k: v for k, v in rep.items() if not isinstance(v, list)}, indent=2))
        print(f"report: {path}")
        return 0

    pipe = build_pipeline(settings, execute=not args.dry_run)
    clinics = tuple(int(x) for x in args.clinics.split(",")) if getattr(args, "clinics", None) else None
    user = UserContext("cli", roles=frozenset({"admin"}) if clinics is None else frozenset(), clinic_ids=clinics)
    if args.cmd == "ask":
        print(json.dumps(pipe.ask(args.question, user, "cli").to_dict(), indent=2, default=str))
        return 0
    if args.cmd == "chat":
        print("Ask questions (empty line to quit).")
        while True:
            try:
                q = input("\n> ").strip()
            except EOFError:
                break
            if not q:
                break
            r = pipe.ask(q, user, "cli-chat")
            print(f"\n[{r.status}] {r.answer}")
            if r.sql:
                print(f"\nSQL:\n{r.sql}")
            if r.rows:
                print("\n" + " | ".join(r.columns))
                for row in r.rows[:20]:
                    print(" | ".join(str(v) for v in row))
            for w in r.assumptions + r.warnings:
                print(f"  * {w}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
