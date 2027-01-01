import { AutoComplete, Flex, Select } from 'antd';
import { useAction, useConfirmAction } from '#board-ui';
import { useMemo, useState } from 'react';
import {
  CLAUDE_MODELS,
  EFFORTS,
  can,
  driverModelOptions,
  type DriverModels,
  type Effort,
  type SessionRow,
} from './model';
import {
  modelInputWidth,
  phoneModelAlign,
  resolveCatalogModelId,
  splitModelEffort,
} from './modelEffort';
import { effortKey, modelKey, reloadKey, switchEffort, switchModel } from './operations';
import { useNarrow } from '../../ui/useNarrow';

/**
 * The session's model and effort as switches (switch-model-effort D12), each only when the driver
 * can switch it and the session runs. Drivers with `set_model` and effort-suffixed catalog models
 * (but without native `set_effort`) split into base model + Effort selectors that both call
 * `switchModel`.
 */
export function ModelEffort({
  session,
  refresh,
  reportedModels,
}: {
  session: SessionRow;
  refresh: () => Promise<unknown>;
  reportedModels?: DriverModels;
}) {
  const act = useAction();
  const confirm = useConfirmAction();
  const narrow = useNarrow();
  // The typed model while the box has focus; null shows the current one.
  const [typed, setTyped] = useState<string | null>(null);
  const { name } = session;
  const model = session.running && can(session, 'set_model');
  const nativeEffort = session.running && can(session, 'set_effort');
  const split = useMemo(
    () => splitModelEffort(reportedModels, session.model),
    [reportedModels, session.model],
  );
  const catalogSplit = model && !nativeEffort && split.hasEffortVariants;
  if (!model && !nativeEffort) return null;

  const reloading = session.reloading || confirm.pending(reloadKey(name));
  const modelPending = act.pending(modelKey(name));
  const effortPending = confirm.pending(effortKey(name));
  const text = typed?.trim() ?? '';
  const lowerText = text.toLowerCase();

  let choices: { value: string; label: string }[];
  let displayModel: string;
  if (catalogSplit) {
    choices = split.models
      .filter(
        ({ value, label }) =>
          label.toLowerCase().includes(lowerText) || value.toLowerCase().includes(lowerText),
      )
      .map(({ value, label }) => ({ value, label }));
    const currentBase = split.currentBase;
    if (
      currentBase &&
      currentBase.toLowerCase().includes(lowerText) &&
      !choices.some(({ value }) => value === currentBase)
    ) {
      choices.push({ value: currentBase, label: currentBase });
    }
    if (text && !choices.some(({ value }) => value === text)) {
      choices.unshift({ value: text, label: text });
    }
    displayModel = typed ?? split.currentBase;
  } else {
    const reported = driverModelOptions(reportedModels);
    const suggestions = reported ?? CLAUDE_MODELS.map((value) => ({ value, label: value }));
    choices = suggestions.filter(({ value, label }) =>
      reported ? label.toLowerCase().includes(lowerText) : value.includes(text),
    );
    const current = session.model ?? '';
    if (current && current.includes(text) && !choices.some(({ value }) => value === current)) {
      choices.push({ value: current, label: current });
    }
    if (text && !choices.some(({ value }) => value === text)) {
      choices.unshift({ value: text, label: text });
    }
    displayModel = typed ?? session.model ?? '';
  }

  const chooseModel = (next: string) => {
    setTyped(null);
    if (next !== session.model) void switchModel(act, name, next, refresh);
  };

  return (
    <Flex gap={8} align="center" className="flotilla-model-effort">
      {model && (
        <AutoComplete
          size="small"
          aria-label={`Model of ${name}`}
          style={{ width: modelInputWidth(displayModel) }}
          value={displayModel}
          placeholder="model"
          options={choices}
          popupMatchSelectWidth={false}
          popupAlign={narrow ? phoneModelAlign : undefined}
          defaultActiveFirstOption
          disabled={reloading || modelPending}
          onChange={(value: string) => setTyped(value)}
          onSelect={(value: string) => {
            if (catalogSplit) {
              const target = resolveCatalogModelId(
                split,
                value,
                split.currentEffort,
                reportedModels?.default,
              );
              chooseModel(target);
            } else {
              chooseModel(value);
            }
          }}
          onBlur={() => setTyped(null)}
        />
      )}
      {nativeEffort && (
        <Select<Effort>
          size="small"
          aria-label={`Effort of ${name}`}
          style={{ width: 90 }}
          value={(session.effort as Effort | null) ?? undefined}
          placeholder="effort"
          options={EFFORTS.map((value) => ({ value, label: value }))}
          popupMatchSelectWidth={false}
          loading={effortPending}
          disabled={reloading || effortPending}
          onChange={(next) => void switchEffort(confirm, session, next, refresh)}
        />
      )}
      {catalogSplit && split.currentEfforts.length > 0 && (
        <Select<string>
          size="small"
          aria-label={`Effort of ${name}`}
          style={{ width: 90 }}
          value={split.currentEffort ?? undefined}
          placeholder="effort"
          options={split.currentEfforts.map((value) => ({ value, label: value }))}
          popupMatchSelectWidth={false}
          loading={modelPending}
          disabled={reloading || modelPending}
          onChange={(nextEffort) => {
            const target = resolveCatalogModelId(
              split,
              split.currentBase,
              nextEffort,
              reportedModels?.default,
            );
            chooseModel(target);
          }}
        />
      )}
    </Flex>
  );
}
