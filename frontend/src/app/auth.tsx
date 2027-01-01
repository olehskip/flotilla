import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import { fetchAuthMe, type AuthMe } from '../api/auth';

type AuthContextValue = {
  auth: AuthMe | null;
  refresh: () => void;
};

const AuthContext = createContext<AuthContextValue>({
  auth: null,
  refresh: () => {},
});

/** Provide current auth status from `/auth/me` to the board UI. */
export function AuthProvider({ children }: { children: ReactNode }): ReactNode {
  const [auth, setAuth] = useState<AuthMe | null>(null);
  const [version, setVersion] = useState(0);
  const refresh = useCallback(() => setVersion((count) => count + 1), []);

  useEffect(() => {
    const controller = new AbortController();
    void fetchAuthMe(controller.signal)
      .then((nextAuth) => {
        if (!controller.signal.aborted) setAuth(nextAuth);
      })
      .catch(() => {
        // Keep current state when `/auth/me` fails transiently or is unavailable.
      });
    return () => controller.abort();
  }, [version]);

  const value = useMemo(() => ({ auth, refresh }), [auth, refresh]);
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

/** Read current auth status and refresh helper from `AuthProvider`. */
export function useAuth(): { auth: AuthMe | null; refresh: () => void } {
  return useContext(AuthContext);
}
