import { useCallback, useEffect, useState } from "react";

export interface AsyncState<T> {
  /** The latest loaded value (kept while a reload is in flight). */
  data: T | null;
  error: unknown;
  loading: boolean;
  reload: () => void;
}

interface Settled<T> {
  key: string;
  data: T | null;
  error: unknown;
}

/** Loads data for a page; a change in `deps` (primitives) or `reload()` loads again.
 * Responses for a superseded request are ignored. */
export function useAsync<T>(load: () => Promise<T>, deps: readonly unknown[]): AsyncState<T> {
  const [version, setVersion] = useState(0);
  const key = JSON.stringify([...deps, version]);
  const [settled, setSettled] = useState<Settled<T>>({ key: "", data: null, error: null });

  useEffect(() => {
    let active = true;
    load().then(
      (data) => {
        if (active) setSettled({ key, data, error: null });
      },
      (error: unknown) => {
        if (active) setSettled((previous) => ({ key, data: previous.data, error }));
      },
    );
    return () => {
      active = false;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `key` encodes the caller's deps
  }, [key]);

  const reload = useCallback(() => setVersion((value) => value + 1), []);
  const loading = settled.key !== key;
  return { data: settled.data, error: loading ? null : settled.error, loading, reload };
}
