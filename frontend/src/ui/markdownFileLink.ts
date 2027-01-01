import { createContext } from 'react';

type FileLink = { download: string; specs?: string; open?: string };

export const MarkdownFileLinkContext = createContext<((url: string) => FileLink | null) | null>(
  null,
);
