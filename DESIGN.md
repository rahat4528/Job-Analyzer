# Design System — AI Job Market Analytics (v4.3)

## Mode & Visual Direction
- **Mode**: Operate (gallery-clean editorial career intelligence studio inspired by clean daylight Swiss-grid design tools)
- **Visual World**: Default **Daylight Studio** (`[data-theme="light"]`, warm `#f8f8f6` canvas, pure `#ffffff` cards, `1px` hairlines `#e6e6e2`, `#111110` primary ink pill CTAs) with optional **Dark Studio** (`[data-theme="dark"]`, `#0d0e11` canvas, `#14161b` surface, `#f4f4f2` chalk-white ink pill CTAs) via `#btn-theme-toggle`.

## Layout Architecture
- **App Shell (`.app-shell`)**: Persistent sticky `244px` left workspace navigation rail (Discovery, Pipeline, Intelligence groups + rail utilities & theme toggle) paired with a fluid main stage featuring a unified pill search bar (`hero-search-box`), tactile pill presets (`quick-chip`), and deterministic 34px company monogram tiles (`renderCompanyMonogram`).
- **Responsive**: Collapses smoothly below `960px` into a single-column top nav + stacked filter/feed layout, and below `768px` transforms tabular job rows into structured cards.

## Palette Tokens & Contrast
- **Light Mode**: `--bg-canvas: #f8f8f6`, `--bg-surface: #ffffff`, `--bg-elevated: #f2f2ef`, `--text-primary: #111110` (~18:1), `--text-muted: #6c6c65` (>5:1 WCAG AA), `--accent: #111110` / `--accent-fg: #ffffff` (18.8:1), `--accent-text: #0f766e`.
- **Dark Mode**: `--bg-canvas: #0d0e11`, `--bg-surface: #14161b`, `--bg-elevated: #1c1f26`, `--text-primary: #f4f4f2`, `--text-muted: #8d93a1`, `--accent: #f4f4f2` / `--accent-fg: #111110` (17.4:1), `--accent-text: #34d399`.
- **Semantic States Only**: Emerald (`#047857` / `#34d399`), Sky (`#0369a1` / `#38bdf8`), Amber (`#b45309` / `#fbbf24`), and Rose (`#be123c` / `#fb7185`) are reserved strictly for status/eligibility/badges.

## Typography
- **UI Sans**: `Manrope`, `-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif` (`--font-sans`)
- **Data / Monospace**: `IBM Plex Mono`, `ui-monospace, SFMono-Regular, Menlo, monospace` (`--font-mono`)
- **Numerals & Floor**: `font-variant-numeric: tabular-nums` enforced across salaries, KPI metrics, scores, and counts; `12px` functional badge/label floor.
