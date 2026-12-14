import type { TaskOptions } from "@/lib/tasks";
import type { ScheduleOutcome, ScheduleUnit, TaskName } from "@/lib/types";

// Planning page helpers (server and client safe).

// One color per task, shared by the timeline bars, the legend and the schedule list.
export const TASK_COLORS: Record<TaskName, { bar: string; dot: string; outline: string; ring: string }> = {
  catalog_sync: { bar: "bg-violet-500", dot: "bg-violet-500", outline: "border-violet-500 bg-violet-100/70", ring: "border-violet-500" },
  price_refresh: { bar: "bg-sky-500", dot: "bg-sky-500", outline: "border-sky-500 bg-sky-100/70", ring: "border-sky-500" },
  api_price_refresh: { bar: "bg-teal-500", dot: "bg-teal-500", outline: "border-teal-500 bg-teal-100/70", ring: "border-teal-500" },
  matching: { bar: "bg-amber-500", dot: "bg-amber-500", outline: "border-amber-500 bg-amber-100/70", ring: "border-amber-500" },
  ai_review: { bar: "bg-fuchsia-500", dot: "bg-fuchsia-500", outline: "border-fuchsia-500 bg-fuchsia-100/70", ring: "border-fuchsia-500" },
  shop_export: { bar: "bg-emerald-500", dot: "bg-emerald-500", outline: "border-emerald-500 bg-emerald-100/70", ring: "border-emerald-500" },
  shop_price_update: { bar: "bg-indigo-500", dot: "bg-indigo-500", outline: "border-indigo-500 bg-indigo-100/70", ring: "border-indigo-500" },
  shop_stock_update: { bar: "bg-lime-500", dot: "bg-lime-500", outline: "border-lime-500 bg-lime-100/70", ring: "border-lime-500" },
};

export const UNIT_LABELS: Record<ScheduleUnit, [string, string]> = {
  hours: ["hour", "hours"],
  days: ["day", "days"],
  weeks: ["week", "weeks"],
  months: ["month", "months"],
};

export const WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"] as const;

export const OUTCOME_LABELS: Record<ScheduleOutcome, string> = {
  enqueued: "Job started",
  waiting: "Waiting for the competitor",
  skipped: "Skipped",
  refused: "Refused",
};

export const OUTCOME_TONES: Record<ScheduleOutcome, "success" | "info" | "warning" | "danger"> = {
  enqueued: "success",
  waiting: "info",
  skipped: "warning",
  refused: "danger",
};

// The options of a saved schedule (API, snake case) as the dialog's options.
export function taskOptionsOf(task: TaskName, options: Record<string, unknown>): TaskOptions {
  const num = (key: string) => (typeof options[key] === "number" ? (options[key] as number) : undefined);
  const bool = (key: string) => options[key] === true;
  const rawCategory = options.category_id ?? options.category;
  const categoryId =
    typeof rawCategory === "number" ? rawCategory : typeof rawCategory === "string" && /^\d+$/.test(rawCategory) ? Number(rawCategory) : undefined;
  const result: TaskOptions = { categoryId };
  if (task === "catalog_sync") Object.assign(result, { maxProducts: num("max_products"), skipProducts: bool("skip_products"), resumeWithinHours: num("resume_within_hours") });
  if (task === "price_refresh") Object.assign(result, { skipFreshHours: num("skip_fresh_hours"), limit: num("limit"), includeMissing: bool("include_missing"), updateDetails: options.update_details !== false });
  if (task === "api_price_refresh") Object.assign(result, { skipFreshHours: num("skip_fresh_hours"), limit: num("limit"), includeMissing: bool("include_missing") });
  if (task === "matching") Object.assign(result, { mode: options.mode, reembed: bool("reembed") });
  if (task === "ai_review") Object.assign(result, { limit: num("limit"), threshold: num("threshold"), dryRun: bool("dry_run") });
  if (task === "shop_export")
    Object.assign(result, {
      references: Array.isArray(options.references) ? (options.references as string[]) : undefined,
      activate: bool("activate"),
      updatePrices: bool("update_prices"),
      includeMissing: bool("include_missing"),
      limit: num("limit"),
    });
  if (task === "shop_price_update" || task === "shop_stock_update") Object.assign(result, { force: bool("force"), limit: num("limit") });
  return result;
}

// Short summary of the options that matter, for the schedule list ("category #12, skip fresh 12 h").
export function optionsSummary(task: TaskName, options: Record<string, unknown>): string | null {
  const parts: string[] = [];
  const category = options.category_id ?? options.category;
  if (category) parts.push(`category #${category}`);
  if (typeof options.skip_fresh_hours === "number") parts.push(`skips prices newer than ${options.skip_fresh_hours} h`);
  if (typeof options.limit === "number") parts.push(`at most ${options.limit}`);
  if (Array.isArray(options.references) && options.references.length) parts.push(`${options.references.length} references`);
  if (task === "matching" && typeof options.mode === "string" && options.mode !== "incremental") parts.push(`mode ${options.mode}`);
  if (options.activate === true) parts.push("publishes");
  if (options.update_prices === true) parts.push("overwrites prices");
  if (options.force === true) parts.push(task === "shop_stock_update" ? "sends every quantity" : "sends every price");
  if (options.dry_run === true) parts.push("suggestions only");
  return parts.length ? parts.join(" · ") : null;
}
