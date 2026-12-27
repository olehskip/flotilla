import { LockOutlined } from '@ant-design/icons';
import { formatTimestamp, useAction } from '#board-ui';
import { Button, Card, Checkbox, Flex, Input, Tag, Typography, type ButtonProps } from 'antd';
import { createElement, useEffect, useState, type MouseEvent } from 'react';
import { useOptionalNotify } from '../notify/NotifyProvider';
import { declineSecretRequest, provideSecretRequest, revokeSecretRequest } from '../notify/model';
import type { SecretRequest, SecretRequestState } from './chat';

const order = { pending: 0, provided: 1, declined: 1, revoked: 2 };
const colors: Partial<Record<SecretRequestState, string>> = {
  pending: 'warning',
  provided: 'success',
};
const row = { gap: 8, align: 'center', wrap: true } as const;
const keepFocus = (event: MouseEvent) => event.preventDefault();
const { Text } = Typography;
const messageClass = 'flotilla-message-text pk-break';

export function SecretStateTag({ state }: { state: SecretRequestState }) {
  return <Tag color={colors[state]}>{state}</Tag>;
}

function timestamp(label: string, ts: string | null) {
  return ts && <Text type="secondary">{`${label} ${formatTimestamp(ts)}`}</Text>;
}

/** Keep the secret only in local state and clear it before submitting or declining. */
export function SecretRequestCard({
  request,
  onDone,
}: {
  request: SecretRequest;
  onDone?: () => Promise<unknown> | void;
}) {
  const act = useAction();
  const notify = useOptionalNotify();
  const [value, setValue] = useState('');
  const [writeFile, setWriteFile] = useState(Boolean(request.target_file));
  const [reason, setReason] = useState<string | null>(null);
  const [result, setResult] = useState<SecretRequest | null>(null);
  const current =
    result?.id === request.id && order[result.state] > order[request.state] ? result : request;
  const { id, label, state, env_var, target_file, decline_reason, description } = current;

  useEffect(() => {
    setValue('');
    setWriteFile(Boolean(request.target_file));
    setReason(null);
    setResult(null);
  }, [request.id, request.target_file]);

  useEffect(() => {
    if (state !== 'pending') {
      setValue('');
      setReason(null);
    }
  }, [state]);

  useEffect(() => () => setValue(''), []);

  const provideKey = `secret-provide:${id}`;
  const declineKey = `secret-decline:${id}`;
  const revokeKey = `secret-revoke:${id}`;
  const keys = [provideKey, declineKey, revokeKey];
  const busy = keys.some(act.pending);
  const error = keys.map(act.error).find((message) => message !== null);

  type Send = (signal: AbortSignal) => Promise<SecretRequest>;
  async function run(key: string, name: string, send: Send) {
    if (busy) return;
    if (key !== revokeKey) setValue('');
    for (const other of keys) if (other !== key) act.clearError(other);
    const outcome = await act.run(key, send, {
      name,
      target: label,
      timeoutMs: 15_000,
      success: null,
      inlineError: true,
      refresh: () => Promise.all([onDone?.(), notify?.refreshAlerts()]),
    });
    if (outcome.status === 'ok') {
      setResult(outcome.value);
      if (key === declineKey) setReason(null);
    }
  }

  const provide = () => {
    if (value.trim())
      void run(provideKey, 'Provide secret for', (signal) =>
        provideSecretRequest(id, value, Boolean(target_file && writeFile), signal),
      );
  };
  const decline = (why: string | null) => () =>
    void run(declineKey, 'Decline secret request', (signal) =>
      declineSecretRequest(id, why, signal),
    );
  const revoke = () =>
    void run(revokeKey, 'Revoke secret', (signal) => revokeSecretRequest(id, signal));
  const showReason = () => {
    setValue('');
    setReason('');
  };
  function button(text: string, onClick: () => void, props: ButtonProps = {}) {
    return createElement(Button, { disabled: busy, onClick, ...props }, text);
  }
  const declining = act.pending(declineKey);
  const declineProps = { danger: true, loading: declining };
  const revokeProps = { danger: true, size: 'small', loading: act.pending(revokeKey) } as const;
  const title = (
    <Flex {...row}>
      <LockOutlined />
      <span>Secret request</span>
      <SecretStateTag state={state} />
      <span className="pk-mono pk-text-secondary">{id}</span>
    </Flex>
  );
  const variable = <code className="pk-mono">{env_var}</code>;
  return (
    <Card size="small" title={title}>
      <Flex vertical gap={8}>
        <strong className={messageClass}>{label}</strong>
        {description && (
          <Text type="secondary" className={messageClass}>
            {description}
          </Text>
        )}
        <Flex {...row}>
          <span className="pk-text-secondary">Env var</span>
          {variable}
        </Flex>
        {state === 'pending' && (
          <>
            <div data-question-fields>
              <Input.Password
                aria-label={`Secret value for ${label}`}
                placeholder={`Enter ${label}`}
                autoComplete="off"
                value={value}
                disabled={busy}
                onChange={(event) => {
                  setValue(event.target.value);
                  act.clearError(provideKey);
                  act.clearError(declineKey);
                }}
                onPressEnter={provide}
              />
            </div>
            {target_file && (
              <Checkbox
                checked={writeFile}
                disabled={busy}
                onChange={(event) => setWriteFile(event.target.checked)}
              >
                Also write {variable} to <code className="pk-mono">{target_file}</code>
              </Checkbox>
            )}
            <Flex {...row}>
              {button('Provide', provide, {
                type: 'primary',
                disabled: !value.trim() || busy,
                loading: act.pending(provideKey),
                onMouseDown: keepFocus,
              })}
              {button('Decline', decline(null), {
                loading: declining && reason === null,
                onMouseDown: keepFocus,
              })}
              {reason === null &&
                button('Decline with reason', showReason, { type: 'link', size: 'small' })}
            </Flex>
            {reason !== null && (
              <Flex {...row} data-question-fields>
                <Input
                  aria-label={`Decline reason for ${label}`}
                  placeholder="Optional reason for declining"
                  maxLength={500}
                  value={reason}
                  disabled={busy}
                  onChange={(event) => {
                    setReason(event.target.value);
                    act.clearError(declineKey);
                  }}
                  onPressEnter={decline(reason)}
                  style={{ flex: '1 1 200px' }}
                />
                {button('Confirm decline', decline(reason), declineProps)}
                {button('Cancel', () => setReason(null))}
              </Flex>
            )}
            <Text type="secondary">
              Stored only in a mode 0600 file; never logged or pasted into chat.
            </Text>
          </>
        )}
        {state === 'provided' && (
          <>
            {current.file_path && (
              <Flex {...row} align="baseline">
                <span className="pk-text-secondary">File</span>
                <code className="pk-mono pk-break">{current.file_path}</code>
              </Flex>
            )}
            {current.target_file_written && target_file && (
              <Flex {...row}>
                <Tag color="blue">Target file updated</Tag>
                <code className="pk-mono pk-break">{target_file}</code>
              </Flex>
            )}
            <Flex {...row} justify="space-between">
              {timestamp('Provided', current.provided_ts)}
              {button('Revoke', revoke, revokeProps)}
            </Flex>
          </>
        )}
        {state === 'declined' && timestamp('Declined', current.declined_ts)}
        {state === 'declined' && decline_reason && (
          <Text className={messageClass}>Reason: {decline_reason}</Text>
        )}
        {state === 'revoked' && timestamp('Revoked', current.revoked_ts)}
        {error && (
          <Text type="danger" className="pk-break">
            {error}
          </Text>
        )}
      </Flex>
    </Card>
  );
}
