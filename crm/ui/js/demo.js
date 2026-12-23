// «Режим показа»: one switch for screen sharing. Masking happens at render time – a masked value is never written to
// the DOM. People get placeholders («Лид 1»), ids become opaque refs.
import { demoMode, setDemoMode } from "./format.js";

export { demoMode, setDemoMode };

const KEY = "demoMode";

// Per browser, default off. Storage may throw (private mode, blocked site data): then it is simply off.
export function loadDemo() {
  try {
    return localStorage.getItem(KEY) === "1";
  } catch {
    return false;
  }
}

export function saveDemo(on) {
  try {
    localStorage.setItem(KEY, on ? "1" : "0");
  } catch {
    /* private mode */
  }
}

// Lead placeholders: «Лид N», numbered in the order leads are first shown in this page life (stable across the
// 60 s refresh, filters and re-renders). Refs are opaque «dN» tokens for data-* attributes instead of real ids.
const labels = new Map(); // real key -> n
const refs = new Map(); // "dN" -> real key

function leadNo(key) {
  const k = String(key || "");
  if (!labels.has(k)) {
    const n = labels.size + 1;
    labels.set(k, n);
    refs.set(`d${n}`, k);
  }
  return labels.get(k);
}

export function leadLabel(key) {
  return `Лид ${leadNo(key)}`;
}

// data-key in the DOM: the real key normally, an opaque ref in demo mode.
export function keyAttr(key) {
  if (!demoMode() || !key) return key || "";
  return `d${leadNo(key)}`;
}

// Back from a data-key attribute to the real key (a demo ref or, normally, the key itself).
export function keyFromAttr(attr) {
  const a = String(attr || "");
  return refs.has(a) ? refs.get(a) : a;
}
