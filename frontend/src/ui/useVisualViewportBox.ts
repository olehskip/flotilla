import { useEffect, useState } from 'react';

/** Track the visual viewport while a phone keyboard shrinks or shifts it, else null. */
export function useVisualViewportBox(enabled: boolean) {
  const [box, setBox] = useState<{ top: number; height: number } | null>(null);
  useEffect(() => {
    if (!enabled) {
      setBox(null);
      return;
    }
    const update = () => {
      const vv = window.visualViewport;
      if (
        !vv ||
        (vv.scale ?? 1) > 1.05 ||
        (window.innerHeight - vv.height <= 40 && vv.offsetTop <= 2)
      ) {
        setBox(null);
        return;
      }
      const top = Math.max(0, Math.round(vv.offsetTop));
      const height = Math.floor(vv.height);
      setBox((current) =>
        current && current.top === top && current.height === height ? current : { top, height },
      );
    };
    update();
    const vv = window.visualViewport;
    window.addEventListener('resize', update);
    vv?.addEventListener('resize', update);
    vv?.addEventListener('scroll', update);
    return () => {
      window.removeEventListener('resize', update);
      vv?.removeEventListener('resize', update);
      vv?.removeEventListener('scroll', update);
    };
  }, [enabled]);
  return box;
}
