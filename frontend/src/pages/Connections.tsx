import { useState } from 'react';
import { api, errorMessage, type StatusResponse } from '../api';

export default function Connections({
  status,
  onStatusChange,
}: {
  status: StatusResponse | null;
  onStatusChange: () => void;
}) {
  const [spotifyError, setSpotifyError] = useState<string | null>(null);
  const [spotifyBusy, setSpotifyBusy] = useState(false);

  const [headersRaw, setHeadersRaw] = useState('');
  const [ytError, setYtError] = useState<string | null>(null);
  const [ytBusy, setYtBusy] = useState(false);

  const handleSpotifyConnect = async () => {
    setSpotifyError(null);
    setSpotifyBusy(true);
    try {
      const { auth_url } = await api.spotifyLogin();
      window.open(auth_url, '_blank', 'noopener');
    } catch (e) {
      setSpotifyError(errorMessage(e));
    } finally {
      setSpotifyBusy(false);
    }
  };

  const handleSpotifyDisconnect = async () => {
    setSpotifyError(null);
    setSpotifyBusy(true);
    try {
      await api.spotifyDisconnect();
      onStatusChange();
    } catch (e) {
      setSpotifyError(errorMessage(e));
    } finally {
      setSpotifyBusy(false);
    }
  };

  const handleYtSetup = async () => {
    setYtError(null);
    setYtBusy(true);
    try {
      await api.ytmusicSetup(headersRaw);
      setHeadersRaw('');
      onStatusChange();
    } catch (e) {
      setYtError(errorMessage(e));
    } finally {
      setYtBusy(false);
    }
  };

  const handleYtFirefox = async () => {
    setYtError(null);
    setYtBusy(true);
    try {
      await api.ytmusicFirefox();
      onStatusChange();
    } catch (e) {
      setYtError(errorMessage(e));
    } finally {
      setYtBusy(false);
    }
  };

  const handleYtDisconnect = async () => {
    setYtError(null);
    setYtBusy(true);
    try {
      await api.ytmusicDisconnect();
      onStatusChange();
    } catch (e) {
      setYtError(errorMessage(e));
    } finally {
      setYtBusy(false);
    }
  };

  const spotifyConfigured = !!status?.spotify.client_id_configured;
  const spotifyConnected = !!status?.spotify.connected;
  const ytConnected = !!status?.ytmusic.connected;

  return (
    <div>
      <h1>Connections</h1>
      <p className="security-note">
        Credentials stay in the local <code>data/</code> directory on this machine and are never
        displayed here or sent anywhere else. Tokens and headers never appear in this UI once saved.
      </p>

      <div className="card-grid">
        <section className="card">
          <h2>Spotify</h2>
          {!spotifyConfigured && (
            <div className="notice">
              <p>
                No Spotify client configured. Set the <code>SPOTIFY_CLIENT_ID</code>
                environment variable for the backend process, then restart it and reload this
                page. No client secret is needed: the app uses the PKCE flow.
              </p>
            </div>
          )}

          {spotifyConnected ? (
            <>
              <p>
                Connected as <strong>{status?.spotify.user?.display_name ?? status?.spotify.user?.id}</strong>
              </p>
              <button className="btn btn-danger" disabled={spotifyBusy} onClick={handleSpotifyDisconnect}>
                Disconnect
              </button>
            </>
          ) : (
            <button className="btn btn-primary" disabled={spotifyBusy || !spotifyConfigured} onClick={handleSpotifyConnect}>
              Connect
            </button>
          )}
          {spotifyError && <p className="field-error">{spotifyError}</p>}
        </section>

        <section className="card">
          <h2>YouTube Music</h2>
          {ytConnected && (
            <p>
              Connected
              {status?.ytmusic.auth_source === 'firefox' && ' via Firefox'}
              {status?.ytmusic.auth_source === 'headers' && ' via pasted headers'}.
            </p>
          )}
          <p>Uses your signed-in Firefox session; stays fresh automatically.</p>
          <button className="btn btn-primary" disabled={ytBusy} onClick={handleYtFirefox}>
            {ytConnected ? 'Refresh from Firefox' : 'Connect from Firefox'}
          </button>
          {ytConnected && (
            <button className="btn btn-danger" disabled={ytBusy} onClick={handleYtDisconnect}>
              Disconnect
            </button>
          )}
          {ytError && <p className="field-error">{ytError}</p>}
          <details>
            <summary>Paste headers manually</summary>
            <p>
              Paste the raw request headers copied from a browser request to music.youtube.com
              (see ytmusicapi&apos;s &quot;headers_raw&quot; setup).
            </p>
            <textarea
              className="headers-textarea"
              rows={8}
              value={headersRaw}
              onChange={(e) => setHeadersRaw(e.target.value)}
              placeholder="Cookie: ...&#10;User-Agent: ...&#10;..."
            />
            <button className="btn" disabled={ytBusy || !headersRaw.trim()} onClick={handleYtSetup}>
              Save
            </button>
          </details>
        </section>
      </div>
    </div>
  );
}
