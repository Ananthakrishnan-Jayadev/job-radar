// Things remembered in this browser. Storage can be refused (private windows,
// blocked site data); then reads give nothing and writes do nothing, and the
// page still works for this visit.

type Where = "local" | "session";

const storage = (where: Where) => (where === "session" ? sessionStorage : localStorage);

/** The text saved under *key*, or null when there's none or storage is refused. */
export function readStore(key: string, where: Where = "local"): string | null {
  try {
    return storage(where).getItem(key);
  } catch {
    return null;
  }
}

/** The JSON saved under *key*, or null when there's none, it's unreadable, or storage is refused. */
export function readStoreJSON(key: string, where: Where = "local"): unknown {
  try {
    return JSON.parse(storage(where).getItem(key) ?? "null");
  } catch {
    return null;
  }
}

/** Save *value* under *key*; null removes it. */
export function writeStore(key: string, value: string | null, where: Where = "local"): void {
  try {
    if (value === null) storage(where).removeItem(key);
    else storage(where).setItem(key, value);
  } catch {
    // Storage refused: nothing is remembered past this visit.
  }
}
