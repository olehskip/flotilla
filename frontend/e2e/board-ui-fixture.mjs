/* global document, window */
import { App } from 'antd';
import { act, createElement as h, StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { flushSync } from 'react-dom';
import { ApiError } from '../src/api/http';
import * as ui from '#board-ui';

let renderError;
const root = createRoot(document.body.appendChild(document.createElement('main')), {
  onUncaughtError(error) {
    renderError = error;
  },
});
const requests = [];
function read(signal) {
  const request = Promise.withResolvers();
  requests.push({ ...request, signal });
  return request.promise;
}
function Panel({ children }) {
  if (!ui.PanelRoot) throw new Error('Missing #board-ui export PanelRoot');
  return h(ui.PanelRoot, { brandColor: '#2f54eb', theme: {} }, h(App, null, children));
}
function mount(useProbe, { strict = false, panel = false } = {}) {
  function Probe() {
    window.current = useProbe();
    return null;
  }
  let child = h(Probe);
  if (strict) child = h(StrictMode, null, child);
  if (panel) child = h(Panel, null, child);
  flushSync(() => root.render(child));
  if (renderError) throw renderError;
}

Object.assign(window, { act, Panel, ApiError, ui, root, h, flushSync, requests, read, mount });
