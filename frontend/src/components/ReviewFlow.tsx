import { useCallback, useEffect, useRef, useState } from 'react';
import { api, errorMessage, type Candidate, type ReviewAddStatus, type TrackMapping } from '../api';
import { toast } from './Toast';
import PasteLink from './PasteLink';

function fmtDur(ms: number | null | undefined): string {
  if (ms == null) return '—';
  const s = Math.round(ms / 1000);
  return `${Math.floor(s / 60)}:${(s % 60).toString().padStart(2, '0')}`;
}

function fmtDelta(spotify: number | null, yt: number | null): string | null {
  if (spotify == null || yt == null) return null;
  const d = (yt - spotify) / 1000;
  return `${d >= 0 ? '+' : '−'}${Math.abs(d).toFixed(1)}s`;
}

const KIND_LABEL: Record<string, string> = { song: 'Song', album_track: 'Album', video: 'Video', pasted: 'Pasted link' };

/** Same ordering as the compare panel: verified, strong matches, then the rest. */
function rank(candidates: Candidate[]): Candidate[] {
  const pick = (cls: string) => candidates.filter((c) => c.classification === cls);
  const rest = candidates.filter((c) => c.classification !== 'verified' && c.classification !== 'strong_match');
  return [...pick('verified'), ...pick('strong_match'), ...rest].slice(0, 9);
}

/**
 * Continuous review: Spotify player left, suggested YouTube video right,
 * Approve (queues + advances) or Next (skip).
 */
export default function ReviewFlow({
  mappings,
  playlistName,
  continueHint,
  backgroundAdd,
  onApproved,
  onDismissed,
  onClose,
}: {
  mappings: TrackMapping[];
  playlistName: string;
  /** Show the "Continue import's Add step will add them" hint on the done screen. */
  continueHint?: boolean;
  /** Playlist exists on YT: Approve schedules an immediate background add; status comes from the parent's poll. */
  backgroundAdd?: { status: ReviewAddStatus | null };
  onApproved: (updated: TrackMapping) => void | Promise<void>;
  /** Called after a track is dismissed (no YouTube Music match); parents refresh like onApproved. */
  onDismissed?: (updated: TrackMapping) => void | Promise<void>;
  onClose: () => void;
}) {
  // Snapshot: the list must not shift as the parent refreshes after approvals.
  const [items] = useState(() => mappings);
  const [index, setIndex] = useState(0);
  const [choice, setChoice] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [flash, setFlash] = useState<string | null>(null);
  const [approved, setApproved] = useState(0);
  const [skipped, setSkipped] = useState(0);
  const [dismissed, setDismissed] = useState(0);
  // Links pasted by the user, per mapping id (shown first in the chips).
  const [pastedBy, setPastedBy] = useState<Record<string, Candidate[]>>({});
  const busyRef = useRef(false);

  const done = index >= items.length;
  const m = done ? null : items[index];
  const pasted = m ? pastedBy[m.id] ?? [] : [];
  const ranked = m
    ? [...pasted, ...rank(m.candidates.filter((c) => !pasted.some((p) => p.video_id === c.video_id)))]
    : [];
  const cand: Candidate | undefined = ranked[choice] ?? ranked[0];

  const goTo = useCallback((i: number) => {
    setIndex(i);
    setChoice(0);
    setError(null);
  }, []);

  const approve = useCallback(async () => {
    if (!m || !cand || busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setError(null);
    try {
      let updated: TrackMapping;
      if (backgroundAdd) {
        const res = await api.reviewApprove(m.id, cand.video_id);
        updated = res.mapping;
        if (res.add === 'blocked_by_job') {
          setFlash(`Saved ✓ ${m.spotify_title} (another job is running; will be added by Add later)`);
        } else {
          setFlash(`Adding in background ✓ ${m.spotify_title}`);
        }
      } else {
        updated = await api.importSelect(m.id, cand.video_id);
        setFlash(`Queued ✓ ${m.spotify_title}`);
      }
      setApproved((n) => n + 1);
      try {
        await onApproved(updated);
      } catch {
        /* parent refresh failure should not block review */
      }
      goTo(index + 1);
    } catch (e) {
      const msg = errorMessage(e);
      setError(msg);
      toast({ kind: 'error', message: `Could not approve “${m.spotify_title}”: ${msg}` });
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  }, [m, cand, index, onApproved, goTo, backgroundAdd]);

  const dismiss = useCallback(async () => {
    if (!m || busyRef.current) return;
    busyRef.current = true;
    setBusy(true);
    setError(null);
    try {
      const updated = await api.dismissTrack(m.id, true);
      setDismissed((n) => n + 1);
      setFlash(`Dismissed ✓ ${m.spotify_title}`);
      try {
        await onDismissed?.(updated);
      } catch {
        /* parent refresh failure should not block review */
      }
      goTo(index + 1);
    } catch (e) {
      const msg = errorMessage(e);
      setError(msg);
      toast({ kind: 'error', message: `Could not dismiss “${m.spotify_title}”: ${msg}` });
    } finally {
      busyRef.current = false;
      setBusy(false);
    }
  }, [m, index, onDismissed, goTo]);

  const pasteLink = useCallback(async (url: string) => {
    if (!m) return;
    const res = await api.candidateFromUrl(m.id, url);
    setPastedBy((prev) => ({
      ...prev,
      [m.id]: [res.candidate, ...(prev[m.id] ?? []).filter((c) => c.video_id !== res.candidate.video_id)],
    }));
    setChoice(0);
  }, [m]);

  const next = useCallback(() => {
    if (!m || busyRef.current) return;
    setSkipped((n) => n + 1);
    goTo(index + 1);
  }, [m, index, goTo]);

  const back = useCallback(() => {
    if (busyRef.current || index === 0) return;
    goTo(index - 1);
  }, [index, goTo]);

  useEffect(() => {
    if (!flash) return;
    const t = window.setTimeout(() => setFlash(null), 2500);
    return () => window.clearTimeout(t);
  }, [flash]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement | null;
      if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.tagName === 'SELECT' || t.isContentEditable)) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const k = e.key;
      if (k === 'Escape') onClose();
      else if (done) return;
      else if (k === 'a' || k === 'A' || k === 'Enter') {
        // Let a focused button handle its own Enter.
        if (k === 'Enter' && t && t.tagName === 'BUTTON') return;
        e.preventDefault();
        void approve();
      } else if (k === 'n' || k === 'N' || k === 'ArrowRight') next();
      else if (k === 'd' || k === 'D') void dismiss();
      else if (k === 'p' || k === 'P' || k === 'ArrowLeft') back();
      else if (/^[1-9]$/.test(k) && Number(k) <= ranked.length) setChoice(Number(k) - 1);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [approve, next, back, dismiss, onClose, done, ranked.length]);

  if (done || !m) {
    return (
      <div className="review-flow card">
        <h2>Review complete</h2>
        <p>
          Reviewed {items.length}: <strong>{approved} {backgroundAdd ? 'approved' : 'queued'}</strong>, <strong>{skipped} skipped</strong>, <strong>{dismissed} dismissed</strong>.
        </p>
        {backgroundAdd && <AddStatusStrip status={backgroundAdd.status} />}
        {backgroundAdd && (backgroundAdd.status?.pending.length ?? 0) > 0 && (
          <p className="muted">Use Add in Continue import to finish these.</p>
        )}
        {!backgroundAdd && continueHint && approved > 0 && (
          <p className="muted">Queued tracks are not added yet: use Continue import's “Add” step to add them.</p>
        )}
        <div className="action-row">
          <button className="btn btn-primary" onClick={onClose}>Close review</button>
          {items.length > 0 && (
            <button className="btn" onClick={() => goTo(0)}>Review again</button>
          )}
        </div>
      </div>
    );
  }

  const delta = cand ? fmtDelta(m.spotify_duration_ms, cand.duration_ms) : null;
  const pct = Math.round((index / items.length) * 100);
  return (
    <div className="review-flow card">
      <div className="review-header">
        <h2>Reviewing {index + 1} of {items.length} — {playlistName}</h2>
        <button className="btn btn-small" onClick={onClose} title="Esc">Close review</button>
      </div>
      <div className="review-progress" role="progressbar" aria-valuemin={0} aria-valuemax={items.length} aria-valuenow={index}>
        <div className="review-progress-fill" style={{ width: `${pct}%` }} />
      </div>
      {flash && <div className="review-flash" role="status">{flash}</div>}
      {backgroundAdd && <AddStatusStrip status={backgroundAdd.status} />}

      <div className="review-columns">
        <div className="review-col">
          <h4>Spotify</h4>
          {m.spotify_track_id ? (
            <iframe
              key={m.id}
              title="Spotify player"
              src={`https://open.spotify.com/embed/track/${encodeURIComponent(m.spotify_track_id)}?utm_source=generator`}
              width="100%"
              height="152"
              frameBorder={0}
              allow="autoplay; clipboard-write; encrypted-media; fullscreen; picture-in-picture"
              loading="lazy"
            />
          ) : (
            <p className="muted">No Spotify player (local file).</p>
          )}
          <div className="review-title">{m.spotify_title}</div>
          <div className="muted">{m.spotify_artists.join(', ')}</div>
          <div className="muted">{m.spotify_album ?? ''}</div>
          <div className="muted">{fmtDur(m.spotify_duration_ms)}</div>
        </div>

        <div className="review-col">
          <h4>YouTube suggestion</h4>
          {!cand && <p className="muted">No YouTube suggestions — paste a link, or dismiss.</p>}
          {cand && (
            <>
              <div className="review-video">
                <iframe
                  key={cand.video_id}
                  title="YouTube player"
                  src={`https://www.youtube-nocookie.com/embed/${encodeURIComponent(cand.video_id)}`}
                  allow="accelerometer; clipboard-write; encrypted-media; gyroscope; picture-in-picture"
                  allowFullScreen
                  loading="lazy"
                />
              </div>
              <div className="review-title">
                {cand.title} {cand.kind && <span className="tag">{KIND_LABEL[cand.kind] ?? cand.kind}</span>}
              </div>
              <div className="muted">{cand.artists.join(', ')}</div>
              <div className="muted">{cand.album ?? ''}</div>
              <div className="muted">
                {fmtDur(cand.duration_ms)}
                {delta && <> ({delta} vs Spotify)</>}
              </div>
              <div className="muted review-reason">{cand.classification}: {cand.reason}</div>
              <div className="review-links">
                <a href={`https://music.youtube.com/watch?v=${encodeURIComponent(cand.video_id)}`} target="_blank" rel="noreferrer">Open in YT Music</a>
                {' · '}
                <a href={`https://www.youtube.com/watch?v=${encodeURIComponent(cand.video_id)}`} target="_blank" rel="noreferrer">Open on YouTube</a>
              </div>
              {ranked.length > 1 && (
                <div className="review-chips">
                  {ranked.map((c, i) => (
                    <button
                      key={c.video_id}
                      type="button"
                      className={`review-chip${i === choice ? ' active' : ''}`}
                      onClick={() => setChoice(i)}
                      title={`${c.title} — ${c.artists.join(', ')}`}
                    >
                      <kbd>{i + 1}</kbd> {c.title}
                    </button>
                  ))}
                </div>
              )}
            </>
          )}
          <PasteLink onSubmit={pasteLink} />
        </div>
      </div>

      {error && <p className="field-error">{error}</p>}
      <div className="review-actions">
        <button className="btn btn-primary btn-large" disabled={busy || !cand} onClick={() => void approve()} title="A / Enter">
          {busy ? 'Approving…' : backgroundAdd ? 'Approve' : 'Approve (queued for import)'}
        </button>
        <button className="btn btn-large" disabled={busy} onClick={next} title="N / →">Next</button>
        <button className="btn" disabled={busy} onClick={() => void dismiss()} title="D">Dismiss (no match)</button>
        <button className="btn" disabled={busy || index === 0} onClick={back} title="P / ←">Back</button>
      </div>
      <p className="muted review-keys">A/Enter approve · N/→ skip · P/← back · D dismiss (no match) · 1–9 choose candidate · Esc close</p>
    </div>
  );
}

function AddStatusStrip({ status }: { status: ReviewAddStatus | null }) {
  if (!status) return null;
  const queued = status.queued.length;
  const pending = status.pending.length;
  if (!status.running && !queued && !pending && !status.added.length && !status.failed.length && !status.blocked && !status.stopped) {
    return null;
  }
  const last = status.added[status.added.length - 1];
  return (
    <div className="review-add-status" role="status">
      <div>
        {status.running ? 'Adding in background: ' : 'Background add: '}
        {queued} queued · {status.added.length} added · {status.failed.length} failed
        {pending > 0 && <> · {pending} pending</>}
        {last && <span className="muted"> — latest: {last.spotify_title}</span>}
      </div>
      {status.failed.length > 0 && (
        <ul className="field-error">
          {status.failed.map((f) => (
            <li key={f.position}>{f.spotify_title}: {f.error}</li>
          ))}
        </ul>
      )}
      {status.stopped && (
        <p className="field-error">
          Stopped: {status.stopped.message}{pending > 0 && ' Remaining tracks keep their approved pick; use Add in Continue import later.'}
        </p>
      )}
      {status.blocked && !status.running && (
        <p className="muted">Another job ({status.blocked.kind}) is running; approved tracks will be added by Add later.</p>
      )}
    </div>
  );
}
