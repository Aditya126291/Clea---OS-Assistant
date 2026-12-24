---
name: mv3-extension-bridge-debug
description: >-
  Debug Clea's zero-banner Chrome/Edge Manifest V3 browser extension bridge on
  ws://127.0.0.1:8766 and its CDP fallback. Use when browser automation fails to
  connect, rejects handshakes, hits restricted pages, or falls back unexpectedly
  to CDPBridge.
---

# MV3 Extension Bridge Debugging Playbook

## Architecture & Verified Files

- **Daemon server (`src/clea/tools/extension_bridge.py`)**:
  - `ExtensionBridge` binds strictly to `127.0.0.1` on port `8766` (`DEFAULT_EXT_BRIDGE_PORT = 8766`, env `CLEA_EXT_BRIDGE_PORT`, disable with `off`).
  - Loads or generates a persistent per-install 256-bit token at `%LOCALAPPDATA%\clea\extension_bridge.token` (`load_or_create_extension_token()`, locked with Windows current-user SID NTFS ACL).
  - Validates handshake in `process_request`: loopback peer IP, `Sec-WebSocket-Protocol: clea-ext.v1, clea-ext.token.<token>` (or `Authorization: Bearer`) checked via `hmac.compare_digest`, and Chromium extension origin `^chrome-extension://[a-p]{32}$` (`is_valid_extension_origin()`).
  - Caches `b1..bN` DOM refs per tab (`CachedExtensionRef`) and exposes tab/DOM/navigation RPCs.
- **MV3 extension (`extension/`)**:
  - `extension/manifest.json`: permissions `tabs`, `scripting`, `activeTab`, `storage`, `alarms`, host `<all_urls>` (never `chrome.debugger`).
  - `extension/background.js`: connects to `ws://127.0.0.1:8766` using `clea-ext.v1` + `clea-ext.token.<token>`, keeps service worker alive via `clea-bridge-keepalive` alarm + 20s ping (`PING_INTERVAL_MS = 20000`), exponential reconnect (`1s` to `30s`), and rejects restricted pages (`chrome://`, `edge://`, `brave://`, `devtools://`, `chrome-extension://`, `about:`, Web Store).
  - `extension/popup.html` & `extension/popup.js`: reads/saves `bridgeToken` and `bridgePort` in `chrome.storage.local` and displays status pill (`Connected`, `Connecting`, `Token Needed`, `Disconnected`).
- **CDP fallback (`src/clea/tools/cdp_bridge.py`)**:
  - `CDPBridge._resolve_extension_bridge()` prefers the active `ExtensionBridge` when connected and falls back to CDP (`CLEA_CDP_WS_URL` -> native `DevToolsActivePort` -> `http://127.0.0.1:9222/json/version`) when disconnected or on `ExtensionRestrictedPageError`.
- **Setup reference**: `docs/browser-extension.md`.

## Safety Boundary

- **NEVER print or echo `%LOCALAPPDATA%\clea\extension_bridge.token`**. Only check existence, byte length, or NTFS ACLs.
- **NEVER overwrite or delete `extension_bridge.token`** unless the user explicitly asks to rotate it and reconfigure the browser popup.

## Step 1: Verify Bridge Listener & Token File (Read-Only, Secret-Safe)

```powershell
Get-NetTCPConnection -LocalPort 8766 -State Listen -ErrorAction SilentlyContinue |
  Select-Object LocalAddress, LocalPort, OwningProcess | Format-Table -AutoSize

$tokPath = "$env:LOCALAPPDATA\clea\extension_bridge.token"
if (Test-Path $tokPath) {
  $item = Get-Item $tokPath
  Write-Host ("Token file present: True, Bytes: " + $item.Length + ", Modified: " + $item.LastWriteTime)
} else {
  Write-Host "Token file present: False (start CleaDaemon once to generate it)"
}
```

## Step 2: Check `daemon.log` for Bridge Bind / Handshake / Fallback Events

```powershell
$daemonLog = "$env:LOCALAPPDATA\clea\logs\daemon.log"
if (Test-Path $daemonLog) {
  Get-Content $daemonLog -Tail 120 |
    Select-String -Pattern 'extension bridge|8766|CDP fallback|restricted_page|clea-ext' |
    ForEach-Object { $_.Line -replace '(?i)(token|bearer)([\s:=]+)\S+', '$1$2[REDACTED]' }
}
```

## Step 3: Triage Common Failure Modes

1. **Port `8766` not listening**:
   - Check if `CLEA_EXT_BRIDGE_PORT=off` is set, or if another process bound `8766` (daemon logs `"MV3 extension bridge failed to bind ... continuing with CDP fallback"`).
2. **Extension popup stuck on `Token Needed` or `Disconnected` (HTTP 401/403)**:
   - Token mismatch between `chrome.storage.local` (`bridgeToken`) and `%LOCALAPPDATA%\clea\extension_bridge.token`, or custom port mismatch with `CLEA_EXT_BRIDGE_PORT`. Have the user copy the token directly via clipboard (`Get-Content "$env:LOCALAPPDATA\clea\extension_bridge.token" | Set-Clipboard`) and paste into the popup without printing it to logs/chat.
3. **Restricted page (`ExtensionRestrictedPageError`)**:
   - Expected on `chrome://`, `edge://`, `about:`, or extension store URLs. `CDPBridge` automatically falls back to CDP if Chrome remote debugging is enabled (`chrome://inspect/#remote-debugging`).
4. **Stale `b#` refs after navigation or SPA update**:
   - Trigger a fresh `ui_snapshot` so `ExtensionBridge` refreshes `CachedExtensionRef` entries for the active tab.
5. **Service worker asleep**:
   - Inspect `chrome://extensions` -> Clea Local Browser Bridge -> **Inspect views: service worker** to verify `clea-bridge-keepalive` alarm and 20s WebSocket pings.

## Step 4: Run Deterministic Mocked Bridge Tests

```powershell
uv run --no-sync pytest tests/test_extension_bridge.py tests/test_cdp_bridge_circuit_breaker.py -q
uv run --no-sync ruff check src/clea/tools/extension_bridge.py src/clea/tools/cdp_bridge.py
```
