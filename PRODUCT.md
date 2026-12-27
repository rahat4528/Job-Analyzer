# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

Software engineers, data/AI practitioners, students, and international job seekers—especially candidates based in Bangladesh and South Asia alongside global remote applicants—evaluating real opportunities, eligibility, salary equivalents (BDT/USD), and application workflows across fragmented boards.

## Product Purpose

AI Job Market Analytics & Global Career Intelligence unifies job discovery, candidate eligibility checking, canonical salary comparison, resume skill-gap benchmarking, empirical AI market analytics, and application lifecycle tracking into one fast, trustworthy workspace.

## Positioning

Unlike generic job aggregators that hide regional restrictions or mix monthly and annual pay, Job Analyzer verifies candidate origin eligibility (Bangladesh local vs. Worldwide remote vs. Visa-sponsored), resolves direct ATS career endpoints while explaining platform barriers, and compares opportunities against empirical compensation and skill-demand datasets.

## Operating Context

10-view single-page web application backed by FastAPI + SQLite (`app.py`, `core/db.py`, `static/index.html`, `static/app.js`, `static/styles.css`), deployed to Render and Vercel (`https://job-analyzer-s3wi.onrender.com` and `https://job-analyzer-pi.vercel.app`). Users frequently switch between search, remote filtering, country explorer, personalized recommendations, 8-stage Kanban tracking, job alerts, source health diagnostics, featured companies, and market analytics.

## Capabilities and Constraints

- Preserve all 10 interactive views, DOM IDs, JS behaviors, API contracts, 64 BDJobs taxonomy categories, and 72 curated companies (`data/companies.json`).
- Dual visual theme: Obsidian & Emerald-Teal executive dark mode default plus an accessible Daylight executive light mode toggle persisted in `localStorage`.
- Fix blocked website access across live source connectors (`ingestion/pipeline.py`, `ingestion/shared_connectors.py`), outbound external links (`noreferrer`, fallback links in `core/apply_resolver.py` and `static/app.js`), and browser CORS/CSP headers (`app.py`).
- No invented commercial claims, fake sample rows in default live feeds, or gradient/neon visual bloat.

## Brand Commitments

- User-selected direction: **Dual Light & Dark Toggle — Obsidian-Teal executive dark + crisp Daylight mode**.
- High-contrast typography using `Plus Jakarta Sans` / `Inter` / `JetBrains Mono` (system fallbacks included cleanly), tabular figures (`font-variant-numeric: tabular-nums`) in data tables and metrics, WCAG AA text & UI contrast.
