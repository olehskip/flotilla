// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react';
import { expect, it, vi } from 'vitest';

async function settings(phone: boolean, saved?: string) {
  vi.resetModules();
  localStorage.clear();
  if (saved !== undefined) localStorage.setItem('flotilla.notify', saved);
  const media = window.matchMedia('(max-width: 599px)');
  Object.defineProperty(media, 'matches', { value: phone, writable: true });
  const query = vi.spyOn(window, 'matchMedia').mockReturnValue(media);
  const { useNotifyPrefs, setPrefs } = await import('./prefs');
  const { result } = renderHook(useNotifyPrefs);
  expect(query).toHaveBeenCalledWith('(max-width: 599px)');
  return {
    result,
    setPrefs,
    resize(matches: boolean) {
      act(() => {
        Object.assign(media, { matches });
        media.dispatchEvent(Object.assign(new Event('change'), { matches }));
      });
    },
  };
}
const savedPrefs = () => JSON.parse(localStorage.getItem('flotilla.notify')!);

it.each([true, false])(
  'D5-D6 applies defaults on invalid data and honors explicit choices, phone=%s',
  async (phone) => {
    for (const saved of [
      undefined,
      '{bad',
      '[]',
      '123',
      '{"on":false}',
      '{"messages":"yes"}',
      '{"messages":true}',
    ]) {
      const { result } = await settings(phone, saved);
      expect(result.current.messages).toBe(!phone);
      expect(result.current.alerts.agent_alert).toBe(true);
    }
    for (const saved of [
      { messages: false },
      { messages: false, messagesChosen: true },
      { messages: true, messagesChosen: true },
    ]) {
      const { result } = await settings(phone, JSON.stringify(saved));
      expect(result.current.messages).toBe(saved.messages);
    }
  },
);

it.each([undefined, '{"messages":true,"on":true}'])(
  'D7 tracks viewport changes after unrelated updates to %s',
  async (saved) => {
    const { result, setPrefs, resize } = await settings(false, saved);
    act(() => setPrefs({ on: false }));
    expect(result.current).toMatchObject({ on: false, messages: true });
    expect(savedPrefs().on).toBe(false);
    for (const key of ['messages', 'messagesChosen']) expect(savedPrefs()).not.toHaveProperty(key);
    resize(true);
    expect(result.current).toMatchObject({ on: false, messages: false });
    resize(false);
    expect(result.current.messages).toBe(true);
    act(() => setPrefs({ mutedUntil: 99999 }));
    for (const key of ['messages', 'messagesChosen']) expect(savedPrefs()).not.toHaveProperty(key);
    resize(true);
    expect(result.current.messages).toBe(false);
  },
);

it.each([false, true])('D8 keeps an explicit choice of %s through resizes', async (messages) => {
  const { result, setPrefs, resize } = await settings(messages);
  act(() => setPrefs({ messages }));
  expect(savedPrefs()).toMatchObject({ messages, messagesChosen: true });
  for (const narrow of [false, true]) {
    resize(narrow);
    expect(result.current.messages).toBe(messages);
  }
});

it('D1 enables new message alerts by default', async () => {
  const { result } = await settings(false);
  expect(result.current.alerts.new_message).toBe(true);
});
