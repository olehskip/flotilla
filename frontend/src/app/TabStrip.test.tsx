// @vitest-environment jsdom
import { fireEvent, render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import { TabStrip } from './TabStrip';
import { openUrl } from './tabs';

vi.mock('../entities/sessions/board', () => ({
  useBoard: () => ({ board: { data: null }, workspaces: { data: null } }),
}));
vi.mock('./QuickSwitcher', () => ({ useOpenQuickSwitcher: () => vi.fn() }));

it('changes pin state only through the tab context menu', async () => {
  openUrl('/sessions/alpha', { background: true });
  render(<TabStrip />);
  const tab = screen.getByRole('tab');
  tab.scrollIntoView = vi.fn();
  fireEvent.keyDown(tab, { key: 'Enter' });
  expect(tab.getAttribute('aria-selected')).toBe('true');

  for (const action of ['Pin', 'Unpin']) {
    const title = `alpha (right-click to ${action.toLowerCase()})`;
    expect(tab.title).toBe(title);
    fireEvent.doubleClick(tab);
    expect(tab.title).toBe(title);
    fireEvent.contextMenu(tab);
    fireEvent.click(await screen.findByRole('menuitem', { name: `${action} tab` }));
  }
  expect(tab.title).toBe('alpha (right-click to pin)');
  expect(screen.getByRole('button', { name: 'Close alpha' })).toBeTruthy();
});
