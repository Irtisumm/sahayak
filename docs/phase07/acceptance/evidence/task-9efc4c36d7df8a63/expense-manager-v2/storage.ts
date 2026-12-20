// storage.ts — JSON file-based persistence for expenses
import fs from 'node:fs';
import path from 'node:path';

const DATA_DIR = path.resolve('data');
const FILE_PATH = path.join(DATA_DIR, 'expenses.json');

export interface Expense {
  id: string;
  category: string;
  amount: number;
  date: string; // YYYY-MM-DD
  note: string;
  createdAt: string;
}

export type ExpenseFilter = {
  category?: string;
  startDate?: string;
  endDate?: string;
};

// Ensure data directory exists
function ensureDir(): void {
  if (!fs.existsSync(DATA_DIR)) {
    fs.mkdirSync(DATA_DIR, { recursive: true });
  }
}

// Read all expenses from JSON file
export function loadExpenses(): Expense[] {
  ensureDir();
  if (!fs.existsSync(FILE_PATH)) {
    fs.writeFileSync(FILE_PATH, JSON.stringify([], null, 2), 'utf8');
    return [];
  }
  const raw = fs.readFileSync(FILE_PATH, 'utf8');
  return JSON.parse(raw) as Expense[];
}

// Save all expenses to JSON file
export function saveExpenses(expenses: Expense[]): void {
  ensureDir();
  fs.writeFileSync(FILE_PATH, JSON.stringify(expenses, null, 2), 'utf8');
}

// Generate a unique ID
export function generateId(): string {
  const chars = 'abcdefghijklmnopqrstuvwxyz0123456789';
  let result = '';
  for (let i = 0; i < 12; i++) {
    result += chars.charAt(Math.floor(Math.random() * chars.length));
  }
  return `${Date.now()}-${result}`;
}
