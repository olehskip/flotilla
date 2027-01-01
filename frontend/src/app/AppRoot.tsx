import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { useState } from 'react';
import { App } from 'antd';
import { EntityPopupHost, EntityPopupProvider, PanelRoot } from '#board-ui';
import { sanitizeLocalNext } from '../api/auth';
import { resetUnauthorizedGuard } from '../api/http';
import { DeployProvider } from '../entities/deploy/provider';
import { NotifyDrawer } from '../entities/notify/NotifyDrawer';
import { NotifyProvider } from '../entities/notify/NotifyProvider';
import { Toasts } from '../entities/notify/Toasts';
import { BoardProvider } from '../entities/sessions/board';
import { NewSessionsProvider } from '../entities/sessions/newSessions';
import { UsageLeftProvider } from '../entities/usage/provider';
import { useNarrow } from '../ui/useNarrow';
import { AuthProvider, useAuth } from './auth';
import { entityRegistry } from './entities';
import { LoginView } from './LoginView';
import { browserAddress } from './tabRoutes';
import { PeekProvider } from './Peek';
import { QuickSwitcherProvider } from './QuickSwitcher';
import { HEAD_HEIGHT, Shell } from './Shell';
import { DARK_THEME, LIGHT_THEME, ThemeDocument, useDarkTheme } from './theme';
import { UiStateSaveNotice } from './UiStateSaveNotice';

const BRAND_COLOR = '#2f54eb';

const onAuthPage = () => globalThis.window?.location?.pathname.startsWith('/auth/');

function AuthenticatedApp() {
  const { auth, refresh } = useAuth();
  if (auth === null && onAuthPage()) return null;
  if (auth && !auth.authenticated && (auth.mode === 'local' || auth.mode === 'oidc')) {
    const params = new URLSearchParams(globalThis.window?.location?.search);
    const next = params.get('next') ?? (onAuthPage() ? '/' : browserAddress());
    return (
      <LoginView
        mode={auth.mode}
        loginUrl={auth.login_url}
        next={sanitizeLocalNext(next)}
        initialError={params.get('error')}
        onSuccess={(destination) => {
          const safeDest = sanitizeLocalNext(destination);
          resetUnauthorizedGuard();
          if (globalThis.window?.location && (onAuthPage() || browserAddress() !== safeDest))
            return window.location.assign(safeDest);
          refresh();
        }}
      />
    );
  }
  return (
    <EntityPopupProvider registry={entityRegistry}>
      <UiStateSaveNotice />
      <BoardProvider>
        <UsageLeftProvider>
          <DeployProvider>
            <NotifyProvider>
              <PeekProvider>
                <NewSessionsProvider>
                  <QuickSwitcherProvider>
                    <Shell />
                  </QuickSwitcherProvider>
                </NewSessionsProvider>
                <EntityPopupHost />
                <Toasts />
                <NotifyDrawer />
              </PeekProvider>
            </NotifyProvider>
          </DeployProvider>
        </UsageLeftProvider>
      </BoardProvider>
    </EntityPopupProvider>
  );
}

/**
 * The board root in the viewer's light or dark theme (spec DK1), the auth provider, the popup
 * provider and host, the shared board, usage-left and version polls, the deploy notice, the
 * notifications (toasts, their drawer), the New sessions dialog, the notice for a refused setting
 * save and the quick switcher around the shell.
 */
export function AppRoot() {
  const [client] = useState(() => new QueryClient());
  const dark = useDarkTheme();
  const narrow = useNarrow();
  return (
    <QueryClientProvider client={client}>
      <PanelRoot
        brandColor={BRAND_COLOR}
        stickyOffset={narrow ? 0 : HEAD_HEIGHT}
        theme={dark ? DARK_THEME : LIGHT_THEME}
      >
        <ThemeDocument dark={dark} />
        <App>
          <AuthProvider>
            <AuthenticatedApp />
          </AuthProvider>
        </App>
      </PanelRoot>
    </QueryClientProvider>
  );
}
