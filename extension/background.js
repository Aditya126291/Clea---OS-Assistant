"use strict";

const DEFAULT_BRIDGE_PORT = 8766;
const EXT_PROTOCOL = "clea-ext.v1";
const EXT_TOKEN_PREFIX = "clea-ext.token.";
const KEEPALIVE_ALARM = "clea-bridge-keepalive";
const PING_INTERVAL_MS = 20000;
const INITIAL_RECONNECT_MS = 1000;
const MAX_RECONNECT_MS = 30000;

const STORAGE_KEYS = {
  token: "bridgeToken",
  port: "bridgePort",
};

const RESTRICTED_PREFIXES = [
  "chrome://",
  "edge://",
  "brave://",
  "devtools://",
  "chrome-extension://",
  "edge-extension://",
  "chrome-untrusted://",
  "view-source:",
  "about:",
];

const RESTRICTED_HOSTS = [
  "chromewebstore.google.com",
  "chrome.google.com/webstore",
  "microsoftedge.microsoft.com/addons",
];

const STRIPPED_SUBDOMAINS = [
  "www.",
  "m.",
  "mobile.",
  "open.",
  "web.",
  "app.",
  "music.",
  "play.",
];

const state = {
  ws: null,
  status: "disconnected", // unconfigured | connecting | connected | disconnected
  lastError: null,
  lastConnectedAt: null,
  lastPongAt: null,
  port: DEFAULT_BRIDGE_PORT,
  hasToken: false,
  reconnectDelayMs: INITIAL_RECONNECT_MS,
  reconnectTimer: null,
  pingTimer: null,
  connecting: false,
  connectEpoch: 0,
  pingSeq: 0,
  pendingPingId: null,
};

function detectBrowser() {
  const ua = (typeof navigator !== "undefined" && navigator.userAgent) ? navigator.userAgent : "";
  const low = ua.toLowerCase();
  if (low.includes("edg/")) return "edge";
  if (low.includes("brave")) return "brave";
  if (low.includes("chrome/")) return "chrome";
  return "chromium";
}

function normalizePort(raw) {
  const n = Number(raw);
  if (!Number.isInteger(n) || n < 1 || n > 65535) {
    return DEFAULT_BRIDGE_PORT;
  }
  return n;
}

function isValidTokenChars(token) {
  // RFC 6455 Sec-WebSocket-Protocol token characters (no whitespace or control chars)
  return typeof token === "string" && token.length >= 8 && /^[A-Za-z0-9._~-]+$/.test(token);
}

function isRestrictedUrl(url) {
  if (!url || typeof url !== "string") return true;
  const low = url.trim().toLowerCase();
  if (!low) return true;
  for (const prefix of RESTRICTED_PREFIXES) {
    if (low.startsWith(prefix)) return true;
  }
  for (const hostPath of RESTRICTED_HOSTS) {
    if (low.startsWith(`https://${hostPath}`) || low.startsWith(`http://${hostPath}`)) {
      return true;
    }
  }
  return false;
}

function makeRpcError(code, message, data) {
  const err = new Error(message);
  err.rpcCode = code;
  if (data !== undefined) {
    err.rpcData = data;
  }
  return err;
}

function classifyScriptingError(err, url) {
  const msg = String((err && err.message) || err || "Script execution failed");
  const low = msg.toLowerCase();
  if (low.includes("no tab with id")) {
    return makeRpcError("tab_not_found", msg, { url: url || "" });
  }
  if (
    low.includes("cannot access") ||
    low.includes("extensions gallery") ||
    low.includes("restricted") ||
    low.includes("cannot be scripted") ||
    low.includes("missing host permission") ||
    low.includes("chrome://") ||
    low.includes("edge://")
  ) {
    return makeRpcError("restricted_page", msg, { url: url || "" });
  }
  return makeRpcError("scripting_error", msg, { url: url || "" });
}

const TWO_PART_PUBLIC_SUFFIX_SLDS = new Set([
  "co",
  "com",
  "org",
  "net",
  "gov",
  "edu",
  "ac",
]);

function normalizeHost(raw) {
  if (!raw || typeof raw !== "string") return "";
  const s = raw.trim().toLowerCase();
  if (!s) return "";
  try {
    const candidate = s.includes("://") ? s : `https://${s}`;
    let host = new URL(candidate).hostname.toLowerCase().replace(/^\.+|\.+$/g, "");
    for (const prefix of STRIPPED_SUBDOMAINS) {
      if (host.startsWith(prefix) && host.length > prefix.length) {
        const remainder = host.slice(prefix.length);
        const remParts = remainder.split(".").filter(Boolean);
        const isTwoPartPublicSuffix =
          remParts.length === 2 && TWO_PART_PUBLIC_SUFFIX_SLDS.has(remParts[0]);
        if (remParts.length >= 2 && !isTwoPartPublicSuffix) {
          host = remainder;
        }
        break;
      }
    }
    return host;
  } catch {
    return s;
  }
}

function isDomainOrUrlHint(raw, normalizedHost) {
  if (!raw || typeof raw !== "string") return false;
  const s = raw.trim().toLowerCase();
  if (!s) return false;
  if (s.includes("://") || s.includes("/") || s.includes(":")) return true;
  if (normalizedHost === "localhost") return true;
  return Boolean(normalizedHost && normalizedHost.includes("."));
}

function extractScheme(raw) {
  if (!raw || typeof raw !== "string" || !raw.includes("://")) return "";
  try {
    return new URL(raw).protocol.replace(/:$/, "").toLowerCase();
  } catch {
    return "";
  }
}

function schemesCompatible(urlA, urlB) {
  const sa = extractScheme(urlA);
  const sb = extractScheme(urlB);
  if (!sa || !sb || sa === sb) return true;
  return (sa === "http" || sa === "https") && (sb === "http" || sb === "https");
}

function extractExplicitPort(raw) {
  if (!raw || typeof raw !== "string") return null;
  const s = raw.trim();
  if (!s) return null;
  if (s.includes("://")) {
    try {
      const u = new URL(s);
      // URL.port is already "" for default scheme ports (http:80, https:443)
      return u.port || "";
    } catch {
      return null;
    }
  }
  const hostPortPart = s.split(/[/?#]/, 1)[0];
  if (/:(\d+)$/.test(hostPortPart)) {
    const portStr = hostPortPart.match(/:(\d+)$/)[1];
    return portStr === "80" || portStr === "443" ? "" : portStr;
  }
  return null;
}

function portsCompatible(urlA, urlB) {
  const pa = extractExplicitPort(urlA);
  const pb = extractExplicitPort(urlB);
  if (pa === null || pb === null) return true;
  return pa === pb;
}

function extractOrigin(raw) {
  if (!raw || typeof raw !== "string" || !raw.includes("://")) return "";
  try {
    const u = new URL(raw);
    if (u.origin && u.origin !== "null") {
      return u.origin.toLowerCase();
    }
    if (u.protocol && u.host) {
      return `${u.protocol}//${u.host}`.toLowerCase();
    }
    return "";
  } catch {
    return "";
  }
}

function hostBrandToken(host) {
  if (!host) return "";
  const parts = host.split(".").filter(Boolean);
  if (parts.length >= 2) {
    const secondLast = parts[parts.length - 2];
    if (["co", "com", "org", "net", "gov", "edu", "ac"].includes(secondLast) && parts.length >= 3) {
      return parts[parts.length - 3];
    }
    return secondLast;
  }
  return parts[0] || "";
}

function stripBrowserTitleSuffix(title) {
  const low = String(title || "").trim().toLowerCase().replace(/\s+/g, " ");
  const suffixes = [" - google chrome", " - microsoft edge", " - brave", " - chromium"];
  for (const suffix of suffixes) {
    if (low.endsWith(suffix) && low.length > suffix.length) {
      return low.slice(0, -suffix.length).trim();
    }
  }
  return low;
}

function isUnverifiedNavUrl(url) {
  if (!url || typeof url !== "string") return true;
  const low = url.trim().toLowerCase();
  if (!low) return true;
  return (
    low === "about:blank" ||
    low.startsWith("about:blank#") ||
    low.startsWith("about:blank?") ||
    low.startsWith("chrome://newtab") ||
    low.startsWith("edge://newtab") ||
    low.startsWith("chrome-error://") ||
    low.startsWith("edge-error://")
  );
}

function urlsRoughlyMatch(actualUrl, expectedUrl) {
  if (!actualUrl || !expectedUrl) return false;
  if (actualUrl === expectedUrl) return true;
  if (!schemesCompatible(actualUrl, expectedUrl) || !portsCompatible(actualUrl, expectedUrl)) {
    return false;
  }
  try {
    const a = new URL(actualUrl);
    const e = new URL(expectedUrl);
    const sameHost = normalizeHost(actualUrl) === normalizeHost(expectedUrl);
    const samePath = a.pathname.replace(/\/+$/, "") === e.pathname.replace(/\/+$/, "");
    const sameQuery = !e.search || a.search === e.search;
    const sameHash = !e.hash || a.hash === e.hash;
    return sameHost && samePath && sameQuery && sameHash;
  } catch {
    return false;
  }
}

function formatTabInfo(tab, win) {
  const windowType = (win && win.type) || "normal";
  const windowState = (win && win.state) || "normal";
  const windowFocused = Boolean(win && win.focused);
  const url = tab.url || tab.pendingUrl || "";
  return {
    id: tab.id,
    windowId: tab.windowId,
    windowType,
    windowState,
    title: tab.title || "",
    url,
    active: Boolean(tab.active),
    focused: Boolean(windowFocused && tab.active),
    windowFocused,
    audible: Boolean(tab.audible),
    index: typeof tab.index === "number" ? tab.index : 0,
    incognito: Boolean(tab.incognito),
    isPwa: windowType === "app",
  };
}

async function listAllTabs(options = {}) {
  const includeInternal = Boolean(options.includeInternal);
  const windows = await chrome.windows.getAll({
    populate: true,
    windowTypes: ["normal", "popup", "app"],
  });
  const tabs = [];
  for (const win of windows) {
    const winTabs = Array.isArray(win.tabs) ? win.tabs : [];
    for (const tab of winTabs) {
      if (typeof tab.id !== "number") continue;
      const url = tab.url || tab.pendingUrl || "";
      if (
        !includeInternal &&
        (url.startsWith("devtools://") ||
          url.startsWith("chrome-extension://") ||
          url.startsWith("edge-extension://") ||
          url.startsWith("chrome-untrusted://"))
      ) {
        continue;
      }
      tabs.push(formatTabInfo(tab, win));
    }
  }
  return tabs;
}

function selectBestTab(tabs, criteria = {}) {
  if (!Array.isArray(tabs) || tabs.length === 0) return null;

  if (typeof criteria.tabId === "number") {
    return tabs.find((t) => t.id === criteria.tabId) || null;
  }

  let pool = tabs;
  if (criteria.preferPwa === true) {
    pool = tabs.filter((t) => t.isPwa || t.windowType === "app");
  } else if (criteria.preferPwa === false) {
    pool = tabs.filter((t) => !t.isPwa && t.windowType !== "app");
  }
  if (pool.length === 0) return null;

  const targetHint = criteria.url || criteria.domain || "";
  const targetUrlClean = String(targetHint || "").trim().toLowerCase();
  const targetOrigin = extractOrigin(targetHint);
  const targetHost = normalizeHost(targetHint);
  const allowBrandFallback = Boolean(targetHost) && !isDomainOrUrlHint(targetHint, targetHost);
  const targetBrand = allowBrandFallback ? hostBrandToken(targetHost) : "";
  const hintRaw = String(criteria.titleHint || "").trim().toLowerCase().replace(/\s+/g, " ");
  const hintClean = stripBrowserTitleSuffix(hintRaw);

  function score(t) {
    const tUrlClean = String(t.url || "").trim().toLowerCase();
    const tOrigin = extractOrigin(t.url);
    const tHost = normalizeHost(t.url);
    const tBrand = allowBrandFallback && tHost ? hostBrandToken(tHost) : "";
    const tTitleRaw = String(t.title || "").trim().toLowerCase().replace(/\s+/g, " ");
    const tTitleClean = stripBrowserTitleSuffix(tTitleRaw);

    let matchRank = 0;
    const targetUrlTrimmed = targetUrlClean.replace(/\/+$/, "");
    const tUrlTrimmed = tUrlClean.replace(/\/+$/, "");
    if (
      (targetUrlClean.includes("://") || targetUrlClean.startsWith("about:")) &&
      tUrlClean &&
      (tUrlClean === targetUrlClean || (targetUrlTrimmed && tUrlTrimmed === targetUrlTrimmed))
    ) {
      matchRank = 6;
    } else if (targetOrigin && tOrigin && tOrigin === targetOrigin) {
      matchRank = 5;
    } else if (
      targetHost &&
      tHost &&
      schemesCompatible(targetHint, t.url) &&
      portsCompatible(targetHint, t.url) &&
      (tHost === targetHost ||
        (targetHost.includes(".") && tHost.includes(".") && tHost.endsWith(`.${targetHost}`)))
    ) {
      matchRank = 4;
    } else if (allowBrandFallback && targetBrand && tBrand && targetBrand === tBrand) {
      matchRank = 3;
    } else if (allowBrandFallback && targetBrand && tTitleRaw.includes(targetBrand)) {
      matchRank = 2;
    }

    let titleRank = 0;
    let titleSpec = 0;
    if (hintClean) {
      if (hintClean === tTitleClean || (hintRaw && hintRaw === tTitleRaw)) {
        titleRank = 3;
        titleSpec = tTitleClean.length;
      } else if (
        tTitleClean.includes(hintClean) ||
        (tTitleClean && hintClean.includes(tTitleClean)) ||
        (tTitleRaw && hintRaw && hintRaw.includes(tTitleRaw))
      ) {
        titleRank = 2;
        titleSpec = tTitleClean.length;
      }
    }

    const focusRank = t.focused ? 3 : t.active ? 2 : t.windowFocused ? 1 : 0;
    const nonBlank =
      t.url.startsWith("about:blank") || t.url.startsWith("chrome://newtab") ? 0 : 1;
    return [matchRank, titleRank, titleSpec, focusRank, nonBlank];
  }

  function cmpScore(a, b) {
    for (let i = 0; i < a.length; i += 1) {
      if (a[i] !== b[i]) return b[i] - a[i];
    }
    return 0;
  }

  const ranked = pool.map((t) => ({ tab: t, s: score(t) })).sort((x, y) => cmpScore(x.s, y.s));
  const best = ranked[0];

  if (criteria.preferPwa === true && (targetHint || hintClean)) {
    if (best.s[0] === 0 && best.s[1] === 0) {
      return null;
    }
  }
  if (criteria.requireMatch && (targetHint || hintClean)) {
    if (best.s[0] === 0 && best.s[1] === 0) {
      return null;
    }
  }

  return best.tab;
}

async function getTabWithWindow(tabId) {
  const tab = await chrome.tabs.get(tabId);
  let win = null;
  try {
    win = await chrome.windows.get(tab.windowId);
  } catch {
    win = null;
  }
  return formatTabInfo(tab, win);
}

async function resolveTargetTab(params = {}) {
  if (typeof params.tabId === "number") {
    try {
      return await getTabWithWindow(params.tabId);
    } catch (err) {
      throw makeRpcError("tab_not_found", `Tab ${params.tabId} not found: ${err.message}`);
    }
  }
  const tabs = await listAllTabs();
  const chosen = selectBestTab(tabs, {
    url: params.url,
    domain: params.domain,
    preferPwa: params.preferPwa,
    titleHint: params.titleHint,
  });
  if (!chosen) {
    throw makeRpcError("no_active_target", "No matching open browser tab found.");
  }
  return chosen;
}

async function waitForTabSettlement(tabId, opts = {}) {
  const timeoutMs = Math.max(80, Math.min(10000, Number(opts.timeoutMs) || 2500));
  const expectedUrl = opts.expectedUrl || null;
  const beforeUrl = opts.beforeUrl || "";
  const beforeTitle = opts.beforeTitle || "";
  const deadline = Date.now() + timeoutMs;
  let lastUrl = beforeUrl;
  let lastTitle = beforeTitle;
  let poll = 0;

  while (true) {
    poll += 1;
    try {
      const tab = await chrome.tabs.get(tabId);
      const curUrl = tab.url || tab.pendingUrl || lastUrl;
      const curTitle = tab.title || lastTitle;
      const status = String(tab.status || "").toLowerCase();
      lastUrl = curUrl;
      lastTitle = curTitle;

      const changed = curUrl !== beforeUrl || curTitle !== beforeTitle;
      if (status === "complete") {
        if (expectedUrl) {
          if (
            urlsRoughlyMatch(curUrl, expectedUrl) ||
            (curUrl &&
              curUrl !== beforeUrl &&
              !curUrl.startsWith("about:blank") &&
              !curUrl.startsWith("chrome://newtab"))
          ) {
            return { url: curUrl, title: curTitle };
          }
        } else if (changed || poll >= 2) {
          return { url: curUrl, title: curTitle };
        }
      }
    } catch {
      return { url: lastUrl, title: lastTitle };
    }

    const remaining = deadline - Date.now();
    if (remaining <= 0) {
      return { url: lastUrl, title: lastTitle };
    }
    const stepDelay = poll < 3 ? 25 : poll < 8 ? 45 : 80;
    await new Promise((resolve) => setTimeout(resolve, Math.min(stepDelay, remaining)));
  }
}

// ---------------------------------------------------------------------------
// On-demand injected page functions (serialized & executed via chrome.scripting)
// ---------------------------------------------------------------------------

function domSnapshotInPage(options) {
  const maxElements = Math.max(1, Math.min(150, Number(options && options.maxElements) || 60));
  const interactiveOnly = Boolean(options && options.interactiveOnly);
  const maxNameLen = 140;
  const maxValLen = 120;

  const INTERACTIVE_ROLES = new Set([
    "link",
    "button",
    "textbox",
    "searchbox",
    "tab",
    "menuitem",
    "menuitemcheckbox",
    "menuitemradio",
    "checkbox",
    "combobox",
    "radio",
    "switch",
    "slider",
    "spinbutton",
    "option",
  ]);

  const ROLE_NORMALIZATION = {
    link: "link",
    button: "button",
    togglebutton: "button",
    popupbutton: "button",
    textbox: "textbox",
    textarea: "textbox",
    searchbox: "searchbox",
    tab: "tab",
    menuitem: "menuitem",
    menuitemcheckbox: "menuitem",
    menuitemradio: "menuitem",
    checkbox: "checkbox",
    combobox: "combobox",
    radio: "radio",
    radiobutton: "radio",
    switch: "switch",
    slider: "slider",
    spinbutton: "spinbutton",
    option: "option",
    heading: "heading",
  };

  function truncate(text, limit) {
    const clean = String(text || "").replace(/\s+/g, " ").trim();
    if (clean.length <= limit) return clean;
    return `${clean.slice(0, Math.max(1, limit - 1)).trimEnd()}…`;
  }

  function deepActiveElement(rootDoc) {
    let active = rootDoc && rootDoc.activeElement;
    let guard = 0;
    while (active && guard < 12) {
      guard += 1;
      if (active.shadowRoot && active.shadowRoot.activeElement) {
        active = active.shadowRoot.activeElement;
        continue;
      }
      if ((active.tagName || "").toLowerCase() === "iframe") {
        try {
          if (active.contentDocument && active.contentDocument.activeElement) {
            active = active.contentDocument.activeElement;
            continue;
          }
        } catch {
          break;
        }
      }
      break;
    }
    return active;
  }

  const activeEl = deepActiveElement(document);

  function clearAllRefs(root, seen) {
    if (!root || seen.has(root)) return;
    seen.add(root);
    try {
      const marked = root.querySelectorAll("[data-clea-ref]");
      for (let i = 0; i < marked.length; i += 1) {
        marked[i].removeAttribute("data-clea-ref");
      }
    } catch {
      // ignore cross-origin or detached errors
    }
    try {
      const all = root.querySelectorAll("*");
      for (let i = 0; i < all.length; i += 1) {
        const node = all[i];
        if (node.shadowRoot) {
          clearAllRefs(node.shadowRoot, seen);
        }
        if ((node.tagName || "").toLowerCase() === "iframe") {
          try {
            if (node.contentDocument) {
              clearAllRefs(node.contentDocument, seen);
            }
          } catch {
            // cross-origin iframe
          }
        }
      }
    } catch {
      // ignore
    }
  }

  const SKIP_TAGS = new Set([
    "script",
    "style",
    "noscript",
    "template",
    "path",
    "meta",
    "link",
  ]);

  function getVisibleRect(el, win, computedStyle) {
    if (!el || el.nodeType !== 1) return null;
    if (el.hidden || el.hasAttribute("inert")) return null;
    if (el.getAttribute("aria-hidden") === "true") return null;
    let style = computedStyle || null;
    if (!style) {
      try {
        style = win.getComputedStyle(el);
      } catch {
        return null;
      }
    }
    if (!style) return null;
    if (style.display === "none" || style.visibility === "hidden" || style.visibility === "collapse") {
      return null;
    }
    if (parseFloat(style.opacity || "1") === 0) {
      return null;
    }
    const rect = el.getBoundingClientRect();
    if (!rect || rect.width <= 0 || rect.height <= 0) {
      return null;
    }
    return rect;
  }

  function isContentEditableEl(node) {
    if (!node || typeof node.getAttribute !== "function") return false;
    const rawAttr = node.getAttribute("contenteditable");
    if (rawAttr !== null) {
      const norm = String(rawAttr).trim().toLowerCase();
      if (norm === "false") return false;
      if (norm === "" || norm === "true" || norm === "plaintext-only") return true;
    }
    return Boolean(node.isContentEditable);
  }

  function isElementDisabled(node) {
    if (!node) return false;
    if (Boolean(node.disabled)) return true;
    if (
      typeof node.getAttribute === "function" &&
      String(node.getAttribute("aria-disabled") || "").trim().toLowerCase() === "true"
    ) {
      return true;
    }
    if (typeof node.matches === "function") {
      try {
        if (node.matches(":disabled")) return true;
      } catch {
        // ignore unsupported selector
      }
    }
    if (typeof node.closest === "function") {
      try {
        if (node.closest("[inert]")) return true;
      } catch {
        // ignore
      }
    }
    return false;
  }

  function inferRole(el) {
    const rawRole = (el.getAttribute("role") || "").trim().toLowerCase().split(/\s+/)[0];
    if (rawRole && ROLE_NORMALIZATION[rawRole]) {
      return ROLE_NORMALIZATION[rawRole];
    }
    const tag = (el.tagName || "").toLowerCase();
    if (tag === "a" && el.hasAttribute("href")) return "link";
    if (tag === "button" || tag === "summary") return "button";
    if (tag === "textarea") return "textbox";
    if (tag === "select") return "combobox";
    if (tag === "option") return "option";
    if (tag === "input") {
      const t = (el.getAttribute("type") || "text").toLowerCase();
      if (t === "hidden") return "";
      if (t === "search") return "searchbox";
      if (t === "checkbox") return "checkbox";
      if (t === "radio") return "radio";
      if (t === "range") return "slider";
      if (t === "number") return "spinbutton";
      if (["button", "submit", "reset", "image"].includes(t)) return "button";
      return "textbox";
    }
    if (isContentEditableEl(el)) {
      return "textbox";
    }
    if (/^h[1-6]$/.test(tag)) return "heading";
    if (el.hasAttribute("tabindex")) {
      const ti = parseInt(el.getAttribute("tabindex") || "-1", 10);
      if (!Number.isNaN(ti) && ti >= 0) return "button";
    }
    return "";
  }

  function computeAccessibleName(el, doc, rootNode) {
    const ariaLabel = el.getAttribute("aria-label");
    if (ariaLabel && ariaLabel.trim()) return truncate(ariaLabel, maxNameLen);

    const lookupRoot =
      rootNode || (typeof el.getRootNode === "function" ? el.getRootNode() : null) || doc;

    function findById(id) {
      if (!id) return null;
      if (lookupRoot && typeof lookupRoot.getElementById === "function") {
        const hit = lookupRoot.getElementById(id);
        if (hit) return hit;
      }
      if (lookupRoot && typeof lookupRoot.querySelector === "function") {
        try {
          const escaped = typeof CSS !== "undefined" && CSS.escape ? CSS.escape(id) : id;
          const hit = lookupRoot.querySelector(`#${escaped}`);
          if (hit) return hit;
        } catch {
          // ignore invalid id selector
        }
      }
      if (doc && doc !== lookupRoot && typeof doc.getElementById === "function") {
        return doc.getElementById(id);
      }
      return null;
    }

    const labelledBy = el.getAttribute("aria-labelledby");
    if (labelledBy) {
      const parts = [];
      for (const id of labelledBy.trim().split(/\s+/)) {
        const refEl = findById(id);
        if (refEl && refEl.textContent) parts.push(refEl.textContent.trim());
      }
      if (parts.length) return truncate(parts.join(" "), maxNameLen);
    }

    const tag = (el.tagName || "").toLowerCase();
    if (el.id && ["input", "textarea", "select"].includes(tag)) {
      try {
        const escaped = (typeof CSS !== "undefined" && CSS.escape) ? CSS.escape(el.id) : el.id;
        const lbl =
          (lookupRoot &&
            typeof lookupRoot.querySelector === "function" &&
            lookupRoot.querySelector(`label[for="${escaped}"]`)) ||
          (doc && doc !== lookupRoot && doc.querySelector(`label[for="${escaped}"]`));
        if (lbl && lbl.textContent && lbl.textContent.trim()) {
          return truncate(lbl.textContent, maxNameLen);
        }
      } catch {
        // ignore invalid selector
      }
    }

    const parentLabel = el.closest ? el.closest("label") : null;
    if (parentLabel && parentLabel.textContent && parentLabel.textContent.trim()) {
      return truncate(parentLabel.textContent, maxNameLen);
    }

    const placeholder = el.getAttribute("placeholder");
    if (placeholder && placeholder.trim()) return truncate(placeholder, maxNameLen);

    const title = el.getAttribute("title");
    if (title && title.trim()) return truncate(title, maxNameLen);

    const alt = el.getAttribute("alt");
    if (alt && alt.trim()) return truncate(alt, maxNameLen);

    if (tag === "input") {
      const t = (el.getAttribute("type") || "").toLowerCase();
      if (["button", "submit", "reset"].includes(t) && el.value) {
        return truncate(el.value, maxNameLen);
      }
    }

    const txt = (typeof el.innerText === "string" && el.innerText.trim())
      ? el.innerText
      : (el.textContent || "");
    return truncate(txt, maxNameLen);
  }

  function extractValue(el) {
    const tag = (el.tagName || "").toLowerCase();
    if (tag === "input") {
      const t = (el.getAttribute("type") || "text").toLowerCase();
      // Never leak password values into snapshots/telemetry
      if (t === "password") return null;
      if (["checkbox", "radio", "button", "submit", "reset", "image"].includes(t)) return null;
      const v = String(el.value || "");
      return v.trim() ? truncate(v, maxValLen) : null;
    }
    if (tag === "textarea") {
      const v = String(el.value || "");
      return v.trim() ? truncate(v, maxValLen) : null;
    }
    if (tag === "select") {
      const opt = el.options && el.selectedIndex >= 0 ? el.options[el.selectedIndex] : null;
      const v = opt ? (opt.text || opt.value || "") : (el.value || "");
      return String(v).trim() ? truncate(v, maxValLen) : null;
    }
    if (isContentEditableEl(el)) {
      const v = String(el.textContent || "");
      return v.trim() ? truncate(v, maxValLen) : null;
    }
    return null;
  }

  function extractChecked(el, role) {
    const tag = (el.tagName || "").toLowerCase();
    if (tag === "input") {
      const t = (el.getAttribute("type") || "").toLowerCase();
      if (t === "checkbox" || t === "radio") return Boolean(el.checked);
    }
    if (["checkbox", "radio", "switch"].includes(role)) {
      const ac = el.getAttribute("aria-checked");
      if (ac === "true") return true;
      if (ac === "false") return false;
    }
    return null;
  }

  const elements = [];
  let truncated = false;
  const visitedRoots = new Set();
  const maxNodesVisited = 6000;
  let nodesVisited = 0;

  function walkRoot(root, doc, win, rootNode, offsetX, offsetY) {
    if (!root || visitedRoots.has(root) || truncated) return;
    visitedRoots.add(root);

    const stack = [];
    const startChildren = root.children || [];
    for (let i = startChildren.length - 1; i >= 0; i -= 1) {
      stack.push(startChildren[i]);
    }

    while (stack.length > 0 && !truncated) {
      const el = stack.pop();
      nodesVisited += 1;
      if (nodesVisited > maxNodesVisited) {
        truncated = true;
        break;
      }
      if (!el || el.nodeType !== 1) continue;

      const tag = (el.tagName || "").toLowerCase();
      if (SKIP_TAGS.has(tag)) {
        continue;
      }
      if (tag === "svg" && !el.getAttribute("role")) {
        continue;
      }
      if (el.hidden || el.getAttribute("aria-hidden") === "true" || el.hasAttribute("inert")) {
        continue;
      }
      let st = null;
      try {
        st = win.getComputedStyle(el);
        if (st && st.display === "none") {
          continue;
        }
      } catch {
        // ignore style error
      }

      // Queue children (reverse order for pre-order DFS)
      if (el.shadowRoot) {
        walkRoot(el.shadowRoot, doc, win, el.shadowRoot, offsetX, offsetY);
      }
      if (tag === "iframe") {
        try {
          if (el.contentDocument && el.contentDocument.body && el.contentWindow) {
            const fRect = el.getBoundingClientRect ? el.getBoundingClientRect() : { x: 0, y: 0 };
            walkRoot(
              el.contentDocument.body,
              el.contentDocument,
              el.contentWindow,
              el.contentDocument,
              offsetX + (fRect.x || 0),
              offsetY + (fRect.y || 0)
            );
          }
        } catch {
          // Cross-origin iframe; skip safely
        }
      }
      const children = el.children || [];
      for (let i = children.length - 1; i >= 0; i -= 1) {
        stack.push(children[i]);
      }

      const role = inferRole(el);
      if (!role) continue;
      if (interactiveOnly && !INTERACTIVE_ROLES.has(role)) continue;
      const rect = getVisibleRect(el, win, st);
      if (!rect) continue;

      const disabled = isElementDisabled(el);
      if (interactiveOnly && disabled) continue;

      const name = computeAccessibleName(el, doc, rootNode);
      const value = extractValue(el);
      if (!name && !value && !["textbox", "searchbox", "combobox", "slider", "spinbutton"].includes(role)) {
        continue;
      }

      if (elements.length >= maxElements) {
        truncated = true;
        break;
      }

      const ref = `b${elements.length + 1}`;
      try {
        el.setAttribute("data-clea-ref", ref);
      } catch {
        continue;
      }

      const href = tag === "a" ? (el.href || el.getAttribute("href") || null) : null;
      const checked = extractChecked(el, role);
      const focused = activeEl === el;

      elements.push({
        ref,
        role,
        tag,
        name,
        value,
        checked,
        disabled,
        focused,
        href,
        rect: {
          x: Math.round((rect.x || 0) + offsetX),
          y: Math.round((rect.y || 0) + offsetY),
          width: Math.round(rect.width || 0),
          height: Math.round(rect.height || 0),
        },
      });
    }
  }

  clearAllRefs(document, new Set());
  if (document.body) {
    walkRoot(document.body, document, window, document, 0, 0);
  }

  return {
    url: location.href,
    title: document.title || "",
    elements,
    truncated,
  };
}

async function domActInPage(params) {
  const ref = String((params && params.ref) || "").trim().toLowerCase();
  const action = String((params && params.action) || "click").trim().toLowerCase();
  const text = params && typeof params.text === "string" ? params.text : null;
  const valueArg = params && params.value !== undefined && params.value !== null
    ? String(params.value)
    : text;
  const keyArg = params && typeof params.key === "string" ? params.key : "";

  function findByRef(root, visited) {
    if (!root || visited.has(root)) return null;
    visited.add(root);
    try {
      const direct = root.querySelector(`[data-clea-ref="${ref}"]`);
      if (direct) return direct;
    } catch {
      // ignore selector error
    }
    const all = root.querySelectorAll ? root.querySelectorAll("*") : [];
    for (let i = 0; i < all.length; i += 1) {
      const node = all[i];
      if (node.shadowRoot) {
        const hit = findByRef(node.shadowRoot, visited);
        if (hit) return hit;
      }
      if ((node.tagName || "").toLowerCase() === "iframe") {
        try {
          if (node.contentDocument) {
            const hit = findByRef(node.contentDocument, visited);
            if (hit) return hit;
          }
        } catch {
          // cross-origin iframe
        }
      }
    }
    return null;
  }

  function deepActiveElement(rootDoc) {
    let active = rootDoc && rootDoc.activeElement;
    let guard = 0;
    while (active && guard < 12) {
      guard += 1;
      if (active.shadowRoot && active.shadowRoot.activeElement) {
        active = active.shadowRoot.activeElement;
        continue;
      }
      if ((active.tagName || "").toLowerCase() === "iframe") {
        try {
          if (active.contentDocument && active.contentDocument.activeElement) {
            active = active.contentDocument.activeElement;
            continue;
          }
        } catch {
          break;
        }
      }
      break;
    }
    return active;
  }

  const el = findByRef(document, new Set());
  if (!el) {
    return {
      ok: false,
      status: "stale_ref",
      ref,
      action,
      error: `Element ref '${ref}' not found in current DOM. Call dom.snapshot() to refresh refs.`,
    };
  }

  const elDoc = el.ownerDocument || document;
  const elWin = (elDoc && elDoc.defaultView) || window;
  const elRoot = typeof el.getRootNode === "function" ? el.getRootNode() : elDoc;
  const tag = (el.tagName || "").toLowerCase();
  const inputType = tag === "input" ? (el.getAttribute("type") || "text").toLowerCase() : "";
  const isPassword = tag === "input" && inputType === "password";
  function isContentEditableEl(node) {
    if (!node || typeof node.getAttribute !== "function") return false;
    const rawAttr = node.getAttribute("contenteditable");
    if (rawAttr !== null) {
      const norm = String(rawAttr).trim().toLowerCase();
      if (norm === "false") return false;
      if (norm === "" || norm === "true" || norm === "plaintext-only") return true;
    }
    return Boolean(node.isContentEditable);
  }

  const isContentEditable = isContentEditableEl(el);
  const isEditable = Boolean(
    isContentEditable ||
    tag === "textarea" ||
    tag === "select" ||
    (tag === "input" && !["button", "submit", "reset", "image", "checkbox", "radio", "hidden"].includes(inputType))
  );

  function isElementDisabled(node) {
    if (!node) return false;
    if (Boolean(node.disabled)) return true;
    if (
      typeof node.getAttribute === "function" &&
      String(node.getAttribute("aria-disabled") || "").trim().toLowerCase() === "true"
    ) {
      return true;
    }
    if (typeof node.matches === "function") {
      try {
        if (node.matches(":disabled")) return true;
      } catch {
        // ignore unsupported selector
      }
    }
    if (typeof node.closest === "function") {
      try {
        if (node.closest("[inert]")) return true;
      } catch {
        // ignore
      }
    }
    return false;
  }

  function isElementReadOnly(node) {
    if (!node) return false;
    if (Boolean(node.readOnly)) return true;
    if (typeof node.hasAttribute === "function" && node.hasAttribute("readonly")) {
      return true;
    }
    if (
      typeof node.getAttribute === "function" &&
      String(node.getAttribute("aria-readonly") || "").trim().toLowerCase() === "true"
    ) {
      return true;
    }
    return false;
  }

  const isDisabled = isElementDisabled(el);
  const isReadOnly = isElementReadOnly(el);

  const readRawVal = () => {
    if (isContentEditable) return el.textContent || "";
    if (isEditable && "value" in el && typeof el.value === "string") return el.value;
    return null;
  };
  const readSafeVal = () => (isPassword ? null : readRawVal());
  const readChecked = () => {
    if (tag === "input" && (inputType === "checkbox" || inputType === "radio") && typeof el.checked === "boolean") {
      return el.checked;
    }
    const ac = el.getAttribute("aria-checked");
    if (ac === "true") return true;
    if (ac === "false") return false;
    return null;
  };
  const readAriaSig = () =>
    [
      el.getAttribute("aria-expanded") || "",
      el.getAttribute("aria-pressed") || "",
      el.getAttribute("aria-selected") || "",
      el.getAttribute("aria-checked") || "",
      el.getAttribute("aria-label") || "",
      el.getAttribute("aria-disabled") || "",
      String(Boolean(el.disabled)),
      String(el.className || ""),
      String(el.textContent || "").trim().slice(0, 200),
    ].join("|");

  const beforeUrl = location.href;
  const beforeTitle = document.title || "";
  const beforeRawVal = readRawVal();
  const beforeChecked = readChecked();
  const beforeAria = readAriaSig();
  const beforeNodeCount = (elDoc.getElementsByTagName ? elDoc.getElementsByTagName("*").length : 0);
  const beforeActive = deepActiveElement(document);
  const beforeScrollX = elWin.scrollX || 0;
  const beforeScrollY = elWin.scrollY || 0;
  const beforeElScrollTop = el.scrollTop || 0;
  const beforeElScrollLeft = el.scrollLeft || 0;

  let mutationObserved = false;
  const observers = [];
  const MutationObsCtor = elWin.MutationObserver || (typeof MutationObserver !== "undefined" ? MutationObserver : null);
  if (typeof MutationObsCtor === "function") {
    const obsOpts = { childList: true, attributes: true, characterData: true, subtree: true };
    const observeTarget = (node) => {
      if (!node) return;
      try {
        const obs = new MutationObsCtor((records) => {
          if (records && records.length > 0) mutationObserved = true;
        });
        obs.observe(node, obsOpts);
        observers.push(obs);
      } catch {
        // ignore observer attach failure
      }
    };
    observeTarget(elDoc.documentElement || elDoc.body);
    if (elRoot && elRoot !== elDoc) {
      observeTarget(elRoot);
    }
  }

  function drainAndDisconnectObservers() {
    for (let i = 0; i < observers.length; i += 1) {
      try {
        const pending = observers[i].takeRecords();
        if (pending && pending.length > 0) mutationObserved = true;
        observers[i].disconnect();
      } catch {
        // ignore
      }
    }
  }

  function setNativeValue(target, nextVal, inputData) {
    if (isContentEditable) {
      target.textContent = nextVal;
    } else if ("value" in target) {
      const proto = Object.getPrototypeOf(target);
      const desc =
        (proto && Object.getOwnPropertyDescriptor(proto, "value")) ||
        (elWin.HTMLInputElement && Object.getOwnPropertyDescriptor(elWin.HTMLInputElement.prototype, "value")) ||
        (elWin.HTMLTextAreaElement && Object.getOwnPropertyDescriptor(elWin.HTMLTextAreaElement.prototype, "value")) ||
        (elWin.HTMLSelectElement && Object.getOwnPropertyDescriptor(elWin.HTMLSelectElement.prototype, "value"));
      if (desc && typeof desc.set === "function") {
        desc.set.call(target, nextVal);
      } else {
        target.value = nextVal;
      }
    }
    const EventCtor = elWin.Event || Event;
    const InputEventCtor = elWin.InputEvent || (typeof InputEvent !== "undefined" ? InputEvent : null);
    const dataPayload = inputData !== undefined ? inputData : nextVal;
    try {
      if (typeof InputEventCtor === "function") {
        target.dispatchEvent(
          new InputEventCtor("input", {
            bubbles: true,
            composed: true,
            inputType: nextVal === "" ? "deleteContentBackward" : "insertText",
            data: dataPayload,
          })
        );
      } else {
        target.dispatchEvent(new EventCtor("input", { bubbles: true, composed: true }));
      }
    } catch {
      target.dispatchEvent(new EventCtor("input", { bubbles: true, composed: true }));
    }
    target.dispatchEvent(new EventCtor("change", { bubbles: true, composed: true }));
  }

  const KEY_SPECS = {
    enter: { key: "Enter", code: "Enter", keyCode: 13 },
    return: { key: "Enter", code: "Enter", keyCode: 13 },
    tab: { key: "Tab", code: "Tab", keyCode: 9 },
    escape: { key: "Escape", code: "Escape", keyCode: 27 },
    esc: { key: "Escape", code: "Escape", keyCode: 27 },
    backspace: { key: "Backspace", code: "Backspace", keyCode: 8 },
    delete: { key: "Delete", code: "Delete", keyCode: 46 },
    space: { key: " ", code: "Space", keyCode: 32 },
    arrowup: { key: "ArrowUp", code: "ArrowUp", keyCode: 38 },
    up: { key: "ArrowUp", code: "ArrowUp", keyCode: 38 },
    arrowdown: { key: "ArrowDown", code: "ArrowDown", keyCode: 40 },
    down: { key: "ArrowDown", code: "ArrowDown", keyCode: 40 },
    arrowleft: { key: "ArrowLeft", code: "ArrowLeft", keyCode: 37 },
    left: { key: "ArrowLeft", code: "ArrowLeft", keyCode: 37 },
    arrowright: { key: "ArrowRight", code: "ArrowRight", keyCode: 39 },
    right: { key: "ArrowRight", code: "ArrowRight", keyCode: 39 },
    home: { key: "Home", code: "Home", keyCode: 36 },
    end: { key: "End", code: "End", keyCode: 35 },
    pageup: { key: "PageUp", code: "PageUp", keyCode: 33 },
    pagedown: { key: "PageDown", code: "PageDown", keyCode: 34 },
  };

  function parseKeyChord(raw) {
    const trimmed = String(raw || "").trim();
    const parts = trimmed.includes("+") && trimmed !== "+"
      ? trimmed.split("+").map((p) => p.trim()).filter(Boolean)
      : [trimmed];
    let ctrlKey = false;
    let altKey = false;
    let shiftKey = false;
    let metaKey = false;
    let mainPart = trimmed;
    if (parts.length > 1) {
      mainPart = parts[parts.length - 1];
      for (let i = 0; i < parts.length - 1; i += 1) {
        const mod = parts[i].toLowerCase();
        if (mod === "ctrl" || mod === "control") ctrlKey = true;
        else if (mod === "alt" || mod === "option") altKey = true;
        else if (mod === "shift") shiftKey = true;
        else if (mod === "meta" || mod === "cmd" || mod === "command" || mod === "win") metaKey = true;
      }
    }
    const baseSpec = KEY_SPECS[mainPart.toLowerCase()];
    if (baseSpec) {
      return { ...baseSpec, ctrlKey, altKey, shiftKey, metaKey };
    }
    let code = mainPart;
    let keyCode = 0;
    if (mainPart.length === 1) {
      const ch = mainPart;
      if (ch >= "0" && ch <= "9") {
        code = `Digit${ch}`;
        keyCode = ch.charCodeAt(0);
      } else if ((ch >= "a" && ch <= "z") || (ch >= "A" && ch <= "Z")) {
        code = `Key${ch.toUpperCase()}`;
        keyCode = ch.toUpperCase().charCodeAt(0);
      } else {
        keyCode = ch.charCodeAt(0);
      }
    }
    return { key: mainPart, code, keyCode, ctrlKey, altKey, shiftKey, metaKey };
  }

  function resolveSelectOption(selectEl, targetStr) {
    const targetLow = targetStr.trim().toLowerCase();
    let matchedOpt = null;
    for (let i = 0; i < selectEl.options.length; i += 1) {
      const opt = selectEl.options[i];
      if (opt.value === targetStr || opt.text === targetStr) {
        matchedOpt = opt;
        break;
      }
    }
    if (!matchedOpt) {
      for (let i = 0; i < selectEl.options.length; i += 1) {
        const opt = selectEl.options[i];
        if (
          String(opt.value || "").trim().toLowerCase() === targetLow ||
          String(opt.text || "").trim().toLowerCase() === targetLow
        ) {
          matchedOpt = opt;
          break;
        }
      }
    }
    return matchedOpt;
  }

  function scrollTargetIntoView() {
    try {
      if (action !== "scroll" && typeof el.scrollIntoView === "function") {
        el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
      }
    } catch {
      // ignore scrollIntoView error
    }
  }

  const MouseEventCtor = elWin.MouseEvent || MouseEvent;
  const PointerEventCtor = elWin.PointerEvent || (typeof PointerEvent !== "undefined" ? PointerEvent : null);
  const KeyboardEventCtor = elWin.KeyboardEvent || KeyboardEvent;

  let actionDispatched = false;
  let explicitDomChanged = false;
  const getTargetCenter = () => {
    const rect = el.getBoundingClientRect ? el.getBoundingClientRect() : { x: 0, y: 0, width: 0, height: 0 };
    return {
      cx: (rect.x || 0) + (rect.width || 0) / 2,
      cy: (rect.y || 0) + (rect.height || 0) / 2,
    };
  };

  try {
    if (action === "focus") {
      scrollTargetIntoView();
      if (typeof el.focus === "function") el.focus();
      actionDispatched = true;
      explicitDomChanged = deepActiveElement(document) === el;
    } else if (action === "click") {
      if (isDisabled) {
        drainAndDisconnectObservers();
        return {
          ok: false,
          status: "element_disabled",
          ref,
          action,
          error: `Element '${ref}' (<${tag}>) is disabled and cannot be clicked.`,
        };
      }
      scrollTargetIntoView();
      const { cx, cy } = getTargetCenter();
      const mOpts = { bubbles: true, cancelable: true, composed: true, clientX: cx, clientY: cy, button: 0 };
      if (typeof PointerEventCtor === "function") {
        el.dispatchEvent(new PointerEventCtor("pointerdown", mOpts));
      }
      el.dispatchEvent(new MouseEventCtor("mousedown", mOpts));
      if (typeof el.focus === "function") el.focus();
      if (typeof PointerEventCtor === "function") {
        el.dispatchEvent(new PointerEventCtor("pointerup", mOpts));
      }
      el.dispatchEvent(new MouseEventCtor("mouseup", mOpts));
      if (typeof el.click === "function") {
        el.click();
      } else {
        el.dispatchEvent(new MouseEventCtor("click", mOpts));
      }
      actionDispatched = true;
    } else if (action === "double_click") {
      if (isDisabled) {
        drainAndDisconnectObservers();
        return {
          ok: false,
          status: "element_disabled",
          ref,
          action,
          error: `Element '${ref}' (<${tag}>) is disabled and cannot be clicked.`,
        };
      }
      scrollTargetIntoView();
      const { cx, cy } = getTargetCenter();
      const m1 = { bubbles: true, cancelable: true, composed: true, clientX: cx, clientY: cy, button: 0, detail: 1 };
      const m2 = { bubbles: true, cancelable: true, composed: true, clientX: cx, clientY: cy, button: 0, detail: 2 };
      if (typeof el.focus === "function") el.focus();
      el.dispatchEvent(new MouseEventCtor("mousedown", m1));
      el.dispatchEvent(new MouseEventCtor("mouseup", m1));
      el.dispatchEvent(new MouseEventCtor("click", m1));
      el.dispatchEvent(new MouseEventCtor("mousedown", m2));
      el.dispatchEvent(new MouseEventCtor("mouseup", m2));
      el.dispatchEvent(new MouseEventCtor("click", m2));
      el.dispatchEvent(new MouseEventCtor("dblclick", m2));
      actionDispatched = true;
    } else if (action === "right_click") {
      scrollTargetIntoView();
      const { cx, cy } = getTargetCenter();
      const mr = { bubbles: true, cancelable: true, composed: true, clientX: cx, clientY: cy, button: 2, buttons: 2 };
      el.dispatchEvent(new MouseEventCtor("mousedown", mr));
      el.dispatchEvent(new MouseEventCtor("mouseup", mr));
      el.dispatchEvent(new MouseEventCtor("contextmenu", mr));
      actionDispatched = true;
    } else if (action === "set_value" || action === "clear") {
      if (!isEditable) {
        drainAndDisconnectObservers();
        return {
          ok: false,
          status: "not_editable",
          ref,
          action,
          error: `Element '${ref}' (<${tag}>) is not an editable input, textarea, select, or contenteditable element.`,
        };
      }
      if (isDisabled) {
        drainAndDisconnectObservers();
        return {
          ok: false,
          status: "element_disabled",
          ref,
          action,
          error: `Element '${ref}' (<${tag}>) is disabled and cannot be modified.`,
        };
      }
      if (isReadOnly) {
        drainAndDisconnectObservers();
        return {
          ok: false,
          status: "element_readonly",
          ref,
          action,
          error: `Element '${ref}' (<${tag}>) is read-only and cannot be modified.`,
        };
      }
      const nextVal = action === "clear" ? "" : (valueArg === null ? "" : valueArg);
      if (tag === "select" && el.options) {
        const matchedOpt = resolveSelectOption(el, nextVal);
        if (!matchedOpt) {
          drainAndDisconnectObservers();
          return {
            ok: false,
            status: action === "clear" ? "not_editable" : "option_not_found",
            ref,
            action,
            error:
              action === "clear"
                ? `Cannot clear <select> element '${ref}' without an empty option.`
                : `Option '${nextVal}' not found in <select> element '${ref}'.`,
          };
        }
        if (isElementDisabled(matchedOpt)) {
          drainAndDisconnectObservers();
          return {
            ok: false,
            status: "element_disabled",
            ref,
            action,
            error: `Option '${nextVal}' in <select> element '${ref}' is disabled.`,
          };
        }
        scrollTargetIntoView();
        if (typeof el.focus === "function") el.focus();
        setNativeValue(el, matchedOpt.value, matchedOpt.value);
        actionDispatched = true;
        explicitDomChanged = el.value === matchedOpt.value;
      } else {
        scrollTargetIntoView();
        if (typeof el.focus === "function") el.focus();
        setNativeValue(el, nextVal, nextVal);
        actionDispatched = true;
        explicitDomChanged = readRawVal() === nextVal;
      }
    } else if (action === "type") {
      if (!isEditable) {
        drainAndDisconnectObservers();
        return {
          ok: false,
          status: "not_editable",
          ref,
          action,
          error: `Element '${ref}' (<${tag}>) is not an editable input, textarea, or contenteditable element.`,
        };
      }
      if (isDisabled) {
        drainAndDisconnectObservers();
        return {
          ok: false,
          status: "element_disabled",
          ref,
          action,
          error: `Element '${ref}' (<${tag}>) is disabled and cannot be typed into.`,
        };
      }
      if (isReadOnly) {
        drainAndDisconnectObservers();
        return {
          ok: false,
          status: "element_readonly",
          ref,
          action,
          error: `Element '${ref}' (<${tag}>) is read-only and cannot be typed into.`,
        };
      }
      if (tag === "select") {
        drainAndDisconnectObservers();
        return {
          ok: false,
          status: "not_editable",
          ref,
          action,
          error: `Element '${ref}' (<select>) does not support text typing; use 'select' or 'set_value'.`,
        };
      }
      scrollTargetIntoView();
      if (typeof el.focus === "function") el.focus();
      const toInsert = valueArg === null ? "" : valueArg;
      const current = readRawVal() || "";
      setNativeValue(el, current + toInsert, toInsert);
      actionDispatched = true;
      explicitDomChanged = readRawVal() === current + toInsert;
    } else if (action === "press") {
      scrollTargetIntoView();
      if (typeof el.focus === "function") el.focus();
      const spec = parseKeyChord(keyArg);
      const kOpts = {
        key: spec.key,
        code: spec.code,
        keyCode: spec.keyCode,
        which: spec.keyCode,
        ctrlKey: spec.ctrlKey,
        altKey: spec.altKey,
        shiftKey: spec.shiftKey,
        metaKey: spec.metaKey,
        bubbles: true,
        cancelable: true,
        composed: true,
      };
      const notCanceled = el.dispatchEvent(new KeyboardEventCtor("keydown", kOpts));
      if (spec.key === "Enter" || spec.key.length === 1) {
        el.dispatchEvent(new KeyboardEventCtor("keypress", kOpts));
      }
      el.dispatchEvent(new KeyboardEventCtor("keyup", kOpts));
      if (notCanceled && spec.key === "Enter" && !spec.ctrlKey && !spec.altKey && !spec.metaKey) {
        if (tag === "a" || tag === "button") {
          if (typeof el.click === "function") el.click();
        } else if (el.form && typeof el.form.requestSubmit === "function") {
          try {
            el.form.requestSubmit();
          } catch {
            // ignore invalid form submit
          }
        }
      }
      actionDispatched = true;
    } else if (action === "select") {
      if (isDisabled) {
        drainAndDisconnectObservers();
        return {
          ok: false,
          status: "element_disabled",
          ref,
          action,
          error: `Element '${ref}' (<${tag}>) is disabled and cannot be selected.`,
        };
      }
      if (isReadOnly) {
        drainAndDisconnectObservers();
        return {
          ok: false,
          status: "element_readonly",
          ref,
          action,
          error: `Element '${ref}' (<${tag}>) is read-only and cannot be selected.`,
        };
      }
      if (tag === "select" && el.options) {
        const targetStr = valueArg === null ? "" : valueArg;
        const matchedOpt = resolveSelectOption(el, targetStr);
        if (!matchedOpt) {
          drainAndDisconnectObservers();
          return {
            ok: false,
            status: "option_not_found",
            ref,
            action,
            error: `Option '${targetStr}' not found in <select> element '${ref}'.`,
          };
        }
        if (isElementDisabled(matchedOpt)) {
          drainAndDisconnectObservers();
          return {
            ok: false,
            status: "element_disabled",
            ref,
            action,
            error: `Option '${targetStr}' in <select> element '${ref}' is disabled.`,
          };
        }
        scrollTargetIntoView();
        if (typeof el.focus === "function") el.focus();
        setNativeValue(el, matchedOpt.value, matchedOpt.value);
        actionDispatched = true;
        explicitDomChanged = el.value === matchedOpt.value;
      } else {
        scrollTargetIntoView();
        if (typeof el.click === "function") el.click();
        actionDispatched = true;
      }
    } else if (action === "scroll") {
      let dx = Number((params && params.deltaX) || 0);
      let dy = Number((params && params.deltaY) || 0);
      const dir = String((params && params.direction) || "").trim().toLowerCase();
      if (dx === 0 && dy === 0) {
        if (dir === "up") dy = -400;
        else if (dir === "left") dx = -400;
        else if (dir === "right") dx = 400;
        else dy = 400;
      }
      const scrollable = (el.scrollHeight > el.clientHeight) || (el.scrollWidth > el.clientWidth);
      if (scrollable && typeof el.scrollBy === "function") {
        el.scrollBy({ left: dx, top: dy, behavior: "instant" });
      } else if (typeof elWin.scrollBy === "function") {
        elWin.scrollBy({ left: dx, top: dy, behavior: "instant" });
      }
      actionDispatched = true;
      explicitDomChanged =
        (elWin.scrollX || 0) !== beforeScrollX ||
        (elWin.scrollY || 0) !== beforeScrollY ||
        (el.scrollTop || 0) !== beforeElScrollTop ||
        (el.scrollLeft || 0) !== beforeElScrollLeft;
    } else {
      drainAndDisconnectObservers();
      return {
        ok: false,
        status: "unsupported_action",
        ref,
        action,
        error: `Unsupported dom.act action '${action}'.`,
      };
    }

    // Flush one microtask turn so microtask-batched framework updates (e.g. Promise/Vue) register
    await Promise.resolve();
  } finally {
    drainAndDisconnectObservers();
  }

  const afterRawVal = readRawVal();
  const afterVal = readSafeVal();
  const afterChecked = readChecked();
  const afterAria = readAriaSig();
  const afterNodeCount = (elDoc.getElementsByTagName ? elDoc.getElementsByTagName("*").length : 0);
  const afterActive = deepActiveElement(document);
  const afterUrl = location.href;
  const afterTitle = document.title || "";
  // Do NOT falsely count our own el.focus() on click/press as a real DOM mutation.
  const focusMovedElsewhere =
    action !== "focus" &&
    afterActive !== beforeActive &&
    afterActive !== el;
  const observedDomChanged = Boolean(
    explicitDomChanged ||
    mutationObserved ||
    afterRawVal !== beforeRawVal ||
    afterChecked !== beforeChecked ||
    afterAria !== beforeAria ||
    afterNodeCount !== beforeNodeCount ||
    focusMovedElsewhere ||
    afterUrl !== beforeUrl ||
    afterTitle !== beforeTitle
  );

  return {
    ok: actionDispatched,
    status: "completed",
    ref,
    action,
    tag,
    role: (el.getAttribute("role") || tag).toLowerCase(),
    name: (el.getAttribute("aria-label") || el.innerText || el.textContent || "").trim().slice(0, 140),
    before_url: beforeUrl,
    after_url: afterUrl,
    before_title: beforeTitle,
    after_title: afterTitle,
    url: afterUrl,
    title: afterTitle,
    value: afterVal,
    checked: afterChecked,
    dom_changed: observedDomChanged,
    navigation_verified: afterUrl !== beforeUrl,
  };
}

function domReadTextInPage(maxChars) {
  const limit = Math.max(200, Math.min(50000, Number(maxChars) || 8000));
  function extractNodeText(node) {
    if (!node) return "";
    if (typeof node.innerText === "string") {
      return node.innerText;
    }
    // Fallback for environments where innerText is unavailable (e.g. JSDOM/headless)
    try {
      const clone = node.cloneNode(true);
      const skip = clone.querySelectorAll ? clone.querySelectorAll("script,style,noscript,template") : [];
      for (let i = 0; i < skip.length; i += 1) {
        skip[i].remove();
      }
      return String(clone.textContent || "");
    } catch {
      return String(node.textContent || "");
    }
  }
  const candidates = [
    document.querySelector("main"),
    document.querySelector("article"),
    document.querySelector('[role="main"]'),
  ];
  let chosen = null;
  for (const cand of candidates) {
    if (cand && extractNodeText(cand).trim().length >= 120) {
      chosen = cand;
      break;
    }
  }
  const raw = extractNodeText(chosen || document.body) || "";
  const cleaned = raw
    .replace(/\r\n/g, "\n")
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
  const truncated = cleaned.length > limit;
  const text = truncated ? `${cleaned.slice(0, limit - 1).trimEnd()}…` : cleaned;
  return {
    ok: true,
    url: location.href,
    title: document.title || "",
    text,
    char_count: text.length,
    truncated,
  };
}

// ---------------------------------------------------------------------------
// JSON-RPC Method Handlers
// ---------------------------------------------------------------------------

async function handleRpcMethod(method, params = {}) {
  switch (method) {
    case "bridge.ping":
      return { pong: true, ts: Date.now(), browser: detectBrowser() };

    case "tabs.list": {
      const tabs = await listAllTabs({ includeInternal: Boolean(params.includeInternal) });
      return { tabs };
    }

    case "tabs.focus": {
      const tabs = await listAllTabs();
      const chosen = selectBestTab(tabs, {
        tabId: params.tabId,
        url: params.url,
        domain: params.domain,
        preferPwa: params.preferPwa,
        titleHint: params.titleHint,
        requireMatch: Boolean(params.url || params.domain || params.titleHint),
      });
      if (!chosen) {
        return {
          ok: false,
          status: "target_not_found",
          error: "No matching open tab found to focus.",
        };
      }
      await chrome.tabs.update(chosen.id, { active: true });
      if (params.focusWindow !== false) {
        const winUpdate = { focused: true };
        if (chosen.windowState === "minimized") {
          winUpdate.state = "normal";
        }
        try {
          await chrome.windows.update(chosen.windowId, winUpdate);
        } catch {
          // ignore window focus failure on restricted OS desktop
        }
      }
      const updated = await getTabWithWindow(chosen.id);
      return { ok: true, status: "focused", tab: updated, tab_id: updated.id };
    }

    case "tabs.navigate": {
      const url = typeof params.url === "string" ? params.url.trim() : "";
      if (!url) {
        throw makeRpcError("invalid_params", "tabs.navigate requires a non-empty url.");
      }
      if (isRestrictedUrl(url)) {
        throw makeRpcError(
          "restricted_page",
          `Cannot navigate/control restricted browser URL: ${url}`,
          { url }
        );
      }

      let matched = null;
      if (typeof params.tabId === "number") {
        try {
          matched = await getTabWithWindow(params.tabId);
        } catch (err) {
          throw makeRpcError("tab_not_found", `Tab ${params.tabId} not found: ${err.message}`);
        }
      } else {
        const tabs = await listAllTabs();
        matched = selectBestTab(tabs, {
          url,
          preferPwa: params.preferPwa,
          titleHint: params.titleHint,
        });
      }

      let targetTabId;
      let beforeUrl = "";
      let beforeTitle = "";
      let isPwa = false;
      let windowType = "normal";
      let windowId = null;

      if (matched) {
        targetTabId = matched.id;
        beforeUrl = matched.url || "";
        beforeTitle = matched.title || "";
        isPwa = matched.isPwa;
        windowType = matched.windowType;
        windowId = matched.windowId;
        const updateProps = { url };
        if (params.activate === true) {
          updateProps.active = true;
        }
        await chrome.tabs.update(targetTabId, updateProps);
        const shouldRestoreMinimized =
          (params.focusWindow === true || params.activate === true) &&
          matched.windowState === "minimized";
        if ((params.focusWindow === true || shouldRestoreMinimized) && windowId !== null) {
          const winUpdate = {};
          if (params.focusWindow === true) winUpdate.focused = true;
          if (matched.windowState === "minimized") winUpdate.state = "normal";
          try {
            await chrome.windows.update(windowId, winUpdate);
          } catch {
            // ignore
          }
        }
      } else if (params.createIfMissing !== false) {
        const normalWins = (await chrome.windows.getAll({ windowTypes: ["normal"] })) || [];
        const normalWin = normalWins.find((w) => w && w.focused) || normalWins[0];
        let createdTab = null;
        if (normalWin && typeof normalWin.id === "number") {
          createdTab = await chrome.tabs.create({
            windowId: normalWin.id,
            url,
            active: params.activate !== false,
          });
        } else if (typeof chrome.windows.create === "function") {
          const createdWin = await chrome.windows.create({
            url,
            type: "normal",
            focused: params.focusWindow === true || params.activate === true,
          });
          createdTab =
            createdWin && Array.isArray(createdWin.tabs) && createdWin.tabs[0]
              ? createdWin.tabs[0]
              : { id: null, windowId: createdWin ? createdWin.id : null };
        } else {
          createdTab = await chrome.tabs.create({ url, active: params.activate !== false });
        }
        targetTabId = createdTab.id;
        windowId = createdTab.windowId;
        windowType = "normal";
        isPwa = false;
      } else {
        return {
          ok: false,
          status: "target_not_found",
          url,
          title: "",
          tab_id: null,
          is_pwa: Boolean(params.preferPwa),
          message: `No open ${params.preferPwa ? "PWA" : "browser"} tab matched '${url}'.`,
        };
      }

      const settled =
        typeof targetTabId === "number"
          ? await waitForTabSettlement(targetTabId, {
              expectedUrl: url,
              beforeUrl,
              beforeTitle,
              timeoutMs: params.settleTimeoutMs || 2500,
            })
          : { url: "", title: "" };
      const observedUrl = settled.url || "";
      const finalUrl = observedUrl || url;
      const finalTitle = settled.title || "";
      const navVerified = Boolean(
        !isUnverifiedNavUrl(observedUrl) &&
          (urlsRoughlyMatch(observedUrl, url) || (observedUrl !== beforeUrl && Boolean(observedUrl)))
      );

      return {
        ok: true,
        status: "navigated",
        tab_id: targetTabId,
        window_id: windowId,
        windowType,
        is_pwa: isPwa,
        before_url: beforeUrl,
        before_title: beforeTitle,
        after_url: finalUrl,
        after_title: finalTitle,
        url: finalUrl,
        requested_url: url,
        title: finalTitle,
        navigation_verified: navVerified,
      };
    }

    case "tabs.open": {
      const url = typeof params.url === "string" ? params.url.trim() : "";
      if (!url) {
        throw makeRpcError("invalid_params", "tabs.open requires a non-empty url.");
      }
      if (isRestrictedUrl(url)) {
        throw makeRpcError("restricted_page", `Cannot open restricted browser URL: ${url}`, { url });
      }
      const reuseExisting = params.reuseExisting !== false;
      const tabs = await listAllTabs();
      const matched = reuseExisting
        ? selectBestTab(tabs, {
            url,
            preferPwa: params.preferPwa,
            requireMatch: true,
          })
        : null;

      if (matched) {
        const beforeUrl = matched.url || "";
        const beforeTitle = matched.title || "";
        const needsNav = !urlsRoughlyMatch(beforeUrl, url);
        const updateProps = { active: params.active !== false };
        if (needsNav) updateProps.url = url;
        await chrome.tabs.update(matched.id, updateProps);
        if (params.focusWindow !== false) {
          const winUpdate = { focused: true };
          if (matched.windowState === "minimized") winUpdate.state = "normal";
          try {
            await chrome.windows.update(matched.windowId, winUpdate);
          } catch {
            // ignore
          }
        }
        const settled = needsNav
          ? await waitForTabSettlement(matched.id, {
              expectedUrl: url,
              beforeUrl,
              beforeTitle,
              timeoutMs: params.settleTimeoutMs || 2500,
            })
          : { url: beforeUrl, title: beforeTitle };
        const observedUrl = settled.url || "";
        const finalUrl = observedUrl || url;
        const finalTitle = settled.title || beforeTitle;
        const navVerified = Boolean(
          !isUnverifiedNavUrl(observedUrl) &&
            (urlsRoughlyMatch(observedUrl, url) || (needsNav && observedUrl !== beforeUrl))
        );
        return {
          ok: true,
          status: needsNav ? "navigated" : "focused",
          reused: true,
          tab_id: matched.id,
          window_id: matched.windowId,
          windowType: matched.windowType,
          is_pwa: matched.isPwa,
          before_url: beforeUrl,
          before_title: beforeTitle,
          after_url: finalUrl,
          after_title: finalTitle,
          url: finalUrl,
          title: finalTitle,
          navigation_verified: navVerified,
        };
      }

      if (params.createIfMissing === false) {
        return {
          ok: false,
          status: "target_not_found",
          url,
          reused: false,
          tab_id: null,
          is_pwa: Boolean(params.preferPwa),
        };
      }

      const normalWins = (await chrome.windows.getAll({ windowTypes: ["normal"] })) || [];
      const normalWin = normalWins.find((w) => w && w.focused) || normalWins[0];
      let created = null;
      if (normalWin && typeof normalWin.id === "number") {
        created = await chrome.tabs.create({
          windowId: normalWin.id,
          url,
          active: params.active !== false,
        });
      } else if (typeof chrome.windows.create === "function") {
        const createdWin = await chrome.windows.create({
          url,
          type: "normal",
          focused: params.focusWindow !== false,
        });
        created =
          createdWin && Array.isArray(createdWin.tabs) && createdWin.tabs[0]
            ? createdWin.tabs[0]
            : { id: null, windowId: createdWin ? createdWin.id : null };
      } else {
        created = await chrome.tabs.create({ url, active: params.active !== false });
      }
      if (params.focusWindow !== false && typeof created.windowId === "number") {
        try {
          await chrome.windows.update(created.windowId, { focused: true });
        } catch {
          // ignore
        }
      }
      const settled =
        typeof created.id === "number"
          ? await waitForTabSettlement(created.id, {
              expectedUrl: url,
              beforeUrl: "",
              beforeTitle: "",
              timeoutMs: params.settleTimeoutMs || 2500,
            })
          : { url: "", title: "" };
      const observedUrl = settled.url || "";
      const finalUrl = observedUrl || url;
      const finalTitle = settled.title || "";
      const navVerified = Boolean(!isUnverifiedNavUrl(observedUrl));
      return {
        ok: true,
        status: "opened",
        reused: false,
        tab_id: created.id,
        window_id: created.windowId,
        windowType: "normal",
        is_pwa: false,
        before_url: "",
        before_title: "",
        after_url: finalUrl,
        after_title: finalTitle,
        url: finalUrl,
        title: finalTitle,
        navigation_verified: navVerified,
      };
    }

    case "tabs.close": {
      const tabs = await listAllTabs();
      const chosen = selectBestTab(tabs, {
        tabId: params.tabId,
        url: params.url,
        domain: params.domain,
        preferPwa: params.preferPwa,
        requireMatch: Boolean(params.url || params.domain),
      });
      if (!chosen) {
        return { ok: false, status: "target_not_found", error: "No matching tab to close." };
      }
      await chrome.tabs.remove(chosen.id);
      return { ok: true, status: "closed", tab_id: chosen.id, url: chosen.url, title: chosen.title };
    }

    case "tabs.history": {
      const direction = String(params.direction || "back").trim().toLowerCase();
      if (direction !== "back" && direction !== "forward") {
        throw makeRpcError("invalid_params", `Invalid history direction: ${direction}`);
      }
      const target = await resolveTargetTab(params);
      const beforeUrl = target.url || "";
      const beforeTitle = target.title || "";
      try {
        if (direction === "back") {
          await chrome.tabs.goBack(target.id);
        } else {
          await chrome.tabs.goForward(target.id);
        }
      } catch (err) {
        const msg = String((err && err.message) || err || "");
        const low = msg.toLowerCase();
        if (low.includes("cannot find")) {
          return {
            ok: false,
            status: "no_history_entry",
            direction,
            tab_id: target.id,
            is_pwa: target.isPwa,
            url: beforeUrl,
            title: beforeTitle,
            message: `No ${direction} navigation history entry available.`,
          };
        }
        if (low.includes("no tab with id")) {
          throw makeRpcError("tab_not_found", msg, { url: beforeUrl, tab_id: target.id });
        }
        if (
          isRestrictedUrl(beforeUrl) ||
          low.includes("cannot access") ||
          low.includes("extensions gallery") ||
          low.includes("restricted") ||
          low.includes("cannot be scripted") ||
          low.includes("missing host permission") ||
          low.includes("chrome://") ||
          low.includes("edge://")
        ) {
          throw makeRpcError("restricted_page", msg, { url: beforeUrl, tab_id: target.id });
        }
        throw makeRpcError("history_error", msg);
      }
      const settled = await waitForTabSettlement(target.id, {
        beforeUrl,
        beforeTitle,
        timeoutMs: params.settleTimeoutMs || 1500,
      });
      const afterUrl = settled.url || beforeUrl;
      const afterTitle = settled.title || beforeTitle;
      return {
        ok: true,
        status: "navigated",
        direction,
        tab_id: target.id,
        is_pwa: target.isPwa,
        before_url: beforeUrl,
        after_url: afterUrl,
        before_title: beforeTitle,
        after_title: afterTitle,
        url: afterUrl,
        title: afterTitle,
        navigation_verified: afterUrl !== beforeUrl || afterTitle !== beforeTitle,
      };
    }

    case "dom.snapshot": {
      const target = await resolveTargetTab(params);
      if (isRestrictedUrl(target.url)) {
        throw makeRpcError(
          "restricted_page",
          `Cannot snapshot restricted browser page: ${target.url}`,
          { url: target.url, tab_id: target.id }
        );
      }
      let results;
      try {
        results = await chrome.scripting.executeScript({
          target: { tabId: target.id },
          func: domSnapshotInPage,
          args: [
            {
              maxElements: params.maxElements || 60,
              interactiveOnly: Boolean(params.interactiveOnly),
            },
          ],
        });
      } catch (err) {
        throw classifyScriptingError(err, target.url);
      }
      const payload = results && results[0] && results[0].result;
      if (!payload || typeof payload !== "object") {
        throw makeRpcError("scripting_error", "dom.snapshot returned empty result.");
      }
      return {
        ok: true,
        tab_id: target.id,
        window_id: target.windowId,
        windowType: target.windowType,
        is_pwa: target.isPwa,
        url: payload.url || target.url,
        title: payload.title || target.title,
        truncated: Boolean(payload.truncated),
        elements: Array.isArray(payload.elements) ? payload.elements : [],
      };
    }

    case "dom.act": {
      const target = await resolveTargetTab(params);
      if (isRestrictedUrl(target.url)) {
        throw makeRpcError(
          "restricted_page",
          `Cannot execute DOM action on restricted browser page: ${target.url}`,
          { url: target.url, tab_id: target.id }
        );
      }
      const beforeUrl = target.url || "";
      const beforeTitle = target.title || "";
      let results;
      try {
        results = await chrome.scripting.executeScript({
          target: { tabId: target.id },
          func: domActInPage,
          args: [params],
        });
      } catch (err) {
        throw classifyScriptingError(err, target.url);
      }
      const payload = results && results[0] && results[0].result;
      if (!payload || typeof payload !== "object") {
        throw makeRpcError("scripting_error", "dom.act returned empty result.");
      }
      if (!payload.ok) {
        return {
          ...payload,
          tab_id: target.id,
          is_pwa: target.isPwa,
        };
      }

      // Check briefly for post-action navigation without blocking long on in-page actions
      const settleMs = Math.max(80, Math.min(2000, Number(params.settleTimeoutMs) || 350));
      const settled = await waitForTabSettlement(target.id, {
        beforeUrl: payload.before_url || beforeUrl,
        beforeTitle: payload.before_title || beforeTitle,
        timeoutMs: settleMs,
      });
      const afterUrl = settled.url || payload.after_url || beforeUrl;
      const afterTitle = settled.title || payload.after_title || beforeTitle;
      const navVerified = Boolean(
        payload.navigation_verified || (afterUrl && afterUrl !== (payload.before_url || beforeUrl))
      );

      return {
        ...payload,
        tab_id: target.id,
        window_id: target.windowId,
        is_pwa: target.isPwa,
        before_url: payload.before_url || beforeUrl,
        after_url: afterUrl,
        before_title: payload.before_title || beforeTitle,
        after_title: afterTitle,
        url: afterUrl,
        title: afterTitle,
        navigation_verified: navVerified,
      };
    }

    case "dom.read_text": {
      const target = await resolveTargetTab(params);
      if (isRestrictedUrl(target.url)) {
        throw makeRpcError(
          "restricted_page",
          `Cannot read text from restricted browser page: ${target.url}`,
          { url: target.url, tab_id: target.id }
        );
      }
      let results;
      try {
        results = await chrome.scripting.executeScript({
          target: { tabId: target.id },
          func: domReadTextInPage,
          args: [params.maxChars || 8000],
        });
      } catch (err) {
        throw classifyScriptingError(err, target.url);
      }
      const payload = results && results[0] && results[0].result;
      if (!payload || typeof payload !== "object") {
        throw makeRpcError("scripting_error", "dom.read_text returned empty result.");
      }
      return {
        ...payload,
        tab_id: target.id,
        is_pwa: target.isPwa,
      };
    }

    default:
      throw makeRpcError("method_not_found", `Unknown RPC method: ${method}`);
  }
}

// ---------------------------------------------------------------------------
// Authenticated WebSocket Connection Lifecycle & Keepalive
// ---------------------------------------------------------------------------

function sendFrame(frame) {
  if (state.ws && state.ws.readyState === WebSocket.OPEN) {
    try {
      state.ws.send(JSON.stringify(frame));
      return true;
    } catch {
      return false;
    }
  }
  return false;
}

function sendKeepalivePing() {
  if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
    return;
  }
  if (state.pendingPingId !== null) {
    // Previous ping never received a pong — treat connection as half-open and reconnect
    state.lastError = "Bridge keepalive ping timed out; reconnecting.";
    closeActiveSocket();
    state.status = "disconnected";
    scheduleReconnect();
    return;
  }
  state.pingSeq += 1;
  const pingId = `ping_${state.pingSeq}`;
  state.pendingPingId = pingId;
  sendFrame({ jsonrpc: "2.0", id: pingId, method: "bridge.ping", params: { ts: Date.now() } });
}

function stopPingTimer() {
  if (state.pingTimer !== null) {
    clearInterval(state.pingTimer);
    state.pingTimer = null;
  }
  state.pendingPingId = null;
}

function startPingTimer() {
  stopPingTimer();
  state.pingTimer = setInterval(() => {
    sendKeepalivePing();
  }, PING_INTERVAL_MS);
}

function clearReconnectTimer() {
  if (state.reconnectTimer !== null) {
    clearTimeout(state.reconnectTimer);
    state.reconnectTimer = null;
  }
}

function scheduleReconnect() {
  clearReconnectTimer();
  const delay = state.reconnectDelayMs;
  state.reconnectDelayMs = Math.min(MAX_RECONNECT_MS, state.reconnectDelayMs * 2);
  state.reconnectTimer = setTimeout(() => {
    state.reconnectTimer = null;
    connectToBridge();
  }, delay);
}

async function loadConfig() {
  const stored = await chrome.storage.local.get([STORAGE_KEYS.token, STORAGE_KEYS.port]);
  const token = typeof stored[STORAGE_KEYS.token] === "string" ? stored[STORAGE_KEYS.token].trim() : "";
  const port = normalizePort(stored[STORAGE_KEYS.port]);
  state.port = port;
  state.hasToken = Boolean(token);
  return { token, port };
}

function closeActiveSocket() {
  stopPingTimer();
  state.connecting = false;
  if (state.ws) {
    const old = state.ws;
    state.ws = null;
    try {
      old.onopen = null;
      old.onmessage = null;
      old.onerror = null;
      old.onclose = null;
      old.close(1000, "reconnect");
    } catch {
      // ignore close errors
    }
  }
}

async function connectToBridge(force = false) {
  if (state.connecting && !force) return;
  if (!force && state.ws && state.ws.readyState === WebSocket.OPEN) return;

  state.connectEpoch += 1;
  const myEpoch = state.connectEpoch;
  state.connecting = true;

  let cfg;
  try {
    cfg = await loadConfig();
  } catch (err) {
    if (state.connectEpoch === myEpoch) {
      state.connecting = false;
      state.status = "disconnected";
      state.lastError = String((err && err.message) || err);
    }
    return;
  }
  // Drop stale concurrent attempt if a newer force/connect started while awaiting storage
  if (state.connectEpoch !== myEpoch) return;

  const { token, port } = cfg;
  if (!token) {
    closeActiveSocket();
    clearReconnectTimer();
    state.status = "unconfigured";
    state.lastError = "Paste your local Clea extension bridge token in the popup.";
    return;
  }
  if (!isValidTokenChars(token)) {
    closeActiveSocket();
    clearReconnectTimer();
    state.status = "disconnected";
    state.lastError = "Token contains invalid characters; copy it directly from extension_bridge.token.";
    return;
  }

  closeActiveSocket();
  clearReconnectTimer();
  state.connecting = true;
  state.status = "connecting";
  state.lastError = null;

  const wsUrl = `ws://127.0.0.1:${port}`;
  let ws;
  try {
    ws = new WebSocket(wsUrl, [EXT_PROTOCOL, `${EXT_TOKEN_PREFIX}${token}`]);
  } catch (err) {
    state.connecting = false;
    state.status = "disconnected";
    state.lastError = String((err && err.message) || err);
    scheduleReconnect();
    return;
  }

  state.ws = ws;

  ws.onopen = () => {
    if (state.ws !== ws) return;
    state.connecting = false;
    state.status = "connected";
    state.lastError = null;
    state.lastConnectedAt = Date.now();
    state.lastPongAt = state.lastConnectedAt;
    state.pendingPingId = null;
    state.reconnectDelayMs = INITIAL_RECONNECT_MS;
    startPingTimer();
    sendFrame({
      jsonrpc: "2.0",
      method: "bridge.hello",
      params: {
        version: chrome.runtime.getManifest().version,
        browser: detectBrowser(),
      },
    });
  };

  ws.onmessage = async (event) => {
    if (state.ws !== ws) return;
    let msg;
    try {
      msg = JSON.parse(String(event.data || ""));
    } catch {
      return;
    }
    if (!msg || typeof msg !== "object") {
      return;
    }
    // Handle pong responses to extension-initiated bridge.ping keepalives
    if (typeof msg.method !== "string") {
      if (msg.id !== undefined && msg.id !== null) {
        if (String(msg.id) === state.pendingPingId || (msg.result && msg.result.pong === true)) {
          state.pendingPingId = null;
          state.lastPongAt = Date.now();
        }
      }
      return;
    }
    const reqId = msg.id;
    const params = msg.params && typeof msg.params === "object" ? msg.params : {};
    try {
      const result = await handleRpcMethod(msg.method, params);
      if (reqId !== undefined && reqId !== null) {
        sendFrame({ jsonrpc: "2.0", id: reqId, result });
      }
    } catch (err) {
      if (reqId !== undefined && reqId !== null) {
        sendFrame({
          jsonrpc: "2.0",
          id: reqId,
          error: {
            code: (err && err.rpcCode) || "internal_error",
            message: String((err && err.message) || err || "Unknown extension error"),
            data: err && err.rpcData !== undefined ? err.rpcData : undefined,
          },
        });
      }
    }
  };

  ws.onerror = () => {
    if (state.ws !== ws) return;
    state.lastError = `Unable to reach Clea bridge at ${wsUrl}.`;
  };

  ws.onclose = (ev) => {
    if (state.ws !== ws) return;
    state.ws = null;
    state.connecting = false;
    stopPingTimer();
    state.status = "disconnected";
    if (!state.lastError && ev && ev.reason) {
      state.lastError = ev.reason;
    }
    scheduleReconnect();
  };
}

function ensureKeepaliveAlarm() {
  chrome.alarms.create(KEEPALIVE_ALARM, { periodInMinutes: 0.5 });
}

function buildStatusSnapshot(portOverride) {
  return {
    ok: true,
    status: state.status,
    connected: state.status === "connected",
    port: portOverride !== undefined ? portOverride : state.port,
    hasToken: state.hasToken,
    lastError: state.lastError,
    lastConnectedAt: state.lastConnectedAt,
    lastPongAt: state.lastPongAt,
    browser: detectBrowser(),
  };
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm && alarm.name === KEEPALIVE_ALARM) {
    if (!state.ws || state.ws.readyState !== WebSocket.OPEN) {
      connectToBridge();
    } else {
      sendKeepalivePing();
    }
  }
});

chrome.runtime.onInstalled.addListener(() => {
  ensureKeepaliveAlarm();
  connectToBridge();
});

chrome.runtime.onStartup.addListener(() => {
  ensureKeepaliveAlarm();
  connectToBridge();
});

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || typeof message !== "object") return false;

  if (message.type === "clea.getStatus") {
    loadConfig()
      .then(({ port }) => {
        sendResponse(buildStatusSnapshot(port));
      })
      .catch((err) => {
        sendResponse({
          ok: false,
          status: state.status,
          port: state.port,
          hasToken: state.hasToken,
          lastError: String((err && err.message) || err),
          browser: detectBrowser(),
        });
      });
    return true;
  }

  if (message.type === "clea.saveConfig") {
    const nextPort = normalizePort(message.port);
    const updates = { [STORAGE_KEYS.port]: nextPort };
    if (typeof message.token === "string" && message.token.trim().length > 0) {
      const cleanedToken = message.token.trim();
      if (!isValidTokenChars(cleanedToken)) {
        sendResponse({
          ok: false,
          status: state.status,
          port: state.port,
          hasToken: state.hasToken,
          lastError: "Token contains invalid characters or is too short; copy it directly from extension_bridge.token.",
          browser: detectBrowser(),
        });
        return false;
      }
      updates[STORAGE_KEYS.token] = cleanedToken;
    }
    chrome.storage.local
      .set(updates)
      .then(async () => {
        state.reconnectDelayMs = INITIAL_RECONNECT_MS;
        await connectToBridge(true);
        sendResponse(buildStatusSnapshot(nextPort));
      })
      .catch((err) => {
        sendResponse({
          ok: false,
          status: state.status,
          port: state.port,
          hasToken: state.hasToken,
          lastError: String((err && err.message) || err),
          browser: detectBrowser(),
        });
      });
    return true;
  }

  if (message.type === "clea.clearToken") {
    chrome.storage.local
      .remove([STORAGE_KEYS.token])
      .then(() => {
        state.connectEpoch += 1;
        closeActiveSocket();
        clearReconnectTimer();
        state.hasToken = false;
        state.status = "unconfigured";
        state.lastError = "Token cleared.";
        sendResponse(buildStatusSnapshot());
      })
      .catch((err) => {
        sendResponse({
          ok: false,
          status: state.status,
          port: state.port,
          hasToken: state.hasToken,
          lastError: String((err && err.message) || err),
          browser: detectBrowser(),
        });
      });
    return true;
  }

  if (message.type === "clea.reconnect") {
    state.reconnectDelayMs = INITIAL_RECONNECT_MS;
    connectToBridge(true)
      .then(() => {
        sendResponse(buildStatusSnapshot());
      })
      .catch((err) => {
        sendResponse({
          ok: false,
          status: state.status,
          port: state.port,
          hasToken: state.hasToken,
          lastError: String((err && err.message) || err),
          browser: detectBrowser(),
        });
      });
    return true;
  }

  return false;
});

// Initialize on service worker wake-up
ensureKeepaliveAlarm();
connectToBridge();
