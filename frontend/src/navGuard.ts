// Guards against accidentally leaving a page while an import job is running.
// Components register a reason via useNavigationGuard(active, reason); in-app
// navigation calls confirmLeave(), and the browser's beforeunload prompt covers
// reloads / closing the tab.
import { useEffect } from 'react';

const active = new Map<symbol, string>();

function onBeforeUnload(e: BeforeUnloadEvent) {
  if (active.size === 0) return;
  e.preventDefault();
  e.returnValue = '';
}

/** True if nothing is guarding, or the user confirmed leaving anyway. */
export function confirmLeave(): boolean {
  if (active.size === 0) return true;
  const reasons = [...new Set(active.values())].join('\n');
  return window.confirm(`${reasons}\n\nLeaving this page will stop showing its progress. Leave anyway?`);
}

export function useNavigationGuard(when: boolean, reason: string) {
  useEffect(() => {
    if (!when) return;
    const key = Symbol();
    active.set(key, reason);
    if (active.size === 1) window.addEventListener('beforeunload', onBeforeUnload);
    return () => {
      active.delete(key);
      if (active.size === 0) window.removeEventListener('beforeunload', onBeforeUnload);
    };
  }, [when, reason]);
}
