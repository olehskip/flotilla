import { Alert, Button, Card, Flex, Input, Typography } from 'antd';
import { useState, type FormEvent, type ReactNode } from 'react';
import { loginLocal, sanitizeLocalNext, type AuthMode } from '../api/auth';
import { safeAuthLoginBase } from '../api/http';
import { Logo } from '../ui/Logo';
import { useDarkTheme } from './theme';

/** Clean sign-in card for `local` password login and `oidc` redirect sign-in. */
export function LoginView(props: {
  mode: AuthMode;
  loginUrl?: string | null;
  next?: string;
  initialError?: string | null;
  onSuccess?: (next: string) => void;
}): ReactNode {
  const dark = useDarkTheme();
  const params = new URLSearchParams(globalThis.window?.location?.search);
  const safeNext = sanitizeLocalNext(props.next ?? params.get('next'));
  const { initialError = params.get('error') } = props;
  const [credentials, setCredentials] = useState({ username: 'flotilla', password: '' });
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState(initialError);

  const oidcBase = safeAuthLoginBase(props.loginUrl) ?? '/auth/login';
  const oidcHref = `${oidcBase}?next=${encodeURIComponent(safeNext)}`;

  const handleSubmit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (submitting) return;
    const { username, password } = credentials;
    const trimmedUser = username.trim();
    if (!trimmedUser || !password) {
      setError('Enter username and password');
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      const result = await loginLocal(trimmedUser, password, safeNext);
      const destination = sanitizeLocalNext(result.next || safeNext);
      if (props.onSuccess) {
        props.onSuccess(destination);
      } else if (typeof window !== 'undefined' && window.location) {
        window.location.assign(destination);
      }
    } catch (caught) {
      setError(caught instanceof Error ? caught.message : 'Sign in failed');
    } finally {
      setSubmitting(false);
    }
  };

  function field(name: keyof typeof credentials, label: string) {
    const id = `flotilla-login-${name}`;
    const Control = name === 'password' ? Input.Password : Input;
    const onChange = ({ target: { value } }: React.ChangeEvent<HTMLInputElement>) =>
      setCredentials((previous) => ({ ...previous, [name]: value }));
    const autoComplete = name === 'password' ? 'current-password' : name;
    const props = { id, name, autoComplete, value: credentials[name], onChange };
    return (
      <div className="flotilla-login-field">
        <label className="flotilla-login-label" htmlFor={id}>
          {label}
        </label>
        <Control size="large" {...props} />
      </div>
    );
  }
  return (
    <div className="flotilla-login-page">
      <Card className="flotilla-login-card">
        <Flex vertical gap={20}>
          <Flex vertical gap={4}>
            <strong className="flotilla-login-brand">
              <Logo dark={dark} size={30} />
              <span>flotilla</span>
            </strong>
            <Typography.Text type="secondary">
              {props.mode === 'oidc'
                ? 'Sign in with your identity provider to continue.'
                : 'Sign in to continue to the board.'}
            </Typography.Text>
          </Flex>

          {error && <Alert type="error" showIcon title={error} />}

          {props.mode === 'oidc' ? (
            <Button type="primary" size="large" block href={oidcHref}>
              Sign in
            </Button>
          ) : (
            <form onSubmit={(event) => void handleSubmit(event)}>
              <input type="hidden" name="next" value={safeNext} />
              <Flex vertical gap={16}>
                {field('username', 'Username')}
                {field('password', 'Password')}
                <Button type="primary" htmlType="submit" size="large" block loading={submitting}>
                  Sign in
                </Button>
              </Flex>
            </form>
          )}
        </Flex>
      </Card>
    </div>
  );
}
