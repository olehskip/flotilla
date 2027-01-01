import { EyeOutlined } from '@ant-design/icons';
import {
  createContext,
  lazy,
  Suspense,
  useContext,
  useEffect,
  useState,
  type ReactNode,
} from 'react';
import { ToolButton } from '../ui/HoverTooltip';
import { isSwitcherKey } from './quickSwitch';

export type PeekTarget = { name: string; delegate?: string };
const PeekContext = createContext<(target: PeekTarget) => void>(() => {});
const PeekDrawer = lazy(() => import('./PeekDrawer'));

export function usePeek() {
  return useContext(PeekContext);
}

export function PeekProvider({ children }: { children: ReactNode }) {
  const [target, setTarget] = useState<PeekTarget | null>(null);
  useEffect(() => {
    if (!target) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !event.isComposing) {
        event.preventDefault();
        event.stopPropagation();
        setTarget(null);
      } else if (isSwitcherKey(event)) setTarget(null);
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [target]);
  return (
    <PeekContext.Provider value={setTarget}>
      {children}
      {target && (
        <Suspense fallback={null}>
          <PeekDrawer key={JSON.stringify(target)} {...target} close={() => setTarget(null)} />
        </Suspense>
      )}
    </PeekContext.Provider>
  );
}

export function PeekButton({ name, delegate }: PeekTarget) {
  const peek = usePeek();
  const label = `Peek ${delegate ?? name}`;
  return (
    <ToolButton
      label={label}
      icon={<EyeOutlined />}
      onClick={(event) => {
        event.stopPropagation();
        peek({ name, delegate });
      }}
    >
      {delegate}
    </ToolButton>
  );
}
