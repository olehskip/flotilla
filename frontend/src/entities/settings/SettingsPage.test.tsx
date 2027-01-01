// @vitest-environment jsdom
import { EntityPopupProvider, createEntityRegistry } from '#board-ui';
import { App } from 'antd';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { type ReactNode } from 'react';
import { afterEach, beforeEach, it, expect, vi } from 'vitest';
import { SettingsPage } from './SettingsPage';
import { resetDoctorToolsStore, refreshDoctorTools } from './toolsStore';
import { dismissWarnings } from './doctorWarnings';
import { BoardProvider } from '../sessions/board';
import { SessionSettingsDialog } from '../sessions/SessionSettingsDialog';
import type { SessionRow } from '../sessions/model';
import {
  flushUiState,
  getSharedValue,
  setSharedValue,
  type UiStateResponse,
} from '../../app/uiState';
import { openUrl, TabContext } from '../../app/tabs';
import {
  registerActiveSessionHandlers,
  getActiveSessionHandlers,
  QuickSwitcherProvider,
} from '../../app/QuickSwitcher';

const settingsData = {
  delegate_agy: false,
  delegate_models: {},
  delegate_codebase_memory: false,
  codebase_memory: false,
  rtk_filter: false,
  redirect_questions_to_manager: false,
  redirect_approvals_to_manager: false,
  guardrails: 'observe',
  native_spawn: 'off',
  new_message_alert: true,
  new_message_alert_minutes: 5,
  manager_start_session: 'ask',
  manager_edit_peers: 'ask',
  manager_control_sessions: 'ask',
  manager_forget_sessions: 'ask',
  resource_mode: 'alert',
};
const toolsPayloadWithWarnings = {
  tools: [
    {
      name: 'git',
      category: 'required',
      available: true,
      path: '/usr/bin/git',
      version: '2.44',
      install_hint: 'sudo apt install git',
    },
    {
      name: 'rtk',
      category: 'optional',
      available: false,
      path: null,
      version: null,
      install_hint: 'Install rtk on PATH',
    },
  ],
  startup_warnings: [
    {
      id: 'missing_rtk',
      severity: 'warning',
      title: 'RTK command filter is enabled but unavailable',
      detail: 'Board setting rtk_filter is on, but rtk was not found.',
      fix_hint: 'Install rtk on PATH or disable RTK command filter.',
      tool: 'rtk',
    },
  ],
};
let tools: typeof toolsPayloadWithWarnings;
let uiState: UiStateResponse['state'];
const healthy = { tools: toolsPayloadWithWarnings.tools, startup_warnings: [] };
const request = vi.fn(async (url: string, init?: RequestInit) => {
  if (url.includes('delegate'))
    return Response.json({ detail: 'simulated tools save failure' }, { status: 500 });
  if (url.startsWith('/api/tools')) return Response.json(tools);
  if (url === '/api/ui-state') {
    if (init?.method === 'PUT') Object.assign(uiState, JSON.parse(String(init.body)).state);
    return Response.json({ state: uiState });
  }
  if (url === '/api/board')
    return Response.json({ sessions: {}, settings: settingsData, workspaces: [] });
  if (url === '/api/settings')
    return Response.json({ ...settingsData, ...JSON.parse(String(init?.body ?? '{}')) });
  if (url === '/api/native-agent-settings') return Response.json({ drivers: {} });
  return Response.json({ instructions: [] });
});
beforeEach(() => {
  tools = healthy;
  uiState = {};
  history.replaceState(null, '', '/settings');
  vi.stubGlobal('fetch', request);
});
afterEach(async () => {
  await act(async () => {
    if (getSharedValue('chat_visibility')) setSharedValue('chat_visibility', {});
    if (getSharedValue('thinking')) setSharedValue('thinking', 'short');
    await flushUiState();
  });
  request.mockClear();
  vi.unstubAllGlobals();
  resetDoctorToolsStore();
  sessionStorage.clear();
});
async function show(children: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = render(
    <QueryClientProvider client={client}>
      <App>
        <EntityPopupProvider registry={createEntityRegistry([])}>
          <BoardProvider>
            <TabContext.Provider
              value={{ id: 'settings', url: '/settings', active: true, from: null }}
            >
              {children}
            </TabContext.Provider>
          </BoardProvider>
        </EntityPopupProvider>
      </App>
    </QueryClientProvider>,
  );
  await act(async () => {});
  return view.container;
}
const tab = (name: RegExp) => screen.getByRole('tab', { name });
const clickTab = (name: RegExp) => fireEvent.click(tab(name));
const rtk = 'RTK command filter';
const labels = {
  general: [
    'Alert on new messages',
    'Move a running tool to the background after',
    'VS Code SSH host',
    'Session tab bar',
  ],
  lifecycle: [
    'Automatic compact',
    'Automatic continue after a usage limit',
    'Automatic reload of stale sessions',
    'Automatic hibernate idle sessions',
    'Cold-Cache Guard',
  ],
  managers: [
    'Start sessions',
    'Edit managed peers',
    'Control managed sessions',
    'Forget managed sessions',
    'Redirect worker questions to manager',
    'Redirect worker approvals to manager',
    'Native subagent spawning',
    'Delegating subagents',
    'Delegate',
  ],
  safety: ['Guardrails', 'Resource alerts'],
  tools: ['Codebase memory MCP', rtk, 'External tools & dependencies'],
};
it('D8 defaults to General, shows only the selected sections and combines them under All', async () => {
  const page = await show(<SettingsPage />);
  const nav = screen.getByRole('tablist', { name: 'Settings sections' });
  for (const label of [
    'General',
    'Lifecycle & Cost',
    'Managers & Delegation',
    'Safety & Resources',
    'Tools & Doctor',
    'All',
  ])
    expect(nav.textContent).toContain(label);
  expect(screen.getByLabelText('Filter settings').getAttribute('placeholder')).toBe(
    'Search settings…',
  );
  for (const [section, items] of Object.entries(labels)) {
    if (section !== 'general') clickTab(new RegExp(section, 'i'));
    for (const label of items) expect(page.textContent).toContain(label);
    if (section !== 'general') expect(page.textContent).not.toContain('Session tab bar');
    if (section === 'general') {
      for (const label of [
        'Automatic compact',
        'Cold-Cache Guard',
        'Redirect worker questions to manager',
        'Guardrails',
        rtk,
        'External tools & dependencies',
      ])
        expect(page.textContent).not.toContain(label);
    }
    if (section === 'lifecycle') expect(page.textContent).not.toContain(rtk);
    if (section === 'managers') {
      expect(screen.queryByText('Guardrails')).toBeNull();
      expect(page.textContent).not.toContain('Resource alerts');
    }
  }
  expect(nav.querySelector('.ant-badge-count')).toBeNull();
  clickTab(/^All$/);
  for (const label of Object.values(labels).flat()) expect(page.textContent).toContain(label);
});
it('D8 shows tools and warnings despite banner dismissal, with badge, help and re-check', async () => {
  history.replaceState(null, '', '/settings#tools');
  tools = toolsPayloadWithWarnings;
  const data = await refreshDoctorTools(false);
  dismissWarnings(data!.startup_warnings);
  const page = await show(<SettingsPage />);
  expect(tab(/Tools/).textContent).toContain('1');
  screen.getByRole('switch', { name: rtk });
  const commands = [...page.querySelectorAll('code')].map((e) => e.textContent);
  expect(commands).toEqual(
    expect.arrayContaining(['rg', 'grep', 'ls', 'git status', 'git log', 'rtk']),
  );
  const warning = toolsPayloadWithWarnings.startup_warnings[0];
  for (const label of [
    ...labels.tools,
    'Reload',
    warning.title,
    warning.detail,
    warning.fix_hint,
    'Installed',
    'Missing',
    'Install rtk on PATH',
    'Refresh',
  ])
    expect(page.textContent).toContain(label);
  expect(page.textContent).toMatch(/warning/i);
  fireEvent.click(screen.getByRole('button', { name: /Re-check/ }));
  await waitFor(() =>
    expect(request).toHaveBeenCalledWith('/api/tools?refresh=1', expect.anything()),
  );
});
it('D8 searches across tabs, synchronizes hash navigation, and refreshes tools after saving', async () => {
  const page = await show(<SettingsPage />);
  const input = screen.getByLabelText<HTMLInputElement>('Filter settings');
  fireEvent.change(input, { target: { value: 'rtk' } });
  expect(page.textContent).toContain(rtk);
  clickTab(/Safety/);
  expect(location.hash).toBe('#safety');
  expect(input.value).toBe('');
  expect(page.textContent).toContain('Guardrails');
  expect(page.textContent).not.toContain(rtk);
  for (const [event, hash] of [
    ['hashchange', 'lifecycle'],
    ['popstate', 'general'],
  ]) {
    history.replaceState(null, '', '/settings#' + hash);
    fireEvent(window, new Event(event));
    expect(tab(new RegExp(hash, 'i')).getAttribute('aria-selected')).toBe('true');
  }
  const changed = vi.fn();
  window.addEventListener('flotilla:urlchange', changed, { once: true });
  act(() => openUrl('/settings#tools'));
  expect(changed).toHaveBeenCalledOnce();
  expect(location.hash).toBe('#tools');
  expect(page.textContent).toContain(rtk);
  expect(page.textContent).not.toContain('Guardrails');
  request.mockClear();
  fireEvent.click(screen.getByRole('switch', { name: rtk }));
  await waitFor(() => expect(request).toHaveBeenCalledWith('/api/tools', expect.anything()));
  expect(request).toHaveBeenCalledWith(
    '/api/settings',
    expect.objectContaining({ method: 'POST', body: JSON.stringify({ rtk_filter: true }) }),
  );
});
const worker = {
  dir: 'project',
  summary: 'worker',
  started: '2026-12-15T00:00:00Z',
  name: 'w1',
  id: 'id-w1',
  kind: 'sdk',
  driver: 'claude',
  role: 'worker',
  running: true,
  status: 'idle',
  capabilities: { native_spawn: true, compact_clear: true },
  rtk_filter: null,
  delegate_agy: null,
  cold_cache_guard: null,
  context: { used: 10000, window: 200000, pct: 5 },
} as SessionRow;
async function dialog(session = worker) {
  await show(
    <SessionSettingsDialog session={session} refresh={async () => {}} onClose={vi.fn()} />,
  );
  return screen.getByRole('dialog');
}
const delegate = 'Delegating subagents';
it('D10 filters the worker dialog and shows inherited RTK choices', async () => {
  const page = await dialog();
  const nav = screen.getByRole('tablist', { name: 'Session settings sections' });
  for (const label of [
    'All',
    'General & Safety',
    'Lifecycle & Cache',
    'Tools & Delegation',
    'Managers & Routing',
  ])
    expect(nav.textContent).toContain(label);
  expect(page.textContent).toMatch(/redirect/i);
  for (const section of ['All', 'General', 'Lifecycle', 'Tools', 'Managers']) {
    if (section !== 'All') clickTab(new RegExp(section));
    expect(!!screen.queryByText('Guardrails')).toBe(['All', 'General'].includes(section));
    expect(page.textContent?.includes('Cold-Cache Guard')).toBe(
      ['All', 'Lifecycle'].includes(section),
    );
    expect(!!screen.queryByLabelText(delegate)).toBe(['All', 'Tools'].includes(section));
    expect(page.textContent).not.toContain('Start sessions');
    if (section === 'Tools') {
      const options = within(
        screen.getByRole('radiogroup', { name: rtk }),
      ).getAllByRole<HTMLInputElement>('radio');
      expect(options.map((o) => [o.value, o.labels?.[0]?.textContent?.trim()])).toEqual([
        ['inherit', 'Board default (Off)'],
        ['off', 'Off'],
        ['on', 'On'],
      ]);
      expect(options[0].closest('.ant-radio-checked')).not.toBeNull();
      expect(page.textContent).toContain('Reload');
    }
  }
});
it('D10 exposes managed session actions for managers', async () => {
  const page = await dialog({ ...worker, role: 'manager' });
  clickTab(/Managers/);
  for (const label of labels.managers.slice(0, 4)) expect(page.textContent).toContain(label);
});
it('D10 gives screen sessions only new message alerts', async () => {
  const page = await dialog({ ...worker, kind: 'screen' });
  expect(screen.queryByLabelText('Session settings sections')).toBeNull();
  expect(page.textContent).toContain('New message alerts');
  expect(page.textContent).not.toMatch(/RTK command filter|Guardrails|Cold-Cache Guard/);
});
it('D10 preserves hidden drafts and returns to All when a different section fails to save', async () => {
  await dialog();
  const on = (name: string) =>
    within(screen.getByRole('radiogroup', { name })).getByRole<HTMLInputElement>('radio', {
      name: 'On',
    });
  clickTab(/Tools/);
  fireEvent.click(on(delegate));
  fireEvent.click(on(rtk));
  clickTab(/Lifecycle/);
  const save = screen.getByRole<HTMLButtonElement>('button', { name: 'Save' });
  expect(save.disabled).toBe(false);
  fireEvent.click(on('Cold-Cache Guard'));
  clickTab(/Tools/);
  expect(on(delegate).closest('.ant-radio-checked')).not.toBeNull();
  clickTab(/Lifecycle/);
  fireEvent.click(save);
  await waitFor(() => expect(tab(/^All$/).getAttribute('aria-selected')).toBe('true'));
  screen.getByLabelText(delegate);
  expect(request).toHaveBeenCalledWith(
    expect.stringContaining('delegate'),
    expect.objectContaining({ method: 'POST' }),
  );
  expect(request).toHaveBeenCalledWith(
    '/api/sessions/w1/rtk-settings',
    expect.objectContaining({ method: 'POST', body: JSON.stringify({ rtk_filter: true }) }),
  );
});
it('D7 unregisters only the owning session handler and renders a standalone switcher', async () => {
  const first = { openSettings: vi.fn() },
    second = { openSettings: vi.fn() };
  const removeFirst = registerActiveSessionHandlers('w1', first);
  expect(getActiveSessionHandlers('w1')).toBe(first);
  const removeSecond = registerActiveSessionHandlers('w1', second);
  removeFirst();
  expect(getActiveSessionHandlers('w1')).toBe(second);
  removeSecond();
  expect(getActiveSessionHandlers('w1') ?? null).toBeNull();
  await show(<QuickSwitcherProvider>ok</QuickSwitcherProvider>);
  screen.getByText('ok');
});

function visibilityOption(group: string, name: string) {
  return within(screen.getByRole('radiogroup', { name: group })).getByRole<HTMLInputElement>(
    'radio',
    { name },
  );
}

it('D2 changes global visibility in General without touching session overrides', async () => {
  setSharedValue('chat_visibility', { sessions: { w1: { tools: false } } });
  await show(<SettingsPage />);
  expect(visibilityOption('Tools', 'Show').checked).toBe(true);
  fireEvent.click(visibilityOption('Delegates', 'Hide'));
  expect(getSharedValue('chat_visibility')).toEqual({
    delegates: false,
    sessions: { w1: { tools: false } },
  });
  fireEvent.click(visibilityOption('Thinking', 'Off'));
  expect(getSharedValue('thinking')).toBe('off');
});

it('D3 D4 saves only explicit choices from General and Safety', async () => {
  setSharedValue('chat_visibility', {
    delegates: false,
    sessions: { w1: { delegates: true, thinking: 'full' } },
  });
  await dialog({ ...worker, capabilities: { ...worker.capabilities, thinking: true } });
  clickTab(/General/);
  expect(visibilityOption('Thinking', 'Full').checked).toBe(true);
  expect(visibilityOption('Delegates', 'Show').checked).toBe(true);
  for (const group of ['Delegates', 'Thinking'])
    fireEvent.click(visibilityOption(group, 'Inherit'));
  fireEvent.click(visibilityOption('Tools', 'Hide'));
  expect(getSharedValue('chat_visibility')?.sessions?.w1).toEqual({
    delegates: true,
    thinking: 'full',
  });
  fireEvent.click(screen.getByRole('button', { name: 'Save' }));
  await waitFor(() =>
    expect(getSharedValue('chat_visibility')).toEqual({
      delegates: false,
      sessions: { w1: { tools: false } },
    }),
  );
});

it('D4 omits unsupported thinking and discards cancelled edits', async () => {
  setSharedValue('chat_visibility', { delegates: false });
  await dialog();
  clickTab(/General/);
  expect(screen.queryByRole('radiogroup', { name: 'Thinking' })).toBeNull();
  fireEvent.click(visibilityOption('Delegates', 'Show'));
  fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));
  expect(getSharedValue('chat_visibility')).toEqual({ delegates: false });
});
