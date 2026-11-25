import { useEffect, useRef } from "react";
import { healthy } from "./api";

/** While `waiting`, checks the backend now and then (less often over time) and calls `onBack` once it answers again. */
export function useReconnect(waiting: boolean, onBack: () => void) {
  const callback = useRef(onBack);
  useEffect(() => {
    callback.current = onBack;
  });
  useEffect(() => {
    if (!waiting) return;
    let stopped = false;
    let timer = 0;
    let tries = 0;
    const check = async () => {
      // No request from a hidden tab; waits 3 s, then doubles up to 60 s between checks
      if (document.hidden) {
        timer = window.setTimeout(check, 3000);
      } else if (await healthy()) {
        if (!stopped) callback.current();
      } else if (!stopped) {
        timer = window.setTimeout(check, Math.min(3000 * 2 ** tries++, 60_000));
      }
    };
    timer = window.setTimeout(check, 2000);
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [waiting]);
}
