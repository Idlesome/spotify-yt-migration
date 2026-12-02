import type { PageKey } from '../App';

const ITEMS: { key: PageKey; label: string }[] = [
  { key: 'connections', label: 'Connections' },
  { key: 'playlists', label: 'Playlists' },
  { key: 'import', label: 'Import' },
  { key: 'verify', label: 'Verify' },
  { key: 'correct', label: 'Correct' },
  { key: 'history', label: 'History' },
  { key: 'settings', label: 'Settings' },
];

export default function Sidebar({
  current,
  onNavigate,
}: {
  current: PageKey;
  onNavigate: (page: PageKey) => void;
}) {
  return (
    <nav className="sidebar">
      <div className="sidebar-brand">migrate.local</div>
      <ul className="sidebar-list">
        {ITEMS.map((item) => (
          <li key={item.key}>
            <button
              className={`sidebar-link ${current === item.key ? 'sidebar-link-active' : ''}`}
              onClick={() => onNavigate(item.key)}
            >
              {item.label}
            </button>
          </li>
        ))}
      </ul>
    </nav>
  );
}
