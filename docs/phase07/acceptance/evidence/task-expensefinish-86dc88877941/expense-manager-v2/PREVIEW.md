# Expense Manager v2 — How to Run & Preview

## Quick Start

```bash
cd /workspace/expense-manager-v2
npm install          # already done
npx tsc              # compile TypeScript → dist/
npm start            # server at http://localhost:3000
```

Or single-step: `npx tsc && node dist/server.js`

## Features Overview

| Feature | How to Access |
|---------|---------------|
| Add expense (category, amount, date, note) | Frontend form on index.html page |
| View all expenses | Main table after adding entries |
| Filter by category | Category buttons ("খাবার", "যাতায়াত", etc.) above table |
| Date range filter | API query params: `?startDate=&endDate=` |
| Calculate total | API endpoint: `GET /api/total` |
| Export CSV | "📥 CSV এক্সপোর্ট" button on frontend or `GET /api/export/csv` |
| Export JSON | "📥 JSON এক্সপোর্ট" button or `GET /api/export` |
| Import expenses | "📤 ইম্পোর্ট" button or `POST /api/import` with `{data: [...]}` |
| Delete entry | Click ✕ button on any row (`DELETE /api/expenses/:id`) |
| Monthly summary | Summary panel on UI or `GET /api/summary/monthly` |
| Category breakdown | Breakdown panel on UI or `GET /api/categories/breakdown` |

## API Endpoints

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/expenses` | Add new expense |
| GET | `/api/expenses` | List expenses (supports `?category=`, `?startDate=`, `?endDate=`) |
| DELETE | `/api/expenses/:id` | Delete expense by ID |
| GET | `/api/total` | Get total sum |
| GET | `/api/summary/monthly` | Monthly aggregation |
| GET | `/api/summary/categories` | Category breakdown |
| GET | `/api/export/csv` | Download CSV |
| GET | `/api/export` | Download JSON |
| POST | `/api/import` | Import from `{data: [...], mode?: 'replace'|'merge'}` |

## Architecture

- **`src/storage.ts`** — JSON file read/write (`data/expenses.json`)
- **`src/service.ts`** — Business logic (add, list, filter, total, CSV, export, import, summary)
- **`src/server.ts`** — Express REST API + static frontend serving
- **`public/index.html`** — Bengali UI with stats bar, category badges, panels
- **`public/app.js`** — Frontend client logic

## Testing

14 integration tests covering all endpoints and features. All passing.

Run: `npx tsx --test test/*.test.ts`

## Screenshot

`preview.png` — headless Chromium screenshot of the app at http://localhost:3000/
