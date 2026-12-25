---
description: Perform read-only triage of Clea daemon.log, voice.log, and audit.jsonl without mutating user state or printing secrets.
---

# Read-Only Log Triage Workflow (`triage-logs`)

Use this workflow to diagnose daemon, voice, planner, extension bridge, or tool-execution issues.

## Hard Safety Rules
- **Read-only only:** NEVER edit, truncate, rotate, or delete any file in `%LOCALAPPDATA%\clea\`.
- **Never print secrets:** NEVER read `.env`, `%LOCALAPPDATA%\clea\session_token`, or `%LOCALAPPDATA%\clea\extension_bridge.token`. Always redact token/key patterns in log output and omit raw tool `arguments` from `audit.jsonl` (which may contain user text or file paths).

## Step 1: Check Log File Presence, Sizes & Timestamps

```powershell
$logDir = "$env:LOCALAPPDATA\clea\logs"
Get-ChildItem $logDir -File -ErrorAction SilentlyContinue |
  Where-Object { $_.Name -in @("daemon.log", "voice.log", "audit.jsonl") } |
  Select-Object Name, Length, LastWriteTime | Format-Table -AutoSize
```

## Step 2: Inspect Recent Warnings & Errors in `daemon.log`

```powershell
$daemonLog = "$env:LOCALAPPDATA\clea\logs\daemon.log"
if (Test-Path $daemonLog) {
  Get-Content $daemonLog -Tail 120 |
    Select-String -Pattern '\[(WARNING|ERROR|CRITICAL)\]|Traceback|Exception|listening on|bridge|Ollama|consolidation' |
    ForEach-Object { $_.Line -replace '(?i)(token|api[_-]?key|bearer|authorization|AIza[0-9A-Za-z_-]{10,}|sk-[A-Za-z0-9_-]{10,})([\s:=]*)\S*', '[REDACTED]' }
}
```

## Step 3: Inspect Recent Warnings & Errors in `voice.log` (If Investigating Voice)

```powershell
$voiceLog = "$env:LOCALAPPDATA\clea\logs\voice.log"
if (Test-Path $voiceLog) {
  Get-Content $voiceLog -Tail 100 |
    Select-String -Pattern '\[(WARNING|ERROR|CRITICAL)\]|Traceback|Exception|WASAPI|stall|reconnect|wake' |
    ForEach-Object { $_.Line -replace '(?i)(token|api[_-]?key|bearer|authorization|AIza[0-9A-Za-z_-]{10,}|sk-[A-Za-z0-9_-]{10,})([\s:=]*)\S*', '[REDACTED]' }
}
```

## Step 4: Summarize Recent `audit.jsonl` Outcomes Without Printing Raw Arguments

`AuditLogger` (`src/clea/tools/registry.py`) logs JSONL records containing `timestamp`, `tool` (or `action`), `risk_level`, `allowed`, `outcome`, and `error`. Inspect only sanitized summary fields:

```powershell
$auditPath = "$env:LOCALAPPDATA\clea\logs\audit.jsonl"
if (Test-Path $auditPath) {
  Get-Content $auditPath -Tail 50 | ForEach-Object {
    try {
      $row = $_ | ConvertFrom-Json
      $cleanErr = if ($row.error) { [string]$row.error -replace '(?i)(token|key|bearer)\S*', '[REDACTED]' } else { "" }
      [PSCustomObject]@{
        Timestamp = $row.timestamp
        Target    = if ($row.tool) { $row.tool } else { $row.action }
        Risk      = $row.risk_level
        Allowed   = $row.allowed
        Outcome   = $row.outcome
        Error     = if ($cleanErr.Length -gt 120) { $cleanErr.Substring(0, 120) } else { $cleanErr }
      }
    } catch { }
  } | Format-Table -AutoSize
}
```

## Step 5: Correlate Findings

- **SQLite / lock errors (`database is locked`, `DaemonAlreadyRunningError`)**: Follow `.agent/workflows/safe-daemon-restart.md` (with the 2-second wait) and check `.agent/rules/backend-memory-sqlite.md`.
- **Ollama / planner timeouts or `finish_reason='length'`**: Activate `.agent/skills/local-qwen-tuning/SKILL.md`.
- **Browser bridge fallback / disconnects on port `8766`**: Activate `.agent/skills/mv3-extension-bridge-debug/SKILL.md`.
- **Memory / consolidation failures**: Activate `.agent/skills/memory-store-audit/SKILL.md`.
