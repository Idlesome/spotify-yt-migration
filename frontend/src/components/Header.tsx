import { useEffect, useRef, useState } from 'react';
import { api, errorMessage, type Health, type ServiceHealth, type SpotifyStatus, type StatusResponse, type YtMusicStatus } from '../api';
import type { PageKey } from '../App';
import { formatClock, formatDuration, setYtBlockedUntil, useRateLimit, useYtBlock } from '../rateLimit';

type Service = 'spotify' | 'ytmusic';

function dotClass(h: Health): string {
  switch (h) {
    case 'ok': return 'status-dot-ok';
    case 'unknown': return 'status-dot-unknown';
    case 'blocked':
    case 'rate_limited': return 'status-dot-warn';
    case 'auth_error':
    case 'error': return 'status-dot-bad';
    default: return 'status-dot-off';
  }
}

function labelClass(h: Health): string {
  if (h === 'blocked' || h === 'rate_limited') return 'status-label-warn';
  if (h === 'auth_error' || h === 'error') return 'status-label-bad';
  return '';
}

function shortLabel(service: Service, h: Health, until: Date | null): string | null {
  switch (h) {
    case 'blocked': return until ? `blocked until ${formatClock(until)}` : 'blocked';
    case 'rate_limited': return until ? `rate-limited (${formatDuration(until.getTime() - Date.now())})` : 'rate-limited';
    case 'auth_error': return 'reconnect needed';
    case 'error': return 'not responding';
    default: return null;
  }
}

function ago(iso: string | null | undefined): string {
  return iso ? formatClock(new Date(iso)) : 'never';
}

function ServiceItem({ service, name, connected, block, health, until, onNavigate, onChecked }: {
  service: Service;
  name: string;
  connected: boolean;
  block: ServiceHealth | undefined;
  health: Health;
  until: Date | null;
  onNavigate: (p: PageKey) => void;
  onChecked: (service: Service, block: SpotifyStatus | YtMusicStatus) => void;
}) {
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const ref = useRef<HTMLSpanElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDoc = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false);
    document.addEventListener('mousedown', onDoc);
    document.addEventListener('keydown', onKey);
    return () => {
      document.removeEventListener('mousedown', onDoc);
      document.removeEventListener('keydown', onKey);
    };
  }, [open]);

  async function check() {
    setBusy(true);
    setErr(null);
    try {
      onChecked(service, service === 'ytmusic' ? await api.checkYtMusic() : await api.checkSpotify());
    } catch (e) {
      setErr(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  async function clearBlock() {
    setBusy(true);
    try {
      await api.clearYtBlock();
      setYtBlockedUntil(null);
    } catch (e) {
      setErr(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const label = shortLabel(service, health, until);
  const message = health === 'blocked' || health === 'rate_limited'
    ? (service === 'ytmusic' ? (block as YtMusicStatus | undefined)?.block_message
      : (block as SpotifyStatus | undefined)?.rate_limit_message) ?? block?.health_message
    : block?.health_message;
  const lastErr = block?.last_error;

  return (
    <span className="status-item status-item-wrap" ref={ref}>
      <button type="button" className="status-btn" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        <span className={`status-dot ${dotClass(health)}`} />
        <span>{name}</span>
        {label && <span className={labelClass(health)}>&middot; {label}</span>}
      </button>
      {open && (
        <div className="status-popover" role="dialog">
          <div>{message ?? 'Status unknown.'}</div>
          <div className="muted">Last success: {ago(block?.last_ok_at)}</div>
          {lastErr && (
            <div className="muted">
              Last error ({ago(lastErr.at)}): {lastErr.message}
            </div>
          )}
          {err && <div className={labelClass('error')}>{err}</div>}
          <div className="status-popover-actions">
            {connected && (
              <button className="btn btn-small" disabled={busy} onClick={check}>
                {busy ? 'Checking…' : 'Check now'}
              </button>
            )}
            {service === 'ytmusic' && health === 'blocked' && (
              <button className="btn btn-small" disabled={busy} onClick={clearBlock}>
                I&rsquo;ve completed the check &mdash; retry now
              </button>
            )}
            {(health === 'auth_error' || health === 'disconnected') && (
              <button className="btn btn-small btn-ghost" onClick={() => { setOpen(false); onNavigate('connections'); }}>
                Go to Connections
              </button>
            )}
          </div>
        </div>
      )}
    </span>
  );
}

/** Poll result combined with the live block store, so a block/limit seen by any
 *  API call shows at once instead of at the next poll. */
function effective(block: ServiceHealth | undefined, connected: boolean, activeUntil: Date | null,
                   active: boolean, blockedValue: Health): Health {
  if (!connected) return 'disconnected';
  if (active && activeUntil) return blockedValue;
  const h = block?.health;
  if (!h) return 'unknown';
  // The poll says blocked but the store already cleared it (retry now / expired).
  if (h === 'blocked' || h === 'rate_limited') return 'unknown';
  return h;
}

export default function Header({ status, onNavigate, onChecked }: {
  status: StatusResponse | null;
  onNavigate: (p: PageKey) => void;
  onChecked: (service: Service, block: SpotifyStatus | YtMusicStatus) => void;
}) {
  const sp = useRateLimit();
  const yt = useYtBlock();
  const [, setTick] = useState(0);
  useEffect(() => {
    const t = setInterval(() => setTick((n) => n + 1), 60_000);
    return () => clearInterval(t);
  }, []);
  const spConnected = !!status?.spotify.connected;
  const ytConnected = !!status?.ytmusic.connected;
  const spHealth = effective(status?.spotify, spConnected, sp.until, sp.active, 'rate_limited');
  const ytHealth = effective(status?.ytmusic, ytConnected, yt.until, yt.active, 'blocked');
  return (
    <header className="app-header">
      <div className="app-title">spotify&nbsp;&rarr;&nbsp;ytmusic</div>
      <div className="status-row">
        <ServiceItem service="spotify" name="Spotify" connected={spConnected} block={status?.spotify}
          health={spHealth} until={sp.until} onNavigate={onNavigate} onChecked={onChecked} />
        <ServiceItem service="ytmusic" name="YouTube Music" connected={ytConnected} block={status?.ytmusic}
          health={ytHealth} until={yt.until} onNavigate={onNavigate} onChecked={onChecked} />
      </div>
    </header>
  );
}
