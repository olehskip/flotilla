import { useQuery } from '@tanstack/react-query';
import * as Icons from '@ant-design/icons';
import { Button, Drawer, Empty, Flex, Popover, Segmented, Spin, Typography } from 'antd';
import { HoverTooltip } from '../ui/HoverTooltip';
import { useStableCallback } from '../ui/useStableCallback';
import { useMediaQuery } from '../ui/useMediaQuery';
import { useNarrow } from '../ui/useNarrow';
import { useVisualViewportBox } from '../ui/useVisualViewportBox';
import { formatTimestamp, useEntityPopups, useNow, usePolling } from '#board-ui';
import React, { Fragment, Suspense, lazy, use, useCallback, useEffect, useState } from 'react';
import { logoutAuth, safeLogoutRedirect } from '../api/auth';
import { Bell } from '../entities/notify/Bell';
import { PhoneQuestions } from '../entities/notify/PhoneQuestions';
import { countNeedsMe } from '../entities/notify/needsMe';
import { useBadgePrefs } from '../entities/notify/prefs';
import { useNotify } from '../entities/notify/NotifyProvider';
import { DoctorWarningBanner } from '../entities/settings/DoctorWarningBanner';
import { refreshDoctorTools } from '../entities/settings/toolsStore';
import { useBoard } from '../entities/sessions/board';
import { useShownPhoneCollapseLevel } from '../entities/sessions/doingPrefs';
import { formatElapsed } from '../entities/sessions/format';
import * as limitsModel from '../entities/usage/model';
import { useUsageLeft } from '../entities/usage/provider';
import { useAuth } from './auth';
import { useOpenQuickSwitcher } from './QuickSwitcher';
import { TabStrip } from './TabStrip';
import { useShowTabStrip } from './tabStripPrefs';
import { currentUrl, pathOf, TabContext, useTabs } from './tabs';
import { SessionPage } from '../entities/sessions/SessionPage';
import { SessionsPage } from '../entities/sessions/SessionsPage';
import * as router from './router';
import { viewLabelWithBadge } from './GroupSwitch';
import { NAV_ITEMS, navItemOf, navItemPath, rememberView, viewLabel } from './navGroups';
import { ErrorBoundary } from '../ui/ErrorBoundary';
import { Logo } from '../ui/Logo';
import { ThemeSwitch, useDarkTheme } from './theme';
import { VIEW_ICONS } from './viewIcons';

// Sticky top bar (56) and tab strip (38).
export const HEAD_HEIGHT = 94;
const overviewIcon = <Icons.StarFilled className="flotilla-overview-star" aria-hidden="true" />;
const VIEWS = NAV_ITEMS.map((value) => ({
  value,
  label: viewLabel(value),
  icon: value === 'overview' ? overviewIcon : VIEW_ICONS[value],
}));

function page<K extends string>(key: K, load: () => Promise<Record<K, React.ComponentType>>) {
  return lazy(async () => ({ default: (await load())[key] }));
}

function otherPage<K extends string>(key: K, load: () => Promise<Record<K, React.ComponentType>>) {
  // Suspense can hold a resolved route behind its fallback for another 300 ms.
  return function LazyPage() {
    const { data: Page } = useQuery<React.ComponentType>({
      queryKey: ['page', key],
      queryFn: async () => (await load())[key],
      staleTime: Infinity,
      retry: false,
      throwOnError: true,
      networkMode: 'always',
    });
    return Page ? <Page /> : <Spin />;
  };
}

const WorkspacePage = lazy(async () => ({
  default: (await import('../entities/workspaces/WorkspacePage')).WorkspacePage,
}));
const PAGES: Record<router.View, React.ComponentType> = {
  sessions: SessionsPage,
  overview: page('StarredPage', () => import('../entities/starred/StarredPage')),
  'needs-me': page('NeedsMePage', () => import('../entities/notify/NeedsMePage')),
  runs: page('RunsPage', () => import('../entities/runs/RunsPage')),
  watches: page('WatchesPage', () => import('../entities/watches/WatchesPage')),
  processes: page('ProcessesPage', () => import('../entities/processes/ProcessesPage')),
  files: page('FilesPage', () => import('../entities/files/FilesPage')),
  workspaces: page('WorkspacesPage', () => import('../entities/workspaces/WorkspacesPage')),
  worktrees: page('WorktreesPage', () => import('../entities/worktrees/WorktreesPage')),
  messages: otherPage('MessagesPage', () => import('../entities/messages/MessagesPage')),
  graph: otherPage('GraphPage', () => import('../entities/graph/GraphPage')),
  cards: page('CardsPage', () => import('../entities/cards/CardsPage')),
  stats: otherPage('StatsPage', () => import('../entities/stats/StatsPage')),
  retro: otherPage('RetroPage', () => import('../entities/retro/RetroPage')),
  harness: page('HarnessPage', () => import('../entities/harness/HarnessPage')),
  'usage-left': page('UsageLeftPage', () => import('../entities/usage/UsageLeftPage')),
  settings: page('SettingsPage', () => import('../entities/settings/SettingsPage')),
  grid: page('GridPage', () => import('../entities/sessions/GridPage')),
};

/** A promise that never settles: suspending on it keeps a tab frozen until it is shown. */
const NEVER = new Promise<never>(() => {});

type FreezeProps = React.PropsWithChildren<{ frozen: boolean }>;
function Frozen({ frozen, children }: FreezeProps) {
  if (frozen) use(NEVER);
  return children;
}

// Render once hidden so polls stop before suspending the tab.
function Freeze({ frozen, children }: FreezeProps) {
  const [settled, setSettled] = useState(frozen);
  useEffect(() => setSettled(frozen), [frozen]);
  return (
    <Suspense fallback={null}>
      <Frozen frozen={frozen && settled}>{children}</Frozen>
    </Suspense>
  );
}

function TabPage({ url, openSections }: { url: string; openSections: () => void }) {
  const pathname = pathOf(url);
  const route = router.parseRoute(pathname === '/' ? '/sessions' : pathname);
  const session = 'session' in route ? { ...route, name: route.session, openSections } : null;
  const Page = route.view && !session && !('workspace' in route) ? PAGES[route.view] : null;
  return (
    <ErrorBoundary what="This page" resetKey={url}>
      {session && <SessionPage key={session.name} {...session} />}
      <Suspense fallback={<Spin />}>
        {'workspace' in route && (
          <WorkspacePage key={route.workspace} id={route.workspace} tab={route.tab} />
        )}
        {Page && <Page />}
      </Suspense>
      {!route.view && (
        <Empty description={`no page ${pathname}`}>
          <router.Link to="/sessions">Go to the sessions</router.Link>
        </Empty>
      )}
    </ErrorBoundary>
  );
}

const CLAUDE_SHORT: Record<string, string> = {
  five_hour: '5h',
  seven_day: '7d',
  seven_day_opus: 'Opus 7d',
  seven_day_sonnet: 'Sonnet 7d',
  overage: 'Overage',
};

const AGY_GROUPS = {
  Gemini: { agy_gemini_5h: '5h', agy_gemini_weekly: '7d' },
  'Claude+GPT': { agy_3p_5h: '5h', agy_3p_weekly: '7d' },
  Argon: { agy_gemini_argon_wtu_weekly: '7d' },
};

function usageValue({ status, utilization }: limitsModel.RateLimit, detail = false) {
  const color =
    status === 'rejected'
      ? 'flotilla-usage-rejected'
      : status === 'allowed_warning'
        ? 'flotilla-usage-warning'
        : 'pk-text-secondary';
  const value =
    utilization === null ? 'n/a' : `${Math.round(utilization * 100)}%${detail ? ' used' : ''}`;
  return <span className={color}>{value}</span>;
}

type Section = { label: string; limits: limitsModel.RateLimit[] };

function UsagePopoverContent({ sections }: { sections: Section[] }) {
  const now = useNow(1000);
  return (
    <Flex vertical gap={8} style={{ maxWidth: 360 }}>
      {sections.map((section) => (
        <Flex key={section.label} vertical gap={4}>
          <Typography.Text strong>{section.label}</Typography.Text>
          {section.limits.map((limit) => {
            const at = limitsModel.toMs(limit.resets_at);
            const when = at === null ? null : formatTimestamp(at)?.slice(0, 16);
            const reset =
              at === null
                ? 'reset time unknown'
                : at <= now
                  ? `reset at ${when}`
                  : `resets in ${formatElapsed((at - now) / 1000)}`;
            return (
              <Flex key={limit.type} justify="space-between" gap={12}>
                <span>{limitsModel.limitName(limit.type)}</span>
                <span className="flotilla-chart-ticks">
                  {usageValue(limit, true)}
                  {' · '}
                  <span className="pk-text-secondary">{reset}</span>
                </span>
              </Flex>
            );
          })}
        </Flex>
      ))}
    </Flex>
  );
}

function usageGroups({ label, limits }: Section, now: number) {
  const item = (limit: limitsModel.RateLimit, short: string, space = false) => {
    const at = limitsModel.toMs(limit.resets_at);
    const left = at !== null && at > now && formatElapsed((at - now) / 1000);
    return (
      <Fragment key={limit.type}>
        {space && ' '}
        {short} {usageValue(limit)}
        {left !== false && <span className="pk-text-secondary">{` (${left})`}</span>}
      </Fragment>
    );
  };
  if (label !== 'Antigravity')
    return limits.map((limit) => {
      const type = label === 'Codex' ? limit.type.slice(6) : limit.type;
      return item(limit, CLAUDE_SHORT[type] ?? limitsModel.limitName(limit.type));
    });
  const byType = new Map(limits.map((limit) => [limit.type, limit]));
  const known = Object.entries(AGY_GROUPS).flatMap(([prefix, keys]) => {
    const items = Object.entries(keys).flatMap(([key, short]) => {
      const limit = byType.get(key);
      byType.delete(key);
      return limit ? [item(limit, short, true)] : [];
    });
    if (!items.length) return [];
    return [React.createElement(Fragment, { key: prefix }, prefix, items)];
  });
  const unknown = limits.filter((limit) => byType.has(limit.type));
  return [...known, ...unknown.map((limit) => item(limit, limit.type.slice(4).replace(/_/g, ' ')))];
}

function Refreshed({ limits }: { limits: limitsModel.RateLimit[] }) {
  const ms = limitsModel.latestRefreshMs(limits);
  const full = ms === null ? null : formatTimestamp(ms);
  const at = limitsModel.refreshedAt(limits);
  if (!at || !full) return null;
  return (
    <span className="pk-text-secondary" title={`Last refreshed: ${full}`}>
      {' '}
      · {at}
    </span>
  );
}

/** Compact clickable summary of live plan limits in the top bar (and mobile drawer). */
function TopBarUsage({ onSelect }: { onSelect?: () => void }) {
  const { usage } = useUsageLeft();
  const now = useNow(30_000);
  const [open, setOpen] = useState(false);
  const live = limitsModel
    .visibleUsageLimits(usage.data?.limits ?? [], now)
    .map((limit) => limitsModel.effectiveLimit(limit, now))
    .sort((a, b) => limitsModel.compareLimitTypes(a.type, b.type));
  if (!live.length) return null;
  const sections = ['Claude', 'Codex', 'Antigravity']
    .map((label) => ({
      label,
      limits: live.filter((limit) => limitsModel.limitProvider(limit.type) === label),
    }))
    .filter((section) => section.limits.length);

  return (
    <Popover
      open={open}
      onOpenChange={setOpen}
      trigger="hover"
      placement="bottomRight"
      content={open ? <UsagePopoverContent sections={sections} /> : null}
    >
      <button
        type="button"
        className="flotilla-top-usage"
        aria-label="Usage summary"
        {...router.openOnClick((background) => {
          setOpen(false);
          router.navigate('/usage-left', { background });
          onSelect?.();
        })}
      >
        {sections.map((section) => {
          const agy = section.label === 'Antigravity';
          return (
            <span className="flotilla-top-usage-line" key={section.label}>
              <strong>{agy ? 'Agy' : section.label}</strong>
              {usageGroups(section, now).map((group, index) => (
                <Fragment key={group.key}>
                  {agy && index > 0 ? ' · ' : ' '}
                  <span>{group}</span>
                </Fragment>
              ))}
              <Refreshed limits={section.limits} />
            </span>
          );
        })}
      </button>
    </Popover>
  );
}

function AuthControl({ drawer = false }: { drawer?: boolean }) {
  const { auth } = useAuth();
  const [signingOut, setSigningOut] = useState(false);

  if (!auth?.authenticated || !auth.logout_url) return null;

  const userLabel = auth.user || auth.email || 'Signed in';
  const email = auth.user && auth.email !== auth.user && auth.email;
  const userTitle = email ? `${auth.user} (${email})` : userLabel;

  const handleSignOut = async () => {
    if (signingOut) return;
    setSigningOut(true);
    try {
      const { redirect_url } = await logoutAuth();
      globalThis.window?.location?.assign(safeLogoutRedirect(redirect_url));
    } catch {
      setSigningOut(false);
    }
  };

  const user = (
    <>
      <Icons.UserOutlined aria-hidden="true" />
      <span className="pk-truncate">{userLabel}</span>
    </>
  );
  const signOut = (
    <Button
      type="text"
      icon={<Icons.LogoutOutlined />}
      loading={signingOut}
      onClick={handleSignOut}
      {...(drawer ? { block: true, size: 'large' as const } : { 'aria-label': 'Sign out' })}
    >
      Sign out
    </Button>
  );
  if (drawer)
    return (
      <div className="flotilla-menu-auth">
        <div className="flotilla-menu-auth-user" title={userTitle}>
          {user}
        </div>
        {signOut}
      </div>
    );

  return (
    <div className="flotilla-auth-control">
      <HoverTooltip title={userTitle} mouseLeaveDelay={0}>
        <span className="flotilla-auth-user">{user}</span>
      </HoverTooltip>
      <HoverTooltip title="Sign out" mouseLeaveDelay={0}>
        {signOut}
      </HoverTooltip>
    </div>
  );
}

export function Shell() {
  const tabsState = useTabs();
  const board = useBoard().board.data;
  const { alerts, telegram } = useNotify();
  const { mode } = useBadgePrefs();
  const needsMeCount = countNeedsMe(alerts, telegram.data?.pending ?? [], board?.sessions, mode);
  const route = router.parseRoute(pathOf(currentUrl(tabsState)));
  return (
    <ShellContent
      tabsState={tabsState}
      forgotten={board?.forgotten_jobs ?? 0}
      needsMeCount={needsMeCount}
      hasSession={'session' in route && !!board?.sessions[route.session]}
    />
  );
}

const ShellContent = React.memo(function ShellContent({
  tabsState,
  forgotten,
  needsMeCount,
  hasSession,
}: {
  tabsState: ReturnType<typeof useTabs>;
  forgotten: number;
  needsMeCount: number;
  hasSession: boolean;
}) {
  const { tabs, active, pages, page } = tabsState;
  const shownUrl = currentUrl(tabsState);
  const route = router.parseRoute(pathOf(shownUrl));
  // Close the card popups when the path changes, so a session link in one shows its page.
  const { entries, close } = useEntityPopups();
  const closePopups = useStableCallback(() =>
    close(
      entries.map(({ key }) => key),
      { reason: 'program' },
    ),
  );
  useEffect(() => {
    closePopups();
  }, [shownUrl, closePopups]);
  useEffect(() => rememberView(route.view), [route.view]);
  usePolling((signal) => refreshDoctorTools(false, signal), { intervalMs: 60_000 });

  const navItem = navItemOf(route.view);
  const activeNav = route.view === null ? 'sessions' : (navItem ?? '');
  const needsMeTitle =
    needsMeCount === 1 ? '1 item needing you' : `${needsMeCount} items needing you`;
  const options = VIEWS.map((view) => ({
    ...view,
    label:
      view.value === 'needs-me'
        ? viewLabelWithBadge(view.label, needsMeCount, true, needsMeTitle)
        : viewLabelWithBadge(view.label, forgotten, view.value === 'resources'),
  }));

  const go = (item: string) => router.navigate(navItemPath(item));
  const navBackgroundHandlers = router.segmentedBackgroundHandlers(
    (index) => NAV_ITEMS[index] && navItemPath(NAV_ITEMS[index]),
    (index) => {
      // Segmented skips onChange for an already-selected group.
      const item = NAV_ITEMS[index];
      if (item && item === activeNav && pathOf(shownUrl) !== navItemPath(item)) go(item);
    },
  );
  // A chat fills the window: the session's, a child's chat/subagent, or a subagent's on the Agents tab.
  const fill =
    'session' in route &&
    (route.child !== null
      ? route.childTab === 'chat' || route.childAgent !== null
      : route.tab === 'chat' || route.agent !== null);
  const currentView = VIEWS.find((view) => view.value === navItem);
  const dark = useDarkTheme();
  const narrow = useNarrow();
  const appMode = useMediaQuery('(display-mode: standalone), (display-mode: fullscreen)');
  const phoneApp =
    narrow && (appMode || ('standalone' in navigator && navigator.standalone === true));
  const showTabStrip = useShowTabStrip();
  const phoneCollapseLevel = useShownPhoneCollapseLevel();
  const hideBoardHeader = narrow && phoneCollapseLevel > 0 && hasSession;
  const [menuOpen, setMenuOpen] = useState(false);
  const openSections = useCallback(() => setMenuOpen(true), []);
  const closeMenu = () => setMenuOpen(false);
  const openQuickSwitcher = useOpenQuickSwitcher();

  const toolSize = narrow ? 'large' : undefined;
  const tool = (label: string, icon: React.ReactNode, onClick: () => void) => (
    <Button type="text" size={toolSize} icon={icon} aria-label={label} onClick={onClick} />
  );
  const box = useVisualViewportBox(narrow);
  const shell = ['flotilla-shell', narrow && 'flotilla-shell-phone', fill && 'flotilla-shell-fill'];

  return (
    <div
      className={narrow || fill ? shell.filter(Boolean).join(' ') : undefined}
      style={narrow && box ? { top: box.top, height: box.height } : undefined}
    >
      <div
        className="flotilla-head flotilla-collapse"
        data-collapsed={hideBoardHeader ? '' : undefined}
        inert={hideBoardHeader}
      >
        <div className="flotilla-collapse-clip">
          <header className="flotilla-top-bar" data-phone-app={phoneApp ? '' : undefined}>
            <strong className="flotilla-brand">
              <Logo dark={dark} />
              {!narrow && 'flotilla'}
            </strong>
            {narrow ? (
              <span className="flotilla-section pk-truncate">
                {currentView ? (
                  <Flex align="center" gap={6}>
                    {currentView.icon}
                    <span>{currentView.label}</span>
                  </Flex>
                ) : (
                  'flotilla'
                )}
              </span>
            ) : (
              <nav className="flotilla-nav" {...navBackgroundHandlers}>
                <Segmented aria-label="View" options={options} value={activeNav} onChange={go} />
              </nav>
            )}
            <div className="flotilla-top-tools">
              {narrow && !hideBoardHeader && <PhoneQuestions />}
              {!narrow && <TopBarUsage />}
              {!narrow && <ThemeSwitch />}
              {phoneApp && tool('Reload page', <Icons.ReloadOutlined />, () => location.reload())}
              <HoverTooltip
                title="Command palette (Ctrl/Cmd+K or Ctrl/Cmd+Shift+P)"
                mouseLeaveDelay={0}
              >
                {tool('Go to a session', <Icons.SearchOutlined />, () => openQuickSwitcher())}
              </HoverTooltip>
              <Bell />
              {!narrow && <AuthControl />}
              {narrow && tool('Sections', <Icons.MenuOutlined />, openSections)}
            </div>
          </header>
          {!narrow && showTabStrip && <TabStrip />}
        </div>
      </div>
      <DoctorWarningBanner narrow={narrow} />
      <Drawer title="flotilla" placement="right" size="default" open={menuOpen} onClose={closeMenu}>
        <nav className="flotilla-menu" aria-label="Sections">
          {options.map((view) => (
            <Button
              key={view.value}
              block
              size="large"
              icon={view.icon}
              type={view.value === activeNav ? 'primary' : 'text'}
              {...router.openOnClick((background) => {
                closeMenu();
                router.navigate(navItemPath(view.value), { background });
              })}
            >
              {view.label}
            </Button>
          ))}
          <TopBarUsage onSelect={closeMenu} />
          <ThemeSwitch />
          <AuthControl drawer />
        </nav>
      </Drawer>
      <main className={fill ? 'flotilla-page flotilla-page-fill' : 'flotilla-page'}>
        {[...pages.map((item) => ({ ...item, from: null })), ...tabs].map(({ id, url, from }) => {
          const shown = id === (active ?? page);
          const value = { id, url, from, active: shown };
          return (
            <TabContext.Provider key={id} value={value}>
              <div className="flotilla-tab" hidden={!shown}>
                <Freeze frozen={!shown}>
                  <TabPage url={url} openSections={openSections} />
                </Freeze>
              </div>
            </TabContext.Provider>
          );
        })}
      </main>
    </div>
  );
});
