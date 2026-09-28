import { useCallback, useEffect, useRef, useState } from "react";

import { ApiError } from "../api/client";
import { getJob } from "../api/endpoints";
import type { Job } from "../api/types";
import { isTerminal } from "../utils/format";

export const FAST_INTERVAL_MS = 1500;
export const SLOW_INTERVAL_MS = 5000;
const FAST_PHASE_MS = 30_000;
const MAX_CONSECUTIVE_ERRORS = 5;

export interface JobPolling {
  job: Job | null;
  error: unknown;
  /** Replace the job with a newer copy (e.g. the cancel response) and resume polling. */
  update: (job: Job) => void;
}

function isTransient(error: unknown): boolean {
  return (
    error instanceof ApiError && (error.status === 0 || error.status >= 500 || error.status === 429)
  );
}

/** Polls GET /jobs/{id} until the job is succeeded, failed or cancelled. Polling stops at a
 * terminal state, on a permanent error (e.g. 404), and when the component unmounts. */
export function useJobPolling(jobId: string): JobPolling {
  const [job, setJob] = useState<Job | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [generation, setGeneration] = useState(0);
  const latest = useRef<Job | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const startedAt = Date.now();
    let timer: number | undefined;
    let failures = 0;

    const schedule = () => {
      const delay = Date.now() - startedAt < FAST_PHASE_MS ? FAST_INTERVAL_MS : SLOW_INTERVAL_MS;
      timer = window.setTimeout(poll, delay * Math.min(2 ** failures, 8));
    };

    const poll = async () => {
      try {
        const current = await getJob(jobId, controller.signal);
        if (controller.signal.aborted) return;
        failures = 0;
        latest.current = current;
        setJob(current);
        setError(null);
        if (!isTerminal(current.status)) schedule();
      } catch (reason) {
        if (controller.signal.aborted) return;
        if (isTransient(reason) && failures < MAX_CONSECUTIVE_ERRORS) {
          failures += 1;
          schedule();
          return;
        }
        setError(reason);
      }
    };

    if (latest.current && latest.current.id === jobId && isTerminal(latest.current.status)) {
      return undefined; // nothing left to watch
    }
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [jobId, generation]);

  const update = useCallback((next: Job) => {
    latest.current = next;
    setJob(next);
    setGeneration((value) => value + 1);
  }, []);

  return { job, error, update };
}
