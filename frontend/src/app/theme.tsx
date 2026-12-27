import { readStored, writeStored } from './storage';
import { subscriptions } from '../ui/board/subscriptions';
import { CheckOutlined, DesktopOutlined, MoonOutlined, SunOutlined } from '@ant-design/icons';
import { Button, Dropdown, theme, type ThemeConfig } from 'antd';
import { useEffect, useSyncExternalStore } from 'react';

/** The viewer's choice (spec DK1): follow the system's colour scheme, or keep one. */
export const THEME_MODES = ['system', 'light', 'dark'] as const;
export type ThemeMode = (typeof THEME_MODES)[number];

const THEME_KEY = 'flotilla.theme';
const DARK_QUERY = '(prefers-color-scheme: dark)';

const stored = readStored(THEME_KEY);
let current = THEME_MODES.find((mode) => mode === stored) ?? 'system';
const getMode = () => current;
const listeners = subscriptions();

/** Keep the choice for this viewer and apply it at once. */
export function setThemeMode(mode: ThemeMode) {
  current = mode;
  writeStored(THEME_KEY, mode);
  listeners.notify();
}

/** Re-render on a change of the choice or, while it follows the system, of the system's scheme. */
function subscribe(listener: () => void) {
  const media = window.matchMedia(DARK_QUERY);
  const unsubscribe = listeners.subscribe(listener);
  media.addEventListener('change', listener);
  return () => {
    unsubscribe();
    media.removeEventListener('change', listener);
  };
}

export function useThemeMode(): ThemeMode {
  return useSyncExternalStore(subscribe, getMode, getMode);
}

/** Whether the board shows dark: the choice, or the system's scheme under System. */
export function useDarkTheme(): boolean {
  const mode = useThemeMode();
  const systemDark = useSyncExternalStore(
    subscribe,
    () =>
      typeof window !== 'undefined' && typeof window.matchMedia === 'function'
        ? window.matchMedia(DARK_QUERY).matches
        : false,
    () => false,
  );
  return mode === 'dark' || (mode === 'system' && systemDark);
}

/**
 * The light theme over the board defaults: text keeps at least 4.5:1 (spec DK2). Status tags read
 * the `color*Text` tokens (see `.ant-tag` in styles.css), the red of filled controls carries
 * white text, and focus outlines (antd draws them in `colorPrimaryBorder`) are the brand blue,
 * 5.9:1 on white instead of 1.6:1.
 */
export const LIGHT_THEME: ThemeConfig = {
  token: {
    colorPrimaryBorder: '#2f54eb',
    colorSuccessText: '#237804',
    colorErrorText: '#cf1322',
    colorError: '#d9363e',
  },
};

/**
 * The dark theme over the board defaults (spec DK1): antd's dark algorithm, and dark values for the
 * neutrals the preset fixes for a light page. Text keeps at least 4.5:1 on the containers, the
 * page and raised surfaces (DK2); the brand blue is too dark for text there, so links, the info
 * text (processing tags), the active tab and focus outlines take a lighter blue, while buttons,
 * switches and bars keep the brand. The red of the badge stays dark enough for white text; red
 * text takes the lighter `colorErrorText`, and danger buttons a light red with dark text on the
 * filled ones.
 */
export const DARK_THEME: ThemeConfig = {
  algorithm: theme.darkAlgorithm,
  token: {
    colorBgLayout: '#0d0f12',
    colorBorderSecondary: '#2a2f37',
    colorTextSecondary: '#a8b0bd',
    colorTextTertiary: '#a8b0bd',
    colorTextDescription: '#a8b0bd',
    colorTextPlaceholder: '#8d96a5',
    colorLink: '#93acff',
    colorLinkHover: '#b4c6ff',
    colorLinkActive: '#93acff',
    colorWarningText: '#e8a33d',
    colorErrorText: '#ff7f7d',
    colorInfoText: '#93acff',
    colorError: '#e5484d',
    colorPrimaryBorder: '#93acff',
  },
  components: {
    Table: { rowHoverBg: '#1a1f2b', headerBg: '#1b1e24' },
    Tabs: { itemSelectedColor: '#93acff', itemHoverColor: '#b4c6ff', itemActiveColor: '#93acff' },
    Button: {
      colorError: '#ff7f7d',
      colorErrorHover: '#ff9f9d',
      colorErrorActive: '#e86b69',
      dangerColor: '#141414',
    },
  },
};

/**
 * The page outside antd's own elements follows the theme: the body's background (the variables
 * of the theme do not reach it) and the browser's own controls and scrollbars (`color-scheme`).
 */
export function ThemeDocument({ dark }: { dark: boolean }) {
  const { token } = theme.useToken();
  useEffect(() => {
    document.documentElement.style.colorScheme = dark ? 'dark' : 'light';
    document.body.style.background = token.colorBgLayout;
  }, [dark, token.colorBgLayout]);
  return null;
}

const MODE_ICONS = { system: <DesktopOutlined />, light: <SunOutlined />, dark: <MoonOutlined /> };
const MODE_LABELS = { system: 'System', light: 'Light', dark: 'Dark' };

/** The top bar's theme switch (spec DK1): System, Light or Dark, kept per viewer. */
export function ThemeSwitch() {
  const mode = useThemeMode();
  return (
    <Dropdown
      trigger={['click']}
      menu={{
        // The current mode has a check, not antd's selected style, whose primary-coloured text
        // is too dark on the dark theme's selection.
        items: THEME_MODES.map((key) => ({
          key,
          icon: MODE_ICONS[key],
          label: MODE_LABELS[key],
          extra: key === mode ? <CheckOutlined aria-label="current" /> : null,
        })),
        onClick: ({ key }) => setThemeMode(key as ThemeMode),
      }}
    >
      {/* A title, not a Tooltip, which would cover the open menu. */}
      <Button
        type="text"
        icon={MODE_ICONS[mode]}
        aria-label={`Theme: ${MODE_LABELS[mode]}`}
        title={`Theme: ${MODE_LABELS[mode]}`}
      />
    </Dropdown>
  );
}
