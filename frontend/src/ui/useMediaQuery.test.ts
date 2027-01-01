import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { expect, it } from 'vitest';
import { useMediaQuery } from './useMediaQuery';

it('D2 returns false during server rendering without window', () => {
  function Probe() {
    return String(useMediaQuery('(min-width: 1280px)'));
  }
  expect(renderToStaticMarkup(createElement(Probe))).toBe('false');
});
