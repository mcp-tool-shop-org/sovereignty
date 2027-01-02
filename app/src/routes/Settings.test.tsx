import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Mock the lib/invoke module — Settings reads daemon_status to derive started_by_shell.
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
import Settings from "./Settings";

const runningConfig = {
  pid: 1,
  port: 47823,
  token: "tok",
  network: "testnet" as const,
  readonly: true,
  ipc_version: 1,
  started_iso: "2026-05-02T00:00:00Z",
};

function makeFetchMock(
  opts: { pendingByGame?: Record<string, number>; omitHealthSummary?: boolean } = {},
) {
  return vi.fn((url: string) => {
    if (typeof url !== "string") {
      // Could be a Request — we ignore.
      return Promise.reject(new Error("non-string url"));
    }
    if (url.endsWith("/health")) {
      const pending_anchors_summary: Record<
        string,
        { pending_count: number; oldest_added_iso: string }
      > = {};
      for (const [gid, count] of Object.entries(opts.pendingByGame ?? {})) {
        if (count > 0) {
          pending_anchors_summary[gid] = {
            pending_count: count,
            oldest_added_iso: "2026-05-02T00:00:00Z",
          };
        }
      }
      const body: Record<string, unknown> = {
        status: "ok",
        version: "2.4.2",
        network: "testnet",
        readonly: true,
        ipc_version: 1,
        uptime_seconds: 12,
      };
      if (!opts.omitHealthSummary) {
        body.pending_anchors_summary = pending_anchors_summary;
      }
      return Promise.resolve(
        new Response(JSON.stringify(body), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    }
    if (url.endsWith("/games")) {
      return Promise.resolve(
        new Response(
          JSON.stringify([
            {
              game_id: "s42",
              ruleset: "campfire_v1",
              current_round: 3,
              max_rounds: 15,
              players: [],
              last_modified_iso: "2026-05-02T00:00:00Z",
            },
          ]),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
      );
    }
    if (url.includes("/pending-anchors")) {
      const m = url.match(/\/games\/([^/]+)\/pending-anchors/);
      const gid = m?.[1] ?? "";
      const count = opts.pendingByGame?.[gid] ?? 0;
      // Daemon wire: `{ pending: string[], entries: {round: PendingEntry} }`.
      // Empty index is two wrapper keys, zero entries. F-ae4241e2.
      const entries: Record<string, unknown> = {};
      const pending: string[] = [];
      for (let i = 0; i < count; i++) {
        const key = String(i);
        pending.push(key);
        entries[key] = { envelope_hash: "deadbeef", added_iso: "2026-05-02T00:00:00Z" };
      }
      return Promise.resolve(
        new Response(JSON.stringify({ pending, entries }), {
          status: 200,
          headers: { "content-type": "application/json" },
        }),
      );
    }
    return Promise.reject(new Error(`unhandled URL: ${url}`));
  });
}

function renderSettings() {
  return render(
    <MemoryRouter>
      <DaemonProvider>
        <Settings />
      </DaemonProvider>
    </MemoryRouter>,
  );
}

describe("Settings — network switcher guardrails (spec §4)", () => {
  beforeEach(() => {
    mocks.daemonStatus.mockReset();
    mocks.daemonStart.mockReset();
    mocks.daemonStop.mockReset();
    mocks.getDaemonConfig.mockReset();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.clearAllMocks();
  });

  it("daemon-down empty state names `sov daemon start` and renders h1 (WEB-UI-C-003)", async () => {
    mocks.daemonStatus.mockResolvedValue({ state: "none" });
    mocks.daemonStart.mockRejectedValue(new Error("daemon start failed"));
    vi.stubGlobal("fetch", makeFetchMock());
    renderSettings();
    await waitFor(() => {
      expect(screen.getByText("Daemon not running")).toBeTruthy();
    });
    expect(screen.getByRole("heading", { level: 1, name: "Settings" })).toBeTruthy();
    expect(screen.getByText("sov daemon start")).toBeTruthy();
    // The fieldsets-disabled-only path is gone — empty state replaces it
    // entirely. No "Switch XRPL network" legend rendered when daemon is down.
    expect(screen.queryByText(/Switch XRPL network/i)).toBeNull();
  });

  it("disables Apply when daemon was started externally (started_by_shell=false)", async () => {
    mocks.daemonStatus.mockResolvedValue({
      state: "running",
      config: runningConfig,
      started_by_shell: false,
    });
    mocks.getDaemonConfig.mockResolvedValue(runningConfig);
    vi.stubGlobal("fetch", makeFetchMock());

    renderSettings();

    await waitFor(() => {
      // WEB-UI-C-008: copy refresh — "started outside the desktop app"
      // (was "started externally"). Names recovery up front.
      expect(screen.getByText(/started outside the desktop app/i)).toBeTruthy();
    });
    // WEB-UI-C-018: button copy is "Switch network" (was "Apply (restarts daemon)").
    const apply = screen.getByRole("button", { name: /Switch network/i }) as HTMLButtonElement;
    // Change select target to mainnet.
    const select = screen.getByLabelText(/Target network/i) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: "mainnet" } });
    expect(apply.disabled).toBe(true);
  });

  it("disables Apply when active game has pending anchors", async () => {
    mocks.daemonStatus.mockResolvedValue({
      state: "running",
      config: runningConfig,
      started_by_shell: true,
    });
    mocks.getDaemonConfig.mockResolvedValue(runningConfig);
    vi.stubGlobal("fetch", makeFetchMock({ pendingByGame: { s42: 3 } }));

    renderSettings();

    await waitFor(() => {
      expect(screen.getByText(/Pending anchors target/i)).toBeTruthy();
    });
    const select = screen.getByLabelText(/Target network/i) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: "devnet" } });
    // WEB-UI-C-018: button copy is "Switch network" (was "Apply (restarts daemon)").
    const apply = screen.getByRole("button", { name: /Switch network/i }) as HTMLButtonElement;
    expect(apply.disabled).toBe(true);
  });

  it("opens confirm dialog when switching to mainnet (clean guardrails)", async () => {
    mocks.daemonStatus.mockResolvedValue({
      state: "running",
      config: runningConfig,
      started_by_shell: true,
    });
    mocks.getDaemonConfig.mockResolvedValue(runningConfig);
    vi.stubGlobal("fetch", makeFetchMock());

    // jsdom/happy-dom doesn't implement HTMLDialogElement.showModal — stub it.
    const showModalSpy = vi
      .spyOn(HTMLDialogElement.prototype, "showModal")
      .mockImplementation(function (this: HTMLDialogElement) {
        this.setAttribute("open", "");
      });
    const closeSpy = vi.spyOn(HTMLDialogElement.prototype, "close").mockImplementation(function (
      this: HTMLDialogElement,
    ) {
      this.removeAttribute("open");
    });

    renderSettings();

    await waitFor(() => {
      expect(screen.getByText(/Switch XRPL network/i)).toBeTruthy();
    });
    const select = screen.getByLabelText(/Target network/i) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: "mainnet" } });
    // WEB-UI-C-018: button copy is "Switch network" (was "Apply (restarts daemon)").
    const apply = screen.getByRole("button", { name: /Switch network/i }) as HTMLButtonElement;
    await waitFor(() => {
      expect(apply.disabled).toBe(false);
    });
    fireEvent.click(apply);

    await waitFor(() => {
      expect(showModalSpy).toHaveBeenCalled();
    });
    expect(screen.getByText(/cost real XRP/i)).toBeTruthy();

    showModalSpy.mockRestore();
    closeSpy.mockRestore();
  });

  it("does NOT prompt for mainnet confirm when switching testnet → devnet", async () => {
    mocks.daemonStatus.mockResolvedValueOnce({
      state: "running",
      config: runningConfig,
      started_by_shell: true,
    });
    mocks.daemonStatus.mockResolvedValue({
      state: "none",
    });
    mocks.getDaemonConfig.mockResolvedValue(runningConfig);
    mocks.daemonStop.mockResolvedValue(undefined);
    mocks.daemonStart.mockResolvedValue({ ...runningConfig, network: "devnet" });
    vi.stubGlobal("fetch", makeFetchMock());

    const showModalSpy = vi
      .spyOn(HTMLDialogElement.prototype, "showModal")
      .mockImplementation(() => {});

    renderSettings();

    await waitFor(() => {
      expect(screen.getByText(/Switch XRPL network/i)).toBeTruthy();
    });
    const select = screen.getByLabelText(/Target network/i) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: "devnet" } });
    // WEB-UI-C-018: button copy is "Switch network" (was "Apply (restarts daemon)").
    const apply = screen.getByRole("button", { name: /Switch network/i }) as HTMLButtonElement;
    await act(async () => {
      fireEvent.click(apply);
    });

    // No modal should open for testnet→devnet.
    expect(showModalSpy).not.toHaveBeenCalled();
    showModalSpy.mockRestore();
  });

  it("disables Apply before probes resolve (F-695769d8)", async () => {
    mocks.daemonStatus.mockResolvedValue({
      state: "running",
      config: runningConfig,
      started_by_shell: true,
    });
    mocks.getDaemonConfig.mockResolvedValue(runningConfig);
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        if (typeof url === "string" && url.endsWith("/health")) {
          return new Promise(() => {});
        }
        return Promise.reject(new Error(`unhandled ${url}`));
      }),
    );

    renderSettings();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Switch to full mode/i })).toBeTruthy();
    });
    const modeApply = screen.getByRole("button", {
      name: /Switch to full mode/i,
    }) as HTMLButtonElement;
    expect(modeApply.disabled).toBe(true);
    fireEvent.click(modeApply);
    expect(mocks.daemonStop).not.toHaveBeenCalled();
  });

  it("pending-anchors 500 leaves Apply disabled with an error (F-695769d8)", async () => {
    mocks.daemonStatus.mockResolvedValue({
      state: "running",
      config: runningConfig,
      started_by_shell: true,
    });
    mocks.getDaemonConfig.mockResolvedValue(runningConfig);
    vi.stubGlobal(
      "fetch",
      vi.fn((url: string) => {
        if (typeof url === "string" && url.endsWith("/health")) {
          // Legacy daemon omitting pending_anchors_summary triggers fallback path
          return Promise.resolve(
            new Response(
              JSON.stringify({
                status: "ok",
                version: "2.0.0",
                network: "testnet",
                readonly: true,
                ipc_version: 1,
                uptime_seconds: 5,
              }),
              { status: 200, headers: { "content-type": "application/json" } },
            ),
          );
        }
        if (typeof url === "string" && url.endsWith("/games")) {
          return Promise.resolve(
            new Response(
              JSON.stringify([
                {
                  game_id: "s42",
                  ruleset: "campfire_v1",
                  current_round: 3,
                  max_rounds: 15,
                  players: [],
                  last_modified_iso: "2026-05-02T00:00:00Z",
                },
              ]),
              { status: 200, headers: { "content-type": "application/json" } },
            ),
          );
        }
        if (typeof url === "string" && url.includes("/pending-anchors")) {
          return Promise.resolve(new Response("nope", { status: 500 }));
        }
        return Promise.reject(new Error(`unhandled ${url}`));
      }),
    );

    renderSettings();
    // The error text can render a tick before the mode button; wait for both
    // (the one-shot getByRole after the text raced on CI runners).
    const modeApply = await waitFor(() => {
      expect(screen.getByText(/sov daemon status --json/)).toBeTruthy();
      return screen.getByRole("button", {
        name: /Switch to full mode/i,
      }) as HTMLButtonElement;
    });
    expect(modeApply.disabled).toBe(true);
  });

  it("reads pending_anchors_summary from a single GET /health without N+1 /games waterfall (d7f1c766)", async () => {
    mocks.daemonStatus.mockResolvedValue({
      state: "running",
      config: runningConfig,
      started_by_shell: true,
    });
    mocks.getDaemonConfig.mockResolvedValue(runningConfig);
    const fetchSpy = makeFetchMock({ pendingByGame: { g1: 2, g2: 1 } });
    vi.stubGlobal("fetch", fetchSpy);

    renderSettings();

    await waitFor(() => {
      expect(screen.getByText(/Pending anchors target/i)).toBeTruthy();
    });

    const calledUrls = fetchSpy.mock.calls.map((c) => String(c[0]));
    expect(calledUrls.filter((u) => u.endsWith("/health"))).toHaveLength(1);
    expect(calledUrls.some((u) => u.endsWith("/games"))).toBe(false);
    expect(calledUrls.some((u) => u.includes("/pending-anchors"))).toBe(false);
  });

  it("started_by_shell still null cannot stop an external daemon (F-695769d8)", async () => {
    mocks.daemonStatus.mockImplementation(() => new Promise(() => {}));
    mocks.getDaemonConfig.mockResolvedValue(runningConfig);
    vi.stubGlobal("fetch", makeFetchMock());

    renderSettings();
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /Switch to full mode|Switch to readonly/i }),
      ).toBeTruthy();
    });
    const modeApply = screen.getByRole("button", {
      name: /Switch to full mode|Switch to readonly/i,
    }) as HTMLButtonElement;
    expect(modeApply.disabled).toBe(true);
    fireEvent.click(modeApply);
    expect(mocks.daemonStop).not.toHaveBeenCalled();
  });

  it("reuses DaemonProvider startedByShell with a single daemonStatus call and fails closed when omitted (5cd19aa7)", async () => {
    mocks.daemonStatus.mockResolvedValue({
      state: "running",
      config: runningConfig,
    });
    mocks.getDaemonConfig.mockResolvedValue(runningConfig);
    vi.stubGlobal("fetch", makeFetchMock());

    renderSettings();

    await waitFor(() => {
      expect(screen.getByText(/started outside the desktop app/i)).toBeTruthy();
    });
    const modeApply = screen.getByRole("button", {
      name: /Switch to full mode/i,
    }) as HTMLButtonElement;
    expect(modeApply.disabled).toBe(true);
    expect(mocks.daemonStatus).toHaveBeenCalledTimes(1);
  });
});
