# OneBox — Handoff

**Status:** living · 2026-11-06. Read this first when resuming. It states where the project is and gives a prompt for the next working session.

## 1. Where we are

- **Code baseline:** on `main` the application code is unchanged since commit `4599ff1` (the PR #6 merge); later commits there touch only docs, tests, `.gitignore` and the MIT `LICENSE`. The branch `fix/audit-findings` (not merged) adds the audit fixes below, one commit each (`git log 4599ff1..fix/audit-findings`).
- **Audit fixes done on that branch (2026-12-12):** sign-in tokens must carry an audience; the HTML sanitizer no longer stalls on crafted mail; subject line breaks are refused; the worker survives a failing retention cleanup (task 0.2); triage retries are capped (0.3); a resync lists only recent mail; an approve that fails to load credentials is finalized instead of left `processing`; CI fails when the database tests cannot run; HTTP tests for the ledger routes and the push endpoint (0.11).
- **Task 0.4 done on `fix/stuck-action-sweep` (2026-12-12, branched from `fix/audit-findings`, not merged):** attempt and lease times come from the database clock; the worker sweeps every 30 s and moves a row still `processing` 60 s after its lease ended to "needs checking" (audited as `swept_expired_lease`); a confirmed result is kept after the lease ended, and a confirmed success is also kept after the sweep (`succeeded_late`); `overdue_processing_actions` in `GET /mail/agent/status` is the alert signal.
- **Task 0.13 done on `fix/reconcile-quiet-period` (2026-12-12, stacked on `fix/stuck-action-sweep`, not merged):** reconcile reports `failed` only 10 minutes after the attempt started (before that the row stays "needs checking" with `error_code` `reconcile_quiet_period`), and the Gmail lookup searches spam and trash. An operator still runs reconcile; owners cannot yet (task 4.1).
- **Verified on 2026-12-12 on that branch:** lint clean; OpenAPI drift check passes; **316 tests pass** against real PostgreSQL. Earlier check at the baseline (2026-11-05): one Alembic head with no schema drift; the API boots and answers `/livez`, `/readyz`, `/actions` (401 without a token) and `/mail/triage`.
- **Built:** the approval ledger and its states; Gmail, Calendar and Tasks writes with deterministic IDs and markers; reconciliation; Pub/Sub push, notification jobs with leases, triage with zero tools; encrypted credential storage; list endpoints; CI.
- **Not built:** sign-in and sessions, connections and switches, email-to-proposals bridge, web client, Outlook, demo mode, deploy, rate limits, disconnect.
- **Decisions are locked in** [DECISIONS/](DECISIONS/). The plan is [ROADMAP.md](ROADMAP.md) (phases and totals) and [TASKS.md](TASKS.md) (every task). The next tasks are 0.5 to 0.9 (error envelope, ledger bypasses, cleanups, plaintext credential column, CI audit).

## 2. Resume prompt (full version)

```
Resume the OneBox project (Python 3.12, FastAPI async, PostgreSQL via SQLAlchemy async + Alembic,
Redis, Gemini on Vertex AI, Google OAuth and Pub/Sub). Read .lock/README.md, then .lock/PRD.md,
.lock/ARCHITECTURE.md, .lock/ROADMAP.md, .lock/TASKS.md, .lock/AGENT_GUIDE.md and the ADRs in
.lock/DECISIONS/ before changing anything.

Task: execute TASKS Phase 0 in the listed order starting at task 0.1, using the commit plan under each task. Minor tasks commit directly
on main; major tasks go on a new branch with a plain name (feat/, fix/, refactor/, docs/ or chore/
prefix, never claude/), as set out in .lock/ENGINEERING_PRACTICES.md section 3 and the "Lands"
column of .lock/TASKS.md.
Workflow per task: state the task and its done-when in one line; write the failing test first
and run it to confirm it fails for the intended reason (RED); implement the smallest fix to GREEN;
refactor with tests green; run lint, the OpenAPI drift check, migrations check and the full suite;
review the diff (and security-review anything touching auth, tokens or external writes); commit
with a conventional message.

Constraints: the AI only proposes and a human approves (ADR-0001); every external write goes
through the ledger; no secrets or personal data in code, docs or logs; minor changes on main and major
changes on a plainly named branch (never claude/); do not push without explicit approval; do not add anything outside the roadmap (freeze rule); keep
changes behavior-neutral unless the step says otherwise.

Acceptance: each step's exit criteria shown by a passing test or command output; suite green;
docs in .lock updated in the same change; report what was run and what was not.
Model: a strong model for planning and security-sensitive steps; a standard coding model for
implementation.
```

## 3. Resume prompt (quick version)

```
Read .lock/TASKS.md. Do Phase 0 task by task, in the listed order: failing test first, minimal fix, refactor,
lint + OpenAPI check + full suite, conventional commit. Minor on main, major on a plain branch
(never claude/). No push without approval.
```

## 4. Environment traps

- Minor work happens on `main`, major work on a branch (see ENGINEERING_PRACTICES section 3). Before starting, confirm `main` is up to date with `origin/main` and the working tree is clean. Prefer the main checkout over an auto-created worktree, whose branch name would start with `claude/`.
- Tests need a throwaway PostgreSQL (not Redis); the required environment variable **names** are in `.github/workflows/backend.yml` and `.env.example`. Never commit values.
- **Integration tests that need PostgreSQL skip silently when it is unreachable** (44 collected tests: with `DATABASE_URL` exported but no database, a run shows 202 passed and 44 skipped; with it unset they fail with a `KeyError`). Confirm they actually ran before trusting a green result.
- CI has a PostgreSQL service but no Redis service. It reports coverage in the run summary (no minimum yet) and has no dependency-scanning tooling.
- Local automation hooks may ask for stated facts before the first shell command or new file; state them and retry.
- Run databases in disposable containers and remove them afterwards.
- Generated OpenAPI (`docs/openapi.json`) must be regenerated whenever routes change.

## 5. Doc debt (do early)

- [ ] **Finish re-fetching the sources behind [RESEARCH_EVIDENCE.md](RESEARCH_EVIDENCE.md) §9.** Done on 2026-11-07: provider limits, platform costs and model prices (§9.1, part of §9.4, `ARCHITECTURE.md` §12). Still unverified: the 16,501-posting hiring count (§9.2), prior-art licenses (§9.3), and the consolidation, privacy and demand claims (§9.4).
- [ ] Render the Mermaid diagrams on a GitHub preview and fix any syntax errors; they were not rendered locally.
- [x] Run the commands in `ENGINEERING_PRACTICES.md` once. Done on 2026-11-07 and corrected (database and Redis startup, `PYTHONPATH`, the Compose variables). Not run: the worker, `pip-compile` and gitleaks, which need real settings or the network.

## 6. Working agreements

- Docs in `.lock/` change in the same change (commit or branch) as the behavior they describe.
- A locked decision changes only through a new ADR.
- Claims follow [THREAT_MODEL.md](THREAT_MODEL.md) §8.
- Evidence lives in [RESEARCH_EVIDENCE.md](RESEARCH_EVIDENCE.md); anything not there is marked unverified.
