import { useEffect, useState } from 'react';
import {
  api,
  errorMessage,
  handleStartError,
  usePollJob,
  type Candidate,
  type CorrectApplyResult,
  type CorrectIssue,
  type SpotifyPlaylist,
  type VerifyRun,
} from '../api';
import type { NavParams } from '../App';
import { useYtBlock } from '../rateLimit';
import PasteLink from '../components/PasteLink';
import StatusBadge from '../components/StatusBadge';
import { PlaylistSearch, usePlaylistFilter } from '../components/PlaylistSearch';

export default function Correct({ navParams }: { navParams: NavParams }) {
  const [spotifyPlaylists, setSpotifyPlaylists] = useState<SpotifyPlaylist[]>([]);
  const [spotifyId, setSpotifyId] = useState<string | null>(navParams.spotifyPlaylistId ?? null);
  const spFilter = usePlaylistFilter(spotifyPlaylists, spotifyId);
  const [runs, setRuns] = useState<VerifyRun[]>([]);
  const [runId, setRunId] = useState<string | null>(navParams.runId ?? null);

  const [issues, setIssues] = useState<CorrectIssue[]>([]);
  const [loadError, setLoadError] = useState<string | null>(null);

  const [candidatesByIdx, setCandidatesByIdx] = useState<Record<number, Candidate[]>>({});
  const [searchingIdx, setSearchingIdx] = useState<number | null>(null);
  const [selections, setSelections] = useState<Record<number, string>>({});

  const [applyJobId, setApplyJobId] = useState<string | null>(null);
  const applyJob = usePollJob<CorrectApplyResult>(applyJobId);
  const ytBlock = useYtBlock();

  useEffect(() => {
    api
      .getSpotifyPlaylists()
      .then(setSpotifyPlaylists)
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
    if (!runId) {
      setIssues([]);
      return;
    }
    setLoadError(null);
    api
      .getCorrectIssues(runId)
      .then(setIssues)
      .catch((e) => setLoadError(errorMessage(e)));
  }, [runId]);

  const handleSearch = async (idx: number) => {
    if (!runId) return;
    setSearchingIdx(idx);
    setLoadError(null);
    try {
      const { candidates } = await api.correctSearch(runId, idx);
      setCandidatesByIdx((prev) => ({ ...prev, [idx]: candidates }));
    } catch (e) {
      setLoadError(errorMessage(e));
    } finally {
      setSearchingIdx(null);
    }
  };

  const handlePaste = async (idx: number, url: string) => {
    if (!runId) return;
    const { candidate } = await api.correctCandidateFromUrl(runId, idx, url);
    setCandidatesByIdx((prev) => ({
      ...prev,
      [idx]: [candidate, ...(prev[idx] ?? []).filter((c) => c.video_id !== candidate.video_id)],
    }));
    handleSelect(idx, candidate.video_id);
  };

  const handleSelect = (idx: number, videoId: string) => {
    setSelections((prev) => ({ ...prev, [idx]: videoId }));
  };

  const selectedCount = Object.keys(selections).length;

  const handleApply = async () => {
    if (!runId || selectedCount === 0) return;
    const confirmed = window.confirm(
      'This will modify your YouTube Music playlist. Replacements are added and verified before old entries are removed.',
    );
    if (!confirmed) return;
    const items = Object.entries(selections).map(([idx, video_id]) => ({ idx: Number(idx), video_id }));
    try {
      const { job_id } = await api.correctApply(runId, items);
      setApplyJobId(job_id);
    } catch (e) {
      handleStartError(e, 'correct.apply', setApplyJobId, setLoadError);
    }
  };

  return (
    <div>
      <h1>Correct</h1>
      {loadError && <p className="field-error">{loadError}</p>}

      <section className="card">
        <h2>Pick a verification run</h2>
        <div className="two-col">
          <label className="field">
            <span>Spotify playlist</span>
            <PlaylistSearch query={spFilter.query} onChange={spFilter.setQuery}
              shown={spFilter.filtered.length} total={spotifyPlaylists.length} />
            <select
              value={spotifyId ?? ''}
              onChange={(e) => {
                setSpotifyId(e.target.value || null);
                setRunId(null);
              }}
            >
              <option value="">Select…</option>
              {spFilter.filtered.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>Run</span>
            <select value={runId ?? ''} onChange={(e) => setRunId(e.target.value || null)} disabled={runs.length === 0}>
              <option value="">Select…</option>
              {runs.map((r) => (
                <option key={r.id} value={r.id}>
                  {r.started_at} ({r.summary.mismatch} mismatch / {r.summary.missing} missing /{' '}
                  {r.summary.unverified} unverified)
                </option>
              ))}
            </select>
          </label>
        </div>
      </section>

      {runId && (
        <section className="card">
          <h2>Issues</h2>
          {issues.length === 0 && <p className="muted">No open issues for this run.</p>}
          <div className="issue-list">
            {issues.map((issue) => (
              <div className="issue-card" key={issue.idx}>
                <div className="issue-header">
                  <StatusBadge classification={issue.classification} />
                  <span className="muted">{issue.reason}</span>
                </div>
                <div className="issue-sides">
                  <div className="issue-side">
                    <h3>Spotify (original)</h3>
                    {issue.data.spotify ? (
                      <>
                        <div>{issue.data.spotify.title}</div>
                        <div className="muted">{issue.data.spotify.artists.join(', ')}</div>
                      </>
                    ) : (
                      <span className="muted">missing</span>
                    )}
                  </div>
                  <div className="issue-side">
                    <h3>YouTube Music (current)</h3>
                    {issue.data.youtube ? (
                      <>
                        <div>{issue.data.youtube.title}</div>
                        <div className="muted">{issue.data.youtube.artists.join(', ')}</div>
                      </>
                    ) : (
                      <span className="muted">missing</span>
                    )}
                  </div>
                </div>

                <button className="btn btn-small" disabled={searchingIdx === issue.idx || ytBlock.active} title={ytBlock.tooltip} onClick={() => handleSearch(issue.idx)}>
                  Search replacements
                </button>

                {issue.data.spotify && <PasteLink onSubmit={(url) => handlePaste(issue.idx, url)} />}

                {candidatesByIdx[issue.idx] && (
                  <ul className="candidate-list">
                    {candidatesByIdx[issue.idx].map((c) => (
                      <li key={c.video_id}>
                        <label className="selectable-item">
                          <input
                            type="radio"
                            name={`issue-${issue.idx}`}
                            checked={selections[issue.idx] === c.video_id}
                            onChange={() => handleSelect(issue.idx, c.video_id)}
                          />
                          <div className="candidate-main">
                            <StatusBadge classification={c.classification} />
                            <span className="candidate-title">{c.title}</span>
                            {c.kind === 'pasted' && <span className="tag tag-video tag-pasted">Pasted link</span>}
                            <span className="muted">{c.artists.join(', ')}</span>
                            <a
                              href={`https://music.youtube.com/watch?v=${encodeURIComponent(c.video_id)}`}
                              target="_blank"
                              rel="noopener noreferrer"
                              onClick={(e) => e.stopPropagation()}>
                              Listen ↗
                            </a>
                          </div>
                        </label>
                        <div className="candidate-reason muted">{c.reason}</div>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            ))}
          </div>
        </section>
      )}

      {runId && issues.length > 0 && (
        <div className="sticky-footer">
          <span>{selectedCount} selected</span>
          <button className="btn btn-primary" disabled={selectedCount === 0 || applyJob.running || ytBlock.active} title={ytBlock.tooltip} onClick={handleApply}>
            Apply corrections
          </button>
        </div>
      )}

      {applyJobId && applyJob.job?.status === 'running' && (
        <div className="progress-wrap">
          <div className="progress-bar">
            <div
              className="progress-bar-fill"
              style={{
                width: `${
                  applyJob.job.progress && applyJob.job.progress.total > 0
                    ? Math.round((applyJob.job.progress.done / applyJob.job.progress.total) * 100)
                    : 0
                }%`,
              }}
            />
          </div>
          <div className="progress-label">
            {applyJob.job.progress?.done ?? 0}/{applyJob.job.progress?.total ?? 0} {applyJob.job.progress?.message ?? ''}
          </div>
        </div>
      )}
      {applyJob.job?.status === 'failed' && <p className="field-error">{applyJob.job.error ?? 'Apply failed.'}</p>}

      {applyJob.done && applyJob.job?.result && (
        <section className="card">
          <h2>Results</h2>
          <ul className="apply-result-list">
            {applyJob.job.result.applied.map((a) => (
              <li key={`applied-${a.idx}`} className="apply-result-ok">
                <StatusBadge classification="corrected" /> #{a.idx} applied
              </li>
            ))}
            {applyJob.job.result.failed.map((f) => (
              <li key={`failed-${f.idx}`} className="apply-result-fail">
                <StatusBadge classification="mismatch" label="Failed" /> #{f.idx} — {f.error} (state: {f.state})
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
