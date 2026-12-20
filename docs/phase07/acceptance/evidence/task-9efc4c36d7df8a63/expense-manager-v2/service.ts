// service.ts — business logic for expense operations
import { loadExpenses, saveExpenses, Expense } from './storage.js';

/** Add an expense to store */
export function addExpense(category: string, amount: number, date: string, note: string): Expense {
  const expenses = loadExpenses();
  const newExpense: Expense = {
    id: `${Date.now()}-${Math.random().toString(36).substr(2, 9)}`,
    category,
    amount,
    date,
    note,
    createdAt: new Date().toISOString(),
  };
  expenses.push(newExpense);
  saveExpenses(expenses);
  return newExpense;
}

/** List all expenses or apply basic filter */
export function getExpenses(filter?: { startDate?: string; endDate?: string }): Expense[] {
  let expenses = loadExpenses();
  if (filter?.startDate || filter?.endDate) {
    expenses = expenses.filter((e) => {
      if (filter.startDate && e.date < filter.startDate) return false;
      if (filter.endDate && e.date > filter.endDate) return false;
      return true;
    });
  }
  return expenses;
}

/** Filter by category */
export function filterByCategory(category: string): Expense[] {
  return loadExpenses().filter((e) => e.category === category);
}

/** Calculate total of all expenses */
export function getTotal(): number {
  return loadExpenses().reduce((sum, e) => sum + e.amount, 0);
}

/** Calculate total for a specific category */
export function getTotalByCategory(category: string): number {
  return loadExpenses()
    .filter((e) => e.category === category)
    .reduce((sum, e) => sum + e.amount, 0);
}

/** Export expenses as CSV string */
export function exportToCSV(): string {
  const expenses = loadExpenses();
  const header = 'id,category,amount,date,note,createdAt\n';
  const rows = expenses.map((e) =>
    `"${e.id}","${e.category}",${e.amount},"${e.date}","${e.note.replace(/"/g, '""')}","${e.createdAt}"`,
  );
  return header + rows.join('\n');
}
