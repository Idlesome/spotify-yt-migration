import { useEffect, useState } from 'react';
import { api, errorMessage, type Settings as SettingsShape } from '../api';

export default function Settings() {
  const [settings, setSettings] = useState<SettingsShape | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api
      .getSettings()
      .then(setSettings)
      .catch((e) => setError(errorMessage(e)));
  }, []);

  const handleSave = async () => {
    if (!settings) return;
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      const updated = await api.putSettings(settings);
      setSettings(updated);
      setSaved(true);
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div>
      <h1>Settings</h1>
      {error && <p className="field-error">{error}</p>}
      {!settings ? (
        <p className="muted">Loading…</p>
      ) : (
        <section className="card">
          <label className="field">
            <span>Duration tolerance (ms)</span>
            <input
              type="number"
              value={settings.duration_tolerance_ms}
              onChange={(e) =>
                setSettings({ ...settings, duration_tolerance_ms: Number(e.target.value) })
              }
            />
          </label>
          <label className="field">
            <span>Search result limit</span>
            <input
              type="number"
              value={settings.search_limit}
              onChange={(e) => setSettings({ ...settings, search_limit: Number(e.target.value) })}
            />
          </label>
          <div className="action-row">
            <button className="btn btn-primary" disabled={busy} onClick={handleSave}>
              Save
            </button>
            {saved && <span className="muted"> Saved.</span>}
          </div>
        </section>
      )}
    </div>
  );
}
