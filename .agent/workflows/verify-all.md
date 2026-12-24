---
description: Run Clea's full Python, protocol codegen, and UI/Electron verification suite without mutating live user data or launching Electron.
---

# Full Verification Workflow (`verify-all`)

Run all checks from the repository root (`C:\Projects\Clea`, or your isolated feature worktree) in Windows PowerShell. Never launch Electron HUD or touch `%LOCALAPPDATA%\clea\*`.

> **Junctioned worktree note:** If running inside a junctioned git worktree (see `.agents/skills/clea-worktree-workflow/SKILL.md`), set `$env:PYTHONPATH = "src"` before running direct Python scripts like `scripts/gen_ts_types.py`.

## Step 1: Python Lint, Format & Protocol Codegen Check

```powershell
uv run --no-sync ruff check .
if ($LASTEXITCODE -ne 0) { throw "ruff check failed" }

uv run --no-sync ruff format --check .
if ($LASTEXITCODE -ne 0) { throw "ruff format check failed" }

uv run --no-sync python scripts/gen_ts_types.py --check
if ($LASTEXITCODE -ne 0) { throw "protocol TS codegen drift detected" }
```

If `scripts/gen_ts_types.py --check` fails after editing `src/clea/core/protocol.py`, regenerate and re-check:

```powershell
uv run --no-sync python scripts/gen_ts_types.py
uv run --no-sync python scripts/gen_ts_types.py --check
```

## Step 2: Python Unit Test Suite

```powershell
uv run --no-sync pytest -q
if ($LASTEXITCODE -ne 0) { throw "pytest failed" }
```

## Step 3: UI Typecheck, Lint, Format & Unit Tests

```powershell
pnpm.cmd --dir ui typecheck
if ($LASTEXITCODE -ne 0) { throw "ui typecheck failed" }

pnpm.cmd --dir ui lint
if ($LASTEXITCODE -ne 0) { throw "ui lint failed" }

pnpm.cmd --dir ui format:check
if ($LASTEXITCODE -ne 0) { throw "ui format check failed" }

pnpm.cmd --dir ui test
if ($LASTEXITCODE -ne 0) { throw "ui tests failed" }
```

## Step 4: Full Web + Electron Production Build (`ui/dist/` and `ui/out/`)

Required whenever `ui/` or `ui/src/protocol/generated.ts` changed, and always before manual Electron testing:

```powershell
pnpm.cmd --dir ui build
if ($LASTEXITCODE -ne 0) { throw "ui build failed" }
```

## Step 5: Cleanliness Check

```powershell
git status --short
```

Confirm `.env`, `%LOCALAPPDATA%\clea\*`, and untracked build artifacts were not modified or staged.
