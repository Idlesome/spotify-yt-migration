import { useEffect, useState } from 'react';

export interface ToastOptions {
  message: string;
  kind?: 'success' | 'error' | 'info';
  action?: { label: string; onClick: () => void };
  durationMs?: number;
}

interface ToastItem extends ToastOptions {
  id: number;
}

let items: ToastItem[] = [];
let nextId = 1;
const listeners = new Set<() => void>();
const emit = () => listeners.forEach((l) => l());

export function dismissToast(id: number) {
  items = items.filter((t) => t.id !== id);
  emit();
}

/** Show a toast; returns its id. Auto-dismisses after durationMs (default 8s). */
export function toast(opts: ToastOptions): number {
  const id = nextId++;
  items = [...items, { ...opts, id }];
  emit();
  const ms = opts.durationMs ?? 8000;
  if (ms > 0) setTimeout(() => dismissToast(id), ms);
  return id;
}

/** Smooth-scroll to an element by id and pulse it briefly. */
export function scrollToAndHighlight(elementId: string) {
  const el = document.getElementById(elementId);
  if (!el) return;
  el.scrollIntoView({ behavior: 'smooth', block: 'center' });
  el.classList.remove('pulse-highlight');
  void el.offsetWidth; // restart the animation if already applied
  el.classList.add('pulse-highlight');
  setTimeout(() => el.classList.remove('pulse-highlight'), 2000);
}

export function ToastHost() {
  const [, force] = useState(0);
  useEffect(() => {
    const l = () => force((n) => n + 1);
    listeners.add(l);
    return () => {
      listeners.delete(l);
    };
  }, []);
  if (items.length === 0) return null;
  return (
    <div className="toast-host" role="status" aria-live="polite">
      {items.map((t) => (
        <div key={t.id} className={`toast toast-${t.kind ?? 'info'}`}>
          <span className="toast-message">{t.message}</span>
          {t.action && (
            <button
              type="button"
              className="btn btn-small toast-action"
              onClick={() => {
                t.action!.onClick();
                dismissToast(t.id);
              }}>
              {t.action.label}
            </button>
          )}
          <button type="button" className="toast-close" aria-label="Dismiss" onClick={() => dismissToast(t.id)}>
            ×
          </button>
        </div>
      ))}
    </div>
  );
}
