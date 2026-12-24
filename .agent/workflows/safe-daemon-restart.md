---
description: Safely stop, wait for SQLite WAL checkpoint/lock release, restart, and verify CleaDaemon and CleaVoice Windows tasks.
---

# Safe Daemon Restart Workflow (`safe-daemon-restart`)

Only run this workflow when explicitly asked to restart live Clea background services. Never run it during unit tests, and **never launch Electron HUD** from agent shells.

## Why the 2-Second Wait Is Mandatory

`CleaDaemon` (`src/clea/core/daemon.py`) holds `InstanceLock` (`%LOCALAPPDATA%\clea\daemon.lock`) and a persistent SQLite WAL connection (`%LOCALAPPDATA%\clea\memory.db` via `src/clea/memory/database.py`). On graceful stop, it runs `PRAGMA wal_checkpoint(TRUNCATE)` and releases `daemon.lock` and TCP ports `8765` / `8766`. Starting a new instance immediately can collide with the lock or incomplete WAL checkpoint on Windows.

## Step 1: Inspect Current Scheduled Task & Process State (Read-Only)

```powershell
Get-ScheduledTask -TaskName CleaDaemon, CleaVoice -ErrorAction SilentlyContinue |
  Select-Object TaskName, State | Format-Table -AutoSize

Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -match 'clea(\.surfaces\.cli\.main)?\s+(daemon|voice)' } |
  Select-Object ProcessId, Name, CommandLine | Format-Table -AutoSize -Wrap
```

## Step 2: Stop `CleaVoice` First, Then `CleaDaemon`

```powershell
Stop-ScheduledTask -TaskName CleaVoice -ErrorAction SilentlyContinue
Stop-ScheduledTask -TaskName CleaDaemon -ErrorAction SilentlyContinue
```

## Step 3: Wait at Least 2 Seconds & Verify Clean Exit

```powershell
Start-Sleep -Seconds 2

$lingering = Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -match 'clea(\.surfaces\.cli\.main)?\s+(daemon|voice)' }
if ($lingering) {
  Write-Warning "Lingering Clea process(es) still exiting; wait another 2s before starting."
  $lingering | Select-Object ProcessId, Name, CommandLine | Format-Table -AutoSize -Wrap
  Start-Sleep -Seconds 2
}
```

Confirm ports `8765` and `8766` are no longer listening before restarting:

```powershell
Get-NetTCPConnection -LocalPort 8765, 8766 -State Listen -ErrorAction SilentlyContinue |
  Select-Object LocalAddress, LocalPort, OwningProcess | Format-Table -AutoSize
```

## Step 4: Start `CleaDaemon`, Wait for Readiness, Then Start `CleaVoice`

```powershell
Start-ScheduledTask -TaskName CleaDaemon
Start-Sleep -Seconds 2
Start-ScheduledTask -TaskName CleaVoice
Start-Sleep -Seconds 2
```

## Step 5: Verify Tasks, Listeners & `daemon.log` (Zero Secrets Printed)

```powershell
Get-ScheduledTask -TaskName CleaDaemon, CleaVoice -ErrorAction SilentlyContinue |
  Select-Object TaskName, State | Format-Table -AutoSize

Get-NetTCPConnection -LocalPort 8765, 8766 -State Listen -ErrorAction SilentlyContinue |
  Select-Object LocalAddress, LocalPort, OwningProcess | Format-Table -AutoSize

Write-Host ("session_token exists: " + (Test-Path "$env:LOCALAPPDATA\clea\session_token"))
Write-Host ("extension_bridge.token exists: " + (Test-Path "$env:LOCALAPPDATA\clea\extension_bridge.token"))

$daemonLog = "$env:LOCALAPPDATA\clea\logs\daemon.log"
if (Test-Path $daemonLog) {
  Get-Content $daemonLog -Tail 30 |
    ForEach-Object { $_ -replace '(?i)(token|api[_-]?key|bearer|authorization)([\s:=]+)\S+', '$1$2[REDACTED]' }
}
```

Expected healthy indicators:
- Both `CleaDaemon` and `CleaVoice` show `Running`.
- `127.0.0.1:8765` (`CleaDaemon`) and `127.0.0.1:8766` (`ExtensionBridge`, unless `CLEA_EXT_BRIDGE_PORT=off`) are `Listen`.
- `daemon.log` shows `Clea daemon listening on ws://127.0.0.1:8765` and `Clea MV3 extension bridge listening on ws://127.0.0.1:8766` with no startup tracebacks.
