import { Fragment, useCallback, useEffect, useRef, useState } from 'react';
import {
  api,
  errorMessage,
  handleStartError,
  usePollJob,
  useActiveJobs,
  EXCLUSIVE_JOB_KINDS,
  type RepairPlan,
  type RepairResult,
  type Candidate,
  type ImportAllResult,
  type ImportExecuteResult,
  type ImportOverviewDetail,
  type ImportOverviewRow,
  type ImportPreview,
  type ImportStatus,
  type JobProgress,
  type TrackEvent,
  type MatchedTrack,
  type NotAddedTrack,
  type ResumePlan,
  type ReviewAddStatus,
  type ResumeResult,
  type TrackMapping,
} from '../api';
import { formatClock, formatDuration as formatWait, useRateLimit, useYtBlock } from '../rateLimit';
import type { Navigate, NavParams } from '../App';
import StatusBadge from '../components/StatusBadge';
import { floorPct, playlistProgress, totalProgress } from '../progress';
import ReviewFlow from '../components/ReviewFlow';
import PasteLink from '../components/PasteLink';
import { confirmLeave, useNavigationGuard } from '../navGuard';
import { toast, scrollToAndHighlight } from '../components/Toast';
import { OwnerTag, PlaylistSearch, filterPlaylists, useShowOthers } from '../components/PlaylistSearch';

function formatDuration(ms: number | null | undefined): string {
  if (ms == null) return '—';
  const totalSeconds = Math.round(ms / 1000);
  const m = Math.floor(totalSeconds / 60);
  const s = totalSeconds % 60;
  return `${m}:${s.toString().padStart(2, '0')}`;
}

export default function Import({ navParams, navigate }: { navParams: NavParams; navigate: Navigate }) {
  const [detailId, setDetailId] = useState<string | null>(navParams.spotifyPlaylistId ?? null);
  if (detailId) {
    return <PlaylistDetail spotifyId={detailId} navigate={navigate} onBack={() => confirmLeave() && setDetailId(null)} />;
  }
  return <Overview onOpen={setDetailId} />;
}

type StatusFilter = 'all' | ImportStatus;
const FILTERS: { key: StatusFilter; label: string }[] = [
  { key: 'all', label: 'All' },
  { key: 'imported', label: 'Imported' },
  { key: 'partial', label: 'Partial' },
  { key: 'not_imported', label: 'Not imported' },
];

function Overview({ onOpen }: { onOpen: (spotifyId: string) => void }) {
  const [rows, setRows] = useState<ImportOverviewRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [filter, setFilter] = useState<StatusFilter>('all');
  const [query, setQuery] = useState('');
  const [confirming, setConfirming] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [showOthers, setShowOthers] = useShowOthers();
  const [allJobId, setAllJobId] = useState<string | null>(null);
  const allJob = usePollJob<ImportAllResult>(allJobId, 750);
  const [cancelling, setCancelling] = useState(false);
  useNavigationGuard(allJob.running, 'Import is still running.');
  const limit = useRateLimit();
  const ytBlock = useYtBlock();
  const { active, refresh: refreshActive } = useActiveJobs();
  const exclusiveJob = active.find((j) => EXCLUSIVE_JOB_KINDS.includes(j.kind));
  const exclusiveRunning = exclusiveJob !== undefined;

  // Reattach after a page reload: an import.all job still running shows up as if just started.
  useEffect(() => {
    if (allJobId) return;
    const running = active.find((j) => j.kind === 'import.all');
    if (running) setAllJobId(running.id);
  }, [active, allJobId]);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    try {
      setRows((await api.getImportOverview()).rows);
    } catch (e) {
      setLoadError(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  useEffect(() => {
    if (allJob.done || allJob.failed) refreshActive();
    if (allJob.done) {
      load();
      // Keep anything not attempted (rate limit / block / cancel) selected so a re-run is one click.
      setSelected(new Set((allJob.job?.result?.remaining ?? []).map((r) => r.spotify_playlist_id)));
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [allJob.done, allJob.failed]);

  // Mirrors the backend: only unambiguous not-imported (import) and partial (continue) playlists can be selected.
  const isSelectable = (r: ImportOverviewRow) =>
    r.ambiguous_yt_ids.length === 0 &&
    (r.status === 'not_imported' || (r.status === 'partial' && r.yt !== null));
  const chosen = rows.filter((r) => isSelectable(r) && selected.has(r.spotify.id));
  const importable = chosen.filter((r) => r.status === 'not_imported');
  const continuable = chosen.filter((r) => r.status === 'partial');
  const named = rows.map((r) => ({ ...r, id: r.spotify.id, name: r.spotify.name, owned: r.spotify.owned }));
  const visibleNamed = showOthers ? named : named.filter((r) => r.owned !== false);
  const hiddenCount = named.length - visibleNamed.length;
  const shown = filterPlaylists(visibleNamed, query).filter((r) => filter === 'all' || r.status === filter);
  // Global gauge follows the owned/others toggle only (not status chips or the free-text search).
  const gaugeRows = visibleNamed;
  const count = (f: StatusFilter) =>
    (f === 'all' ? visibleNamed.length : visibleNamed.filter((r) => r.status === f).length);
  const shownSelectable = shown.filter(isSelectable);
  const shownChosen = shownSelectable.filter((r) => selected.has(r.spotify.id)).length;
  const busy = allJob.running;

  const toggle = (id: string, on: boolean) =>
    setSelected((prev) => {
      const next = new Set(prev);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });
  const toggleAllShown = (on: boolean) =>
    setSelected((prev) => {
      const next = new Set(prev);
      for (const r of shownSelectable) {
        if (on) next.add(r.spotify.id);
        else next.delete(r.spotify.id);
      }
      return next;
    });

  const startAll = async () => {
    setConfirming(false);
    setLoadError(null);
    try {
      setCancelling(false);
      const { job_id } = await api.importAll(false, false, chosen.map((r) => r.spotify.id));
      setAllJobId(job_id);
      refreshActive();
    } catch (e) {
      handleStartError(e, 'import.all', setAllJobId, setLoadError);
      refreshActive();
    }
  };

  return (
    <div>
      <h1>Import</h1>
      {loadError && <p className="field-error">{loadError}</p>}

      <section className="card">
        <div className="action-row">
          <button className="btn" disabled={loading || allJob.running} onClick={load}>
            {loading ? 'Refreshing…' : 'Refresh'}
          </button>
          <button
            className="btn btn-primary"
            disabled={(importable.length === 0 && continuable.length === 0) || allJob.running || exclusiveRunning || loading || limit.active || ytBlock.active}
            title={ytBlock.tooltip ?? limit.tooltip}
            onClick={() => setConfirming(true)}
          >
            Import selected ({chosen.length === 0 ? 'none' : [
              ...(importable.length > 0 ? [`${importable.length} new`] : []),
              ...(continuable.length > 0 ? [`${continuable.length} partial`] : []),
            ].join(', ')})
          </button>
          {chosen.length > 0 && !busy && (
            <button className="btn btn-ghost" onClick={() => { setSelected(new Set()); setConfirming(false); }}>
              Clear selection
            </button>
          )}
        </div>
        <p className="muted">
          Tick playlists in the table below to import them. Partial playlists are continued (missing tracks added only).
        </p>
        {exclusiveRunning && !allJob.running && (
          <p className="muted">Another operation is running ({exclusiveJob?.kind}); importing is disabled until it finishes.</p>
        )}

        {confirming && (
          <div className="result-panel">
            <p>
              This will create {importable.length} new playlist{importable.length === 1 ? '' : 's'} on YouTube Music
              {continuable.length > 0 &&
                ` and continue ${continuable.length} partial playlist${continuable.length === 1 ? '' : 's'}`}.
              Tracks without a confident match are skipped and reported, never substituted. Playlists you did not
              select are left untouched.
            </p>
            <ul>
              {importable.map((r) => (
                <li key={r.spotify.id}>
                  {r.spotify.name} ({r.spotify.track_count} tracks)
                </li>
              ))}
            </ul>
            {continuable.length > 0 && (
              <>
                <p className="muted">
                  Existing tracks are never changed or removed. Only tracks with a proposed match are added;
                  unmatched tracks stay skipped and nothing is substituted.
                </p>
                <ul>
                  {continuable.map((r) => (
                    <li key={r.spotify.id}>Continue: {r.spotify.name} ({r.reason})</li>
                  ))}
                </ul>
              </>
            )}
            <div className="action-row">
              <button className="btn btn-primary" onClick={startAll}>
                Confirm: import {importable.length}
                {continuable.length > 0 && `, continue ${continuable.length}`}
              </button>
              <button className="btn btn-ghost" onClick={() => setConfirming(false)}>
                Cancel
              </button>
            </div>
          </div>
        )}

        {allJobId && allJob.job?.status === 'running' && (
          <ProgressBar done={allJob.job.progress?.done ?? 0} total={allJob.job.progress?.total ?? 0}
            message={allJob.job.progress?.message} step={allJob.job.progress?.step} feed={allJob.job.progress} />
        )}
        {allJobId && allJob.job?.status === 'running' && (
          <button className="btn btn-ghost" disabled={cancelling} onClick={async () => {
            setCancelling(true);
            try { await api.cancelJob(allJobId); } catch { setCancelling(false); }
          }}>
            {cancelling ? 'Cancelling…' : 'Cancel'}
          </button>
        )}
        {allJob.job?.status === 'failed' && <p className="field-error">{allJob.job.error ?? 'Import failed.'}</p>}
        {allJob.done && allJob.job?.result && <ImportAllSummary result={allJob.job.result} />}
      </section>

      <RepairPanel busy={exclusiveRunning || allJob.running} onApplied={load} onJobChange={refreshActive} />

      {rows.length > 0 && <GlobalGauge rows={gaugeRows} />}

      <section className="card">
        <div className="chip-row">
          {FILTERS.map((f) => (
            <button key={f.key} className={`chip ${filter === f.key ? 'chip-active' : ''}`}
              onClick={() => setFilter(f.key)}>
              {f.label} ({count(f.key)})
            </button>
          ))}
        </div>
        <PlaylistSearch query={query} onChange={setQuery} shown={shown.length} total={visibleNamed.length}
          showOthers={showOthers} onShowOthers={setShowOthers} hiddenCount={hiddenCount} />
        {rows.length === 0 && !loading && !loadError && <p className="muted">No Spotify playlists found.</p>}
        {rows.length > 0 && (
          <table className="data-table">
            <thead>
              <tr>
                <th className="col-check">
                  <IndeterminateCheckbox
                    checked={shownSelectable.length > 0 && shownChosen === shownSelectable.length}
                    indeterminate={shownChosen > 0 && shownChosen < shownSelectable.length}
                    disabled={shownSelectable.length === 0 || busy}
                    title="Select all importable playlists shown"
                    onChange={toggleAllShown}
                  />
                </th>
                <th>Spotify playlist</th>
                <th>Tracks</th>
                <th>Progress</th>
                <th>Status</th>
                <th>Reason</th>
                <th>YouTube Music</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((r) => (
                <tr key={r.spotify.id} className="row-clickable" onClick={() => onOpen(r.spotify.id)}>
                  <td className="col-check" onClick={(e) => e.stopPropagation()}>
                    {isSelectable(r) && (
                      <input
                        type="checkbox"
                        aria-label={`Select ${r.spotify.name}`}
                        checked={selected.has(r.spotify.id)}
                        disabled={busy}
                        onChange={(e) => toggle(r.spotify.id, e.target.checked)}
                      />
                    )}
                  </td>
                  <td>{r.spotify.name}<OwnerTag owned={r.spotify.owned} owner={r.spotify.owner} /></td>
                  <td>{r.spotify.track_count}</td>
                  <td><PlaylistGauge row={r} /></td>
                  <td>
                    <StatusBadge classification={r.status} />
                  </td>
                  <td className="muted">{r.reason}</td>
                  <td>
                    {r.yt ? (
                      <>
                        <div>{r.yt.title}</div>
                        <div className="muted">{r.yt.track_count ?? '?'} tracks</div>
                      </>
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </div>
  );
}

function gaugeTone(ratio: number, complete: boolean) {
  return complete ? 'gauge-done' : ratio > 0 ? 'gauge-partial' : 'gauge-zero';
}

function GlobalGauge({ rows }: { rows: ImportOverviewRow[] }) {
  const t = totalProgress(rows);
  const pct = t.playlists > 0 && t.complete === t.playlists ? 100 : Math.min(99, floorPct(t.ratio));
  const R = 42;
  const C = 2 * Math.PI * R;
  const tone = gaugeTone(t.ratio, t.playlists > 0 && t.complete === t.playlists);
  return (
    <section className="card global-gauge">
      <div
        className={`gauge-ring ${tone}`}
        role="progressbar"
        aria-label="Spotify tracks on YouTube Music"
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={pct}
      >
        <svg viewBox="0 0 100 100" width="104" height="104" aria-hidden="true">
          <circle className="gauge-ring-track" cx="50" cy="50" r={R} />
          <circle
            className="gauge-ring-fill"
            cx="50" cy="50" r={R}
            strokeDasharray={C}
            strokeDashoffset={C * (1 - pct / 100)}
            transform="rotate(-90 50 50)"
          />
        </svg>
        <span className="gauge-ring-pct">{pct}%</span>
      </div>
      <p className="gauge-caption">
        {t.done} of {t.target} tracks on YouTube Music · {t.complete} of {t.playlists} playlists complete
        {t.dismissed > 0 && <> · {t.dismissed} dismissed</>}
      </p>
    </section>
  );
}

function PlaylistGauge({ row }: { row: ImportOverviewRow }) {
  const p = playlistProgress(row);
  const pct = floorPct(p.ratio);
  return (
    <div
      className={`gauge-bar ${gaugeTone(p.ratio, p.complete)}`}
      role="progressbar"
      aria-label={`${row.spotify.name} on YouTube Music`}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={pct}
      title={`${p.done} / ${p.target} tracks`}
    >
      <span className="gauge-bar-track"><span className="gauge-bar-fill" style={{ width: `${pct}%` }} /></span>
      <span className="gauge-bar-pct">{pct}%</span>
    </div>
  );
}

function IndeterminateCheckbox({ checked, indeterminate, disabled, title, onChange }: {
  checked: boolean;
  indeterminate: boolean;
  disabled?: boolean;
  title?: string;
  onChange: (checked: boolean) => void;
}) {
  const ref = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (ref.current) ref.current.indeterminate = indeterminate;
  }, [indeterminate]);
  return (
    <input ref={ref} type="checkbox" aria-label={title} title={title} checked={checked} disabled={disabled}
      onChange={(e) => onChange(e.target.checked)} />
  );
}

/** Finds orphaned / duplicate YT playlists left by interrupted imports; dry run first, then confirm. */
function RepairPanel({ busy, onApplied, onJobChange }: { busy: boolean; onApplied: () => void; onJobChange: () => void }) {
  const [plan, setPlan] = useState<RepairPlan | null>(null);
  const [checking, setChecking] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [jobId, setJobId] = useState<string | null>(null);
  const job = usePollJob<RepairResult>(jobId);
  const ytBlock = useYtBlock();

  useEffect(() => {
    if (job.done || job.failed) {
      onJobChange();
      if (job.done) onApplied();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [job.done, job.failed]);

  const check = async () => {
    setError(null);
    setPlan(null);
    setConfirming(false);
    setJobId(null);
    setChecking(true);
    try {
      setPlan(await api.importRepairPlan());
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setChecking(false);
    }
  };

  const apply = async () => {
    setConfirming(false);
    setError(null);
    try {
      setJobId((await api.importRepairApply()).job_id);
      onJobChange();
    } catch (e) {
      handleStartError(e, 'import.repair', setJobId, setError);
    }
  };

  const nLink = plan?.link.length ?? 0;
  const nDel = plan?.delete_duplicate.length ?? 0;
  const list = (title: string, items: RepairPlan['link']) =>
    items.length > 0 && (
      <>
        <p><strong>{title} ({items.length})</strong></p>
        <ul>
          {items.map((e) => (
            <li key={e.yt_playlist_id}>
              {e.spotify_name} &rarr; YT "{e.yt_title}" ({e.yt_playlist_id}, {e.yt_track_count} tracks) <span className="muted">{e.reason}</span>
            </li>
          ))}
        </ul>
      </>
    );

  return (
    <section className="card">
      <h2>Repair / restore links</h2>
      <p className="muted">
        Finds YouTube Music playlists created by an import that failed before they were linked. Checking is read-only.
      </p>
      <div className="action-row">
        <button className="btn" disabled={checking || busy || job.running || ytBlock.active} title={ytBlock.tooltip} onClick={check}>
          {checking ? 'Checking…' : 'Repair / restore links'}
        </button>
      </div>
      {error && <p className="field-error">{error}</p>}
      {plan && !jobId && (
        <div className="result-panel">
          {nLink + nDel + plan.review.length === 0 && <p>Nothing to repair.</p>}
          {list('Will be linked', plan.link)}
          {list('Empty duplicates that will be deleted', plan.delete_duplicate)}
          {list('Needs your review (non-empty duplicates, never deleted automatically; use the Wipe tool)', plan.review)}
          {nLink + nDel > 0 && !confirming && (
            <button className="btn btn-primary" disabled={busy || ytBlock.active} title={ytBlock.tooltip} onClick={() => setConfirming(true)}>Apply…</button>
          )}
          {confirming && (
            <div className="action-row">
              <span>
                This will link {nLink} playlist{nLink === 1 ? '' : 's'} and delete {nDel} empty duplicate
                {nDel === 1 ? '' : 's'} from YouTube Music.
              </span>
              <button className="btn btn-primary" onClick={apply}>Confirm</button>
              <button className="btn btn-ghost" onClick={() => setConfirming(false)}>Cancel</button>
            </div>
          )}
        </div>
      )}
      {jobId && job.job?.status === 'running' && (
        <ProgressBar done={job.job.progress?.done ?? 0} total={job.job.progress?.total ?? 0}
          message={job.job.progress?.message} step={job.job.progress?.step} />
      )}
      {job.job?.status === 'failed' && <p className="field-error">{job.job.error ?? 'Repair failed.'}</p>}
      {job.done && job.job?.result && (
        <div className="result-panel">
          <p>
            Linked <strong>{job.job.result.linked.length}</strong>, deleted{' '}
            <strong>{job.job.result.deleted.length}</strong> empty duplicate(s), {job.job.result.errors.length} error(s).
            {job.job.result.review.length > 0 && ` ${job.job.result.review.length} non-empty duplicate(s) need review.`}
          </p>
          {job.job.result.errors.map((e) => (
            <p key={e.yt_playlist_id} className="field-error">{e.spotify_name}: {e.error}</p>
          ))}
        </div>
      )}
    </section>
  );
}

function StoppedBanner({ result, stopped }: { result: ImportAllResult; stopped: NonNullable<ImportAllResult['stopped']> }) {
  const n = result.imported.length + (result.resumed?.length ?? 0);
  const remaining = result.remaining ?? [];
  const retryAt = stopped.retry_at ? new Date(stopped.retry_at) : null;
  const wait =
    retryAt && !Number.isNaN(retryAt.getTime())
      ? ` after ${formatWait(retryAt.getTime() - Date.now())} (at ${formatClock(retryAt)})`
      : stopped.retry_after_s != null
        ? ` after ~${formatWait(stopped.retry_after_s * 1000)}`
        : ' later';
  const text =
    stopped.reason === 'spotify_rate_limited'
      ? `Stopped: Spotify rate limit. Imported ${n}; ${remaining.length} remaining. They are still selected: import again${wait}.`
      : stopped.reason === 'ytmusic_blocked'
        ? `Stopped: YouTube Music is temporarily blocking requests. Imported ${n}; ${remaining.length} remaining. They are still selected: import again${wait} to finish them.`
      : stopped.reason === 'cancelled'
        ? `Stopped: cancelled. Imported ${n}; ${remaining.length} remaining. They are still selected: import again to continue.`
        : `Stopped: ${stopped.message}. Imported ${n}; ${remaining.length} remaining.`;
  return (
    <div className="field-error" role="alert">
      <p><strong>{text}</strong></p>
      {remaining.length > 0 && (
        <details>
          <summary>Remaining ({remaining.length})</summary>
          <ul>
            {remaining.map((r) => (
              <li key={r.spotify_playlist_id}>{r.name}</li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

function plural(n: number, word: string) {
  return `${n} ${word}${n === 1 ? '' : 's'}`;
}

function artistsText(artists: string[]) {
  return artists.length > 0 ? artists.join(', ') : '—';
}

/** The tracks an import actually added, each with the YouTube Music video it was matched to. */
function MatchedTracksTable({ matched }: { matched: MatchedTrack[] }) {
  if (matched.length === 0) return <p className="muted">No tracks were added.</p>;
  return (
    <table className="data-table matched-table">
      <thead>
        <tr>
          <th>#</th>
          <th>Spotify track</th>
          <th aria-hidden="true"></th>
          <th>Added from YouTube Music</th>
          <th>Match</th>
        </tr>
      </thead>
      <tbody>
        {matched.map((m) => (
          <tr key={m.position}>
            <td className="muted">{m.position}</td>
            <td>
              <div>{m.spotify_title}</div>
              <div className="muted">{artistsText(m.spotify_artists)}</div>
            </td>
            <td className="matched-arrow" aria-hidden="true">✓ →</td>
            <td>
              <div>
                {m.video_id ? (
                  <a href={`https://music.youtube.com/watch?v=${m.video_id}`} target="_blank" rel="noreferrer">
                    {m.youtube_title ?? m.video_id}
                  </a>
                ) : (m.youtube_title ?? '—')}
              </div>
              <div className="muted">{artistsText(m.youtube_artists)}</div>
            </td>
            <td title={m.reason ?? undefined}>
              <StatusBadge classification={m.status} />
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function NotAddedList({ items }: { items: NotAddedTrack[] }) {
  if (items.length === 0) return null;
  return (
    <>
      <p><strong>Not added ({items.length})</strong> <span className="muted">— no confident match; nothing substituted</span></p>
      <ul>
        {items.map((n) => (
          <li key={n.position}>
            #{n.position} {n.spotify_title ?? '(unknown)'} — <span className="muted">{n.reason}</span>
          </li>
        ))}
      </ul>
    </>
  );
}

/** One playlist's outcome: a collapsible block listing matched and not-added tracks. */
function PlaylistTrackReport({ name, verb, matched, notAdded, extra, open }: {
  name: string;
  verb: string;
  matched: MatchedTrack[];
  notAdded: NotAddedTrack[];
  extra?: string;
  open: boolean;
}) {
  return (
    <details className="track-report" open={open}>
      <summary>
        <strong>{name}</strong> <span className="muted">({verb})</span> —{' '}
        <span className="matched-count">✓ {plural(matched.length, 'track')} matched and added</span>
        {notAdded.length > 0 && <>, <span className="not-added-count">{notAdded.length} not added</span></>}
        {extra && <span className="muted">, {extra}</span>}
      </summary>
      <MatchedTracksTable matched={matched} />
      <NotAddedList items={notAdded} />
    </details>
  );
}

function ImportAllSummary({ result }: { result: ImportAllResult }) {
  const resumed = result.resumed ?? [];
  const reports = [
    ...result.imported.map((i) => ({ id: i.spotify_playlist_id, name: i.name, verb: 'new playlist',
      matched: i.matched ?? [], notAdded: i.not_added ?? [], extra: undefined as string | undefined })),
    ...resumed.map((r) => ({ id: r.spotify_playlist_id, name: r.name, verb: 'continued',
      matched: r.matched ?? [], notAdded: r.not_added ?? [],
      extra: r.needs_correct_count > 0 ? `${r.needs_correct_count} need Correct` : undefined })),
  ];
  const totalMatched = reports.reduce((n, r) => n + r.matched.length, 0);
  const totalNotAdded = reports.reduce((n, r) => n + r.notAdded.length, 0);
  return (
    <div className="result-panel">
      {result.stopped && <StoppedBanner result={result} stopped={result.stopped} />}
      <p>
        Imported <strong>{result.imported.length}</strong>
        {resumed.length > 0 && <>, continued <strong>{resumed.length}</strong></>}, failed{' '}
        <strong>{result.failed.length}</strong>, skipped <strong>{result.skipped.length}</strong>.
      </p>
      {reports.length > 0 && (
        <>
          <p className="track-totals">
            <span className="matched-count">✓ {plural(totalMatched, 'track')} matched and added</span>
            {totalNotAdded > 0 && <> · <span className="not-added-count">{totalNotAdded} not added</span></>}
            {reports.length > 1 && <span className="muted"> — expand a playlist to see each track</span>}
          </p>
          {reports.map((r) => (
            <PlaylistTrackReport key={r.id} name={r.name} verb={r.verb} matched={r.matched}
              notAdded={r.notAdded} extra={r.extra} open={reports.length === 1} />
          ))}
        </>
      )}
      {result.failed.length > 0 && (
        <>
          <p>Failed:</p>
          <ul>
            {result.failed.map((f) => (
              <li key={f.spotify_playlist_id}>
                {f.name} — <span className="field-error">{f.error}</span>
              </li>
            ))}
          </ul>
        </>
      )}
      {result.skipped.length > 0 && (
        <details>
          <summary>Skipped ({result.skipped.length})</summary>
          <ul>
            {result.skipped.map((s) => (
              <li key={s.spotify_playlist_id}>
                {s.name} — {s.reason}
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  );
}

function PlaylistDetail({ spotifyId, navigate, onBack }: { spotifyId: string; navigate: Navigate; onBack: () => void }) {
  const [detail, setDetail] = useState<ImportOverviewDetail | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    try {
      setDetail(await api.getImportOverviewDetail(spotifyId));
      setError(null);
    } catch (e) {
      setError(errorMessage(e));
    }
  }, [spotifyId]);

  useEffect(() => {
    load();
  }, [load]);

  return (
    <div>
      <h1>Import</h1>
      <div className="action-row">
        <button className="btn" onClick={onBack}>
          ← Back to overview
        </button>
      </div>
      {error && <p className="field-error">{error}</p>}
      {detail && <DetailBody detail={detail} navigate={navigate} reload={load} />}
    </div>
  );
}

function DetailBody({ detail, navigate, reload }: { detail: ImportOverviewDetail; navigate: Navigate; reload: () => Promise<void> }) {
  const { spotify, yt } = detail;
  const queuedCount = detail.mappings.filter((m) => m.queued).length;
  return (
    <>
      <section className="card">
        <h2>
          {spotify.name} <StatusBadge classification={detail.status} />
        </h2>
        <p>{detail.reason}</p>
        {detail.ambiguous_yt_ids.length > 0 && (
          <p className="muted">Ambiguous YT playlist ids: {detail.ambiguous_yt_ids.join(', ')}</p>
        )}
        <div className="side-by-side">
          <div>
            <h3>Spotify</h3>
            <p>{spotify.name}</p>
            <p className="muted">{spotify.track_count} tracks · owner {spotify.owner}</p>
            {spotify.description && <p className="muted">{spotify.description}</p>}
          </div>
          <div>
            <h3>YouTube Music</h3>
            {yt ? (
              <>
                <p>{yt.title}</p>
                <p className="muted">
                  {yt.track_count ?? '?'} tracks{detail.linked ? ' · linked' : ' · matched by exact name'}
                </p>
                {detail.last_verified_at && <p className="muted">Last verified {detail.last_verified_at}</p>}
              </>
            ) : (
              <p className="muted">No YouTube Music playlist.</p>
            )}
          </div>
        </div>
        {detail.status !== 'not_imported' && yt && (
          <div className="action-row">
            <button className="btn btn-primary"
              onClick={() => navigate('verify', { spotifyPlaylistId: spotify.id, ytPlaylistId: yt.id })}>
              Verify
            </button>
          </div>
        )}
      </section>

      {detail.status !== 'not_imported' && yt && (
        <ContinueImport detail={detail} navigate={navigate} reload={reload} />
      )}

      {detail.status === 'not_imported' ? (
        <ImportFlow detail={detail} reload={reload} />
      ) : (
        detail.mappings.length > 0 && (
          <section className="card">
            <h2>Mappings from last import</h2>
            {queuedCount > 0 ? (
              <div className="queued-callout">
                <span>
                  <strong>{queuedCount}</strong> approved track{queuedCount === 1 ? '' : 's'} waiting to be added to
                  YouTube Music.
                </span>
                <button className="btn btn-primary" onClick={() => scrollToAndHighlight('continue-import-btn')}>
                  Continue import
                </button>
              </div>
            ) : (
              detail.mappings.some((m) => m.proposed === null) && (
                <p className="muted">Approving a track queues it; run Continue import to add queued tracks.</p>
              )
            )}
            <SplitMappingTables
              mappings={detail.mappings}
              showQueued
              onRefresh={reload}
              onApprove={async (mappingId, videoId) => {
                await api.importSelect(mappingId, videoId);
                await reload();
                const m = detail.mappings.find((x) => x.id === mappingId);
                toast({
                  kind: 'success',
                  message: `Queued “${m?.spotify_title ?? 'track'}”. Run Continue import to add it to YouTube Music.`,
                  action: { label: 'Continue import', onClick: () => scrollToAndHighlight('continue-import-btn') },
                });
              }}
            />
          </section>
        )
      )}

      {yt && detail.yt_items && detail.yt_items.length > 0 && (
        <section className="card">
          <h2>Cached YouTube Music tracks</h2>
          <table className="data-table">
            <thead>
              <tr>
                <th>#</th>
                <th>Title</th>
                <th>Artists</th>
                <th>Duration</th>
              </tr>
            </thead>
            <tbody>
              {detail.yt_items.map((i) => (
                <tr key={i.position}>
                  <td>{i.position}</td>
                  <td>{i.title}</td>
                  <td className="muted">{i.artists.join(', ')}</td>
                  <td className="muted">{formatDuration(i.duration_ms)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
    </>
  );
}

/** Rows worth a side-by-side review: unresolved, no proposal yet (candidates may be empty: paste a link or dismiss). */
function reviewable(rows: TrackMapping[]): TrackMapping[] {
  return rows.filter(
    (m) => !m.proposed && m.status !== 'verified' && m.status !== 'strong_match' && m.status !== 'dismissed',
  );
}

function ReviewButton({ n, onClick }: { n: number; onClick: () => void }) {
  if (n <= 0) return null;
  return (
    <div className="action-row">
      <button className="btn btn-primary" onClick={onClick}>
        Review {n} unmatched track{n === 1 ? '' : 's'}
      </button>
    </div>
  );
}

/** Additive "Continue import": plan (read-only), then add only the missing tracks. */
function ContinueImport({ detail, navigate, reload }: { detail: ImportOverviewDetail; navigate: Navigate; reload: () => Promise<void> }) {
  const sid = detail.spotify.id;
  const [prepJobId, setPrepJobId] = useState<string | null>(null);
  const prepJob = usePollJob<ResumePlan>(prepJobId, 750);
  const [plan, setPlan] = useState<ResumePlan | null>(null);
  const [execJobId, setExecJobId] = useState<string | null>(null);
  const execJob = usePollJob<ResumeResult>(execJobId);
  const [error, setError] = useState<string | null>(null);
  const [reviewing, setReviewing] = useState<TrackMapping[] | null>(null);
  const [addStatus, setAddStatus] = useState<ReviewAddStatus | null>(null);
  const wasAdding = useRef(false);

  // On mount: pick up approved tracks left waiting by a restart/stop.
  useEffect(() => {
    api.getReviewAddStatus(sid).then(setAddStatus).catch(() => { /* ignore */ });
  }, [sid]);
  const resumeAdds = async () => {
    try {
      await api.reviewResume(sid);
      wasAdding.current = true;
      setAddStatus(await api.getReviewAddStatus(sid));
    } catch (e) {
      setError(errorMessage(e));
    }
  };

  // Poll the background review-add worker while reviewing or while it runs;
  // when it finishes, refresh the plan (to_add shrinks, present grows).
  useEffect(() => {
    let stop = false;
    const tick = async () => {
      try {
        const st = await api.getReviewAddStatus(sid);
        if (stop) return;
        setAddStatus(st);
        const active = st.running;
        if (wasAdding.current && !active) {
          wasAdding.current = false;
          try { setPlan(await api.getResumePlan(sid)); } catch { /* keep current plan */ }
          void reload();
        }
        if (active) wasAdding.current = true;
      } catch { /* ignore transient poll errors */ }
    };
    if (!reviewing && !wasAdding.current) return;
    void tick();
    const t = window.setInterval(tick, 1500);
    return () => { stop = true; window.clearInterval(t); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sid, reviewing !== null, addStatus?.running]);

  useEffect(() => {
    if (prepJob.done && prepJob.job?.result) setPlan(prepJob.job.result);
  }, [prepJob.done, prepJob.job]);

  useEffect(() => {
    if (execJob.done) reload();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [execJob.done]);

  const start = async () => {
    setError(null);
    setPlan(null);
    setExecJobId(null);
    try {
      setPrepJobId((await api.resumePrepare(sid)).job_id);
    } catch (e) {
      setError(errorMessage(e));
    }
  };

  const refreshPlan = async () => {
    try {
      setPlan(await api.getResumePlan(sid));
    } catch (e) {
      setError(errorMessage(e));
    }
  };

  // Approve path: unlike choose(), errors propagate so ComparePanel shows them.
  const approve = async (mappingId: string, videoId: string) => {
    await api.importSelect(mappingId, videoId);
    const p = await api.getResumePlan(sid);
    setPlan(p);
    const m = rows.find((x) => x.id === mappingId);
    const n = p.to_add.length;
    toast({
      kind: 'success',
      message: `Queued “${m?.spotify_title ?? 'track'}”. Click Add ${n} track${n === 1 ? '' : 's'} to add it.`,
      action: { label: 'Add now', onClick: () => scrollToAndHighlight('continue-add-btn') },
    });
  };

  const choose = async (mappingId: string, videoId: string | null) => {
    try {
      await api.importSelect(mappingId, videoId);
      await refreshPlan();
    } catch (e) {
      setError(errorMessage(e));
    }
  };

  const run = async () => {
    setError(null);
    try {
      setExecJobId((await api.resumeExecute(sid, null)).job_id);
    } catch (e) {
      handleStartError(e, 'import.resume.execute', setExecJobId, setError);
    }
  };

  const rows = plan ? [...plan.to_add, ...plan.unmatched].sort((a, b) => a.position - b.position) : [];
  const busy = prepJob.running || execJob.running;
  useNavigationGuard(busy, 'Continue import is still running.');
  const limit = useRateLimit();
  const ytBlock = useYtBlock();
  return (
    <section className="card">
      <h2>Continue import</h2>
      <p className="muted">Only adds missing tracks. Existing tracks are never changed or removed.</p>
      <div className="action-row">
        <button id="continue-import-btn" className="btn btn-primary" disabled={busy || limit.active || ytBlock.active} title={ytBlock.tooltip ?? limit.tooltip} onClick={start}>
          Continue import (add missing tracks)
        </button>
      </div>
      {prepJobId && prepJob.job?.status === 'running' && (
        <ProgressBar done={prepJob.job.progress?.done ?? 0} total={prepJob.job.progress?.total ?? 0}
          message={prepJob.job.progress?.message} step={prepJob.job.progress?.step} feed={prepJob.job.progress} />
      )}
      {prepJob.job?.status === 'failed' && <p className="field-error">{prepJob.job.error ?? 'Planning failed.'}</p>}
      {error && <p className="field-error">{error}</p>}
      {addStatus && !addStatus.running && addStatus.pending.length > 0 && (
        <p className="muted">
          {addStatus.pending.length} approved track{addStatus.pending.length === 1 ? '' : 's'} waiting to be added —{' '}
          <button className="btn" disabled={limit.active || ytBlock.active} title={ytBlock.tooltip ?? limit.tooltip}
            onClick={resumeAdds}>Resume</button>
        </p>
      )}

      {plan && (
        <>
          <p>
            <strong>{plan.present}</strong> already present / <strong>{plan.to_add.length}</strong> to add /{' '}
            <strong>{plan.unmatched.length}</strong> unmatched / <strong>{plan.needs_correct.length}</strong> need Correct
          </p>
          {rows.length > 0 && (
            <>
              <p className="muted">
                Unmatched tracks are never substituted; pick a candidate to include them, or leave them out.
              </p>
              {reviewing ? (
                <ReviewFlow mappings={reviewing} playlistName={detail.spotify.name} continueHint
                  backgroundAdd={{ status: addStatus }} onApproved={refreshPlan} onDismissed={refreshPlan} onClose={() => setReviewing(null)} />
              ) : (
                <ReviewButton n={reviewable(rows).length} onClick={() => setReviewing(reviewable(rows))} />
              )}
              <MappingTable mappings={rows} onChoose={choose} onApprove={approve} onRefresh={refreshPlan} showQueued />
            </>
          )}
          {plan.needs_correct.length > 0 && (
            <>
              <h3>Need Correct (not changed by Continue)</h3>
              <ul>
                {plan.needs_correct.map((n) => (
                  <li key={n.position}>
                    #{n.position} {n.spotify_title} — {n.classification}: {n.reason}
                  </li>
                ))}
              </ul>
              <div className="action-row">
                <button className="btn"
                  onClick={() => navigate('verify', { spotifyPlaylistId: sid, ytPlaylistId: plan.yt_playlist_id })}>
                  Go to Verify / Correct
                </button>
              </div>
            </>
          )}
          <div className="action-row">
            <button id="continue-add-btn" className="btn btn-primary" disabled={busy || plan.to_add.length === 0 || ytBlock.active} title={ytBlock.tooltip} onClick={run}>
              Add {plan.to_add.length} track{plan.to_add.length === 1 ? '' : 's'}
            </button>
          </div>
        </>
      )}

      {execJobId && execJob.job?.status === 'running' && (
        <ProgressBar done={execJob.job.progress?.done ?? 0} total={execJob.job.progress?.total ?? 0}
          message={execJob.job.progress?.message} step={execJob.job.progress?.step} />
      )}
      {execJob.job?.status === 'failed' && <p className="field-error">{execJob.job.error ?? 'Adding failed.'}</p>}
      {execJob.done && execJob.job?.result && (
        <div className="result-panel">
          <p>
            Added <strong>{execJob.job.result.added.length}</strong>, failed{' '}
            <strong>{execJob.job.result.failed.length}</strong>, skipped{' '}
            <strong>{execJob.job.result.skipped.length}</strong>.
          </p>
          {execJob.job.result.matched && (
            <>
              <p className="track-totals">
                <span className="matched-count">
                  ✓ {plural(execJob.job.result.matched.length, 'track')} matched and added
                </span>
              </p>
              <MatchedTracksTable matched={execJob.job.result.matched} />
            </>
          )}
          {execJob.job.result.failed.length > 0 && (
            <ul>
              {execJob.job.result.failed.map((f) => (
                <li key={f.position}>
                  #{f.position} {f.spotify_title} — <span className="field-error">{f.error}</span> ({f.state})
                </li>
              ))}
            </ul>
          )}
          {execJob.job.result.skipped.length > 0 && (
            <details>
              <summary>Skipped ({execJob.job.result.skipped.length})</summary>
              <ul>
                {execJob.job.result.skipped.map((s) => (
                  <li key={s.position}>
                    #{s.position} {s.spotify_title} — {s.reason}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}
    </section>
  );
}

/** Single-playlist flow: prepare -> review/manual select -> execute. */
function ImportFlow({ detail, reload }: { detail: ImportOverviewDetail; reload: () => Promise<void> }) {
  const limit = useRateLimit();
  const ytBlock = useYtBlock();
  const selectedId = detail.spotify.id;
  const [prepareJobId, setPrepareJobId] = useState<string | null>(null);
  const prepareJob = usePollJob<ImportPreview>(prepareJobId, 750);

  const [mappings, setMappings] = useState<TrackMapping[] | null>(detail.mappings.length > 0 ? detail.mappings : null);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [reviewing, setReviewing] = useState<TrackMapping[] | null>(null);

  const [title, setTitle] = useState(detail.spotify.name);
  const [description, setDescription] = useState(detail.spotify.description ?? '');

  const [executeJobId, setExecuteJobId] = useState<string | null>(null);
  const executeJob = usePollJob<ImportExecuteResult>(executeJobId);
  useNavigationGuard(prepareJob.running || executeJob.running, 'An import is still running.');

  useEffect(() => {
    if (prepareJob.done && prepareJob.job?.result) setMappings(prepareJob.job.result.mappings);
  }, [prepareJob.done, prepareJob.job]);

  useEffect(() => {
    if (executeJob.done && executeJob.job?.result) reload();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [executeJob.done]);

  // Reloading flips the status to imported/partial, which swaps this flow for
  // the read-only mapping table (unmatched tracks stay listed there).

  const refreshPreview = async () => {
    try {
      setMappings((await api.getImportPreview(selectedId)).mappings);
    } catch (e) {
      setPreviewError(errorMessage(e));
    }
  };

  const handlePrepare = async () => {
    setPreviewError(null);
    setMappings(null);
    setExecuteJobId(null);
    try {
      const { job_id } = await api.importPrepare(selectedId);
      setPrepareJobId(job_id);
    } catch (e) {
      setPreviewError(errorMessage(e));
    }
  };

  const handleChoose = async (mappingId: string, videoId: string | null) => {
    try {
      await api.importSelect(mappingId, videoId);
      await refreshPreview();
    } catch (e) {
      setPreviewError(errorMessage(e));
    }
  };

  // Approve path: errors propagate so ComparePanel shows them.
  const handleApprove = async (mappingId: string, videoId: string) => {
    await api.importSelect(mappingId, videoId);
    const title = mappings?.find((x) => x.id === mappingId)?.spotify_title ?? 'track';
    await refreshPreview();
    toast({
      kind: 'success',
      message: `Queued “${title}”. It will be added when you create the playlist.`,
      action: { label: 'Go to Create', onClick: () => scrollToAndHighlight('create-playlist-btn') },
    });
  };

  const handleExecute = async () => {
    setPreviewError(null);
    try {
      const { job_id } = await api.importExecute(selectedId, title, description);
      setExecuteJobId(job_id);
    } catch (e) {
      handleStartError(e, 'import.execute', setExecuteJobId, setPreviewError);
    }
  };

  const summary: Record<string, number> = {};
  (mappings ?? []).forEach((m) => {
    summary[m.status] = (summary[m.status] ?? 0) + 1;
  });

  return (
    <>
      <section className="card">
        <h2>1. Prepare (search &amp; match)</h2>
        <div className="action-row">
          <button className="btn btn-primary" disabled={prepareJob.running || limit.active || ytBlock.active} title={ytBlock.tooltip ?? limit.tooltip} onClick={handlePrepare}>
            {mappings ? 'Re-prepare' : 'Prepare (search & match)'}
          </button>
        </div>
        {prepareJobId && prepareJob.job?.status === 'running' && (
          <ProgressBar done={prepareJob.job.progress?.done ?? 0} total={prepareJob.job.progress?.total ?? 0}
            message={prepareJob.job.progress?.message} step={prepareJob.job.progress?.step} feed={prepareJob.job.progress} />
        )}
        {prepareJob.job?.status === 'failed' && <p className="field-error">{prepareJob.job.error ?? 'Prepare job failed.'}</p>}
        {previewError && <p className="field-error">{previewError}</p>}
      </section>

      {mappings && (
        <>
          <section className="card">
            <h2>Summary</h2>
            <div className="summary-tiles">
              <div className="tile">
                <div className="tile-count">{mappings.length}</div>
                <div className="tile-label">Total</div>
              </div>
              {Object.entries(summary).map(([key, count]) => (
                <div className="tile" key={key}>
                  <div className="tile-count">{count}</div>
                  <div className="tile-label">{key}</div>
                </div>
              ))}
            </div>
          </section>

          <section className="card">
            <h2>2. Review matches</h2>
            {reviewing ? (
              <ReviewFlow mappings={reviewing} playlistName={detail.spotify.name}
                onApproved={refreshPreview} onDismissed={refreshPreview} onClose={() => setReviewing(null)} />
            ) : (
              <ReviewButton n={reviewable(mappings).length} onClick={() => setReviewing(reviewable(mappings))} />
            )}
            <SplitMappingTables mappings={mappings} onChoose={handleChoose} onApprove={handleApprove} onRefresh={refreshPreview} />
          </section>

          <section className="card">
            <h2>3. Create on YouTube Music</h2>
            <label className="field">
              <span>Title</span>
              <input value={title} onChange={(e) => setTitle(e.target.value)} />
            </label>
            <p className="muted">
              Keep the title identical to the Spotify name so the playlist is recognised as imported later.
            </p>
            <label className="field">
              <span>Description</span>
              <textarea rows={2} value={description} onChange={(e) => setDescription(e.target.value)} />
            </label>
            <div className="action-row">
              <button id="create-playlist-btn" className="btn btn-primary" disabled={executeJob.running || ytBlock.active} title={ytBlock.tooltip} onClick={handleExecute}>
                Create playlist on YouTube Music
              </button>
            </div>
            {executeJobId && executeJob.job?.status === 'running' && (
              <ProgressBar done={executeJob.job.progress?.done ?? 0} total={executeJob.job.progress?.total ?? 0}
                message={executeJob.job.progress?.message} step={executeJob.job.progress?.step} />
            )}
            {executeJob.job?.status === 'failed' && <p className="field-error">{executeJob.job.error ?? 'Create job failed.'}</p>}
          </section>
        </>
      )}
    </>
  );
}

/**
 * Mapping tables split by status: everything that isn't a strong match
 * (unimported / missing / verified / etc.) first, strong matches in a
 * separate table below.
 */
function SplitMappingTables({
  mappings,
  onChoose,
  onApprove,
  onRefresh,
  showQueued,
}: {
  mappings: TrackMapping[];
  onChoose?: (mappingId: string, videoId: string | null) => void;
  onApprove?: (mappingId: string, videoId: string) => Promise<void> | void;
  /** Re-fetch the parent's mappings (after dismiss / undo / pasted link). */
  onRefresh?: () => Promise<void> | void;
  showQueued?: boolean;
}) {
  const strong = mappings.filter((m) => m.status === 'strong_match');
  const rest = mappings.filter((m) => m.status !== 'strong_match');
  return (
    <>
      {rest.length > 0 ? (
        <MappingTable mappings={rest} onChoose={onChoose} onApprove={onApprove} onRefresh={onRefresh} showQueued={showQueued} />
      ) : (
        <p className="muted">No other tracks.</p>
      )}
      {strong.length > 0 && (
        <details>
          <summary>
            <h3 style={{ display: 'inline' }}>Strong match ({strong.length})</h3>
          </summary>
          <MappingTable mappings={strong} onChoose={onChoose} onApprove={onApprove} onRefresh={onRefresh} showQueued={showQueued} />
        </details>
      )}
    </>
  );
}

/** YouTube Music search for "<song> <artists>", so the user can check by hand. */
function ytMusicSearchUrl(m: TrackMapping): string {
  const q = [m.spotify_title, ...m.spotify_artists].join(' ');
  return `https://music.youtube.com/search?q=${encodeURIComponent(q).replace(/%20/g, '+')}`;
}

/** Mapping review table; pass onChoose to enable manual select/clear. */
function MappingTable({
  mappings,
  onChoose,
  onApprove,
  onRefresh,
  showQueued,
}: {
  mappings: TrackMapping[];
  onChoose?: (mappingId: string, videoId: string | null) => void;
  onApprove?: (mappingId: string, videoId: string) => Promise<void> | void;
  /** Re-fetch the parent's mappings (after dismiss / undo / pasted link). */
  onRefresh?: () => Promise<void> | void;
  /** Show the "Queued" tag on proposals not yet added to YouTube Music. */
  showQueued?: boolean;
}) {
  const [openCandidatesFor, setOpenCandidatesFor] = useState<string | null>(null);
  const [openCompareFor, setOpenCompareFor] = useState<string | null>(null);
  const approve: ((mappingId: string, videoId: string) => Promise<void> | void) | undefined =
    onApprove ?? (onChoose ? (id, videoId) => onChoose(id, videoId) : undefined);
  const setDismissed = async (m: TrackMapping, dismissed: boolean) => {
    try {
      await api.dismissTrack(m.id, dismissed);
      await onRefresh?.();
    } catch (e) {
      toast({ kind: 'error', message: `Could not ${dismissed ? 'dismiss' : 'undo dismiss for'} “${m.spotify_title}”: ${errorMessage(e)}` });
      throw e;
    }
  };
  return (
    <table className="data-table">
      <thead>
        <tr>
          <th>#</th>
          <th>Spotify track</th>
          <th>Status</th>
          <th>Proposed YT match</th>
          <th>Reason</th>
          {onChoose && <th>Actions</th>}
        </tr>
      </thead>
      <tbody>
        {mappings.map((m) => (
          <Fragment key={m.id}>
            <tr>
              <td>{m.position}</td>
              <td>
                <div>{m.spotify_title}</div>
                <div className="muted">{m.spotify_artists.join(', ')}</div>
                <div className="muted">{formatDuration(m.spotify_duration_ms)}</div>
              </td>
              <td>
                <StatusBadge classification={m.status} />
              </td>
              <td>
                {m.proposed ? (
                  <>
                    <div>
                      {m.proposed.title}
                      {m.candidates.some((c) => c.video_id === m.proposed!.video_id && c.kind === 'video') && (
                        <> <VideoTag /></>
                      )}
                      {m.candidates.some((c) => c.video_id === m.proposed!.video_id && c.kind === 'album_track') && (
                        <> <AlbumTag /></>
                      )}
                      {m.candidates.some((c) => c.video_id === m.proposed!.video_id && c.kind === 'pasted') && (
                        <> <PastedTag /></>
                      )}
                      {showQueued && m.queued && <> <span className="tag tag-queued">Queued</span></>}
                    </div>
                    <div className="muted">{m.proposed.artists.join(', ')}</div>
                    <div className="muted">{formatDuration(m.proposed.duration_ms)}</div>
                  </>
                ) : m.status === 'dismissed' ? (
                  <>
                    <div className="muted">Dismissed — no YT match</div>
                    {onRefresh && (
                      <button className="btn btn-small"
                        onClick={() => void setDismissed(m, false).catch(() => {})}>
                        Undo
                      </button>
                    )}
                  </>
                ) : (
                  <>
                    <div className="muted">no selection (skipped)</div>
                    <a href={ytMusicSearchUrl(m)} target="_blank" rel="noopener noreferrer">
                      Search YouTube Music ↗
                    </a>
                    {approve && (
                      <div>
                        <button className="btn btn-small"
                          onClick={() => setOpenCompareFor(openCompareFor === m.id ? null : m.id)}>
                          Compare…
                        </button>
                      </div>
                    )}
                  </>
                )}
              </td>
              <td>
                <details>
                  <summary>reason</summary>
                  <p className="reason-text">{m.reason}</p>
                </details>
              </td>
              {onChoose && (
                <td className="actions-cell">
                  {m.status !== 'dismissed' && (
                    <button className="btn btn-small"
                      onClick={() => setOpenCandidatesFor(openCandidatesFor === m.id ? null : m.id)}>
                      Choose…
                    </button>
                  )}
                  {m.proposed && (
                    <button className="btn btn-small btn-ghost" onClick={() => void Promise.resolve(onChoose(m.id, null)).catch(() => {})}>
                      Clear
                    </button>
                  )}
                </td>
              )}
            </tr>
            {approve && m.proposed === null && m.status !== 'dismissed' && openCompareFor === m.id && (
              <tr>
                <td colSpan={6}>
                  <ComparePanel
                    m={m}
                    hasChoose={!!onChoose}
                    onMappingUpdated={onRefresh ? () => { void Promise.resolve(onRefresh()).catch(() => {}); } : undefined}
                    onDismiss={onRefresh ? async () => {
                      await setDismissed(m, true);
                      setOpenCompareFor(null);
                    } : undefined}
                    onClose={() => setOpenCompareFor(null)}
                    onApprove={async (mappingId, videoId) => {
                      await approve(mappingId, videoId);
                      setOpenCompareFor(null);
                    }}
                  />
                </td>
              </tr>
            )}
            {onChoose && m.status !== 'dismissed' && openCandidatesFor === m.id && (
              <tr>
                <td colSpan={6}>
                  <CandidateList
                    candidates={m.candidates}
                    selectedVideoId={m.proposed?.video_id ?? null}
                    onSelect={(videoId) => {
                      void Promise.resolve(onChoose(m.id, videoId)).catch(() => {});
                      setOpenCandidatesFor(null);
                    }}
                  />
                </td>
              </tr>
            )}
          </Fragment>
        ))}
      </tbody>
    </table>
  );
}

// Verified first, then strong matches, then every other candidate in original
// (YouTube Music search) order. "unverified" vs "mismatch" is deliberately not
// used for ranking: neither reliably indicates how likely the track is correct.
function rankCandidates(candidates: Candidate[]): Candidate[] {
  const pick = (cls: string) => candidates.filter((c) => c.classification === cls);
  const rest = candidates.filter((c) => c.classification !== "verified" && c.classification !== "strong_match");
  return [...pick("verified"), ...pick("strong_match"), ...rest].slice(0, 5);
}

function ComparePanel({
  m,
  hasChoose,
  onApprove,
  onDismiss,
  onMappingUpdated,
  onClose,
}: {
  m: TrackMapping;
  hasChoose: boolean;
  onApprove: (mappingId: string, videoId: string) => Promise<void>;
  onDismiss?: () => Promise<void>;
  onMappingUpdated?: (m: TrackMapping) => void;
  onClose: () => void;
}) {
  const [pasted, setPasted] = useState<Candidate[]>([]);
  const ranked = rankCandidates(m.candidates.filter((c) => !pasted.some((p) => p.video_id === c.video_id)));
  const picks = [...pasted, ...ranked];
  const [selectedId, setSelectedId] = useState<string | null>(ranked[0]?.video_id ?? null);
  const sel = picks.find((c) => c.video_id === selectedId) ?? picks[0];
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function approve() {
    if (!sel) return;
    setBusy(true);
    setError(null);
    try {
      await onApprove(m.id, sel.video_id);
    } catch (e) {
      const msg = e instanceof Error ? e.message : String(e);
      setError(msg);
      toast({ kind: 'error', message: `Could not approve “${m.spotify_title}”: ${msg}` });
      setBusy(false);
    }
  }
  async function dismiss() {
    if (!onDismiss) return;
    setBusy(true);
    setError(null);
    try {
      await onDismiss();
    } catch (e) {
      setError(errorMessage(e));
      setBusy(false);
    }
  }
  async function pasteLink(url: string) {
    const res = await api.candidateFromUrl(m.id, url);
    setPasted((prev) => [res.candidate, ...prev.filter((c) => c.video_id !== res.candidate.video_id)]);
    setSelectedId(res.candidate.video_id);
    onMappingUpdated?.(res.mapping);
  }
  return (
    <div className="compare-panel">
      <div className="side-by-side">
        <div>
          <h4>Spotify</h4>
          <div>{m.spotify_title}</div>
          <div className="muted">{m.spotify_artists.join(', ')}</div>
          <div className="muted">{formatDuration(m.spotify_duration_ms)}</div>
          <iframe
            title="Spotify player"
            src={`https://open.spotify.com/embed/track/${encodeURIComponent(m.spotify_track_id)}`}
            width="100%"
            height="152"
            allow="autoplay; clipboard-write; encrypted-media; fullscreen; picture-in-picture"
            loading="lazy"
            style={{ border: 0, borderRadius: 12 }}
          />
          <p className="muted">
            Full track if you're logged into Spotify in this browser, otherwise a 30-second preview.
          </p>
        </div>
        <div>
          <h4>YouTube Music ({picks.length > 0 ? `pick from ${picks.length}` : 'no candidates'})</h4>
          {picks.length === 0 && <p className="muted">No candidates found — paste a link below.</p>}
          <ul className="compare-candidates">
            {picks.map((c, i) => (
              <li key={c.video_id}>
                <button
                  type="button"
                  className={c.video_id === sel?.video_id ? 'is-selected' : ''}
                  aria-pressed={c.video_id === sel?.video_id}
                  onClick={() => setSelectedId(c.video_id)}>
                  <span className="muted">#{i + 1}</span>
                  <span className="compare-cand-title">{c.title}</span>
                  {c.kind === 'video' && <VideoTag />}{c.kind === 'album_track' && <AlbumTag />}{c.kind === 'pasted' && <PastedTag />}
                  <span className="muted">{c.artists.join(', ')}</span>
                  <span className="muted">{formatDuration(c.duration_ms)}</span>
                  <StatusBadge classification={c.classification} />
                </button>
              </li>
            ))}
          </ul>
          <PasteLink onSubmit={pasteLink} />
          {sel && (
            <>
              <iframe
                key={sel.video_id}
                title="YouTube player"
                src={`https://www.youtube-nocookie.com/embed/${encodeURIComponent(sel.video_id)}`}
                width="100%"
                height="200"
                allow="autoplay; encrypted-media; picture-in-picture"
                allowFullScreen
                loading="lazy"
                style={{ border: 0 }}
              />
              <div>
                <a
                  href={`https://music.youtube.com/watch?v=${encodeURIComponent(sel.video_id)}`}
                  target="_blank"
                  rel="noopener noreferrer">
                  Open in YouTube Music ↗
                </a>
              </div>
              <p className="muted">If the player says the video is unavailable, use this link.</p>
            </>
          )}
        </div>
      </div>
      <div className="compare-actions">
        <button className="btn btn-primary" disabled={busy || !sel} onClick={approve}>
          Approve — sounds the same
        </button>
        {onDismiss && (
          <button className="btn btn-ghost" disabled={busy} onClick={dismiss}>
            Dismiss — no match on YouTube Music
          </button>
        )}
        <button className="btn btn-ghost" disabled={busy} onClick={onClose}>
          Close
        </button>
      </div>
      {error && <div className="field-error">{error}</div>}
      {hasChoose && m.candidates.length > ranked.length && (
        <p className="muted">
          Only the top 5 are shown here; use Choose… to see all {m.candidates.length} candidates.
        </p>
      )}
    </div>
  );
}

function agoText(iso: string): string {
  const s = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
  if (Number.isNaN(s)) return 'just now';
  if (s < 5) return 'just now';
  if (s < 60) return `${s}s ago`;
  return `${Math.floor(s / 60)}m ${s % 60}s ago`;
}

function ProgressBar({ done, total, message, feed, step }: {
  done: number;
  total: number;
  message?: string;
  feed?: JobProgress | null;
  step?: JobProgress['step'];
}) {
  const pct = total > 0 ? Math.round((done / total) * 100) : 0;
  return (
    <div className="progress-wrap">
      <div className="progress-bar">
        <div className="progress-bar-fill" style={{ width: `${pct}%` }} />
      </div>
      <div className="progress-label">
        {done}/{total} {message ? `— ${message}` : ''}
      </div>
      {step && (
        <div className="progress-step muted" aria-live="polite">
          {step.message}
          {step.total != null && step.done != null ? ` (${step.done}/${step.total})` : ''}
          {' · '}updated {agoText(step.at)}
        </div>
      )}
      {feed && <LiveTrackFeed progress={feed} />}
    </div>
  );
}

const OUTCOME_ICON: Record<string, string> = { matched: '✓', needs_review: '⚠', not_found: '✗', dismissed: '⊘' };

function outcomeText(e: TrackEvent) {
  if (e.outcome === 'matched' && e.rescored) return 'Matched from stored candidates — no search, queued';
  if (e.outcome === 'matched') return e.reused ? 'Already matched — search skipped, queued' : 'Match found — queued';
  if (e.outcome === 'dismissed') return 'Dismissed — no YouTube Music match';
  if (e.outcome === 'needs_review') return 'Skipped — no confident match (review later)';
  return 'Skipped — not found on YouTube Music';
}

/** Live view of the track being checked right now and the outcome of each recent one. */
function LiveTrackFeed({ progress }: { progress: JobProgress }) {
  const { current, recent = [], counts = {} } = progress;
  if (!current && recent.length === 0) return null;
  return (
    <div className="live-feed">
      <p className="live-counts">
        <span className="outcome-matched">✓ {counts.matched ?? 0} match{(counts.matched ?? 0) === 1 ? '' : 'es'} found — queued</span>
        {' · '}
        <span className="outcome-needs_review">⚠ {counts.needs_review ?? 0} no confident match</span>
        {' · '}
        <span className="outcome-not_found">✗ {counts.not_found ?? 0} not found</span>
        <span className="muted"> (unmatched tracks are skipped, never substituted)</span>
      </p>
      {current && (
        <div className="live-current" aria-live="polite">
          <span className="live-dot" aria-hidden="true" /> Checking now:{' '}
          <strong>{current.spotify_title}</strong>
          <span className="muted"> — {current.spotify_artists.join(', ')}</span>
          <span className="muted">
            {' '}· track {current.n}/{current.total}{current.playlist_name ? ` of ${current.playlist_name}` : ''}
          </span>
        </div>
      )}
      {recent.length > 0 && (
        <ul className="live-recent">
          {recent.map((e) => (
            <li key={`${e.playlist_id ?? ''}:${e.position}`} className={`outcome-row outcome-${e.outcome}${e.reused ? ' outcome-reused' : ''}`}>
              <span className="live-icon" aria-hidden="true">{OUTCOME_ICON[e.outcome ?? ''] ?? '•'}</span>
              <span className="live-track">
                <strong>{e.spotify_title}</strong>
                <span className="muted"> — {e.spotify_artists.join(', ')}</span>
                {e.playlist_name && <span className="muted"> · {e.playlist_name}</span>}
              </span>
              <span className="live-outcome">
                {outcomeText(e)}
                {e.outcome === 'matched' && (
                  <>
                    {' → '}
                    {e.youtube_title ?? e.video_id}
                    {e.youtube_artists && e.youtube_artists.length > 0 && (
                      <span className="muted"> — {e.youtube_artists.join(', ')}</span>
                    )}{' '}
                    {e.status && <StatusBadge classification={e.status} />}
                  </>
                )}
                {e.outcome !== 'matched' && e.reason && (
                  <span className="muted live-reason" title={e.reason}> {e.reason}</span>
                )}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function AlbumTag() {
  return <span className="tag tag-video" title="Album tracklist">Album</span>;
}

function PastedTag() {
  return <span className="tag tag-video tag-pasted">Pasted link</span>;
}

function VideoTag() {
  return <span className="tag tag-video">Video</span>;
}

function CandidateList({
  candidates,
  selectedVideoId,
  onSelect,
}: {
  candidates: Candidate[];
  selectedVideoId: string | null;
  onSelect: (videoId: string) => void;
}) {
  if (candidates.length === 0) return <p className="muted">No candidates found.</p>;
  return (
    <ul className="candidate-list">
      {candidates.map((c) => (
        <li key={c.video_id} className={c.video_id === selectedVideoId ? 'candidate-selected' : ''}>
          <div className="candidate-main">
            <StatusBadge classification={c.classification} />
            <span className="candidate-title">{c.title}</span>
            {c.kind === 'video' && <VideoTag />}{c.kind === 'album_track' && <AlbumTag />}{c.kind === 'pasted' && <PastedTag />}
            <span className="muted">{c.artists.join(', ')}</span>
            <span className="muted">{formatDuration(c.duration_ms)}</span>
          </div>
          <div className="candidate-reason muted">{c.reason}</div>
          <button className="btn btn-small" onClick={() => onSelect(c.video_id)}>
            Choose
          </button>
        </li>
      ))}
    </ul>
  );
}
