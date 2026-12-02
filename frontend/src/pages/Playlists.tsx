import { useEffect, useState } from 'react';
import {
  api,
  errorMessage,
  handleStartError,
  usePollJob,
  type PlaylistLink,
  type SpotifyPlaylist,
  type WipeMode,
  type WipeResult,
  type YtPlaylist,
} from '../api';
import { useYtBlock } from '../rateLimit';import type { Navigate } from '../App';
import { OwnerTag, PlaylistSearch, usePlaylistFilter } from '../components/PlaylistSearch';

/** System / auto-generated playlists the backend refuses to wipe. */
const isProtected = (id: string) => id === 'LM' || id === 'SE' || id.startsWith('RD');

export default function Playlists({ navigate }: { navigate: Navigate }) {
  const ytBlock = useYtBlock();
  const [spotifyPlaylists, setSpotifyPlaylists] = useState<SpotifyPlaylist[]>([]);
  const [ytPlaylists, setYtPlaylists] = useState<YtPlaylist[]>([]);
  const [links, setLinks] = useState<PlaylistLink[]>([]);
  const [selectedSpotify, setSelectedSpotify] = useState<string | null>(null);
  const [selectedYt, setSelectedYt] = useState<string | null>(null);
  const spFilter = usePlaylistFilter(spotifyPlaylists, selectedSpotify);
  const ytFilter = usePlaylistFilter(ytPlaylists, selectedYt);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const [wipeIds, setWipeIds] = useState<Set<string>>(new Set());
  const [wipeMode, setWipeMode] = useState<WipeMode>('delete');
  const [wipeConfirm, setWipeConfirm] = useState('');
  const [wipeJobId, setWipeJobId] = useState<string | null>(null);
  const wipeJob = usePollJob<WipeResult>(wipeJobId);

  const loadAll = async () => {
    setError(null);
    try {
      const [sp, yt, lk] = await Promise.all([api.getSpotifyPlaylists(), api.getYtPlaylists(), api.getLinks()]);
      setSpotifyPlaylists(sp);
      setYtPlaylists(yt);
      setLinks(lk);
    } catch (e) {
      setError(errorMessage(e));
    }
  };

  useEffect(() => {
    loadAll();
  }, []);

  const wipeFinished = wipeJob.done || wipeJob.failed;
  useEffect(() => {
    if (wipeFinished) {
      setWipeIds(new Set());
      setWipeConfirm('');
      loadAll();
    }
  }, [wipeFinished]);

  const wipeSelectable = ytFilter.filtered.filter((p) => !isProtected(p.id));
  const allVisibleSelected = wipeSelectable.length > 0 && wipeSelectable.every((p) => wipeIds.has(p.id));
  const wipeSelected = ytPlaylists.filter((p) => wipeIds.has(p.id));
  const wipeRunning = wipeJob.running;

  const toggleWipe = (id: string) => {
    setWipeIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const toggleAllVisible = () => {
    setWipeIds((prev) => {
      const next = new Set(prev);
      for (const p of wipeSelectable) {
        if (allVisibleSelected) next.delete(p.id);
        else next.add(p.id);
      }
      return next;
    });
  };

  const handleWipe = async () => {
    if (wipeSelected.length === 0 || wipeConfirm !== 'WIPE') return;
    setError(null);
    try {
      const { job_id } = await api.wipeYtPlaylists(
        wipeSelected.map((p) => p.id),
        wipeMode,
        wipeConfirm,
      );
      setWipeJobId(job_id);
    } catch (e) {
      handleStartError(e, 'ytmusic_wipe', setWipeJobId, setError);
    }
  };

  const handleCreateLink = async () => {
    if (!selectedSpotify || !selectedYt) return;
    setBusy(true);
    setError(null);
    try {
      await api.createLink(selectedSpotify, selectedYt);
      setSelectedSpotify(null);
      setSelectedYt(null);
      await loadAll();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  const handleUnlink = async (spotifyPlaylistId: string) => {
    setBusy(true);
    setError(null);
    try {
      await api.deleteLink(spotifyPlaylistId);
      await loadAll();
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div>
      <h1>Playlists</h1>
      {error && <p className="field-error">{error}</p>}

      <div className="two-col">
        <section className="card">
          <h2>Spotify playlists</h2>
          <PlaylistSearch query={spFilter.query} onChange={spFilter.setQuery}
            shown={spFilter.filtered.length} total={spotifyPlaylists.length}
            showOthers={spFilter.showOthers} onShowOthers={spFilter.setShowOthers}
            hiddenCount={spFilter.hiddenCount} />
          <ul className="selectable-list">
            {spFilter.filtered.map((p) => (
              <li key={p.id}>
                <label className="selectable-item">
                  <input
                    type="radio"
                    name="spotify-select"
                    checked={selectedSpotify === p.id}
                    onChange={() => setSelectedSpotify(p.id)}
                  />
                  <span>
                    {p.name} <span className="muted">({p.track_count} tracks)</span>
                    <OwnerTag owned={p.owned} owner={p.owner} />
                  </span>
                </label>
              </li>
            ))}
            {spotifyPlaylists.length === 0 && <li className="muted">No playlists found.</li>}
            {spotifyPlaylists.length > 0 && spFilter.filtered.length === 0 && (
              <li className="muted">No playlists match your filter.</li>
            )}
          </ul>
        </section>

        <section className="card">
          <h2>YouTube Music playlists</h2>
          <PlaylistSearch query={ytFilter.query} onChange={ytFilter.setQuery}
            shown={ytFilter.filtered.length} total={ytPlaylists.length} />
          <ul className="selectable-list">
            {ytFilter.filtered.map((p) => (
              <li key={p.id}>
                <label className="selectable-item">
                  <input
                    type="radio"
                    name="yt-select"
                    checked={selectedYt === p.id}
                    onChange={() => setSelectedYt(p.id)}
                  />
                  <span>
                    {p.name} <span className="muted">({p.track_count} tracks)</span>
                  </span>
                </label>
              </li>
            ))}
            {ytPlaylists.length === 0 && <li className="muted">No playlists found.</li>}
            {ytPlaylists.length > 0 && ytFilter.filtered.length === 0 && (
              <li className="muted">No playlists match your filter.</li>
            )}
          </ul>
        </section>
      </div>

      <div className="action-row">
        <button className="btn btn-primary" disabled={!selectedSpotify || !selectedYt || busy} onClick={handleCreateLink}>
          Link selected playlists
        </button>
      </div>

      <section className="card">
        <h2>Links</h2>
        <table className="data-table">
          <thead>
            <tr>
              <th>Spotify name &harr; YT title</th>
              <th>Track counts</th>
              <th>Last verified</th>
              <th>Unresolved</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {links.map((l) => (
              <tr key={l.spotify_playlist_id}>
                <td>
                  {l.spotify_name} &harr; {l.yt_title}
                </td>
                <td>
                  {l.spotify_track_count} / {l.yt_track_count}
                </td>
                <td>{l.last_verified_at ?? 'never'}</td>
                <td>{l.unresolved_count}</td>
                <td className="actions-cell">
                  <button
                    className="btn btn-small"
                    onClick={() =>
                      navigate('verify', {
                        spotifyPlaylistId: l.spotify_playlist_id,
                        ytPlaylistId: l.yt_playlist_id,
                      })
                    }
                  >
                    Verify now
                  </button>
                  <button className="btn btn-small btn-danger" disabled={busy} onClick={() => handleUnlink(l.spotify_playlist_id)}>
                    Unlink
                  </button>
                </td>
              </tr>
            ))}
            {links.length === 0 && (
              <tr>
                <td colSpan={5} className="muted">
                  No links yet.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </section>

      <section className="card">
        <h2>Wipe YouTube Music playlists</h2>
        <p className="muted">
          Use this to start a migration over. Protected playlists (Liked Music, Episodes for Later, auto-generated
          mixes) cannot be selected. Deleting a playlist also removes its link here. This cannot be undone.
          The list below follows the YouTube Music filter above.
        </p>
        <div className="chip-row">
          <label className="selectable-item">
            <input type="radio" name="wipe-mode" checked={wipeMode === 'delete'}
              disabled={wipeRunning} onChange={() => setWipeMode('delete')} />
            <span>Delete playlists</span>
          </label>
          <label className="selectable-item">
            <input type="radio" name="wipe-mode" checked={wipeMode === 'clear'}
              disabled={wipeRunning} onChange={() => setWipeMode('clear')} />
            <span>Remove all tracks (keep playlists)</span>
          </label>
        </div>
        <label className="selectable-item">
          <input type="checkbox" checked={allVisibleSelected}
            disabled={wipeSelectable.length === 0 || wipeRunning} onChange={toggleAllVisible} />
          <span>Select all visible</span>
        </label>
        <ul className="selectable-list">
          {ytFilter.filtered.map((p) => (
            <li key={p.id}>
              <label className="selectable-item">
                <input type="checkbox" checked={wipeIds.has(p.id)}
                  disabled={isProtected(p.id) || wipeRunning} onChange={() => toggleWipe(p.id)} />
                <span>
                  {p.name} <span className="muted">({p.track_count} tracks{isProtected(p.id) ? ', protected' : ''})</span>
                </span>
              </label>
            </li>
          ))}
          {ytFilter.filtered.length === 0 && <li className="muted">No playlists to show.</li>}
        </ul>

        {wipeSelected.length > 0 && (
          <div>
            <p>
              <strong>
                {wipeMode === 'delete'
                  ? `Permanently delete ${wipeSelected.length} playlist(s):`
                  : `Remove all tracks from ${wipeSelected.length} playlist(s):`}
              </strong>
            </p>
            <ul>
              {wipeSelected.map((p) => (
                <li key={p.id}>
                  {p.name} <span className="muted">({p.track_count} tracks)</span>
                </li>
              ))}
            </ul>
            <label>
              Type <code>WIPE</code> to confirm{' '}
              <input type="text" value={wipeConfirm} disabled={wipeRunning} autoComplete="off"
                onChange={(e) => setWipeConfirm(e.target.value)} />
            </label>{' '}
            <button className="btn btn-danger" disabled={wipeConfirm !== 'WIPE' || wipeRunning || ytBlock.active} title={ytBlock.tooltip} onClick={handleWipe}>
              {wipeMode === 'delete' ? 'Delete playlists' : 'Remove all tracks'}
            </button>
          </div>
        )}

        {wipeRunning && (() => {
          const done = wipeJob.job?.progress?.done ?? 0;
          const total = wipeJob.job?.progress?.total ?? 0;
          const pct = total > 0 ? Math.round((done / total) * 100) : 0;
          return (
            <div className="progress-wrap">
              <div className="progress-bar">
                <div className="progress-bar-fill" style={{ width: `${pct}%` }} />
              </div>
              <div className="progress-label">
                {done}/{total} {wipeJob.job?.progress?.message}
              </div>
            </div>
          );
        })()}

        {wipeJob.failed && <p className="field-error">{wipeJob.job?.error ?? wipeJob.error ?? 'Wipe failed'}</p>}
        {wipeJob.done && wipeJob.job?.result && (
          <div>
            <h3>Results</h3>
            <ul>
              {wipeJob.job.result.done.map((d) => (
                <li key={d.id}>
                  {d.title}: {d.mode === 'delete' ? 'deleted' : `cleared (${d.removed ?? 0} tracks removed)`}
                </li>
              ))}
              {wipeJob.job.result.failed.map((f) => (
                <li key={f.id} className="field-error">
                  {f.title}: {f.error}
                </li>
              ))}
            </ul>
          </div>
        )}
      </section>
    </div>
  );
}
