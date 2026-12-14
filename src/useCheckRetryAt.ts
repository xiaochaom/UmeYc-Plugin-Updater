import { useEffect, useState } from 'react';

export function useCheckRetryAt(retryAt = 0) {
  const [now, setNow] = useState(Date.now);
  const blockedUntil = retryAt * 1000 > Math.max(now, Date.now()) ? retryAt : 0;
  useEffect(() => {
    if (!blockedUntil) return;
    const delay = Math.max(1, blockedUntil * 1000 - Date.now());
    const timer = window.setTimeout(() => setNow(Date.now()), Math.min(delay, 2_147_483_647));
    return () => window.clearTimeout(timer);
  }, [blockedUntil, now]);
  return blockedUntil;
}
