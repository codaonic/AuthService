// One live connection for the whole console (GET /admin/api/stream). Pages
// subscribe with useLiveEvents() and update themselves as things happen,
// instead of waiting for a refresh.
import { createContext, ReactNode, useContext, useEffect, useRef, useState } from "react";
import { AuditEvent } from "./api";

/** "resync": the connection came back after a drop; reload what's shown, as
 * events from while it was down were missed. */
export type LiveMessage = AuditEvent | "resync";
type Listener = (message: LiveMessage) => void;
export type LiveStatus = "connecting" | "live" | "reconnecting";

interface LiveContextValue {
  subscribe: (listener: Listener) => () => void;
  status: LiveStatus;
}

const LiveContext = createContext<LiveContextValue>({ subscribe: () => () => {}, status: "connecting" });

export function LiveEventsProvider({ children }: { children: ReactNode }) {
  const listeners = useRef(new Set<Listener>());
  const [status, setStatus] = useState<LiveStatus>("connecting");

  useEffect(() => {
    // EventSource reconnects by itself after a dropped connection (the
    // server asks for 3 seconds), but gives up for good when a reconnect is
    // answered with an error -- a 401 once the session has ended, or a 502
    // from a proxy while the server restarts. Then this opens a new one,
    // waiting longer each time, or goes to sign-in if the session is gone.
    let source: EventSource | null = null;
    let retry: number | undefined;
    let attempts = 0;
    let dropped = false;
    let stopped = false;
    const emit = (m: LiveMessage) => listeners.current.forEach((l) => l(m));

    const connect = () => {
      source = new EventSource("/admin/api/stream");
      source.onopen = () => {
        attempts = 0;
        setStatus("live");
        if (dropped) emit("resync");
        dropped = false;
      };
      source.onerror = async () => {
        dropped = true;
        setStatus("reconnecting");
        if (source?.readyState !== EventSource.CLOSED || stopped) return;
        const me = await fetch("/admin/api/me", { credentials: "same-origin" }).catch(() => null);
        if (stopped) return;
        if (me?.status === 401) {
          window.location.assign("/admin/login");
          return;
        }
        attempts += 1;
        retry = window.setTimeout(connect, Math.min(30_000, 2_000 * 2 ** Math.min(attempts, 4)));
      };
      source.onmessage = (e) => {
        try {
          emit(JSON.parse(e.data) as AuditEvent);
        } catch {
          /* not an event -- ignore */
        }
      };
    };

    connect();
    return () => {
      stopped = true;
      window.clearTimeout(retry);
      source?.close();
    };
  }, []);

  const subscribe = (listener: Listener) => {
    listeners.current.add(listener);
    return () => {
      listeners.current.delete(listener);
    };
  };

  return <LiveContext.Provider value={{ subscribe, status }}>{children}</LiveContext.Provider>;
}

/** Calls `handler` for every live event, always with the page's latest state. */
export function useLiveEvents(handler: Listener) {
  const { subscribe } = useContext(LiveContext);
  const latest = useRef(handler);
  latest.current = handler;
  useEffect(() => subscribe((m) => latest.current(m)), [subscribe]);
}

export function useLiveStatus(): LiveStatus {
  return useContext(LiveContext).status;
}

/** A small "Live" / "Reconnecting…" note for page headers. */
export function LiveIndicator() {
  const status = useLiveStatus();
  return (
    <span className={`live-indicator live-indicator--${status}`} role="status">
      <span className="live-indicator__dot" aria-hidden="true" />
      {status === "live" ? "Updating live" : status === "reconnecting" ? "Reconnecting…" : "Connecting…"}
    </span>
  );
}

/** Runs `fn` once things go quiet for `ms`, so a burst of events causes one reload. */
export function useDebounced(fn: () => void, ms: number) {
  const timer = useRef<ReturnType<typeof setTimeout>>();
  const latest = useRef(fn);
  latest.current = fn;
  useEffect(() => () => clearTimeout(timer.current), []);
  return () => {
    clearTimeout(timer.current);
    timer.current = setTimeout(() => latest.current(), ms);
  };
}
