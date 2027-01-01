// @vitest-environment jsdom
import { render, screen } from '@testing-library/react';
import { expect, it, vi } from 'vitest';
import type { ResourceSettings } from './model';
import { ResourceControls } from './ResourceControls';

const baseSettings: ResourceSettings = {
  resource_mode: 'alert',
  resource_auto_stop: false,
  resource_oom_kill: true,
  resource_warn_mem_pct: 15,
  resource_warn_swap_gib: 8,
  resource_warn_load: 1.5,
  resource_warn_rss_pct: 25,
  resource_warn_cpu_pct: 50,
  resource_critical_mem_pct: 5,
  resource_critical_swap_gib: 32,
  resource_critical_load: 4,
};

it.each(['alert', 'off'] as const)('D7 shows the OOM checkbox in %s mode', (mode) => {
  render(
    <ResourceControls
      current={{ ...baseSettings, resource_mode: mode }}
      disabled={false}
      saving={false}
      error={null}
      onChange={vi.fn()}
      save={async () => true}
    />,
  );
  const checkbox = screen.getByRole<HTMLInputElement>('checkbox', { name: /oom/i });
  if (mode === 'alert') expect(checkbox.checked).toBe(true);
  else expect(checkbox.disabled).toBe(true);
});
