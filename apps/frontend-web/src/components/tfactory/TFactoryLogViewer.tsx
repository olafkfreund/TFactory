/**
 * TFactory log viewer — Task 10 (#11) commit 4.
 *
 * Connects to ws(s)://.../api/tfactory/tasks/{spec_id}/logs/stream and
 * renders the JSON payload the backend (Task 9 commit 3) sends on
 * connect:
 *
 *   {
 *     "spec_id": "<id>",
 *     "captured_at": "<iso>",
 *     "files": {
 *       "planner": ["line1", "line2", ...],
 *       "gen_functional": [...],
 *       "evaluator": [...],
 *       ...
 *     }
 *   }
 *
 * The component injects a ``wsFactory`` prop so tests can swap in a
 * FakeWebSocket. URL construction uses VITE_WS_BASE_URL when set,
 * else derives ws(s):// from window.location.
 */

import { useEffect, useMemo, useRef, useState } from 'react';
import { AlertTriangle, Loader2, Plug, Unplug } from 'lucide-react';
import { useTranslation } from 'react-i18next';

// ── WS URL helper ────────────────────────────────────────────────────

/**
 * Build the absolute WebSocket URL for the log stream.
 *
 * Resolution order:
 *   1. ``VITE_WS_BASE_URL`` env (e.g., "ws://api.example.com:3102") +
 *      "/api/tfactory/tasks/{spec_id}/logs/stream".
 *   2. ``window.location`` — promote http(s) → ws(s); same host + port.
 *
 * Exposed for testing.
 */
export function buildLogStreamUrl(
  specId: string,
  envBase?: string,
  location?: { protocol: string; host: string },
  projectId?: string,
): string {
  const path = `/api/tfactory/tasks/${specId}/logs/stream${projectId ? `?project_id=${encodeURIComponent(projectId)}` : ''}`;
  if (envBase) {
    // Allow caller to omit trailing slash; we always join with /api/...
    const cleanBase = envBase.replace(/\/+$/, '');
    return `${cleanBase}${path}`;
  }
  const loc = location ?? (typeof window !== 'undefined' ? window.location : null);
  if (!loc) return path;
  const proto = loc.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${loc.host}${path}`;
}

// ── Connection state ─────────────────────────────────────────────────

export type WsState = 'connecting' | 'open' | 'closed' | 'error';

interface Props {
  specId: string;
  projectId?: string;
  /** Test seam: replace ``new WebSocket(url)``. */
  wsFactory?: (url: string) => WebSocket;
  /** Test seam: pin an env-style base. Otherwise reads VITE_WS_BASE_URL. */
  wsBaseUrl?: string;
  /** The parent's poll answer: each new value asks for a fresh snapshot. */
  refreshOn?: unknown;
  /** The run has ended, so no new lines are expected. */
  ended?: boolean;
}

// ── Log payload shape (mirrors backend tail_log_payload) ────────────

interface LogStreamPayload {
  spec_id: string;
  captured_at: string;
  files: Record<string, string[]>;
}

// Three of the detail poll's default periods.
const LIVE_MS = 15_000;

// ── Component ────────────────────────────────────────────────────────

export function TFactoryLogViewer({
  specId, projectId, wsFactory, wsBaseUrl, refreshOn, ended,
}: Props) {
  const { t } = useTranslation('common');
  const [state, setState] = useState<WsState>('connecting');
  const [payload, setPayload] = useState<LogStreamPayload | null>(null);
  const [error, setError] = useState<string | null>(null);

  // We use a ref for the socket so cleanup can close it even after
  // unmount, without React warnings about state-in-cleanup.
  const socketRef = useRef<WebSocket | null>(null);
  // True only while the latest snapshot brought lines the one before did not.
  const [live, setLive] = useState(false);
  const lastFiles = useRef<string | null>(null);
  const refreshRef = useRef<() => void>(() => {});
  const endedRef = useRef(ended);
  endedRef.current = ended;

  // Failing detail polls stop the refreshes, so "Live" expires on its own.
  useEffect(() => {
    if (!live) return;
    const timer = setTimeout(() => {
      setLive(false);
    }, LIVE_MS);
    return () => {
      clearTimeout(timer);
    };
  }, [live, payload]);

  const envBase = useMemo(() => {
    if (wsBaseUrl !== undefined) return wsBaseUrl;
    try {
      return (import.meta.env?.VITE_WS_BASE_URL as string | undefined) ?? undefined;
    } catch {
      return undefined;
    }
  }, [wsBaseUrl]);

  useEffect(() => {
    const url = buildLogStreamUrl(specId, envBase, undefined, projectId);
    const factory = wsFactory ?? ((u: string) => new WebSocket(u));

    // Reconnect-with-backoff: a dropped log stream (proxy idle-timeout, network
    // blip, pod restart) should silently re-establish rather than die. Terminal
    // server codes (4001/4003 auth, 4400 invalid spec, 4404 missing task) are NOT retried —
    // reconnecting would just fail identically. `disposed` stops any pending
    // reconnect from firing after unmount.
    let disposed = false;
    let attempt = 0;
    let handshakeFailures = 0;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;

    // No retry until a refresh, so leave a plain closed line, not an alert or spinner.
    const park = () => {
      parked = true;
      setState('closed');
      setError(null);
    };

    const scheduleReconnect = () => {
      if (disposed) return;
      // 1s, 2s, 4s … capped at 30s.
      const delay = Math.min(30_000, 1_000 * 2 ** attempt);
      attempt += 1;
      setState('connecting');
      reconnectTimer = setTimeout(() => {
        // Hidden since the drop: wait for the next refresh.
        if (document.visibilityState === 'hidden') park();
        else connect();
      }, delay);
    };

    lastFiles.current = null;
    setLive(false);

    // The server sends one snapshot per connection, so a refresh reconnects.
    // A socket still waiting for its snapshot is left to finish, then refreshed.
    let stale = false;
    let got = false;
    // Dropped while hidden or after the run ended: the next refresh reconnects.
    let parked = false;
    refreshRef.current = () => {
      const old = socketRef.current;
      if (disposed || !old) return;
      if (parked) {
        parked = false;
        connect(true);
        return;
      }
      if (old.readyState > WebSocket.OPEN) return;
      if (!got) {
        stale = true;
        return;
      }
      old.onopen = old.onmessage = old.onerror = old.onclose = null;
      old.close();
      connect(true);
    };

    function connect(quiet = false) {
      if (disposed) return;
      let socket: WebSocket;
      try {
        socket = factory(url);
      } catch (err) {
        // A construction throw is a hard, repeatable failure (bad URL / no
        // WebSocket) — surface it rather than loop on reconnect.
        setError(err instanceof Error ? err.message : String(err));
        setState('error');
        return;
      }
      socketRef.current = socket;
      let opened = false;
      stale = false;
      got = false;

      if (!quiet) setState('connecting');
      setError(null);

      socket.onopen = () => {
        opened = true;
        attempt = 0; // healthy connection — reset backoff
        handshakeFailures = 0;
        setState('open');
      };

      socket.onmessage = (ev: MessageEvent) => {
        got = true;
        try {
          const data = typeof ev.data === 'string' ? ev.data : '';
          const parsed = JSON.parse(data) as LogStreamPayload;
          setPayload(parsed);
          const files = JSON.stringify(parsed.files);
          setLive(lastFiles.current !== null && lastFiles.current !== files);
          lastFiles.current = files;
          setError(null);
          if (stale) {
            stale = false;
            refreshRef.current();
          }
        } catch (err) {
          setError(`Failed to parse log payload: ${err instanceof Error ? err.message : err}`);
          // Treat as error state so the UI shows the alert clearly
          setState('error');
        }
      };

      socket.onerror = () => {
        setState('error');
        setError('WebSocket error');
      };

      socket.onclose = (ev: CloseEvent) => {
        setLive(false);
        if (ev.code === 4001 || ev.code === 4003) {
          setState('error');
          setError(t('errors.signInAgain'));
          return;
        }
        // Known failures are terminal: surface them and stop.
        if (ev.code === 4400) {
          setState('error');
          setError('Invalid spec_id');
          return;
        }
        if (ev.code === 4404) {
          setState('error');
          setError(`Task not found: ${specId}`);
          return;
        }
        // A clean close (1000) is intentional/terminal — stay closed.
        if (ev.code === 1000) {
          setState('closed');
          return;
        }
        if (!opened && ++handshakeFailures >= 3) {
          setState('error');
          setError(t('errors.signInAgain'));
          return;
        }
        // Abnormal close (1006 idle-timeout, network drop, pod restart) →
        // retry with backoff so the live stream re-establishes itself.
        setState('closed');
        if (document.visibilityState === 'hidden' || (endedRef.current && got)) {
          park();
          return;
        }
        scheduleReconnect();
      };
    }

    connect();

    return () => {
      disposed = true;
      if (reconnectTimer !== null) clearTimeout(reconnectTimer);
      const socket = socketRef.current;
      try {
        if (socket && (socket.readyState === WebSocket.OPEN
          || socket.readyState === WebSocket.CONNECTING)) {
          socket.close();
        }
      } catch {
        // ignore
      }
      socketRef.current = null;
    };
  }, [specId, projectId, envBase, wsFactory, t]);

  // Not on mount: the first connection is already a fresh one.
  const seen = useRef(refreshOn);
  useEffect(() => {
    if (seen.current === refreshOn) return;
    seen.current = refreshOn;
    refreshRef.current();
  }, [refreshOn]);

  // ── Render ───────────────────────────────────────────────────────

  return (
    <div
      data-testid="tfactory-log-viewer"
      data-ws-state={state}
      className="flex flex-col gap-2"
    >
      <StatusLine state={state} error={error} live={live && !ended} ended={ended} />
      {payload ? (
        <LogPanels payload={payload} />
      ) : (
        <NoPayloadPlaceholder state={state} />
      )}
    </div>
  );
}

// ── Subcomponents ────────────────────────────────────────────────────

function StatusLine({ state, error, live, ended }: {
  state: WsState;
  error: string | null;
  live: boolean;
  ended?: boolean;
}) {
  if (state === 'connecting') {
    return (
      <div role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
        <Loader2 className="h-3 w-3 animate-spin" aria-hidden />
        Connecting to log stream…
      </div>
    );
  }
  if (state === 'open') {
    return (
      <div data-testid="ws-status-open" className="flex items-center gap-2 text-sm text-success">
        <Plug className="h-3 w-3" aria-hidden />
        {live ? 'Live' : ended ? 'Run finished' : 'Connected — no new lines'}
      </div>
    );
  }
  if (state === 'closed' && !error) {
    return (
      <div data-testid="ws-status-closed" className="flex items-center gap-2 text-sm text-muted-foreground">
        <Unplug className="h-3 w-3" aria-hidden />
        Connection closed
      </div>
    );
  }
  // error or closed-with-reason
  return (
    <div role="alert" className="flex items-center gap-2 text-sm text-destructive">
      <AlertTriangle className="h-3 w-3" aria-hidden />
      {error ?? 'WebSocket error'}
    </div>
  );
}

function NoPayloadPlaceholder({ state }: { state: WsState }) {
  if (state === 'connecting') return null;
  return (
    <p className="text-xs italic text-muted-foreground">
      No log data received yet.
    </p>
  );
}

function LogPanels({ payload }: { payload: LogStreamPayload }) {
  const fileNames = Object.keys(payload.files).sort();
  if (fileNames.length === 0) {
    return (
      <p
        data-testid="log-files-empty"
        className="text-xs italic text-muted-foreground"
      >
        No log files yet — agents haven't produced output for this task.
      </p>
    );
  }
  return (
    <div className="flex flex-col gap-3">
      {fileNames.map((name) => (
        <section
          key={name}
          data-testid={`log-section-${name}`}
          className="rounded border border-border bg-muted"
        >
          <header className="border-b border-border px-3 py-1 font-mono text-xs text-foreground">
            {name}.log
          </header>
          <pre
            data-testid={`log-content-${name}`}
            className="max-h-80 overflow-auto whitespace-pre-wrap p-3 text-xs"
          >
            {payload.files[name].join('\n')}
          </pre>
        </section>
      ))}
    </div>
  );
}
