# Change Log — Expense Manager v1 → v2

## [2.0.1] — 2026-12-22

### New Features (v2.0.1)
- **Monthly summary API** — `GET /api/summary/monthly` returns total & per-category breakdowns by month.
- **Category breakdown API** — `GET /api/summary/categories` returns spending distribution across all categories.
- **JSON export/import API** — `GET /api/export` downloads expenses as JSON; `POST /api/import` accepts `{data: [...], mode?: "replace"|"merge"}` to restore or merge entries.
- **Delete endpoint** — `DELETE /api/expenses/:id` removes an entry by ID.
- **UI panels** — Frontend now includes monthly summary panel, category breakdown panel, import/export buttons, and delete confirmations.
- **Stats bar** — Shows total expense, entry count, and unique category count at a glance.
- **Color-coded category badges** — Each category gets a distinct badge color on the table.

### Testing
- **14 integration tests** covering add, list, filter-by-category, date-range filter, total, CSV export, JSON export, monthly summary, category breakdown, empty list, special characters, delete, import-replace, import-merge. All passing (`test_output.txt`).

### Build
- Clean `tsc --noEmit` with zero errors. Compiles to `dist/`.

---

## What Changed in v2

### Storage Layer
- **SQLite removed → JSON file (`data/expenses.json`)** — no database setup required; just start the server.
- Added `generateId()` for unique expense IDs.
- `ExpenseFilter` type for typed date-range filtering.

### New Features
- **Category-based filtering** (GET `/api/expenses?category=...`).
- **Date-range filtering** (`startDate`, `endDate` query params).
- **CSV export** endpoint at `GET /api/export/csv`.
- **Total calculation** endpoint at `GET /api/total`.
- Bengali UI with 7 categories (খাবার, যাতায়াত, বিনোদন, কেনাকাটা, চিকিৎসা, শিক্ষা, অন্যান্য).
- Stats bar showing total expense, entry count, and category count.
- Color-coded category badges on the frontend table.

### Architecture
- Code split into 3 modules:
  - `storage.ts` — read/write JSON file persistence.
  - `service.ts` — business logic (add, list, filter, total, CSV).
  - `server.ts` — Express HTTP API + static file serving.
- ESM-only (`"type": "module"`), modern TypeScript target (ES2022).

### Testing
- 7 integration tests covering add, total, filter-by-category, CSV export, empty list, date-range filter, special characters.
- All tests pass (`test_output.txt`).

### Build
- Clean `tsc --noEmit` with zero errors.
- Compiles to `dist/` directory.
