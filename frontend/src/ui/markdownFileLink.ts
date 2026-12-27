import { createContext } from 'react';

export const MarkdownFileLinkContext = createContext<((url: string) => string | null) | null>(null);
