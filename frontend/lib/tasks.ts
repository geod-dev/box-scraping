import type { MatchingMode, TaskName } from "@/lib/types";

// Options of a job as chosen in the start dialog (server and client safe). The server action
// keeps those of the task and turns them into the API options.
export type TaskOptions = {
  // Every task: only this category and its sub-categories.
  categoryId?: number;
  // Catalog sync and price refresh: only what failed in that run.
  retryFailedRunId?: number;
  // Catalog sync.
  maxProducts?: number;
  skipProducts?: boolean;
  resumeWithinHours?: number;
  // Price refresh (and API prices: skipFreshHours, includeMissing, limit).
  skipFreshHours?: number;
  updateDetails?: boolean;
  includeMissing?: boolean;
  includeFailed?: boolean; // API prices: false leaves out the products whose last API answer failed
  limit?: number;
  // Jev review of the matches waiting for a human.
  productIds?: number[];
  threshold?: number;
  dryRun?: boolean;
  // Matching.
  mode?: MatchingMode;
  reembed?: boolean;
  // Shop export: these catalog references (Antalis product numbers), publish, overwrite prices.
  references?: string[];
  activate?: boolean;
  updatePrices?: boolean;
  // Shop price update: also send the prices equal to the ones last sent.
  force?: boolean;
};

// Category names by id, null when the category no longer exists (see lib/job-categories).
export type CategoryNames = ReadonlyMap<number, string | null>;

// The category a job is limited to: `options.category_id`, or the `category` of a price
// refresh when it is an id (it may also be an external id or a URL).
export function jobCategoryId(job: { options?: Record<string, unknown> | null }): number | null {
  const options = job.options ?? {};
  const raw = options.category_id ?? options.category;
  const id = typeof raw === "string" && /^\d+$/.test(raw) ? Number(raw) : raw;
  return typeof id === "number" && Number.isInteger(id) && id > 0 ? id : null;
}

// "category: Name" of a job limited to a category ("#id" once the category is gone), else null.
export function jobCategoryLabel(job: { options?: Record<string, unknown> | null }, names: CategoryNames): string | null {
  const id = jobCategoryId(job);
  return id === null ? null : `category: ${names.get(id) ?? `#${id}`}`;
}

// Task of a job, with its category when it is limited to one.
export function jobTitle(job: { task: TaskName; options?: Record<string, unknown> | null }, names: CategoryNames): string {
  const category = jobCategoryLabel(job, names);
  return category ? `${TASK_LABELS[job.task]} · ${category}` : TASK_LABELS[job.task];
}

export const TASK_LABELS: Record<TaskName, string> = {
  catalog_sync: "Catalog sync",
  price_refresh: "Price refresh",
  matching: "Matching",
  api_price_refresh: "API prices",
  ai_review: "Jev review",
  shop_export: "Shop export",
  shop_price_update: "Shop prices",
  shop_stock_update: "Shop stock",
};
