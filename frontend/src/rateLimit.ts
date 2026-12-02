// Global Spotify rate-limit state: fed by /api/status, by 429 responses and by
// failed jobs; read by the banner and by every Spotify-dependent button.
import { useEffect, useSyncExternalStore } from 'react';

/** A tiny external store holding "unavailable until" for one service. */
function createUntilStore() {
  let untilMs: number | null = null;
  const listeners = new Set<() => void>();
  return {
    set(iso: string | null | undefined): void {
      const next = iso ? Date.parse(iso) : NaN;
      const value = Number.isNaN(next) ? null : next;
      if (value === untilMs) return;
      untilMs = value;
      listeners.forEach((l) => l());
    },
    get: () => untilMs,
    subscribe: (l: () => void) => {
      listeners.add(l);
      return () => {
        listeners.delete(l);
      };
    },
  };
}

const spotifyStore = createUntilStore();
const ytStore = createUntilStore();

export const setRateLimitedUntil = spotifyStore.set;
/** YouTube Music "unusual traffic" block (Google's automated-traffic check). */
export const setYtBlockedUntil = ytStore.set;

/** '45 s', '12 min', '15 h 28 min' (same style as the backend). */
export function formatDuration(ms: number): string {
  const secs = Math.max(0, ms / 1000);
  if (secs < 90) return `${Math.round(secs)} s`;
  const totalMin = Math.ceil(secs / 60);
  if (totalMin < 60) return `${totalMin} min`;
  const h = Math.floor(totalMin / 60);
  const m = totalMin % 60;
  return m ? `${h} h ${m} min` : `${h} h`;
}

/** Absolute time in the browser's locale; adds the date when not today. */
export function formatClock(d: Date): string {
  const time = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  if (d.toDateString() === new Date().toDateString()) return time;
  return `${d.toLocaleDateString([], { day: 'numeric', month: 'short' })} ${time}`;
}

export function rateLimitText(retryAt: string | Date, now = Date.now()): string {
  const d = typeof retryAt === 'string' ? new Date(retryAt) : retryAt;
  return `try again in ${formatDuration(d.getTime() - now)} (at ${formatClock(d)})`;
}

export interface RateLimitState {
  /** Rate-limited / blocked right now. */
  active: boolean;
  until: Date | null;
  /** Tooltip for disabled buttons, undefined when not limited. */
  tooltip: string | undefined;
}

function useUntil(store: ReturnType<typeof createUntilStore>, label: string): RateLimitState {
  const until = useSyncExternalStore(store.subscribe, store.get);
  // Re-render every minute (countdown) and drop the state when the time passes.
  useEffect(() => {
    if (until === null) return;
    const wait = until - Date.now();
    if (wait <= 0) {
      store.set(null);
      return;
    }
    const t = setTimeout(() => store.set(null), wait + 500);
    return () => clearTimeout(t);
  }, [store, until]);
  const active = until !== null && until > Date.now();
  const d = active ? new Date(until as number) : null;
  return { active, until: d, tooltip: d ? `${label}: ${rateLimitText(d)}` : undefined };
}

export function useRateLimit(): RateLimitState {
  return useUntil(spotifyStore, 'Spotify is rate-limiting this app');
}

/** State of the YouTube Music block; gate every YT-dependent action on `.active`. */
export function useYtBlock(): RateLimitState {
  return useUntil(ytStore, 'YouTube Music is temporarily blocking requests');
}
