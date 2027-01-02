import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  daemonStatus: vi.fn(),
  daemonStart: vi.fn(),
  daemonStop: vi.fn(),
  getDaemonConfig: vi.fn(),
}));

vi.mock("../lib/invoke", () => ({
  daemonStatus: mocks.daemonStatus,
  daemonStart: mocks.daemonStart,
  daemonStop: mocks.daemonStop,
  getDaemonConfig: mocks.getDaemonConfig,
}));

import { MemoryRouter } from "react-router-dom";
import { DaemonProvider } from "../hooks/useDaemon";
import Audit from "./Audit";

const cfg = {
  pid: 1,
  port: 47823,
  token: "tok",
  network: "testnet" as const,
  readonly: false,
  ipc_version: 1,
  started_iso: "2026-05-02T00:00:00Z",
};

function jsonResponse(body: unknown, init?: ResponseInit) {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
    ...init,
  });
}

function fetchMockFor(games: unknown[], extras: Record<string, unknown> = {}) {
  return vi.fn(async (input: RequestInfo | URL) => {
    const url = typeof input === "string" ? input : input.toString();
    if (url.endsWith("/games")) return jsonResponse(games);
    if (url.endsWith("/events")) return new Response(null, { status: 200 });
    for (const [path, body] of Object.entries(extras)) {
      if (url.endsWith(path)) return jsonResponse(body);
    }
    if (url.includes("/anchor-status/")) {
      // Wire shape per sov_daemon/server.py:486-539 — Stage 7-B WEB-UI-B-003.
      const m = url.match(/\/anchor-status\/(.+)$/);
      return jsonResponse({
        round: m?.[1] ?? "?",
        anchor_status: "anchored",
        envelope_hash: "a".repeat(64),
        txid: "ABC123DEF",
      });
    }
    return new Response("not found", { status: 404 });
  });
}

function renderAudit() {
  return render(
    <MemoryRouter>
      <DaemonProvider>
        <Audit />
      </DaemonProvider>
    </MemoryRouter>,
  );
}

describe("Audit /audit route", () => {
  beforeEach(() => {
    mocks.daemonStatus.mockResolvedValue({ state: "running", config: cfg });
    mocks.getDaemonConfig.mockResolvedValue(cfg);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it("renders empty state when no games", async () => {
    vi.stubGlobal("fetch", fetchMockFor([]));
    renderAudit();
    await waitFor(() => {
      expect(screen.getByText(/No games yet/i)).toBeTruthy();
    });
  });

  it("renders games list using semantic <details> per row", async () => {
    vi.stubGlobal(
      "fetch",
      fetchMockFor([
        {
          game_id: "s42",
          ruleset: "campfire_v1",
          current_round: 5,
          max_rounds: 15,
          players: [],
          last_modified_iso: "2026-05-02T00:00:00Z",
        },
      ]),
    );
    const { container } = renderAudit();
    await waitFor(() => {
      expect(screen.getByText("s42")).toBeTruthy();
    });
    expect(container.querySelectorAll("details").length).toBeGreaterThan(0);
    expect(screen.getByText(/network: testnet/)).toBeTruthy();
  });

  it("sorts games by last_modified_iso descending", async () => {
    vi.stubGlobal(
      "fetch",
      fetchMockFor([
        {
          game_id: "s_old",
          ruleset: "campfire_v1",
          current_round: 1,
          max_rounds: 15,
          players: [],
          last_modified_iso: "2026-01-01T00:00:00Z",
        },
        {
          game_id: "s_new",
          ruleset: "campfire_v1",
          current_round: 1,
          max_rounds: 15,
          players: [],
          last_modified_iso: "2026-05-02T00:00:00Z",
        },
      ]),
    );
    const { container } = renderAudit();
    await waitFor(() => {
      expect(screen.getByText("s_new")).toBeTruthy();
    });
    const ids = Array.from(container.querySelectorAll("summary")).map((s) => s.textContent ?? "");
    const newIdx = ids.findIndex((t) => t.includes("s_new"));
    const oldIdx = ids.findIndex((t) => t.includes("s_old"));
    expect(newIdx).toBeGreaterThanOrEqual(0);
    expect(newIdx).toBeLessThan(oldIdx);
  });

  it("nav uses aria-current='page' for /audit", async () => {
    vi.stubGlobal("fetch", fetchMockFor([]));
    renderAudit();
    await waitFor(() => {
      const link = screen.getAllByRole("link").find((l) => l.textContent === "Audit");
      expect(link?.getAttribute("aria-current")).toBe("page");
    });
  });

  it("daemon-down empty state names `sov daemon start` (WEB-UI-C-001)", async () => {
    mocks.daemonStatus.mockResolvedValue({ state: "none" });
    // Auto-start failure surfaces as a thrown error from daemonStart — keeps
    // the Provider's status === "error" branch from kicking in here.
    mocks.daemonStart.mockRejectedValue(new Error("daemon start failed"));
    vi.stubGlobal("fetch", fetchMockFor([]));
    renderAudit();
    await waitFor(() => {
      expect(screen.getByText("Daemon not running")).toBeTruthy();
    });
    // The recovery command must be surfaced verbatim — pinned by snapshot.
    expect(screen.getByText("sov daemon start")).toBeTruthy();
  });

  it("does not coerce a /games 500 into the empty-games state (F-4d7467be)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/games")) return new Response("nope", { status: 500 });
        return new Response(null, { status: 200 });
      }),
    );
    renderAudit();
    await waitFor(() => {
      expect(screen.getByText(/Could not load games/i)).toBeTruthy();
    });
    expect(screen.getByText("sov daemon status --json")).toBeTruthy();
    expect(screen.queryByText(/No games yet/i)).toBeNull();
  });

  it("anchor-status 500 is unreachable, not Not-on-chain (F-39ed55c9)", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = typeof input === "string" ? input : input.toString();
        if (url.endsWith("/games")) {
          return jsonResponse([
            {
              game_id: "s42",
              ruleset: "campfire_v1",
              current_round: 1,
              max_rounds: 15,
              players: [],
              last_modified_iso: "2026-05-02T00:00:00Z",
            },
          ]);
        }
        if (url.endsWith("/games/s42/proofs")) {
          return jsonResponse([
            { round: 1, envelope_hash: "a".repeat(64), final: false, path: "/tmp/r1.json" },
          ]);
        }
        if (url.includes("/anchor-status/")) {
          return new Response("nope", { status: 500 });
        }
        return new Response("not found", { status: 404 });
      }),
    );
    const { container } = renderAudit();
    await waitFor(() => {
      expect(screen.getByText("s42")).toBeTruthy();
    });
    const details = container.querySelector("details") as HTMLDetailsElement;
    act(() => {
      details.open = true;
      fireEvent(details, new Event("toggle"));
    });
    await waitFor(() => {
      expect(screen.getAllByText(/unreachable/i).length).toBeGreaterThanOrEqual(2);
    });
    expect(screen.getByText(/anchor status:/i)).toBeTruthy();
    expect(container.querySelector("tbody td")?.nextElementSibling?.textContent).toMatch(
      /anchor status:\s*⊘\s*unreachable/i,
    );
    expect(container.querySelector("span[aria-label]:not([role])")).toBeNull();
    expect(screen.queryByText(/Not on chain/i)).toBeNull();
    expect(screen.queryByText(/No local anchor/i)).toBeNull();
    expect(screen.getByRole("button", { name: /Retry/i })).toBeTruthy();
  });

  it("expanding a row fetches proofs + statuses (rounds table)", async () => {
    vi.stubGlobal(
      "fetch",
      fetchMockFor(
        [
          {
            game_id: "s42",
            ruleset: "campfire_v1",
            current_round: 3,
            max_rounds: 15,
            players: [],
            last_modified_iso: "2026-05-02T00:00:00Z",
          },
        ],
        {
          // Wire shape per sov_daemon/server.py:439-446 — Stage 7-B WEB-UI-B-004.
          "/games/s42/proofs": [
            { round: 1, envelope_hash: "a".repeat(64), final: false, path: "/tmp/r1.json" },
            { round: 2, envelope_hash: "b".repeat(64), final: false, path: "/tmp/r2.json" },
            { round: 3, envelope_hash: "c".repeat(64), final: false, path: "/tmp/r3.json" },
          ],
        },
      ),
    );
    const { container } = renderAudit();
    await waitFor(() => {
      expect(screen.getByText("s42")).toBeTruthy();
    });
    const details = container.querySelector("details") as HTMLDetailsElement;
    act(() => {
      details.open = true;
      fireEvent(details, new Event("toggle"));
    });

    await waitFor(() => {
      expect(screen.getByText(/Verify all rounds/i)).toBeTruthy();
    });
  });

  it("uses inline anchor_status from /proofs with zero /anchor-status round-trips", async () => {
    const fetchSpy = fetchMockFor(
      [
        {
          game_id: "s42",
          ruleset: "campfire_v1",
          current_round: 2,
          max_rounds: 15,
          players: [],
          last_modified_iso: "2026-05-02T00:00:00Z",
        },
      ],
      {
        "/games/s42/proofs": [
          {
            round: 1,
            envelope_hash: "a".repeat(64),
            final: false,
            path: "/tmp/r1.json",
            anchor_status: "anchored",
            txid: "ABCDEF1234567890",
          },
          {
            round: 2,
            envelope_hash: "b".repeat(64),
            final: false,
            path: "/tmp/r2.json",
            anchor_status: "pending",
          },
        ],
      },
    );
    vi.stubGlobal("fetch", fetchSpy);
    const { container } = renderAudit();
    await waitFor(() => {
      expect(screen.getByText("s42")).toBeTruthy();
    });
    const details = container.querySelector("details") as HTMLDetailsElement;
    act(() => {
      details.open = true;
      fireEvent(details, new Event("toggle"));
    });

    await waitFor(() => {
      expect(screen.getByText(/Verify all rounds/i)).toBeTruthy();
    });
    const anchorStatusCalls = fetchSpy.mock.calls.filter(([input]) =>
      String(input).includes("/anchor-status/"),
    );
    expect(anchorStatusCalls).toHaveLength(0);
    expect(screen.getByText(/ABCDEF…7890/)).toBeTruthy();
    expect(container.querySelector("span[aria-label]:not([role])")).toBeNull();
  });

  it("renders a level-one heading on daemon-down screens", async () => {
    mocks.daemonStatus.mockResolvedValue({ state: "none" });
    mocks.daemonStart.mockRejectedValue(new Error("daemon start failed"));
    vi.stubGlobal("fetch", fetchMockFor([]));
    renderAudit();
    await waitFor(() => {
      expect(screen.getByText("Daemon not running")).toBeTruthy();
    });
    expect(screen.getByRole("heading", { level: 1, name: "Audit Viewer" })).toBeTruthy();
  });
});
