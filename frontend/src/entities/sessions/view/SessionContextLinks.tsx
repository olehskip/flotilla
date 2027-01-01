import { Badge, Flex } from 'antd';
import { sessionGet } from '../../../api/client';
import type { components } from '../../../api/schema';
import { Link } from '../../../app/router';
import { HoverTooltip } from '../../../ui/HoverTooltip';
import { reviewArtifactPath } from '../reviewArtifactPath';
import { useSessionResource } from '../useSessionResource';
import type { SessionLayout } from './SessionLayout';

const fetchContext = sessionGet<components['schemas']['SessionContextLinks']>('context-links');
const dots = {
  passing: 'success',
  running: 'processing',
  failed: 'error',
  canceled: 'default',
  pending: 'warning',
} as const;

function reviewLink(review: components['schemas']['ContextReview']) {
  const { url, title, target, status, provider, number } = review;
  try {
    const href = new URL(url);
    if (!['http:', 'https:'].includes(href.protocol) || href.username || href.password) return null;
  } catch {
    return null;
  }
  const label = (provider === 'gitlab' ? '!' : '#') + number;
  const hint = `${title} → ${target} · CI ${status}`;
  return (
    <HoverTooltip title={hint}>
      <a href={url} target="_blank" rel="noopener noreferrer" aria-label={`${label} ${hint}`}>
        <Badge status={dots[status]} /> {label}
      </a>
    </HoverTooltip>
  );
}

export function SessionContextLinks({
  name,
  active,
  specsPath,
}: Pick<SessionLayout, 'name' | 'active' | 'specsPath'>) {
  const { resource } = useSessionResource((signal) => fetchContext(name, signal), {
    intervalMs: 20_000,
    enabled: active,
    scope: name,
    timeoutMs: 12_000,
  });
  if (!resource.data) return null;
  const { ahead, behind, review, specs } = resource.data;
  const sync = [ahead && `↑${ahead}`, behind && `↓${behind}`].filter(Boolean).join(' ');
  const link = review && reviewLink(review);
  if (!sync && !link && !specs.length) return null;
  return (
    <Flex className="flotilla-session-context" align="center" gap={4}>
      {sync && (
        <span className="pk-mono pk-text-secondary" title="Commits ahead and behind upstream">
          {sync}
        </span>
      )}
      {link}
      {specs.slice(0, 2).map((path) => (
        <Link
          key={path}
          to={reviewArtifactPath(specsPath, 'path', path)}
          className="pk-truncate"
          title={path}
        >
          {path.slice('specs/'.length)}
        </Link>
      ))}
      {specs.length > 2 && (
        <Link to={specsPath} title="All specs">
          +{specs.length - 2}
        </Link>
      )}
    </Flex>
  );
}
