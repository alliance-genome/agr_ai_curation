import { getEnvVar } from '@/utils/env';

function reconnectDelay(key: string, defaultMs: number): number {
  const delay = Number(getEnvVar(key, String(defaultMs)));
  // Browsers store setTimeout delays as signed 32-bit milliseconds.
  if (!Number.isInteger(delay) || delay <= 0 || delay > 2 ** 31 - 1) {
    throw new Error(`${key} must fit a positive 32-bit timer delay in milliseconds`);
  }
  return delay;
}

/** Every subscription starts with a fresh database snapshot, followed by live events. */
export function subscribeToBatchProgress(
  batchId: string,
  onMessage: (event: MessageEvent<string>, stop: () => void) => boolean,
): () => void {
  const initialDelay = reconnectDelay('VITE_BATCH_STREAM_RECONNECT_INITIAL_MS', 1000);
  const maxDelay = reconnectDelay('VITE_BATCH_STREAM_RECONNECT_MAX_MS', 30000);
  if (initialDelay > maxDelay) {
    throw new Error('Batch stream initial reconnect delay exceeds its maximum');
  }
  let delay = initialDelay;
  let retryTimer: number | undefined;
  let source: EventSource | null = null;

  function disconnect() {
    if (source) {
      source.onmessage = null;
      source.onerror = null;
      source.close();
      source = null;
    }
  }

  function stop() {
    window.clearTimeout(retryTimer);
    disconnect();
  }

  function connect() {
    source = new EventSource(`/api/batches/${batchId}/stream`, { withCredentials: true });
    source.onmessage = (event) => {
      const acceptedProgressSnapshot = onMessage(event, stop);
      if (acceptedProgressSnapshot) delay = initialDelay;
    };
    source.onerror = () => {
      disconnect();
      retryTimer = window.setTimeout(connect, delay);
      delay = Math.min(delay * 2, maxDelay);
    };
  }

  connect();
  return stop;
}
