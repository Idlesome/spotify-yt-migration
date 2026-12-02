import type { ImportOverviewRow } from './api';

export interface PlaylistProgress {
  /** Spotify tracks minus intentionally dismissed ones. */
  target: number;
  /** Tracks on YouTube Music, capped at target. */
  done: number;
  /** 0..1 */
  ratio: number;
  complete: boolean;
}

/** Single source of truth for "how much of this playlist is on YouTube Music". */
export function playlistProgress(r: ImportOverviewRow): PlaylistProgress {
  const target = Math.max(0, (r.spotify.track_count ?? 0) - (r.dismissed_count ?? 0));
  const done = r.yt ? Math.min(r.yt.track_count ?? 0, target) : 0;
  // Only the backend's "imported" status means complete: a partial playlist can
  // have YT track_count >= target (extra tracks) while still having unmatched ones.
  const complete = r.status === 'imported';
  const raw = target > 0 ? done / target : r.yt ? 1 : 0;
  const ratio = complete ? 1 : Math.min(raw, 0.99);
  return { target, done, ratio, complete };
}

/** Floored whole percent, so 100 is only shown when truly complete. */
export function floorPct(ratio: number): number {
  return Math.min(100, Math.max(0, Math.floor(ratio * 100 + 1e-9)));
}

export function totalProgress(rows: ImportOverviewRow[]) {
  let done = 0;
  let target = 0;
  let dismissed = 0;
  let complete = 0;
  for (const r of rows) {
    const p = playlistProgress(r);
    done += p.done;
    target += p.target;
    dismissed += r.dismissed_count ?? 0;
    if (p.complete) complete += 1;
  }
  return { done, target, dismissed, complete, playlists: rows.length, ratio: target > 0 ? done / target : 0 };
}
