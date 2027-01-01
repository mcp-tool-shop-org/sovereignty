import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const SITE_DIR = dirname(dirname(fileURLToPath(import.meta.url)));

function readSiteFile(relPath) {
  return readFileSync(join(SITE_DIR, relPath), 'utf8');
}

/**
 * Parse a 6-digit hex color (#rrggbb) and compute WCAG 2.x relative luminance.
 */
function hexToLuminance(hex) {
  const clean = hex.trim().replace(/^#/, '');
  assert.match(clean, /^[0-9a-fA-F]{6}$/, `Expected 6-digit hex color, got ${hex}`);
  const channels = [0, 2, 4].map((offset) => {
    const v = parseInt(clean.slice(offset, offset + 2), 16) / 255;
    return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
}

function contrastRatio(fgHex, bgHex) {
  const l1 = hexToLuminance(fgHex);
  const l2 = hexToLuminance(bgHex);
  const lighter = Math.max(l1, l2);
  const darker = Math.min(l1, l2);
  return (lighter + 0.05) / (darker + 0.05);
}

function extractCssVars(cssBlock) {
  const vars = {};
  for (const match of cssBlock.matchAll(/(--[a-zA-Z0-9-]+)\s*:\s*([^;]+);/g)) {
    vars[match[1]] = match[2].trim();
  }
  return vars;
}

describe('site theme dependency and layout wiring', () => {
  it('upgrades @mcptoolshop/site-theme to ^2.4.3 or higher', () => {
    const pkg = JSON.parse(readSiteFile('package.json'));
    const spec = pkg.dependencies?.['@mcptoolshop/site-theme'];
    assert.ok(spec, '@mcptoolshop/site-theme dependency must be present');
    const match = spec.match(/(\d+)\.(\d+)\.(\d+)/);
    assert.ok(match, `Unexpected version spec: ${spec}`);
    const [, major, minor, patch] = match.map(Number);
    const isAtLeast243 =
      major > 2 || (major === 2 && (minor > 4 || (minor === 4 && patch >= 3)));
    assert.ok(isAtLeast243, `Expected @mcptoolshop/site-theme >= 2.4.3, got ${spec}`);
  });

  it('uses upstream @mcptoolshop/site-theme BaseLayout without stale local override', () => {
    assert.equal(
      existsSync(join(SITE_DIR, 'src/components/BaseLayout.astro')),
      false,
      'Local BaseLayout.astro override must be removed in favor of @mcptoolshop/site-theme',
    );
    const indexSource = readSiteFile('src/pages/index.astro');
    assert.match(
      indexSource,
      /import BaseLayout from '@mcptoolshop\/site-theme\/components\/BaseLayout\.astro';/,
      'index.astro must import BaseLayout from @mcptoolshop/site-theme',
    );
    assert.doesNotMatch(
      indexSource,
      /<a\s+href="#main"[^>]*class="skip-link"/,
      'index.astro must not render a duplicate skip link inside <main>',
    );
    assert.doesNotMatch(
      indexSource,
      /<div\s+id="main"/,
      'index.astro must not render a duplicate #main wrapper inside <main>',
    );
  });

  it('configures packageUrl and packageLabel for PyPI in site-config.ts', () => {
    const configSource = readSiteFile('src/site-config.ts');
    assert.match(configSource, /packageUrl:\s*'https:\/\/pypi\.org\/project\/sovereignty-game\/'/);
    assert.match(configSource, /packageLabel:\s*'PyPI'/);
  });

  it('protects code cards against horizontal overflow at 320px in global.css', () => {
    const globalCss = readSiteFile('src/styles/global.css');
    assert.match(globalCss, /\[data-copy-card\]\s*\{[^}]*min-width:\s*0;/s);
  });
});

describe('Starlight light and dark mode contrast (WCAG 2.2 AA)', () => {
  const starlightCss = readSiteFile('src/styles/starlight-custom.css');

  it('scopes dark overrides and never uses an unscoped :root block', () => {
    assert.doesNotMatch(
      starlightCss,
      /(?:^|\n)\s*:root\s*\{/,
      'starlight-custom.css must not use an unscoped :root { } block that bleeds into light mode',
    );
    assert.match(starlightCss, /:root\[data-theme='dark'\]/);
    assert.match(starlightCss, /:root\[data-theme='light'\]/);
  });

  it('meets >= 4.5:1 text contrast and >= 3:1 UI border contrast in light mode', () => {
    const lightBlockMatch = starlightCss.match(/:root\[data-theme='light'\]\s*\{([\s\S]*?)\n\}/);
    assert.ok(lightBlockMatch, 'Missing :root[data-theme="light"] block');
    const lightVars = extractCssVars(lightBlockMatch[1]);

    const bg = lightVars['--sl-color-bg'];
    const bgNav = lightVars['--sl-color-bg-nav'];
    const bgSidebar = lightVars['--sl-color-bg-sidebar'];
    const accentLow = lightVars['--sl-color-accent-low'];

    // Text >= 4.5:1
    for (const [fgName, bgColor] of [
      ['--sl-color-text', bg],
      ['--sl-color-text', bgNav],
      ['--sl-color-white', bg],
      ['--sl-color-text-accent', bg],
      ['--sl-color-text-accent', bgSidebar],
      ['--sl-color-text-accent', accentLow],
      ['--sl-color-accent', bg],
      ['--sl-color-accent', bgNav],
      ['--sl-color-gray-3', bg],
      ['--sl-color-gray-4', bg],
    ]) {
      const ratio = contrastRatio(lightVars[fgName], bgColor);
      assert.ok(
        ratio >= 4.5,
        `Light mode ${fgName} (${lightVars[fgName]}) on ${bgColor} contrast ${ratio.toFixed(2)}:1 < 4.5:1`,
      );
    }

    // UI borders >= 3.0:1
    for (const [borderName, bgColor] of [
      ['--sl-color-hairline', bg],
      ['--sl-color-hairline', bgNav],
      ['--sl-color-hairline-light', bg],
      ['--ec-brdCol', bg],
    ]) {
      const ratio = contrastRatio(lightVars[borderName], bgColor);
      assert.ok(
        ratio >= 3.0,
        `Light mode border ${borderName} (${lightVars[borderName]}) on ${bgColor} contrast ${ratio.toFixed(2)}:1 < 3.0:1`,
      );
    }
  });

  it('meets >= 4.5:1 text contrast and >= 3:1 UI border contrast in dark mode', () => {
    const darkBlockMatch = starlightCss.match(/:root\[data-theme='dark'\]\s*\{([\s\S]*?)\n\}/);
    assert.ok(darkBlockMatch, 'Missing :root[data-theme="dark"] block');
    const darkVars = extractCssVars(darkBlockMatch[1]);

    const bg = darkVars['--sl-color-bg'];
    for (const fgName of ['--sl-color-text', '--sl-color-white', '--sl-color-text-accent', '--sl-color-accent']) {
      const ratio = contrastRatio(darkVars[fgName], bg);
      assert.ok(
        ratio >= 4.5,
        `Dark mode ${fgName} (${darkVars[fgName]}) on ${bg} contrast ${ratio.toFixed(2)}:1 < 4.5:1`,
      );
    }

    for (const borderName of ['--sl-color-hairline', '--ec-brdCol']) {
      const ratio = contrastRatio(darkVars[borderName], bg);
      assert.ok(
        ratio >= 3.0,
        `Dark mode border ${borderName} (${darkVars[borderName]}) on ${bg} contrast ${ratio.toFixed(2)}:1 < 3.0:1`,
      );
    }
  });
});

describe('built HTML accessibility verification (when dist/ is present)', () => {
  const distIndexPath = join(SITE_DIR, 'dist/index.html');

  it('renders skip link before header, mobile nav fallback, and keyboard-scrollable code cards', (t) => {
    if (!existsSync(distIndexPath)) {
      t.skip('dist/index.html not built yet — run `npm run build` first');
      return;
    }

    const html = readFileSync(distIndexPath, 'utf8');

    const bodyIdx = html.indexOf('<body');
    const skipIdx = html.indexOf('href="#main"');
    const headerIdx = html.indexOf('<header');
    const mainIdx = html.indexOf('<main');

    assert.ok(bodyIdx >= 0, '<body> tag missing');
    assert.ok(skipIdx > bodyIdx, 'Skip link must appear inside <body>');
    assert.ok(headerIdx > skipIdx, 'Skip link must appear BEFORE <header>');
    assert.ok(mainIdx > headerIdx, '<main> must appear after <header>');

    // Exactly one id="main" landmark
    const mainIds = html.match(/\bid="main"/g) ?? [];
    assert.equal(mainIds.length, 1, `Expected exactly 1 id="main", found ${mainIds.length}`);

    // Accessible mobile navigation below 768px
    assert.match(html, /aria-label="Toggle navigation menu"/, 'Mobile menu toggle missing');
    assert.match(html, /aria-label="Mobile navigation"/, 'Mobile navigation landmark missing');
    assert.match(html, />PyPI</, 'PyPI registry link missing');

    // Code cards use min-w-0 and keyboard-focusable horizontal scroll on <pre>
    const copyCards = html.match(/<div[^>]*data-copy-card[^>]*>/g) ?? [];
    assert.ok(copyCards.length >= 4, `Expected at least 4 code cards, found ${copyCards.length}`);
    for (const card of copyCards) {
      assert.match(card, /\bmin-w-0\b/, `Code card missing min-w-0 class: ${card}`);
    }

    const preTags = html.match(/<pre\b[^>]*>/g) ?? [];
    assert.ok(preTags.length >= 4, `Expected at least 4 <pre> blocks, found ${preTags.length}`);
    for (const pre of preTags) {
      assert.match(pre, /\btabindex="0"/, `<pre> block missing tabindex="0": ${pre}`);
      assert.match(pre, /\boverflow-x-auto\b/, `<pre> block missing overflow-x-auto: ${pre}`);
    }
  });
});
