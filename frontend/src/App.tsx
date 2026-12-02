import { useCallback, useEffect, useState } from 'react';
import Sidebar from './components/Sidebar';
import Header from './components/Header';
import Banner from './components/Banner';
import RateLimitBanner from './components/RateLimitBanner';
import { setRateLimitedUntil, setYtBlockedUntil } from './rateLimit';
import { api, errorMessage, type StatusResponse } from './api';
import Connections from './pages/Connections';
import Playlists from './pages/Playlists';
import Import from './pages/Import';
import Verify from './pages/Verify';
import Correct from './pages/Correct';
import History from './pages/History';
import Settings from './pages/Settings';
import ErrorBoundary from './components/ErrorBoundary';
import { confirmLeave } from './navGuard';
import { ToastHost } from './components/Toast';

export type PageKey = 'connections' | 'playlists' | 'import' | 'verify' | 'correct' | 'history' | 'settings';

/** Loose bag of prefill params passed between pages via navigate(). */
export interface NavParams {
  spotifyPlaylistId?: string;
  ytPlaylistId?: string;
  runId?: string;
  [key: string]: string | undefined;
}

export type Navigate = (page: PageKey, params?: NavParams) => void;

export default function App() {
  const [page, setPage] = useState<PageKey>('connections');
  const [navParams, setNavParams] = useState<NavParams>({});
  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [backendError, setBackendError] = useState<string | null>(null);

  const refreshStatus = useCallback(async () => {
    try {
      const s = await api.getStatus();
      setStatus(s);
      setRateLimitedUntil(s.spotify.rate_limited_until);
      setYtBlockedUntil(s.ytmusic.blocked_until);
      setBackendError(null);
    } catch (e) {
      setBackendError(errorMessage(e));
    }
  }, []);

  useEffect(() => {
    refreshStatus();
    const onFocus = () => refreshStatus();
    window.addEventListener('focus', onFocus);
    return () => window.removeEventListener('focus', onFocus);
  }, [refreshStatus]);

  const navigate: Navigate = (nextPage, params = {}) => {
    if (!confirmLeave()) return;
    setNavParams(params);
    setPage(nextPage);
  };

  return (
    <div className="app-shell">
      <Sidebar current={page} onNavigate={(p) => navigate(p)} />
      <div className="app-main">
        <Header
          status={status}
          onNavigate={(p) => navigate(p)}
          onChecked={(service, block) => {
            setStatus((prev) => (prev ? { ...prev, [service]: block } : prev));
            if (service === 'spotify') setRateLimitedUntil((block as StatusResponse['spotify']).rate_limited_until);
            else setYtBlockedUntil((block as StatusResponse['ytmusic']).blocked_until);
          }}
        />
        {backendError && <Banner message={backendError} />}
        <RateLimitBanner />
        <div className="page-content">
          <ErrorBoundary key={page}>
          {page === 'connections' && <Connections status={status} onStatusChange={refreshStatus} />}
          {page === 'playlists' && <Playlists navigate={navigate} />}
          {page === 'import' && <Import navParams={navParams} navigate={navigate} />}
          {page === 'verify' && <Verify navParams={navParams} navigate={navigate} />}
          {page === 'correct' && <Correct navParams={navParams} />}
          {page === 'history' && <History />}
          {page === 'settings' && <Settings />}
          </ErrorBoundary>
        </div>
      </div>
      <ToastHost />
    </div>
  );
}
