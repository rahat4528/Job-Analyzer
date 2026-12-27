# Design System — AI Job Market Analytics (v4.2)

## Mode & Visual Direction
- **Mode**: Operate (high-density product intelligence workspace across 10 interactive views)
- **Visual World**: Dual-theme Obsidian & Deep Teal dark default (`[data-theme="dark"]`) paired with Daylight Executive stone-paper light mode (`[data-theme="light"]`), toggled via header control `#btn-theme-toggle` and persisted in `localStorage("ja_theme")`.

## Palette Tokens

### Dark Mode (`:root`, `[data-theme="dark"]`)
- **Canvas**: `#0b0f14` (`--bg-canvas`)
- **Primary Surface**: `#121821` (`--bg-surface`)
- **Elevated Control / Card Well**: `#171f2b` (`--bg-elevated`)
- **Input Background**: `#0e141c` (`--bg-input`)
- **Borders**: `#232d3b` (`--border-subtle`), `#334257` (`--border-control`)
- **Ink**: `#f1f5f9` (`--text-primary`), `#adbbc9` (`--text-secondary`), `#7f90a6` (`--text-muted`)
- **Primary Accent**: `#0f766e` (`--accent`, WCAG AA 5.45:1 contrast with `#ffffff` button ink), `#34d399` (`--accent-text` for text on dark surfaces)

### Light Mode (`[data-theme="light"]`)
- **Canvas**: `#f5f6f4` (`--bg-canvas`)
- **Primary Surface**: `#ffffff` (`--bg-surface`)
- **Elevated Control / Card Well**: `#eff2f5` (`--bg-elevated`)
- **Borders**: `#dde3ea` (`--border-subtle`), `#b5c0ce` (`--border-control`)
- **Ink**: `#0f172a` (`--text-primary`), `#334155` (`--text-secondary`), `#526378` (`--text-muted`)
- **Primary Accent**: `#0f766e` (`--accent` & `--accent-text`, WCAG AA >= 5.4:1 contrast across buttons and surface text)

## Typography
- **UI Sans**: `Manrope`, `-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif` (`--font-sans`)
- **Data / Monospace**: `IBM Plex Mono`, `ui-monospace, SFMono-Regular, Menlo, monospace` (`--font-mono`)
- **Numerals**: `font-variant-numeric: tabular-nums` enforced across salaries, KPI metrics, scores, and analytics tables.
- **Legibility Floor**: `12px` minimum functional label/badge floor, `14px` body base, no skipped heading hierarchy.

## Browser UI, Accessibility & Blocked-Site Resilience
- Paired `color-scheme`, `::selection`, `accent-color`, `scrollbar-color`, `:focus-visible`, `@media (prefers-reduced-motion: reduce)`, and `@media (forced-colors: active)`.
- External links use `rel="noopener noreferrer" referrerpolicy="no-referrer"`, paired with `fallback_urls` in `ApplicationResolution` and wildcard Vercel preview CORS regex + explicit CSP directives in `app.py`.
