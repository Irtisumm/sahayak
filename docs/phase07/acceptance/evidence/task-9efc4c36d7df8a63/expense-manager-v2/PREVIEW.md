# Expense Manager v2 — How to Run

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
| Delete entry | Click ✕ button on any row |

## Architecture

- **`src/storage.ts`** — JSON file read/write (`data/expenses.json`)
- **`src/service.ts`** — Business logic (add, list, filter, total, CSV)
- **`src/server.ts`** — Express REST API + static frontend serving
- **`public/index.html`** — Bengali UI with stats bar and category badges
- **`public/app.js`** — Frontend client logic
