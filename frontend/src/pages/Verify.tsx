import { useEffect, useMemo, useState } from 'react';
import {
  api,
  errorMessage,
  usePollJob,
  type Classification,
  type SpotifyPlaylist,
  type VerifyReport,
  type VerifyResultRow,
  type VerifyRun,
  type YtPlaylist,
} from '../api';
import { useRateLimit, useYtBlock } from '../rateLimit';
import type { Navigate, NavParams } from '../App';
import StatusBadge from '../components/StatusBadge';
import { PlaylistSearch, usePlaylistFilter } from '../components/PlaylistSearch';

const CHIPS: { key: string; label: string; classes: Classification[] }[] = [
  { key: 'all', label: 'All', classes: [] },
  { key: 'verified', label: 'Verified', classes: ['verified'] },
  { key: 'strong_match', label: 'Strong', classes: ['strong_match'] },
  { key: 'mismatch', label: 'Mismatch', classes: ['mismatch'] },
  { key: 'unverified', label: 'Unverified', classes: ['unverified', 'ambiguous'] },
  { key: 'missing', label: 'Missing', classes: ['missing'] },
  { key: 'extra', label: 'Extra', classes: ['extra', 'duplicate_extra'] },
  { key: 'dismissed', label: 'Dismissed', classes: ['dismissed'] },
];

function formatMs(ms: number | null | undefined): string {
  if (ms == null) return '—';
  const sign = ms < 0 ? '-' : '+';
  return `${sign}${Math.abs(Math.round(ms / 1000))}s`;
}

type SortKey = 'position' | 'delta' | 'classification';

export default function Verify({ navParams, navigate }: { navParams: NavParams; navigate: Navigate }) {
  const limit = useRateLimit();
  const ytBlock = useYtBlock();
  const [spotifyPlaylists, setSpotifyPlaylists] = useState<SpotifyPlaylist[]>([]);
  const [ytPlaylists, setYtPlaylists] = useState<YtPlaylist[]>([]);
  const [spotifyId, setSpotifyId] = useState<string | null>(navParams.spotifyPlaylistId ?? null);
  const [listsLoaded, setListsLoaded] = useState(false);
  const [pickedYtId, setPickedYtId] = useState<string | null>(null);
  const spFilter = usePlaylistFilter(spotifyPlaylists, spotifyId);

  const spotifyPlaylist = useMemo(
    () => spotifyPlaylists.find((p) => p.id === spotifyId) ?? null,
    [spotifyPlaylists, spotifyId],
  );
  // Exact-name matches only (no case folding or trimming).
  const ytMatches = useMemo(
    () => (spotifyPlaylist ? ytPlaylists.filter((p) => p.name === spotifyPlaylist.name) : []),
    [spotifyPlaylist, ytPlaylists],
  );
  const ytId: string | null = useMemo(() => {
    if (pickedYtId && ytMatches.some((p) => p.id === pickedYtId)) return pickedYtId;
    const nav = navParams.ytPlaylistId;
    if (nav && ytMatches.some((p) => p.id === nav)) return nav;
    return ytMatches.length === 1 ? ytMatches[0].id : null;
  }, [pickedYtId, ytMatches, navParams.ytPlaylistId]);
  const ytPlaylist = ytMatches.find((p) => p.id === ytId) ?? null;

  const selectSpotify = (id: string | null) => {
    setSpotifyId(id);
    setPickedYtId(null);
    setReport(null);
    setReportError(null);
    setJobId(null);
  };
  const [loadError, setLoadError] = useState<string | null>(null);

  const [runs, setRuns] = useState<VerifyRun[]>([]);

  const [jobId, setJobId] = useState<string | null>(null);
  const job = usePollJob<VerifyReport>(jobId);

  const [report, setReport] = useState<VerifyReport | null>(null);
  const [reportError, setReportError] = useState<string | null>(null);

  const [filter, setFilter] = useState('all');
  const [sortKey, setSortKey] = useState<SortKey>('position');
  const [sortDir, setSortDir] = useState<1 | -1>(1);

  useEffect(() => {
    Promise.all([api.getSpotifyPlaylists(), api.getYtPlaylists()])
      .then(([sp, yt]) => {
        setSpotifyPlaylists(sp);
        setYtPlaylists(yt);
        setListsLoaded(true);
      })
      .catch((e) => setLoadError(errorMessage(e)));
  }, []);

  useEffect(() => {
    if (!spotifyId) {
      setRuns([]);
      return;
    }
    api
      .getVerifyRuns(spotifyId)
      .then(setRuns)
      .catch((e) => setLoadError(errorMessage(e)));
  }, [spotifyId]);

  useEffect(() => {
    if (job.done && job.job?.result) {
      setReport(job.job.result);
    }
  }, [job.done, job.job]);

  const handleRun = async () => {
    if (!spotifyId || !ytId) return;
    setReportError(null);
    setReport(null);
    try {
      const { job_id } = await api.verify(spotifyId, ytId);
      setJobId(job_id);
    } catch (e) {
      setReportError(errorMessage(e));
    }
  };

  const openRun = async (runId: string) => {
    setReportError(null);
    try {
      const detail = await api.getVerifyRun(runId);
      setReport({ run: detail.run, results: detail.results, summary: detail.summary });
    } catch (e) {
      setReportError(errorMessage(e));
    }
  };

  const filteredResults = useMemo(() => {
    if (!report) return [];
    const chip = CHIPS.find((c) => c.key === filter);
    let rows = report.results;
    if (chip && chip.classes.length > 0) {
      rows = rows.filter((r) => chip.classes.includes(r.classification));
    }
    const sorted = [...rows].sort((a, b) => {
      let av: number | string;
      let bv: number | string;
      if (sortKey === 'position') {
        av = a.spotify_position ?? a.yt_position ?? 0;
        bv = b.spotify_position ?? b.yt_position ?? 0;
      } else if (sortKey === 'delta') {
        av = a.data.duration_delta_ms ?? 0;
        bv = b.data.duration_delta_ms ?? 0;
      } else {
        av = a.classification;
        bv = b.classification;
      }
      if (av < bv) return -1 * sortDir;
      if (av > bv) return 1 * sortDir;
      return 0;
    });
    return sorted;
  }, [report, filter, sortKey, sortDir]);

  const toggleSort = (key: SortKey) => {
    if (sortKey === key) {
      setSortDir((d) => (d === 1 ? -1 : 1));
    } else {
      setSortKey(key);
      setSortDir(1);
    }
  };

  return (
    <div>
      <h1>Verify</h1>
      {loadError && <p className="field-error">{loadError}</p>}

      <section className="card">
        <h2>Legend</h2>
        <p className="legend-note">
          <StatusBadge classification="verified" /> means both sides carry matching ISRC identifiers — the
          strongest evidence available. <StatusBadge classification="strong_match" /> means title, artists (YouTube may credit
          fewer artists than Spotify, if it keeps the primary one) and
          duration all line up (ignoring remaster tags, featured-artist placement and punctuation), but YouTube Music exposes no ISRC, so this is a metadata match only — it is{' '}
          <strong>not proof</strong> the underlying recording is identical. Treat strong matches as good, but
          unverified at the recording level.
        </p>
      </section>

      <section className="card">
        <h2>Run a verification</h2>
        <div className="two-col">
          <label className="field">
            <span>Spotify playlist</span>
            <PlaylistSearch query={spFilter.query} onChange={spFilter.setQuery}
              shown={spFilter.filtered.length} total={spotifyPlaylists.length}
              showOthers={spFilter.showOthers} onShowOthers={spFilter.setShowOthers}
              hiddenCount={spFilter.hiddenCount} />
            <select value={spotifyId ?? ''} onChange={(e) => selectSpotify(e.target.value || null)}>
              <option value="">Select…</option>
              {spFilter.filtered.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}{p.owned === false ? ` (by ${p.owner})` : ''}
                </option>
              ))}
            </select>
          </label>
          <div className="field">
            <span>YouTube Music playlist (matched by name)</span>
            {!spotifyPlaylist && <p className="muted">Select a Spotify playlist to pair it.</p>}
            {spotifyPlaylist && !listsLoaded && !loadError && <p className="muted">Loading…</p>}
            {spotifyPlaylist && listsLoaded && ytMatches.length === 0 && (
              <p className="field-error">
                No YouTube Music playlist named "{spotifyPlaylist.name}" was found.
              </p>
            )}
            {ytPlaylist && ytMatches.length === 1 && (
              <div className="card">
                <strong>{ytPlaylist.name}</strong>
                <div className="muted">
                  {ytPlaylist.track_count} tracks · {ytPlaylist.id}
                </div>
              </div>
            )}
            {ytMatches.length > 1 && (
              <div>
                <p className="muted">Multiple playlists share this name. Choose one:</p>
                {ytMatches.map((p) => (
                  <label key={p.id} style={{ display: 'block' }}>
                    <input
                      type="radio"
                      name="yt-match"
                      checked={ytId === p.id}
                      onChange={() => setPickedYtId(p.id)}
                    />{' '}
                    {p.name} <span className="muted">— {p.track_count} tracks · {p.id}</span>
                  </label>
                ))}
              </div>
            )}
          </div>
        </div>
        <div className="action-row">
          <button className="btn btn-primary" disabled={!spotifyId || !ytId || job.running || limit.active || ytBlock.active} title={ytBlock.tooltip ?? limit.tooltip} onClick={handleRun}>
            Run verification
          </button>
        </div>
        {jobId && job.job?.status === 'running' && (
          <div className="progress-wrap">
            <div className="progress-bar">
              <div
                className="progress-bar-fill"
                style={{
                  width: `${
                    job.job.progress && job.job.progress.total > 0
                      ? Math.round((job.job.progress.done / job.job.progress.total) * 100)
                      : 0
                  }%`,
                }}
              />
            </div>
            <div className="progress-label">
              {job.job.progress?.done ?? 0}/{job.job.progress?.total ?? 0} {job.job.progress?.message ?? ''}
            </div>
          </div>
        )}
        {job.job?.status === 'failed' && <p className="field-error">{job.job.error ?? 'Verification failed.'}</p>}
        {reportError && <p className="field-error">{reportError}</p>}
      </section>

      {runs.length > 0 && (
        <section className="card">
          <h2>Past runs</h2>
          <ul className="run-list">
            {runs.map((r) => (
              <li key={r.id}>
                <button className="btn btn-small btn-ghost" onClick={() => openRun(r.id)}>
                  {r.started_at} — {r.summary.verified + r.summary.strong_match}/{r.summary.total} matched{r.summary.dismissed ? ` · ${r.summary.dismissed} dismissed` : ''}
                </button>
                <button
                  className="btn btn-small"
                  onClick={() => navigate('correct', { runId: r.id, spotifyPlaylistId: r.spotify_playlist_id })}
                >
                  Fix issues
                </button>
              </li>
            ))}
          </ul>
        </section>
      )}

      {report && (
        <section className="card">
          <h2>Report{report.run ? ` — run ${report.run.id}` : ''}</h2>
          <div className="summary-tiles">
            {Object.entries(report.summary).map(([key, count]) => {
              const total = report.summary.total || 1;
              const pct = key === 'total' ? 100 : Math.round(((count as number) / total) * 100);
              return (
                <div className="tile" key={key}>
                  <div className="tile-count">{count}</div>
                  <div className="tile-label">{key}</div>
                  {key !== 'total' && <div className="tile-pct">{pct}%</div>}
                </div>
              );
            })}
          </div>

          <div className="chip-row">
            {CHIPS.map((c) => (
              <button
                key={c.key}
                className={`chip ${filter === c.key ? 'chip-active' : ''}`}
                onClick={() => setFilter(c.key)}
              >
                {c.label}
              </button>
            ))}
          </div>

          <table className="data-table">
            <thead>
              <tr>
                <th className="sortable" onClick={() => toggleSort('position')}>
                  Position
                </th>
                <th>Spotify</th>
                <th>YouTube Music</th>
                <th className="sortable" onClick={() => toggleSort('delta')}>
                  Δ duration
                </th>
                <th className="sortable" onClick={() => toggleSort('classification')}>
                  Classification
                </th>
                <th>Reason</th>
              </tr>
            </thead>
            <tbody>
              {filteredResults.map((r) => (
                <ResultRow key={r.idx} row={r} />
              ))}
              {filteredResults.length === 0 && (
                <tr>
                  <td colSpan={6} className="muted">
                    No rows match this filter.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </section>
      )}
    </div>
  );
}

function ResultRow({ row }: { row: VerifyResultRow }) {
  return (
    <tr>
      <td>{row.spotify_position ?? row.yt_position ?? '—'}</td>
      <td>
        {row.data.spotify ? (
          <>
            <div>{row.data.spotify.title}</div>
            <div className="muted">{row.data.spotify.artists.join(', ')}</div>
          </>
        ) : (
          <span className="muted">missing</span>
        )}
      </td>
      <td>
        {row.data.youtube ? (
          <>
            <div>{row.data.youtube.title}</div>
            <div className="muted">{row.data.youtube.artists.join(', ')}</div>
          </>
        ) : (
          <span className="muted">missing</span>
        )}
      </td>
      <td>{formatMs(row.data.duration_delta_ms)}</td>
      <td>
        <StatusBadge classification={row.classification} />
      </td>
      <td className="reason-cell">{row.reason}</td>
    </tr>
  );
}
