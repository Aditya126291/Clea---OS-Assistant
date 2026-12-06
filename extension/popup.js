"use strict";

const statusPill = document.getElementById("status-pill");
const statusDetail = document.getElementById("status-detail");
const portInput = document.getElementById("port-input");
const tokenInput = document.getElementById("token-input");
const toggleTokenBtn = document.getElementById("toggle-token-btn");
const saveBtn = document.getElementById("save-btn");
const reconnectBtn = document.getElementById("reconnect-btn");

function renderStatus(info) {
  if (!info) return;
  const st = info.status || "disconnected";
  statusPill.className = `pill ${st}`;
  if (st === "connected") {
    statusPill.textContent = "Connected";
  } else if (st === "connecting") {
    statusPill.textContent = "Connecting";
  } else if (st === "unconfigured") {
    statusPill.textContent = "Token Needed";
  } else {
    statusPill.textContent = "Disconnected";
  }

  if (info.port && document.activeElement !== portInput) {
    portInput.value = String(info.port);
  }
  if (info.hasToken && !tokenInput.value) {
    tokenInput.placeholder = "Token saved (paste new token to replace)";
  }

  if (st === "connected") {
    statusDetail.className = "status-line";
    statusDetail.textContent = `Connected to ws://127.0.0.1:${info.port} (${info.browser || "chromium"})`;
  } else if (info.lastError) {
    statusDetail.className = "status-line error";
    statusDetail.textContent = info.lastError;
  } else {
    statusDetail.className = "status-line";
    statusDetail.textContent = `Endpoint: ws://127.0.0.1:${info.port || 8766}`;
  }
}

function refreshStatus() {
  chrome.runtime.sendMessage({ type: "clea.getStatus" }, (resp) => {
    if (chrome.runtime.lastError) {
      statusDetail.className = "status-line error";
      statusDetail.textContent = chrome.runtime.lastError.message;
      return;
    }
    renderStatus(resp);
  });
}

toggleTokenBtn.addEventListener("click", () => {
  const hidden = tokenInput.type === "password";
  tokenInput.type = hidden ? "text" : "password";
  toggleTokenBtn.textContent = hidden ? "Hide" : "Show";
});

saveBtn.addEventListener("click", () => {
  const port = Number(portInput.value);
  if (!Number.isInteger(port) || port < 1 || port > 65535) {
    statusDetail.className = "status-line error";
    statusDetail.textContent = "Port must be an integer between 1 and 65535.";
    return;
  }
  const token = tokenInput.value.trim();
  chrome.runtime.sendMessage({ type: "clea.saveConfig", port, token }, (resp) => {
    if (chrome.runtime.lastError) {
      statusDetail.className = "status-line error";
      statusDetail.textContent = chrome.runtime.lastError.message;
      return;
    }
    renderStatus(resp);
    if (resp && resp.ok !== false) {
      tokenInput.value = "";
      setTimeout(refreshStatus, 600);
    }
  });
});

reconnectBtn.addEventListener("click", () => {
  chrome.runtime.sendMessage({ type: "clea.reconnect" }, (resp) => {
    if (chrome.runtime.lastError) {
      statusDetail.className = "status-line error";
      statusDetail.textContent = chrome.runtime.lastError.message;
      return;
    }
    renderStatus(resp);
    setTimeout(refreshStatus, 600);
  });
});

refreshStatus();
