"use server";

import { revalidatePath } from "next/cache";
import { apiFetch, isApiError } from "@/lib/api";
import type { ActionResult } from "@/lib/action-result";
import { categoryOptions, type CategoryOption } from "@/lib/categories";
import type { TaskOptions } from "@/lib/tasks";
import type {
  BannedCategory,
  Estimate,
  Job,
  MatchingMode,
  PricingPreview,
  PricingRule,
  PricingSettings,
  PricingSettingsOut,
  RecurrencePreview,
  RerunResult,
  Schedule,
  ScheduleUnit,
  TaskName,
  UnbanResult,
} from "@/lib/types";

// Server actions run on the server only. Each one validates its input, calls the
// scraper API with the server-side key, and returns a result the UI can display.

const KEY_PATTERN = /^[a-z0-9_-]{1,64}$/;
// A catalog reference (Antalis product number) of a shop export.
const REFERENCE_PATTERN = /^[A-Za-z0-9._-]{1,64}$/;
const MODES: readonly MatchingMode[] = ["incremental", "deprecated", "all"];

function isPositiveInt(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value > 0;
}

// Free text kept in the matching history; trimmed and bounded.
function note(value: string | undefined, max = 1000): string | undefined {
  const trimmed = value?.trim().slice(0, max);
  return trimmed ? trimmed : undefined;
}

async function run<T, R = undefined>(
  work: () => Promise<T>,
  after?: (data: T) => { data?: R; redirectTo?: string },
): Promise<ActionResult<R>> {
  try {
    const data = await work();
    revalidatePath("/", "layout");
    return { ok: true, ...after?.(data) };
  } catch (error) {
    return failure(error);
  }
}

// The API message, and the job that blocks the request when the API names one (worker_busy...).
function failure(error: unknown): { ok: false; message: string; jobId?: number } {
  if (!isApiError(error)) return { ok: false, message: "Something went wrong. Please try again." };
  const jobId = error.details.job_id;
  return { ok: false, message: error.message, jobId: isPositiveInt(jobId) ? jobId : undefined };
}

const toJob = (job: Job) => ({ redirectTo: `/jobs/${job.id}` });

const isCount = (value: unknown): value is number => typeof value === "number" && Number.isInteger(value) && value >= 0;
const isHours = (value: unknown): value is number => typeof value === "number" && Number.isFinite(value) && value >= 0 && value <= 24 * 365;

// The API options of a task from the dialog's options, or why they are invalid. Only the
// options of the task are kept; a category and a run to retry exclude each other.
function taskOptions(task: TaskName, o: TaskOptions): { options: Record<string, unknown> } | { error: string } {
  if (o.categoryId !== undefined && !isPositiveInt(o.categoryId)) return { error: "Invalid category." };
  if (o.retryFailedRunId !== undefined && !isPositiveInt(o.retryFailedRunId)) return { error: "Invalid run id." };
  if (o.categoryId !== undefined && o.retryFailedRunId !== undefined) return { error: "Choose either a category or a run to retry." };
  if (task === "catalog_sync") {
    if (o.maxProducts !== undefined && !isCount(o.maxProducts)) return { error: "Invalid number of products." };
    if (o.resumeWithinHours !== undefined && !isHours(o.resumeWithinHours)) return { error: "Invalid number of hours." };
    return {
      options: {
        category_id: o.categoryId,
        retry_failed_run_id: o.retryFailedRunId,
        max_products: o.maxProducts,
        skip_products: o.skipProducts === true ? true : undefined,
        resume_within_hours: o.resumeWithinHours,
      },
    };
  }
  if (task === "price_refresh") {
    if (o.limit !== undefined && !isPositiveInt(o.limit)) return { error: "Invalid number of products." };
    if (o.skipFreshHours !== undefined && !isHours(o.skipFreshHours)) return { error: "Invalid number of hours." };
    return {
      options: {
        category: o.categoryId !== undefined ? String(o.categoryId) : undefined,
        retry_failed_run_id: o.retryFailedRunId,
        skip_fresh_hours: o.skipFreshHours,
        include_missing: o.includeMissing === true ? true : undefined,
        update_details: o.updateDetails === false ? false : undefined,
        limit: o.limit,
      },
    };
  }
  if (task === "ai_review") {
    if (o.retryFailedRunId !== undefined) return { error: "A Jev review has no failed pages to retry." };
    if (o.limit !== undefined && !isPositiveInt(o.limit)) return { error: "Invalid number of matches." };
    if (o.threshold !== undefined && !(typeof o.threshold === "number" && o.threshold >= 0.5 && o.threshold <= 1)) return { error: "The certainty threshold must be between 0.5 and 1." };
    if (o.productIds !== undefined && !(Array.isArray(o.productIds) && o.productIds.length <= 5000 && o.productIds.every(isPositiveInt))) return { error: "Invalid products." };
    return {
      options: {
        category_id: o.categoryId,
        product_ids: o.productIds?.length ? o.productIds : undefined,
        limit: o.limit,
        threshold: o.threshold,
        dry_run: o.dryRun === true ? true : undefined,
      },
    };
  }
  if (task === "api_price_refresh") {
    if (o.retryFailedRunId !== undefined) return { error: "API prices have no failed pages to retry." };
    if (o.limit !== undefined && !isPositiveInt(o.limit)) return { error: "Invalid number of products." };
    if (o.skipFreshHours !== undefined && !isHours(o.skipFreshHours)) return { error: "Invalid number of hours." };
    return {
      options: {
        category: o.categoryId !== undefined ? String(o.categoryId) : undefined,
        skip_fresh_hours: o.skipFreshHours,
        include_missing: o.includeMissing === true ? true : undefined,
        limit: o.limit,
      },
    };
  }
  if (task === "shop_export") {
    if (o.retryFailedRunId !== undefined) return { error: "A shop export has no failed pages to retry." };
    if (o.limit !== undefined && !isPositiveInt(o.limit)) return { error: "Invalid number of products." };
    const references = o.references ?? [];
    if (!Array.isArray(references) || references.length > 5000 || !references.every((r) => typeof r === "string" && REFERENCE_PATTERN.test(r)))
      return { error: "Invalid references: up to 5000 Antalis product numbers (letters, digits, - _ .)." };
    if (references.length === 0 && o.categoryId === undefined) return { error: "Give the references to export, or a category." };
    return {
      options: {
        references: references.length ? references : undefined,
        category: o.categoryId !== undefined ? String(o.categoryId) : undefined,
        include_missing: o.includeMissing === true ? true : undefined,
        activate: o.activate === true ? true : undefined,
        update_prices: o.updatePrices === true ? true : undefined,
        limit: o.limit,
      },
    };
  }
  if (task === "shop_price_update" || task === "shop_stock_update") {
    if (o.retryFailedRunId !== undefined || o.categoryId !== undefined) return { error: "A shop update covers every product in the shop." };
    if (o.limit !== undefined && !isPositiveInt(o.limit)) return { error: "Invalid number of products." };
    return { options: { force: o.force === true ? true : undefined, limit: o.limit } };
  }
  if (task === "matching") {
    if (o.mode && !MODES.includes(o.mode)) return { error: "Unknown matching mode." };
    if (o.retryFailedRunId !== undefined) return { error: "A matching run has no failed pages to retry." };
    return { options: { mode: o.mode ?? "incremental", reembed: o.reembed === true ? true : undefined, category_id: o.categoryId } };
  }
  return { error: "Unknown task." };
}

export async function startWorker(input: { key: string; task: TaskName; options?: TaskOptions }): Promise<ActionResult> {
  if (!KEY_PATTERN.test(input.key)) return { ok: false, message: "Invalid competitor key." };
  const built = taskOptions(input.task, input.options ?? {});
  if ("error" in built) return { ok: false, message: built.error };
  return run(
    () => apiFetch<Job>(`/competitors/${input.key}/worker/start`, { method: "POST", body: { task: input.task, options: built.options } }),
    toJob,
  );
}

// What a job with these options would cost, without starting it.
export async function estimateTask(input: { key: string; task: TaskName; options?: TaskOptions }): Promise<ActionResult<Estimate>> {
  if (!KEY_PATTERN.test(input.key)) return { ok: false, message: "Invalid competitor key." };
  const built = taskOptions(input.task, input.options ?? {});
  if ("error" in built) return { ok: false, message: built.error };
  try {
    const estimate = await apiFetch<Estimate>(`/competitors/${input.key}/worker/estimate`, { method: "POST", body: { task: input.task, options: built.options } });
    return { ok: true, data: estimate };
  } catch (error) {
    return failure(error);
  }
}

// The category tree of a competitor as picker options, loaded when a job dialog opens.
export async function loadCategoryOptions(input: { key: string }): Promise<ActionResult<CategoryOption[]>> {
  if (!KEY_PATTERN.test(input.key)) return { ok: false, message: "Invalid competitor key." };
  return { ok: true, data: await categoryOptions(input.key) };
}

// Deletes the category with its whole subtree; every later catalog sync skips it.
export async function banCategory(input: { id: number; reason?: string; bannedBy?: string }): Promise<ActionResult<BannedCategory>> {
  if (!isPositiveInt(input.id)) return { ok: false, message: "Invalid category id." };
  return run(
    () => apiFetch<BannedCategory>(`/categories/${input.id}/ban`, { method: "POST", body: { reason: note(input.reason), banned_by: note(input.bannedBy, 100) } }),
    (data) => ({ data }),
  );
}

// Recreates the category, empty and under a new id; `scrape` also queues its catalog sync
// (if that is refused, nothing is unbanned).
export async function unbanCategory(input: { banId: number; scrape: boolean; unbannedBy?: string }): Promise<ActionResult<UnbanResult>> {
  if (!isPositiveInt(input.banId)) return { ok: false, message: "Invalid ban id." };
  return run(
    () =>
      apiFetch<UnbanResult>(`/categories/banned/${input.banId}/unban`, {
        method: "POST",
        body: { scrape: input.scrape === true, unbanned_by: note(input.unbannedBy, 100) },
      }),
    (data) => ({ data }),
  );
}

export async function workerControl(input: { key: string; action: "pause" | "resume" | "stop" }): Promise<ActionResult> {
  if (!KEY_PATTERN.test(input.key)) return { ok: false, message: "Invalid competitor key." };
  if (!["pause", "resume", "stop"].includes(input.action)) return { ok: false, message: "Unknown action." };
  return run(() => apiFetch(`/competitors/${input.key}/worker/${input.action}`, { method: "POST" }));
}

export async function jobControl(input: { id: number; action: "pause" | "resume" | "cancel" }): Promise<ActionResult> {
  if (!isPositiveInt(input.id)) return { ok: false, message: "Invalid job id." };
  if (!["pause", "resume", "cancel"].includes(input.action)) return { ok: false, message: "Unknown action." };
  return run(() => apiFetch(`/jobs/${input.id}/${input.action}`, { method: "POST" }));
}

export async function restartJob(input: { id: number }): Promise<ActionResult> {
  if (!isPositiveInt(input.id)) return { ok: false, message: "Invalid job id." };
  return run(() => apiFetch<Job>(`/jobs/${input.id}/restart`, { method: "POST" }), toJob);
}

export async function deleteJob(input: { id: number }): Promise<ActionResult> {
  if (!isPositiveInt(input.id)) return { ok: false, message: "Invalid job id." };
  return run(() => apiFetch(`/jobs/${input.id}`, { method: "DELETE" }));
}

export async function retryFailedRun(input: { id: number }): Promise<ActionResult> {
  if (!isPositiveInt(input.id)) return { ok: false, message: "Invalid run id." };
  return run(() => apiFetch<Job>(`/runs/${input.id}/retry-failed`, { method: "POST" }), toJob);
}

export async function rerunDeprecated(input: { competitor?: string }): Promise<ActionResult<RerunResult>> {
  if (input.competitor && !KEY_PATTERN.test(input.competitor)) return { ok: false, message: "Invalid competitor key." };
  return run(
    () => apiFetch<RerunResult>("/matching/deprecated/rerun", { method: "POST", body: input.competitor ? { competitor: input.competitor } : {} }),
    (data) => ({ data }),
  );
}

export async function validateMatch(input: {
  productId: number;
  antalisProductId?: number;
  decidedBy?: string;
  comment?: string;
}): Promise<ActionResult> {
  if (!isPositiveInt(input.productId)) return { ok: false, message: "Invalid product id." };
  if (input.antalisProductId !== undefined && !isPositiveInt(input.antalisProductId)) {
    return { ok: false, message: "Invalid Antalis product id." };
  }
  return run(() =>
    apiFetch(`/matching/products/${input.productId}/validate`, {
      method: "POST",
      body: { antalis_product_id: input.antalisProductId, decided_by: note(input.decidedBy, 100), comment: note(input.comment) },
    }),
  );
}

export async function rejectMatch(input: { productId: number; decidedBy?: string; comment?: string }): Promise<ActionResult> {
  if (!isPositiveInt(input.productId)) return { ok: false, message: "Invalid product id." };
  return run(() =>
    apiFetch(`/matching/products/${input.productId}/reject`, {
      method: "POST",
      body: { decided_by: note(input.decidedBy, 100), comment: note(input.comment) },
    }),
  );
}

export async function resetMatch(input: { productId: number; decidedBy?: string; clearRejections?: boolean }): Promise<ActionResult> {
  if (!isPositiveInt(input.productId)) return { ok: false, message: "Invalid product id." };
  return run(() =>
    apiFetch(`/matching/products/${input.productId}/reset`, {
      method: "POST",
      body: { decided_by: note(input.decidedBy, 100), clear_rejections: input.clearRejections === true },
    }),
  );
}

export async function setNotificationRead(input: { id: number; read: boolean }): Promise<ActionResult> {
  if (!isPositiveInt(input.id)) return { ok: false, message: "Invalid notification id." };
  return run(() => apiFetch(`/notifications/${input.id}/${input.read ? "read" : "unread"}`, { method: "POST" }));
}

export async function markAllNotificationsRead(input: { competitor?: string }): Promise<ActionResult> {
  if (input.competitor && !KEY_PATTERN.test(input.competitor)) {
    return { ok: false, message: "Invalid competitor key." };
  }
  return run(() =>
    apiFetch("/notifications/read-all", {
      method: "POST",
      query: { competitor: input.competitor },
    }),
  );
}

// ---------------------------------------------------------------- recurring jobs (Planning)

const UNITS: readonly ScheduleUnit[] = ["hours", "days", "weeks", "months"];
const TIME_PATTERN = /^([01]\d|2[0-3]):[0-5]\d$/;

export type RecurrenceInput = {
  every: number;
  unit: ScheduleUnit;
  atTime?: string | null;
  weekdays?: number[];
  dayOfMonth?: number | null;
  // ISO date-time of the first possible occurrence (default: now).
  startsAt?: string | null;
  timezone?: string;
};

export type ScheduleInput = RecurrenceInput & {
  name: string;
  competitor: string;
  task: TaskName;
  options?: TaskOptions;
  enabled?: boolean;
  createdBy?: string;
};

function recurrenceBody(r: RecurrenceInput): { body: Record<string, unknown> } | { error: string } {
  if (!isPositiveInt(r.every) || r.every > 1000) return { error: "Every: a whole number between 1 and 1000." };
  if (!UNITS.includes(r.unit)) return { error: "Unknown unit." };
  if (r.atTime && !TIME_PATTERN.test(r.atTime)) return { error: "Time: HH:MM." };
  const weekdays = r.weekdays ?? [];
  if (!Array.isArray(weekdays) || !weekdays.every((d) => Number.isInteger(d) && d >= 0 && d <= 6)) return { error: "Invalid weekdays." };
  if (r.dayOfMonth != null && !(Number.isInteger(r.dayOfMonth) && r.dayOfMonth >= 1 && r.dayOfMonth <= 31)) return { error: "Day of the month: 1 to 31." };
  if (r.startsAt && Number.isNaN(Date.parse(r.startsAt))) return { error: "Invalid start date." };
  return {
    body: {
      every: r.every,
      unit: r.unit,
      at_time: r.unit === "hours" ? null : r.atTime || null,
      weekdays: r.unit === "weeks" ? [...new Set(weekdays)].sort() : [],
      day_of_month: r.unit === "months" ? r.dayOfMonth ?? null : null,
      starts_at: r.startsAt || null,
      timezone: r.timezone || "Europe/Paris",
    },
  };
}

// `update`: without the competitor and the author, which do not change.
function scheduleBody(input: ScheduleInput, update = false): { body: Record<string, unknown> } | { error: string } {
  const name = input.name?.trim();
  if (!name || name.length > 200) return { error: "Give the schedule a name (200 characters at most)." };
  if (!KEY_PATTERN.test(input.competitor)) return { error: "Choose a competitor." };
  const recurrence = recurrenceBody(input);
  if ("error" in recurrence) return recurrence;
  const built = taskOptions(input.task, input.options ?? {});
  if ("error" in built) return { error: built.error };
  return {
    body: {
      ...recurrence.body,
      name,
      job: { task: input.task, options: built.options },
      ...(update ? {} : { competitor: input.competitor, enabled: input.enabled !== false, created_by: note(input.createdBy, 100) }),
    },
  };
}

// The next occurrences of a recurrence, while the form is being filled (nothing is saved).
export async function previewRecurrence(input: RecurrenceInput): Promise<ActionResult<RecurrencePreview>> {
  const built = recurrenceBody(input);
  if ("error" in built) return { ok: false, message: built.error };
  try {
    return { ok: true, data: await apiFetch<RecurrencePreview>("/schedules/preview", { method: "POST", body: built.body }) };
  } catch (error) {
    return failure(error);
  }
}

export async function createSchedule(input: ScheduleInput): Promise<ActionResult<Schedule>> {
  const built = scheduleBody(input);
  if ("error" in built) return { ok: false, message: built.error };
  return run(
    () => apiFetch<Schedule>("/schedules", { method: "POST", body: built.body }),
    (schedule) => ({ data: schedule }),
  );
}

export async function updateSchedule(input: ScheduleInput & { id: number }): Promise<ActionResult<Schedule>> {
  if (!isPositiveInt(input.id)) return { ok: false, message: "Invalid schedule." };
  const built = scheduleBody(input, true);
  if ("error" in built) return { ok: false, message: built.error };
  return run(
    () => apiFetch<Schedule>(`/schedules/${input.id}`, { method: "PATCH", body: built.body }),
    (schedule) => ({ data: schedule }),
  );
}

export async function setScheduleEnabled(input: { id: number; enabled: boolean }): Promise<ActionResult> {
  if (!isPositiveInt(input.id)) return { ok: false, message: "Invalid schedule." };
  return run(() => apiFetch<Schedule>(`/schedules/${input.id}`, { method: "PATCH", body: { enabled: input.enabled === true } }));
}

export async function deleteSchedule(input: { id: number }): Promise<ActionResult> {
  if (!isPositiveInt(input.id)) return { ok: false, message: "Invalid schedule." };
  return run(() => apiFetch<void>(`/schedules/${input.id}`, { method: "DELETE" }));
}

export async function runScheduleNow(input: { id: number }): Promise<ActionResult> {
  if (!isPositiveInt(input.id)) return { ok: false, message: "Invalid schedule." };
  return run(() => apiFetch<Job>(`/schedules/${input.id}/run`, { method: "POST" }), toJob);
}

// ---------------------------------------------------------------- pricing

const DECIMAL_PATTERN = /^-?\d{1,6}(\.\d{1,4})?$/;
const PRICING_RULES: readonly PricingRule[] = ["competitor", "formula", "min_margin", "max_margin", "list_cap", "fallback", "no_price"];

function pricingBody(s: PricingSettings): { body: PricingSettings } | { error: string } {
  const decimals: [string, string | null][] = [
    ["Adjustment", s.adjust_percent],
    ["Price ratio", s.max_price_ratio],
    ["Purchase discount", s.list_discount_percent],
    ["Minimum margin", s.min_margin_percent],
    ["Maximum margin", s.max_margin_percent],
    ["Margin without competitor", s.fallback_margin_percent],
    ["Rounding", s.round_to],
    ["VAT", s.vat_percent],
  ];
  for (const [label, value] of decimals) {
    if (value === null && label === "Maximum margin") continue;
    if (typeof value !== "string" || !DECIMAL_PATTERN.test(value.trim())) return { error: `${label}: enter a number (dot as decimal separator).` };
  }
  if (!["cheapest", "median", "average"].includes(s.reference)) return { error: "Unknown reference price." };
  if (s.mode !== "rule" && s.mode !== "formula") return { error: "Unknown pricing mode." };
  if (typeof s.formula !== "string" || s.formula.length > 1000) return { error: "Formula: 1000 characters at most." };
  if (s.mode === "formula" && !s.formula.trim()) return { error: "Formula: write a formula, or switch back to the simple rule." };
  if (!Number.isInteger(s.max_price_age_days) || s.max_price_age_days < 1) return { error: "Price age: at least 1 day." };
  if (!Array.isArray(s.competitors) || !s.competitors.every((c) => KEY_PATTERN.test(c))) return { error: "Invalid competitors." };
  return {
    // Only the fields of the rule: the API refuses unknown ones (updated_at, competitors_available...).
    body: {
      mode: s.mode,
      formula: s.formula,
      reference: s.reference,
      competitors: s.competitors,
      include_auto_matched: s.include_auto_matched === true,
      max_price_age_days: s.max_price_age_days,
      max_price_ratio: s.max_price_ratio.trim(),
      unknown_tax_is_incl: s.unknown_tax_is_incl === true,
      use_api_cost: s.use_api_cost === true,
      list_discount_percent: s.list_discount_percent.trim(),
      min_margin_percent: s.min_margin_percent.trim(),
      fallback_margin_percent: s.fallback_margin_percent.trim(),
      cap_at_list_price: s.cap_at_list_price === true,
      round_to: s.round_to.trim(),
      vat_percent: s.vat_percent.trim(),
      adjust_percent: s.adjust_percent.trim(),
      max_margin_percent: s.max_margin_percent === null || s.max_margin_percent.trim() === "" ? null : s.max_margin_percent.trim(),
    },
  };
}

export type PricingPreviewInput = {
  settings?: PricingSettings;
  search?: string;
  rule?: PricingRule;
  withCompetitors?: boolean;
  sort?: "reference" | "margin" | "vs_list" | "change";
  offset?: number;
  limit?: number;
};

// Prices computed with the saved rule, or with the rule being edited (nothing is saved).
export async function previewPricing(input: PricingPreviewInput): Promise<ActionResult<PricingPreview>> {
  let settings: PricingSettings | undefined;
  if (input.settings) {
    const built = pricingBody(input.settings);
    if ("error" in built) return { ok: false, message: built.error };
    settings = built.body;
  }
  if (input.rule && !PRICING_RULES.includes(input.rule)) return { ok: false, message: "Unknown rule." };
  try {
    const data = await apiFetch<PricingPreview>("/pricing/preview", {
      method: "POST",
      body: {
        settings,
        search: input.search?.trim().slice(0, 200) || undefined,
        rule: input.rule,
        with_competitors: typeof input.withCompetitors === "boolean" ? input.withCompetitors : undefined,
        sort: input.sort && ["reference", "margin", "vs_list", "change"].includes(input.sort) ? input.sort : "reference",
        offset: isCount(input.offset) ? input.offset : 0,
        limit: isPositiveInt(input.limit) && input.limit <= 500 ? input.limit : 50,
      },
    });
    return { ok: true, data };
  } catch (error) {
    return failure(error);
  }
}

export async function savePricing(input: { settings: PricingSettings; updatedBy?: string }): Promise<ActionResult<PricingSettingsOut>> {
  const built = pricingBody(input.settings);
  if ("error" in built) return { ok: false, message: built.error };
  return run(
    () => apiFetch<PricingSettingsOut>("/pricing/settings", { method: "PUT", body: { ...built.body, updated_by: note(input.updatedBy, 100) } }),
    (saved) => ({ data: saved }),
  );
}
