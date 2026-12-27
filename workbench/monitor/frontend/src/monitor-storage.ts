export function readMonitorPreference(key: string): unknown {
  try {
    return JSON.parse(localStorage.getItem(key) ?? 'null') as unknown
  } catch {
    return null
  }
}

export function writeMonitorPreference(key: string, value: unknown): void {
  try {
    localStorage.setItem(key, JSON.stringify(value))
  } catch {
    // Preferences remain usable in memory when browser storage is unavailable.
  }
}

export function clearMonitorPreference(key: string): void {
  try {
    localStorage.removeItem(key)
  } catch {
    // Reset the current view even if the browser will not remove its saved value.
  }
}
