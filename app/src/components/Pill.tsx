// Status pill — matches the v2.1 spec §9 table.
// Use <span role="status"> for live regions (spec §1: status pill semantic).

import styles from "./Pill.module.css";

export type PillVariant = "neutral" | "success" | "warn" | "error" | "accent";

export interface PillProps {
  variant?: PillVariant;
  /** When true, renders with role="status" for screen-reader live region announcements. */
  live?: boolean;
  children: React.ReactNode;
  title?: string;
}

export function Pill({ variant = "neutral", live = false, children, title }: PillProps) {
  // WEB-UI-D-024: when `live`, attach `.live` class so the pulsing dot
  // pseudo-element renders for sighted users (sibling to the role="status"
  // SR semantic). Reduced-motion handled in CSS.
  const cls = `${styles.pill} ${styles[variant] ?? ""} ${live ? styles.live : ""}`.trim();
  // WEB-UI-D-027 / WCAG 4.1.2: expose `title` copy to screen readers without
  // placing prohibited `aria-label` on a generic `<span>`. Live pills carry
  // `role="status"` (where `aria-label` is permitted); non-live pills expose
  // extra `title` detail via visually-hidden text instead.
  // Spec §1 mandates `<span role="status">` for live-region pills. Biome's
  // useSemanticElements rule prefers `<output>` for role="status"; both have
  // identical screen-reader behavior. Honor the spec.
  return live ? (
    // biome-ignore lint/a11y/useSemanticElements: spec §1 mandates span role="status"
    <span className={cls} role="status" title={title} aria-label={title}>
      {children}
    </span>
  ) : (
    <span className={cls} title={title}>
      {children}
      {title ? <span className={styles.srOnly}>{` — ${title}`}</span> : null}
    </span>
  );
}
