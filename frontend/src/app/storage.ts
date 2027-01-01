/** Distinguish blocked storage (undefined) from a missing preference (null). */
export function readStored(key: string) {
  try {
    return localStorage.getItem(key);
  } catch {
    return undefined;
  }
}

/** A blocked or quota-full device keeps the choice in memory until reload. */
export function writeStored(key: string, value: string) {
  try {
    localStorage.setItem(key, value);
    return true;
  } catch {
    return false;
  }
}
