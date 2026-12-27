import { createContext } from 'react';
import type { LightboxImage } from '../entities/sessions/ChatImages';

export type ChatImageTarget =
  | { kind: 'local'; displayPath: string; apiUrl: string }
  | { kind: 'external'; url: string }
  | { kind: 'blocked'; displayPath: string };

const SCHEME_RE = /^[a-zA-Z][a-zA-Z0-9+.-]*:/;
// eslint-disable-next-line no-control-regex
const CONTROL_RE = /[\u0000-\u001f\u007f]/;

function localTarget(displayPath: string, sessionName: string): ChatImageTarget {
  const apiUrl = `/api/sessions/${encodeURIComponent(sessionName)}/image?path=${encodeURIComponent(displayPath)}`;
  return { kind: 'local', displayPath, apiUrl };
}

/**
 * Classify a Markdown image `src` inside a session chat: local paths route through the session's
 * image endpoint, `http:` / `https:` URLs stay external, and unsafe or unknown schemes are blocked.
 */
export function classifyChatImageSrc(rawSrc: string, sessionName: string): ChatImageTarget {
  const trimmed = rawSrc.trim();
  if (!trimmed || CONTROL_RE.test(trimmed)) {
    return { kind: 'blocked', displayPath: rawSrc };
  }
  if (/^https?:\/\//i.test(trimmed)) {
    return { kind: 'external', url: trimmed };
  }
  if (/^file:\/\//i.test(trimmed)) {
    try {
      const parsed = new URL(trimmed);
      if (parsed.host && parsed.host.toLowerCase() !== 'localhost') {
        return { kind: 'blocked', displayPath: rawSrc };
      }
      const displayPath = decodeURIComponent(parsed.pathname);
      if (!displayPath || CONTROL_RE.test(displayPath)) {
        return { kind: 'blocked', displayPath: rawSrc };
      }
      return localTarget(displayPath, sessionName);
    } catch {
      return { kind: 'blocked', displayPath: rawSrc };
    }
  }
  if (SCHEME_RE.test(trimmed) || trimmed.startsWith('//')) {
    return { kind: 'blocked', displayPath: rawSrc };
  }
  return localTarget(trimmed, sessionName);
}

export type MarkdownImageConfig = {
  sessionName: string;
  openImage: (image: LightboxImage) => void;
};

export const MarkdownImageContext = createContext<MarkdownImageConfig | null>(null);
