import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './ui/board/board.css';
import './styles.css';
import { AppRoot } from './app/AppRoot';
import { ErrorBoundary } from './ui/ErrorBoundary';
import { reportUncaughtErrors } from './ui/errorReports';

reportUncaughtErrors();

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <ErrorBoundary what="The board" reload>
      <AppRoot />
    </ErrorBoundary>
  </StrictMode>,
);
