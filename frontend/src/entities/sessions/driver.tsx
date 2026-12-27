import { Tag } from 'antd';
import type { Session } from './model';

/** The session's driver as a small tag, only for one other than Claude (sdk-only DR4). */
export function DriverTag({ session }: { session: Pick<Session, 'driver'> }) {
  if (!session.driver || session.driver === 'claude') return null;
  return <Tag color="geekblue">{session.driver}</Tag>;
}

/** Compact 14x14 driver glyph with accessible title, tuned for light and dark themes. */
export function DriverIcon({ driver }: { driver: string | null | undefined }) {
  const key = driver?.trim().toLowerCase();
  if (!key) return null;

  if (key === 'claude') {
    return (
      <span
        className="flotilla-driver-icon flotilla-driver-icon--claude"
        title="Claude"
        aria-label="Claude"
      >
        <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <path
            d="M8 1.5V14.5M1.5 8H14.5M3.4 3.4L12.6 12.6M12.6 3.4L3.4 12.6"
            stroke="currentColor"
            strokeWidth="1.75"
            strokeLinecap="round"
          />
        </svg>
      </span>
    );
  }

  if (key === 'antigravity' || key === 'agy') {
    return (
      <span
        className="flotilla-driver-icon flotilla-driver-icon--agy"
        title="Antigravity"
        aria-label="Antigravity"
      >
        <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <circle cx="8" cy="8" r="2.6" fill="currentColor" />
          <ellipse
            cx="8"
            cy="8"
            rx="6.2"
            ry="2.6"
            transform="rotate(-28 8 8)"
            stroke="currentColor"
            strokeWidth="1.4"
          />
        </svg>
      </span>
    );
  }

  if (key === 'codex') {
    return (
      <span
        className="flotilla-driver-icon flotilla-driver-icon--codex"
        title="Codex"
        aria-label="Codex"
      >
        <svg width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true">
          <rect
            x="1.5"
            y="2.5"
            width="13"
            height="11"
            rx="2"
            stroke="currentColor"
            strokeWidth="1.4"
          />
          <path
            d="M4.5 6.2L6.8 8L4.5 9.8M8.2 9.8H11.5"
            stroke="currentColor"
            strokeWidth="1.4"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </span>
    );
  }

  return (
    <span
      className="flotilla-driver-icon flotilla-driver-icon--fallback"
      title={driver ?? undefined}
      aria-label={driver ?? undefined}
    >
      {key.slice(0, 1).toUpperCase()}
    </span>
  );
}
