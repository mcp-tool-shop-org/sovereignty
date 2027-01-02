// Daemon connection Context provider per docs/v2.1-tauri-shell.md §8.
//
// Lifecycle: on mount, fetch status → if running attach, otherwise auto-start
// with --readonly (default per spec §4). Routes consume via useDaemon().

import { type ReactNode, createContext, useCallback, useContext, useEffect, useState } from "react";
import { formatError } from "../lib/errorFormat";
import { daemonStart, daemonStatus, daemonStop, getDaemonConfig } from "../lib/invoke";
import type { DaemonConfig, DaemonState, DaemonStatus, XRPLNetwork } from "../types/daemon";

/** Compose a typed daemon/shell error into one rendered string. Until the
 *  banner UI is split into separate message + hint slots, the hint trails
 *  the message in the same `error` field — surfaces the recovery copy that
 *  was previously dropped by `String(e)`. WEB-UI-C-007. */
function renderTypedError(e: unknown): string {
  const { message, hint } = formatError(e);
  return hint ? `${message} — ${hint}` : message;
}

export type DaemonUiStatus = "loading" | DaemonState | "error";

export interface DaemonContextValue {
  status: DaemonUiStatus;
  config: DaemonConfig | null;
  /** Whether the running daemon was launched by this desktop shell (`null` when not running/loading, `false` when external or missing — fail-closed). */
  startedByShell: boolean | null;
  error: string | null;
  startDaemon: (readonly: boolean, network?: XRPLNetwork) => Promise<void>;
  stopDaemon: () => Promise<void>;
  refresh: () => Promise<DaemonStatus | null>;
}

const DaemonContext = createContext<DaemonContextValue | null>(null);

export interface DaemonProviderProps {
  children: ReactNode;
  /** Test seam: skip the auto-start effect so unit tests can drive lifecycle. */
  autoStart?: boolean;
}

export function DaemonProvider({ children, autoStart = true }: DaemonProviderProps) {
  const [status, setStatus] = useState<DaemonUiStatus>("loading");
  const [config, setConfig] = useState<DaemonConfig | null>(null);
  const [startedByShell, setStartedByShell] = useState<boolean | null>(null);
  const [error, setError] = useState<string | null>(null);

  const refresh = useCallback(async (): Promise<DaemonStatus | null> => {
    try {
      const s = await daemonStatus();
      setStatus(s.state);
      setConfig(s.config ?? null);
      // Fail closed: an old shell binary omitting started_by_shell is treated as external (false).
      setStartedByShell(s.state === "running" ? s.started_by_shell === true : null);
      setError(null);
      if (s.state === "running") {
        const c = await getDaemonConfig();
        setConfig(c);
      }
      return s;
    } catch (e) {
      setStatus("error");
      setStartedByShell(null);
      setError(renderTypedError(e));
      return null;
    }
  }, []);

  const startDaemon = useCallback(async (readonly_: boolean, network?: XRPLNetwork) => {
    try {
      const c = await daemonStart(readonly_, network);
      setConfig(c);
      setStatus("running");
      setStartedByShell(true);
      setError(null);
    } catch (e) {
      setError(renderTypedError(e));
      throw e;
    }
  }, []);

  const stopDaemon = useCallback(async () => {
    try {
      await daemonStop();
      setStatus("none");
      setConfig(null);
      setStartedByShell(null);
    } catch (e) {
      setError(renderTypedError(e));
      throw e;
    }
  }, []);

  // Auto-start on mount per spec §4 ("Shell startup sequence"). Reuse the
  // status returned by refresh() so startup spawns a single daemonStatus()
  // subprocess instead of two.
  useEffect(() => {
    if (!autoStart) return;
    let cancelled = false;
    (async () => {
      try {
        const s = await refresh();
        if (cancelled || !s) return;
        if (s.state === "none" || s.state === "stale") {
          await startDaemon(true);
        }
      } catch (e) {
        if (cancelled) return;
        setError(renderTypedError(e));
        setStatus("error");
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [autoStart, refresh, startDaemon]);

  return (
    <DaemonContext.Provider
      value={{ status, config, startedByShell, error, startDaemon, stopDaemon, refresh }}
    >
      {/* Real DOM node so App.test can assert PanicModal is not a descendant.
          display:contents keeps layout identical to a fragment. F-6a56da09. */}
      <div data-testid="daemon-provider" style={{ display: "contents" }}>
        {children}
      </div>
    </DaemonContext.Provider>
  );
}

export function useDaemon(): DaemonContextValue {
  const ctx = useContext(DaemonContext);
  if (!ctx) throw new Error("useDaemon must be used inside <DaemonProvider>");
  return ctx;
}
