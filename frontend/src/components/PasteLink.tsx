import { useState } from 'react';
import { errorMessage } from '../api';

/** Paste a YouTube / YouTube Music link to use as a candidate. */
export default function PasteLink({ onSubmit }: { onSubmit: (url: string) => Promise<void> }) {
  const [url, setUrl] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const submit = async () => {
    const v = url.trim();
    if (!v || busy) return;
    setBusy(true);
    setError(null);
    try {
      await onSubmit(v);
      setUrl('');
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="paste-link">
      <div className="action-row">
        <input
          type="text"
          value={url}
          placeholder="Paste a YouTube Music or YouTube link"
          disabled={busy}
          onChange={(e) => setUrl(e.target.value)}
          onKeyDown={(e) => {
            e.stopPropagation();
            if (e.key === 'Enter') {
              e.preventDefault();
              void submit();
            }
          }}
          style={{ flex: 1, minWidth: 0 }}
        />
        <button type="button" className="btn btn-small" disabled={busy || !url.trim()} onClick={() => void submit()}>
          {busy ? 'Checking…' : 'Use link'}
        </button>
      </div>
      {error && <p className="field-error">{error}</p>}
    </div>
  );
}
