import { useCallback, useMemo, useState } from 'react';

interface Named {
  id: string;
  name: string;
  /** false = created by someone else; undefined/true = treated as mine. */
  owned?: boolean;
}

const SHOW_OTHERS_KEY = 'showPlaylistsByOthers';

function readShowOthers(): boolean {
  try {
    return localStorage.getItem(SHOW_OTHERS_KEY) === '1';
  } catch {
    return false;
  }
}

/** Per-browser "Show playlists by others" toggle (default off), shared by all pages via one localStorage key. */
export function useShowOthers(): [boolean, (v: boolean) => void] {
  const [show, setShow] = useState<boolean>(readShowOthers);
  const set = useCallback((v: boolean) => {
    setShow(v);
    try {
      localStorage.setItem(SHOW_OTHERS_KEY, v ? '1' : '0');
    } catch {
      /* storage unavailable; keep in-memory only */
    }
  }, []);
  return [show, set];
}

/** Case-insensitive; every space-separated word must appear in the name. */
export function filterPlaylists<T extends Named>(items: T[], query: string, keepId?: string | null): T[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  if (words.length === 0) return items;
  return items.filter((p) => {
    if (keepId && p.id === keepId) return true;
    const name = p.name.toLowerCase();
    return words.every((w) => name.includes(w));
  });
}

/**
 * Text filter state for a playlist picker. The currently selected playlist
 * always stays in the result so a <select> never goes blank while typing.
 */
export function usePlaylistFilter<T extends Named>(items: T[], selectedId?: string | null) {
  const [query, setQuery] = useState('');
  const [showOthers, setShowOthers] = useShowOthers();
  // A selected playlist stays visible even if it is by someone else.
  const visible = useMemo(
    () => (showOthers ? items : items.filter((p) => p.owned !== false || p.id === selectedId)),
    [items, showOthers, selectedId],
  );
  const hiddenCount = items.length - visible.length;
  const filtered = useMemo(() => filterPlaylists(visible, query, selectedId), [visible, query, selectedId]);
  return { query, setQuery, filtered, showOthers, setShowOthers, hiddenCount };
}

interface Props {
  query: string;
  onChange: (q: string) => void;
  shown: number;
  total: number;
  placeholder?: string;
  showOthers?: boolean;
  onShowOthers?: (v: boolean) => void;
  hiddenCount?: number;
}

export function PlaylistSearch({ query, onChange, shown, total, placeholder = 'Filter playlists…',
  showOthers, onShowOthers, hiddenCount = 0 }: Props) {
  return (
    <div className="playlist-search">
      <input
        type="search"
        value={query}
        placeholder={placeholder}
        aria-label={placeholder}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Escape') onChange('');
        }}
      />
      {query.trim() !== '' && (
        <span className="muted playlist-search-count">
          {shown} of {total}
        </span>
      )}
      {onShowOthers && (
        <label className="muted">
          <input type="checkbox" checked={!!showOthers} onChange={(e) => onShowOthers(e.target.checked)} /> Show
          playlists by others
        </label>
      )}
      {!showOthers && hiddenCount > 0 && (
        <span className="muted">
          {hiddenCount} playlist{hiddenCount === 1 ? '' : 's'} by others hidden
        </span>
      )}
    </div>
  );
}

/** Small "by <owner>" tag for playlists created by someone else. */
export function OwnerTag({ owned, owner }: { owned?: boolean; owner?: string | null }) {
  if (owned !== false) return null;
  return <span className="muted"> by {owner ?? 'someone else'}</span>;
}
