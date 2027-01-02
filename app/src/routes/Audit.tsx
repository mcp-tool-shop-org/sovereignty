// /audit — XRPL anchor verification viewer (Wave 5 differentiator).
//
// Per spec §2:
//   - Top-level: <details> per game, sorted by latest first.
//   - Expanded: rounds table with anchor status + verify button.
//   - Verify-all-rounds: sequential per-round, cancelable, session-cached.
//   - SSE: payload-driven for anchor events (no re-fetch); single re-fetch
//     for game.state_changed if expanded.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { DisconnectedPlugGlyph, EmptyBoxGlyph, EmptyState } from "../components/EmptyState";
import { EventFeed, type FeedEntry } from "../components/EventFeed";
import { ExpandableRow } from "../components/ExpandableRow";
import { LoadingSpinner } from "../components/LoadingSpinner";
import { Pill } from "../components/Pill";
import { useDaemon } from "../hooks/useDaemon";
import { useDaemonEvents } from "../hooks/useDaemonEvents";
import { type RoundVerifyState, useVerifyFlow } from "../hooks/useVerifyFlow";
import { DaemonClient } from "../lib/daemonClient";
import { formatError } from "../lib/errorFormat";
import { isSafeExplorerUrl } from "../lib/url";
import {
  anchorStatusDisplay,
  browseAnchorVisual,
  networkResetDisplay,
  verifyFailureDisplay,
} from "../lib/verifyDisplay";
import type { AnchorStatusResponse, GameSummary, SSEEvent } from "../types/daemon";
import styles from "./Audit.module.css";

interface RoundRow {
  round: string;
  status: AnchorStatusResponse | null;
  /** Set when /anchor-status failed — not a local-index miss. F-39ed55c9. */
  loadError?: string;
  // Explorer URL is NOT part of AnchorStatusResponse — daemon's
  // /anchor-status/{round} endpoint never emits it. SSE
  // `anchor.batch_complete` payload carries `explorer_url`; we store it on
  // the row when the event arrives. Stage 7-B WEB-UI-B-003.
  explorerUrl?: string;
}

/** Browse-column presentation driven off AnchorStatusResponse.anchor_status
 *  (not a copied ternary). Imported by the wire-shape pin. */
export function auditBrowseAnchorParts(status: AnchorStatusResponse): {
  icon: string;
  variant: "success" | "warn" | "error";
  label: string;
} {
  const visual = browseAnchorVisual(status.anchor_status);
  return { ...visual, label: anchorStatusDisplay(status.anchor_status) };
}

interface GameSection {
  summary: GameSummary;
  rounds: RoundRow[] | null;
  loading: boolean;
}

export default function Audit() {
  const { status, config, error: daemonError } = useDaemon();
  const [games, setGames] = useState<GameSection[] | null>(null);
  const [gamesError, setGamesError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<string>>(new Set());
  const [eventsForGame, setEventsForGame] = useState<Map<string, FeedEntry[]>>(new Map());
  const clientRef = useRef<DaemonClient | null>(null);

  if (config) {
    clientRef.current = new DaemonClient(config);
  } else {
    clientRef.current = null;
  }

  // Initial load.
  const loadGames = useCallback(async () => {
    const client = clientRef.current;
    if (!client) return;
    try {
      const list = await client.games();
      const sorted = [...list].sort((a, b) =>
        b.last_modified_iso.localeCompare(a.last_modified_iso),
      );
      setGames(sorted.map((g) => ({ summary: g, rounds: null, loading: false })));
      setGamesError(null);
    } catch (e) {
      // F-4d7467be: a 401/500/network error is not "no games yet".
      const { message, hint } = formatError(e);
      setGamesError(hint ? `${message} — ${hint}` : message);
    }
  }, []);

  useEffect(() => {
    if (status !== "running" || !config) return;
    void loadGames();
  }, [status, config, loadGames]);

  // Expand → fetch rounds + statuses for the game.
  const onToggleGame = useCallback(async (gameId: string, open: boolean) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (open) next.add(gameId);
      else next.delete(gameId);
      return next;
    });
    if (!open) return;
    const client = clientRef.current;
    if (!client) return;
    setGames(
      (prev) =>
        prev?.map((g) =>
          g.summary.game_id === gameId && g.rounds === null ? { ...g, loading: true } : g,
        ) ?? null,
    );
    try {
      // proofs() returns ProofMeta[] — extract `round` for display and URL
      // keys. When the daemon emits inline `anchor_status` on ProofMeta,
      // build rows directly in one HTTP round-trip (zero N+1 /anchor-status
      // waterfall). For older daemons/mocks omitting `anchor_status`, fetch
      // missing rows concurrently via Promise.all.
      const proofs = await client.proofs(gameId);
      const rounds: RoundRow[] = await Promise.all(
        proofs.map(async (meta): Promise<RoundRow> => {
          const round = String(meta.round);
          if (meta.anchor_status !== undefined) {
            const status: AnchorStatusResponse = {
              round,
              anchor_status: meta.anchor_status,
              envelope_hash: meta.envelope_hash,
              ...(meta.txid ? { txid: meta.txid } : {}),
            };
            return { round, status };
          }
          try {
            const status = await client.anchorStatus(gameId, round);
            return { round, status };
          } catch (e) {
            // F-39ed55c9: do not write missing — a 5xx/401/timeout is not a
            // local-index miss.
            const { message } = formatError(e);
            return {
              round,
              status: null,
              loadError: message,
            };
          }
        }),
      );
      setGames(
        (prev) =>
          prev?.map((g) => {
            if (g.summary.game_id !== gameId) return g;
            const prevExplorer = new Map(
              (g.rounds ?? []).filter((r) => r.explorerUrl).map((r) => [r.round, r.explorerUrl]),
            );
            const merged = rounds.map((r) => {
              const explorerUrl = prevExplorer.get(r.round);
              return explorerUrl ? { ...r, explorerUrl } : r;
            });
            return { ...g, rounds: merged, loading: false };
          }) ?? null,
      );
    } catch {
      setGames(
        (prev) =>
          prev?.map((g) =>
            g.summary.game_id === gameId ? { ...g, rounds: [], loading: false } : g,
          ) ?? null,
      );
    }
  }, []);

  const retryRound = useCallback(async (gameId: string, round: string) => {
    const client = clientRef.current;
    if (!client) return;
    try {
      const status = await client.anchorStatus(gameId, round);
      setGames(
        (prev) =>
          prev?.map((g) => {
            if (g.summary.game_id !== gameId || !g.rounds) return g;
            return {
              ...g,
              rounds: g.rounds.map((r) => (r.round === round ? { round, status } : r)),
            };
          }) ?? null,
      );
    } catch (e) {
      const { message } = formatError(e);
      setGames(
        (prev) =>
          prev?.map((g) => {
            if (g.summary.game_id !== gameId || !g.rounds) return g;
            return {
              ...g,
              rounds: g.rounds.map((r) =>
                r.round === round ? { round, status: null, loadError: message } : r,
              ),
            };
          }) ?? null,
      );
    }
  }, []);

  // SSE handler — payload-driven flips for anchor events; single re-fetch for state_changed if expanded.
  const onEvent = useCallback(
    (event: SSEEvent) => {
      const data = event.data as Record<string, unknown> | undefined;
      const gid = (data?.game_id as string | undefined) ?? null;

      if (event.type === "anchor.batch_complete" && gid) {
        const txid = data?.txid as string | undefined;
        const explorerUrl = data?.explorer_url as string | undefined;
        const rounds = (data?.rounds as string[] | undefined) ?? [];
        // Flip pending → anchored from payload alone, no re-fetch. Explorer
        // URL rides on RoundRow.explorerUrl (not on AnchorStatusResponse —
        // daemon's anchor-status endpoint never emits it; cross-domain C).
        setGames(
          (prev) =>
            prev?.map((g) => {
              if (g.summary.game_id !== gid) return g;
              if (!g.rounds) return g;
              const updated = g.rounds.map((r) =>
                rounds.includes(r.round)
                  ? {
                      ...r,
                      loadError: undefined,
                      status: {
                        round: r.round,
                        envelope_hash: r.status?.envelope_hash ?? null,
                        ...(r.status ?? {}),
                        anchor_status: "anchored" as const,
                        txid,
                      },
                      explorerUrl,
                    }
                  : r,
              );
              return { ...g, rounds: updated };
            }) ?? null,
        );
      }

      if (event.type === "anchor.pending_added" && gid) {
        // Update pending count summary by appending a placeholder row if needed.
        const round = data?.round as string | undefined;
        if (round) {
          setGames(
            (prev) =>
              prev?.map((g) => {
                if (g.summary.game_id !== gid) return g;
                if (!g.rounds) return g;
                const exists = g.rounds.some((r) => r.round === round);
                if (exists) return g;
                return {
                  ...g,
                  rounds: [
                    ...g.rounds,
                    {
                      round,
                      status: {
                        round,
                        anchor_status: "pending",
                        envelope_hash: null,
                      },
                    },
                  ],
                };
              }) ?? null,
          );
        }
      }

      if (event.type === "game.state_changed" && gid && expanded.has(gid)) {
        // Single re-fetch only for expanded game.
        void onToggleGame(gid, true);
      }

      if (gid) {
        setEventsForGame((prev) => {
          const next = new Map(prev);
          const existing = next.get(gid) ?? [];
          next.set(gid, [...existing, { ts: Date.now(), event }].slice(-10));
          return next;
        });
      }
    },
    [expanded, onToggleGame],
  );
  useDaemonEvents(onEvent);

  // Cancel any in-flight verify on route unmount handled inside useVerifyFlow's cancel.

  if (status === "loading") {
    return (
      <main className={styles.main}>
        <Nav />
        <header className={styles.header}>
          <h1>Audit Viewer</h1>
        </header>
        <LoadingSpinner label="Loading audit view" />
      </main>
    );
  }

  // Daemon-down branch must precede the games-loading branch — otherwise the
  // LoadingSpinner masks the empty state when `games` is null because the
  // games-load effect only runs on `status === "running"`. WEB-UI-C-001.
  if (status !== "running" || !config) {
    return (
      <main className={styles.main}>
        <Nav />
        <header className={styles.header}>
          <h1>Audit Viewer</h1>
        </header>
        <EmptyState
          glyph={<DisconnectedPlugGlyph />}
          title="Daemon not running"
          body={
            <>
              Run <code>sov daemon start</code> in your terminal to begin verifying anchored proofs.
            </>
          }
        />
        {daemonError ? (
          <p className={styles.error} role="alert">
            {daemonError}
          </p>
        ) : null}
      </main>
    );
  }

  if (gamesError) {
    return (
      <main className={styles.main}>
        <Nav />
        <header className={styles.header}>
          <h1>Audit Viewer</h1>
        </header>
        <EmptyState
          glyph={<DisconnectedPlugGlyph />}
          title="Could not load games"
          body={
            <>
              {gamesError} Run <code>sov daemon status --json</code> to inspect.
            </>
          }
        />
      </main>
    );
  }

  if (games === null) {
    return (
      <main className={styles.main}>
        <Nav />
        <header className={styles.header}>
          <h1>Audit Viewer</h1>
        </header>
        <LoadingSpinner label="Loading audit view" />
      </main>
    );
  }

  return (
    <main className={styles.main}>
      <Nav />

      <header className={styles.header}>
        <h1>Audit Viewer</h1>
        <div className={styles.pills}>
          <Pill variant="neutral">network: {config.network}</Pill>
          <Pill variant="success" live>
            ● daemon
          </Pill>
        </div>
      </header>

      <p className={styles.intro}>Games ({games.length})</p>

      {games.length === 0 ? (
        <EmptyState
          glyph={<EmptyBoxGlyph />}
          title="No games yet"
          body={
            <>
              Start one with <code>sov play campfire_v1</code> in your terminal.
            </>
          }
        />
      ) : (
        <div className={styles.list}>
          {games.map((g) => (
            <GameRow
              key={g.summary.game_id}
              game={g}
              events={eventsForGame.get(g.summary.game_id) ?? []}
              onToggle={onToggleGame}
              onRetryRound={retryRound}
            />
          ))}
        </div>
      )}
    </main>
  );
}

function Nav() {
  return (
    <nav aria-label="primary">
      <Link to="/">Home</Link>
      <Link to="/audit" aria-current="page">
        Audit
      </Link>
      <Link to="/game">Game</Link>
      <Link to="/settings">Settings</Link>
    </nav>
  );
}

interface GameRowProps {
  game: GameSection;
  events: FeedEntry[];
  onToggle: (gameId: string, open: boolean) => void | Promise<void>;
  onRetryRound: (gameId: string, round: string) => void | Promise<void>;
}

function GameRow({ game, events, onToggle, onRetryRound }: GameRowProps) {
  const verify = useVerifyFlow();
  const gameId = game.summary.game_id;

  // Cancel verify on unmount (cancel-on-navigate-away per spec §2).
  useEffect(() => {
    return () => {
      verify.cancel();
    };
  }, [verify.cancel]);

  const summarize = useMemo(() => {
    if (!game.rounds) {
      return `${game.summary.current_round} round${game.summary.current_round === 1 ? "" : "s"}`;
    }
    const total = game.rounds.length;
    const unreachable = game.rounds.filter((r) => r.loadError).length;
    const pending = game.rounds.filter((r) => r.status?.anchor_status === "pending").length;
    const missing = game.rounds.filter((r) => r.status?.anchor_status === "missing").length;
    if (unreachable > 0) return `${total} rounds · ${unreachable} unreachable`;
    if (missing > 0) return `${total} rounds · ${missing} missing`;
    if (pending > 0) return `${total} rounds · ${pending} pending`;
    return `${total} rounds · all anchored`;
  }, [game.rounds, game.summary.current_round]);

  const summaryHeader = (
    <span className={styles.summaryRow}>
      <span className={styles.gameId}>{game.summary.game_id}</span>
      <span className={styles.muted}>{game.summary.ruleset}</span>
      <span className={styles.muted}>{summarize}</span>
    </span>
  );

  return (
    <ExpandableRow
      summary={summaryHeader}
      onToggle={(open) => {
        void onToggle(gameId, open);
      }}
    >
      {game.loading ? (
        <LoadingSpinner label="Loading rounds" />
      ) : !game.rounds || game.rounds.length === 0 ? (
        <EmptyState glyph={<EmptyBoxGlyph />} title="No rounds yet" />
      ) : (
        <>
          <table className={styles.roundsTable}>
            <thead>
              <tr>
                <th>Round</th>
                <th>Anchor</th>
                <th>txid</th>
                <th>Verify</th>
              </tr>
            </thead>
            <tbody>
              {game.rounds.map((r) => (
                <RoundRowView
                  key={r.round}
                  row={r}
                  verifyState={verify.perRound.get(r.round) ?? { kind: "idle" }}
                  onRetry={() => {
                    void onRetryRound(gameId, r.round);
                  }}
                />
              ))}
            </tbody>
          </table>

          <div className={styles.verifyBar}>
            <button
              type="button"
              aria-busy={verify.isRunning}
              disabled={verify.isRunning || !game.rounds}
              onClick={() => {
                if (!game.rounds) return;
                void verify.start(
                  gameId,
                  game.rounds.map((r) => r.round),
                );
              }}
            >
              {verify.isRunning ? "Verifying…" : "Verify all rounds"}
            </button>
            {verify.isRunning ? (
              <button type="button" onClick={verify.cancel}>
                Cancel
              </button>
            ) : null}
            <span aria-live="polite" className={styles.verifyStatus}>
              {verify.isRunning && verify.currentRound
                ? `Verifying round ${verify.currentRound}…`
                : ""}
            </span>
          </div>

          {events.length > 0 ? (
            <div className={styles.gameEvents}>
              <h4 className={styles.h4}>Recent events for {gameId}</h4>
              <EventFeed events={events} limit={10} />
            </div>
          ) : null}
        </>
      )}
    </ExpandableRow>
  );
}

function RoundRowView({
  row,
  verifyState,
  onRetry,
}: {
  row: RoundRow;
  verifyState: RoundVerifyState;
  onRetry: () => void;
}) {
  const status = row.status;
  const txid = status?.txid ?? "";
  // WEB-UI-D-022: txid truncation symmetric (6/4) for higher copy/paste
  // recognition. XRPL hashes are 64-char hex; 4/2 dropped too much suffix.
  const txidShort = txid.length > 10 ? `${txid.slice(0, 6)}…${txid.slice(-4)}` : txid || "—";

  let verifyCell: React.ReactNode = "—";
  if (verifyState.kind === "verifying") {
    verifyCell = <Pill variant="neutral">⋯</Pill>;
  } else if (verifyState.kind === "verified") {
    verifyCell = (
      <Pill variant="success" title="verified">
        ✓
      </Pill>
    );
  } else if (verifyState.kind === "pending") {
    verifyCell = (
      <Pill variant="warn" title="Pending — not yet submitted to the chain">
        ⊘ Pending
      </Pill>
    );
  } else if (verifyState.kind === "reset") {
    // Warn, never success: a reset anchor is unverifiable, not verified.
    const display = networkResetDisplay(verifyState.note);
    verifyCell = (
      <Pill variant="warn" title={display.detail}>
        ↺ {display.short}
      </Pill>
    );
  } else if (verifyState.kind === "failed") {
    // WEB-UI-C-005 / C-006: render human copy + recovery hint, not the raw
    // enum identifier the state machine uses internally.
    const display = verifyFailureDisplay(verifyState.reason);
    verifyCell = (
      <Pill variant="error" title={display.detail}>
        ✗ {display.short}
      </Pill>
    );
  }

  if (row.loadError || !status) {
    const unreachable = verifyFailureDisplay("daemon_unreachable");
    return (
      <tr>
        <td>{row.round}</td>
        <td>
          <Pill variant="warn" title={row.loadError ?? unreachable.detail}>
            <span className={styles.srOnly}>anchor status: </span>
            <span aria-hidden="true">⊘ </span>unreachable
          </Pill>{" "}
          <button type="button" onClick={onRetry}>
            Retry
          </button>
        </td>
        <td>
          <span className={styles.muted}>—</span>
        </td>
        <td>{verifyCell}</td>
      </tr>
    );
  }

  const parts = auditBrowseAnchorParts(status);

  return (
    <tr>
      <td>{row.round}</td>
      <td>
        <Pill variant={parts.variant}>
          <span className={styles.srOnly}>anchor status: </span>
          <span aria-hidden="true">{parts.icon} </span>
          {parts.label}
        </Pill>
      </td>
      <td>
        {txid && isSafeExplorerUrl(row.explorerUrl) ? (
          <a href={row.explorerUrl} target="_blank" rel="noreferrer noopener">
            {txidShort}
          </a>
        ) : (
          <span className={styles.muted}>{txidShort}</span>
        )}
      </td>
      <td>{verifyCell}</td>
    </tr>
  );
}
