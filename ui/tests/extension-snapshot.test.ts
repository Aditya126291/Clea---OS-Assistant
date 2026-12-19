import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const BG_JS_PATH = path.resolve(__dirname, "../../extension/background.js");
const BG_JS_SOURCE = fs.readFileSync(BG_JS_PATH, "utf-8");

function extractFunctionSource(source: string, fnHeader: string): string {
  const start = source.indexOf(fnHeader);
  if (start === -1) {
    throw new Error(`Could not find ${fnHeader} in extension/background.js`);
  }
  // Skip past parameter list (which may contain default `{}` objects) before counting body braces.
  const openParen = source.indexOf("(", start);
  let parenDepth = 0;
  let bodyStart = start;
  for (let i = openParen; i < source.length; i += 1) {
    const ch = source[i];
    if (ch === "(") parenDepth += 1;
    else if (ch === ")") {
      parenDepth -= 1;
      if (parenDepth === 0) {
        bodyStart = i + 1;
        break;
      }
    }
  }
  let braceDepth = 0;
  let started = false;
  for (let i = bodyStart; i < source.length; i += 1) {
    const ch = source[i];
    if (ch === "{") {
      braceDepth += 1;
      started = true;
    } else if (ch === "}") {
      braceDepth -= 1;
      if (started && braceDepth === 0) {
        return source.slice(start, i + 1);
      }
    }
  }
  throw new Error(`Unterminated function body for ${fnHeader}`);
}

type DomSnapshotFn = (options?: { maxElements?: number; interactiveOnly?: boolean }) => {
  elements: Array<{
    ref: string;
    role: string;
    tag: string;
    name: string;
    rect: { x: number; y: number; width: number; height: number };
  }>;
  truncated: boolean;
};

type WaitForTabSettlementFn = (
  tabId: number,
  opts?: {
    beforeUrl?: string;
    beforeTitle?: string;
    expectedUrl?: string | null;
    timeoutMs?: number;
  },
) => Promise<{ url: string; title: string }>;

function loadDomSnapshotFn(): DomSnapshotFn {
  const fnSrc = extractFunctionSource(BG_JS_SOURCE, "function domSnapshotInPage(");
  return new Function(`${fnSrc}\nreturn domSnapshotInPage;`)() as DomSnapshotFn;
}

function loadWaitForTabSettlementFn(chromeMock: unknown): WaitForTabSettlementFn {
  const urlsMatchSrc = extractFunctionSource(BG_JS_SOURCE, "function urlsRoughlyMatch(");
  const waitSrc = extractFunctionSource(BG_JS_SOURCE, "async function waitForTabSettlement(");
  return new Function("chrome", `${urlsMatchSrc}\n${waitSrc}\nreturn waitForTabSettlement;`)(
    chromeMock,
  ) as WaitForTabSettlementFn;
}

interface DomElementLike {
  getAttribute(name: string): string | null;
  attachShadow(init: { mode: "open" | "closed" }): { appendChild(node: DomElementLike): void };
  textContent: string | null;
  contentDocument?: DomDocumentLike | null;
}

interface DomDocumentLike {
  body: { innerHTML: string };
  getElementById(id: string): DomElementLike | null;
  createElement(tag: string): DomElementLike;
}

function getRuntimeDocument(): DomDocumentLike {
  return (globalThis as unknown as { document: DomDocumentLike }).document;
}

function mockRect(
  el: DomElementLike,
  rect: { x: number; y: number; width: number; height: number },
) {
  Object.defineProperty(el, "getBoundingClientRect", {
    configurable: true,
    value: () => ({
      ...rect,
      left: rect.x,
      top: rect.y,
      right: rect.x + rect.width,
      bottom: rect.y + rect.height,
      toJSON: () => rect,
    }),
  });
}

describe("extension/background.js domSnapshotInPage & waitForTabSettlement", () => {
  afterEach(() => {
    getRuntimeDocument().body.innerHTML = "";
    vi.restoreAllMocks();
  });

  it("snapshots visible, position:fixed, Shadow DOM, and iframe elements while skipping hidden/opacity:0/inert nodes without extra reflows", () => {
    const domSnapshotInPage = loadDomSnapshotFn();
    const doc = getRuntimeDocument();

    doc.body.innerHTML = `
      <main>
        <button id="vis-btn">Submit Order</button>
        <div style="display: none"><button id="disp-none-child">Hidden Display</button></div>
        <div style="visibility: hidden">
          <button id="vis-hidden">Hidden Visibility</button>
          <button id="vis-override" style="visibility: visible">Visible Child</button>
        </div>
        <button id="zero-opacity" style="opacity: 0">Ghost Button</button>
        <button id="inert-btn" inert>Inert Button</button>
        <button id="aria-hidden-btn" aria-hidden="true">Aria Hidden</button>
        <button id="fixed-btn" style="position: fixed; top: 12px; left: 24px;">Floating CTA</button>
        <div id="shadow-host"></div>
        <iframe id="child-frame"></iframe>
      </main>
    `;

    const visBtn = doc.getElementById("vis-btn")!;
    const dispChild = doc.getElementById("disp-none-child")!;
    const visHidden = doc.getElementById("vis-hidden")!;
    const visOverride = doc.getElementById("vis-override")!;
    const zeroOpacity = doc.getElementById("zero-opacity")!;
    const inertBtn = doc.getElementById("inert-btn")!;
    const ariaHiddenBtn = doc.getElementById("aria-hidden-btn")!;
    const fixedBtn = doc.getElementById("fixed-btn")!;
    const shadowHost = doc.getElementById("shadow-host")!;
    const iframe = doc.getElementById("child-frame")!;

    // Track getBoundingClientRect calls on visBtn to verify zero post-setAttribute layout thrash
    let visBtnRectCalls = 0;
    Object.defineProperty(visBtn, "getBoundingClientRect", {
      configurable: true,
      value: () => {
        visBtnRectCalls += 1;
        return { x: 10, y: 20, width: 120, height: 36, left: 10, top: 20, right: 130, bottom: 56 };
      },
    });
    mockRect(dispChild, { x: 0, y: 0, width: 100, height: 30 });
    mockRect(visHidden, { x: 0, y: 0, width: 100, height: 30 });
    mockRect(visOverride, { x: 15, y: 80, width: 90, height: 28 });
    mockRect(zeroOpacity, { x: 0, y: 0, width: 100, height: 30 });
    mockRect(inertBtn, { x: 0, y: 0, width: 100, height: 30 });
    mockRect(ariaHiddenBtn, { x: 0, y: 0, width: 100, height: 30 });
    mockRect(fixedBtn, { x: 24, y: 12, width: 110, height: 32 });
    mockRect(shadowHost, { x: 0, y: 150, width: 200, height: 50 });
    mockRect(iframe, { x: 100, y: 200, width: 300, height: 200 });

    // Attach Shadow DOM button
    const shadow = shadowHost.attachShadow({ mode: "open" });
    const shadowBtn = doc.createElement("button");
    shadowBtn.textContent = "Shadow Action";
    mockRect(shadowBtn, { x: 5, y: 155, width: 88, height: 26 });
    shadow.appendChild(shadowBtn);

    // Populate same-origin iframe button
    const frameDoc = iframe.contentDocument!;
    frameDoc.body.innerHTML = `<button id="frame-btn">Inside Iframe</button>`;
    const frameBtn = frameDoc.getElementById("frame-btn")!;
    mockRect(frameBtn, { x: 14, y: 18, width: 95, height: 30 });

    const snap = domSnapshotInPage({ maxElements: 50, interactiveOnly: true });
    const names = snap.elements.map((e) => e.name);

    expect(names).toEqual([
      "Submit Order",
      "Visible Child",
      "Floating CTA",
      "Shadow Action",
      "Inside Iframe",
    ]);
    expect(snap.elements.map((e) => e.ref)).toEqual(["b1", "b2", "b3", "b4", "b5"]);
    expect(visBtn.getAttribute("data-clea-ref")).toBe("b1");
    expect(shadowBtn.getAttribute("data-clea-ref")).toBe("b4");
    expect(frameBtn.getAttribute("data-clea-ref")).toBe("b5");
    // Iframe coordinates include iframe offsetX/offsetY (100+14, 200+18)
    expect(snap.elements[4].rect).toEqual({ x: 114, y: 218, width: 95, height: 30 });
    // Single getBoundingClientRect call per element (reused after setAttribute, zero forced reflow)
    expect(visBtnRectCalls).toBe(1);
  });

  it("waitForTabSettlement uses fast progressive polling backoff (25ms -> 45ms -> 80ms) and exits on URL change", async () => {
    const delays: number[] = [];
    const origSetTimeout = globalThis.setTimeout;
    vi.spyOn(globalThis, "setTimeout").mockImplementation(((cb: () => void, ms?: number) => {
      delays.push(Number(ms ?? 0));
      cb();
      return 0 as unknown as ReturnType<typeof setTimeout>;
    }) as typeof setTimeout);

    let pollCount = 0;
    const chromeMock = {
      tabs: {
        get: vi.fn(async () => {
          pollCount += 1;
          if (pollCount < 10) {
            return { url: "https://example.com/start", title: "Loading", status: "loading" };
          }
          return { url: "https://example.com/done", title: "Done", status: "complete" };
        }),
      },
    };

    const waitForTabSettlement = loadWaitForTabSettlementFn(chromeMock);
    const res = await waitForTabSettlement(7, {
      beforeUrl: "https://example.com/start",
      beforeTitle: "Loading",
      expectedUrl: "https://example.com/done",
      timeoutMs: 5000,
    });

    expect(res).toEqual({ url: "https://example.com/done", title: "Done" });
    // Polls 1..2 -> 25ms, polls 3..7 -> 45ms, polls 8..9 -> 80ms
    expect(delays.slice(0, 9)).toEqual([25, 25, 45, 45, 45, 45, 45, 80, 80]);
    expect(origSetTimeout).toBeDefined();
  });
});
