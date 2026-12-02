import { useEffect, useState } from 'react';
import { api } from '../api';
import { rateLimitText, setYtBlockedUntil, useRateLimit, useYtBlock } from '../rateLimit';

export default function RateLimitBanner() {
  const spotify = useRateLimit();
  const yt = useYtBlock();
  const [, setTick] = useState(0);
  const [clearing, setClearing] = useState(false);
  const any = spotify.active || yt.active;
  useEffect(() => {
    if (!any) return;
    const t = setInterval(() => setTick((n) => n + 1), 60_000);
    return () => clearInterval(t);
  }, [any]);

  async function clearBlock() {
    setClearing(true);
    try {
      await api.clearYtBlock();
      setYtBlockedUntil(null);
    } catch {
      // keep the banner; the user can try again
    } finally {
      setClearing(false);
    }
  }

  if (!any) return null;
  return (
    <>
      {spotify.active && spotify.until && (
        <div className="banner banner-warning" role="status">
          <strong>Spotify is rate-limiting this app &mdash; {rateLimitText(spotify.until)}.</strong>{' '}
          Spotify limits how many requests an app can make; making requests before then can extend the wait.
          Already imported playlists are safe.
        </div>
      )}
      {yt.active && yt.until && (
        <div className="banner banner-warning" role="status">
          <strong>YouTube Music is temporarily blocking requests &mdash; {rateLimitText(yt.until)}.</strong>{' '}
          Google's &ldquo;unusual traffic&rdquo; check usually follows many changes in a short time. Opening
          music.youtube.com in your browser and completing any check it shows can lift it sooner. Playlists
          already created are safe; interrupted ones can be finished with Continue import.{' '}
          <button className="btn btn-small" disabled={clearing} onClick={clearBlock}>
            I&rsquo;ve completed the check &mdash; retry now
          </button>
        </div>
      )}
    </>
  );
}
