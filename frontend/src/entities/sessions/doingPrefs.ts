import { panelFields, panelPrefs } from '../../app/panelPrefs';
import { useSyncExternalStore } from 'react';

export type DoingSection =
  'now' | 'runs' | 'watches' | 'jobs' | 'tasks' | 'subagents' | 'background' | 'automation' | 'mcp';
export type PhoneCollapseLevel = 0 | 1 | 2;
export type DoingPrefs = {
  hidden: boolean;
  sideHidden: boolean;
  phoneCollapseLevel: PhoneCollapseLevel;
  collapsed: Record<DoingSection, boolean>;
};

const DOING_KEY = 'flotilla.doing';

/** Decode the supported flags, treating missing and invalid values as expanded. */
export function parsePrefs(value: string | null): DoingPrefs {
  const stored = panelFields(value) as Partial<DoingPrefs>;
  return {
    hidden: stored.hidden === true,
    sideHidden: stored.sideHidden === true,
    phoneCollapseLevel:
      stored.phoneCollapseLevel === 1 || stored.phoneCollapseLevel === 2
        ? stored.phoneCollapseLevel
        : 0,
    collapsed: {
      now: stored.collapsed?.now === true,
      runs: stored.collapsed?.runs === true,
      watches: stored.collapsed?.watches === true,
      jobs: stored.collapsed?.jobs === true,
      tasks: stored.collapsed?.tasks === true,
      subagents: stored.collapsed?.subagents === true,
      background: stored.collapsed?.background === true,
      automation: stored.collapsed?.automation === true,
      mcp: stored.collapsed?.mcp === true,
    },
  };
}

const prefs = panelPrefs(DOING_KEY, parsePrefs);
const savePhoneCollapseLevel = prefs.setter('phoneCollapseLevel');
export const getDoingPrefs = prefs.get;
export const useDoingPrefs = prefs.usePrefs;

/** Show or hide Doing for all sessions on this device. */
export const setDoingHidden = prefs.setter('hidden');

/** Show or hide Doing and Notes together on this device. */
export const setDoingSideHidden = prefs.setter('sideHidden');

/**
 * Whether typing in the phone composer hides the board header for now. Kept in memory only, so
 * it never becomes the device's saved level.
 */
let composerCollapse = false;

/** Turn the typing collapse on or off and tell the subscribed views. */
function setComposerCollapse(on: boolean) {
  if (composerCollapse === on) return;
  composerCollapse = on;
  prefs.notify();
}

/**
 * The phone header level to show: the saved level, or 1 while the composer has focus after
 * being focused at 0.
 */
export function getShownPhoneCollapseLevel(): PhoneCollapseLevel {
  const { phoneCollapseLevel } = getDoingPrefs();
  return composerCollapse && phoneCollapseLevel === 0 ? 1 : phoneCollapseLevel;
}

/** Read the shown phone header level and update when it changes. */
export function useShownPhoneCollapseLevel(): PhoneCollapseLevel {
  return useSyncExternalStore(prefs.subscribe, getShownPhoneCollapseLevel);
}

/** The phone composer got focus: at level 0, hide the board header without saving it. */
export function focusPhoneComposer(): void {
  if (getDoingPrefs().phoneCollapseLevel === 0) setComposerCollapse(true);
}

/** The phone composer lost focus: show the saved level again. */
export function blurPhoneComposer(): void {
  setComposerCollapse(false);
}

/**
 * Remember how much of the phone session header is visible on this device. A level the user
 * picks replaces the typing collapse, so it stays after the composer loses focus.
 */
export function setPhoneCollapseLevel(phoneCollapseLevel: PhoneCollapseLevel): void {
  const wasCollapsed = composerCollapse;
  const before = getDoingPrefs();
  composerCollapse = false;
  savePhoneCollapseLevel(phoneCollapseLevel);
  if (wasCollapsed && getDoingPrefs() === before) prefs.notify();
}

/** Move the shown phone header level one step by hand and remember the result. */
export function stepPhoneCollapseLevel(direction: 'up' | 'down'): void {
  setPhoneCollapseLevel(nextPhoneCollapseLevel(getShownPhoneCollapseLevel(), direction));
}

/** Move one level in the swipe direction, stopping at either end. */
export function nextPhoneCollapseLevel(
  level: PhoneCollapseLevel,
  direction: 'up' | 'down',
): PhoneCollapseLevel {
  if (direction === 'up') return level === 0 ? 1 : 2;
  return level === 2 ? 1 : 0;
}

/** Set one section's visibility without changing the other sections. */
export function setDoingSectionCollapsed(section: DoingSection, collapsed: boolean): void {
  prefs.change((prefs) =>
    prefs.collapsed[section] === collapsed
      ? prefs
      : { ...prefs, collapsed: { ...prefs.collapsed, [section]: collapsed } },
  );
}
