import { useEffect, useState } from 'react';
import { api, errorMessage, type HistoryResponse } from '../api';

function prettyDetail(detail: unknown): string {
  if (typeof detail === 'string') return detail;
  try {
    return JSON.stringify(detail, null, 2);
  } catch {
    return String(detail);
  }
}

export default function History() {
  const [history, setHistory] = useState<HistoryResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api
      .getHistory()
      .then(setHistory)
      .catch((e) => setError(errorMessage(e)));
  }, []);

  return (
    <div>
      <h1>History</h1>
      {error && <p className="field-error">{error}</p>}

      <section className="card">
        <h2>Operations</h2>
        <table className="data-table">
          <thead>
            <tr>
              <th>Time</th>
              <th>Operation</th>
              <th>Detail</th>
            </tr>
          </thead>
          <tbody>
            {(history?.operations ?? []).map((op, i) => (
              <tr key={i}>
                <td>{op.ts ?? op.timestamp ?? '—'}</td>
                <td>{op.operation}</td>
                <td>
                  <pre className="pretty-json">{prettyDetail(op.detail)}</pre>
                </td>
              </tr>
            ))}
            {(!history || history.operations.length === 0) && (
              <tr>
                <td colSpan={3} className="muted">
                  No operations recorded yet.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </section>

      <section className="card">
        <h2>Corrections</h2>
        <table className="data-table">
          <thead>
            <tr>
              <th>Status</th>
              <th>Old video id</th>
              <th>New video id</th>
              <th>Time</th>
              <th>Error</th>
            </tr>
          </thead>
          <tbody>
            {(history?.corrections ?? []).map((c, i) => (
              <tr key={i}>
                <td>{c.status}</td>
                <td>{c.old_video_id ?? '—'}</td>
                <td>{c.new_video_id ?? '—'}</td>
                <td>{c.created_at ?? c.timestamp ?? '—'}</td>
                <td>{c.error ?? '—'}</td>
              </tr>
            ))}
            {(!history || history.corrections.length === 0) && (
              <tr>
                <td colSpan={5} className="muted">
                  No corrections recorded yet.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </section>
    </div>
  );
}
