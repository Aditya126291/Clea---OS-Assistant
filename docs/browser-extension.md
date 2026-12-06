# Clea Local Browser Extension (Chrome / Edge MV3)

Clea's Manifest V3 browser extension provides zero-banner, zero-dialog browser and PWA automation over an authenticated `127.0.0.1` WebSocket—eliminating Chrome 144+/158's remote-debugging consent popups and yellow debugging banners.

Because the extension uses only `tabs`, `scripting`, `activeTab`, `storage`, and `alarms` (never `chrome.debugger`), Chrome and Edge never display remote-debugging warnings. Whenever the extension is disconnected or encounters a browser-restricted page (such as `chrome://`, `edge://`, or the Chrome Web Store), Clea automatically falls back to its existing CDP bridge.

## 5-Step Setup

1. **Start Clea Daemon once** so Clea generates your per-install bridge token at:
   ```text
   %LOCALAPPDATA%\clea\extension_bridge.token
   ```
   (The file is locked to your Windows user account via NTFS ACL and listened on `ws://127.0.0.1:8766` by default.)

2. **Open the browser extensions page**:
   - **Chrome:** navigate to `chrome://extensions`
   - **Edge:** navigate to `edge://extensions`

3. **Enable Developer Mode** using the toggle in the top-right corner (Chrome) or left sidebar (Edge).

4. **Load the unpacked extension**:
   - Click **Load unpacked** and select:
     ```text
     C:\Projects\Clea\extension
     ```

5. **Paste the local token once**:
   - Copy the contents of `%LOCALAPPDATA%\clea\extension_bridge.token` (PowerShell: `Get-Content "$env:LOCALAPPDATA\clea\extension_bridge.token" | Set-Clipboard`).
   - Click the **Clea Browser Bridge** extension icon in the toolbar, paste the token into **Bridge Auth Token**, and click **Save & Connect**.
   - Confirm the status pill switches to **Connected**. The token is persisted in `chrome.storage.local` and reconnects automatically across restarts.

## Optional Configuration

- **Custom localhost port:** Set `CLEA_EXT_BRIDGE_PORT=<port>` before starting Clea (default: `8766`) and update **Localhost Bridge Port** in the extension popup to match.
- **Disable the extension bridge:** Set `CLEA_EXT_BRIDGE_PORT=off` to run CDP-only.
- **Security model:** The bridge binds strictly to `127.0.0.1`, validates every WebSocket handshake token in constant time (`hmac.compare_digest`), and rejects cross-origin web requests.
