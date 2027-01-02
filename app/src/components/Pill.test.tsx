import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { Pill } from "./Pill";

describe("Pill", () => {
  it("renders children", () => {
    render(<Pill>running</Pill>);
    expect(screen.getByText("running")).toBeTruthy();
  });

  it("uses role='status' when live=true (spec §1)", () => {
    render(<Pill live>live</Pill>);
    const el = screen.getByRole("status");
    expect(el.textContent).toBe("live");
  });

  it("does NOT use role='status' when live is unset", () => {
    render(<Pill>quiet</Pill>);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("applies title attribute without prohibited aria-label on generic span", () => {
    const { container } = render(<Pill title="hover text">x</Pill>);
    const el = container.querySelector("span");
    expect(el?.getAttribute("title")).toBe("hover text");
    expect(el?.getAttribute("aria-label")).toBeNull();
    expect(el?.textContent).toContain("x");
  });

  // ── Stage 9-D Theme 2 (WEB-UI-D-002 .. D-005) ─────────────────────────

  it("WEB-UI-D-024: live pill carries the .live className for the pulsing dot", () => {
    render(<Pill live>live</Pill>);
    const el = screen.getByRole("status");
    expect(el.className).toMatch(/live/);
  });

  it("WEB-UI-D-024: non-live pill does NOT carry the .live className", () => {
    render(<Pill>quiet</Pill>);
    const el = screen.getByText("quiet");
    expect(el.className).not.toMatch(/\blive\b/);
  });

  it("WEB-UI-D-002: variant classes apply across success / warn / error / accent", () => {
    const { rerender } = render(<Pill variant="success">ok</Pill>);
    expect(screen.getByText("ok").className).toMatch(/success/);
    rerender(<Pill variant="warn">warn</Pill>);
    expect(screen.getByText("warn").className).toMatch(/warn/);
    rerender(<Pill variant="error">err</Pill>);
    expect(screen.getByText("err").className).toMatch(/error/);
    rerender(<Pill variant="accent">accent</Pill>);
    expect(screen.getByText("accent").className).toMatch(/accent/);
  });

  it("WEB-UI-D-027: exposes title to SR via visually-hidden text for non-live pill and aria-label for live role='status'", () => {
    const { container, rerender } = render(
      <Pill title="verification failed: not on chain">x</Pill>,
    );
    const nonLive = container.querySelector("span");
    expect(nonLive?.getAttribute("aria-label")).toBeNull();
    expect(nonLive?.textContent).toContain("verification failed: not on chain");

    rerender(
      <Pill live title="daemon connected">
        live
      </Pill>,
    );
    const liveEl = screen.getByRole("status");
    expect(liveEl.getAttribute("aria-label")).toBe("daemon connected");
  });
});

describe("Pill — token sweep snapshot (Stage 9-D Theme 2)", () => {
  // Snapshot tests pin the fact that `.success/.warn/.error/.accent` classes
  // are applied; the actual color tokens are asserted at the CSS module level
  // (drift would change which token name the class references; the test
  // exists to fail loud on rename).
  it("token sweep — colored pills carry their semantic class", () => {
    const variants = ["success", "warn", "error", "accent"] as const;
    for (const v of variants) {
      const { container, unmount } = render(<Pill variant={v}>{v}</Pill>);
      const span = container.querySelector("span");
      expect(span).not.toBeNull();
      expect(span?.className).toMatch(new RegExp(v));
      unmount();
    }
  });
});
