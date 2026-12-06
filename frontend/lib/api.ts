import "server-only";

import { SessionRequiredError, requireSession } from "@/lib/session";

// Server-only client for the Competitor catalog API.
// The API key is read from the environment on the server and never reaches the browser; every
// request first checks the password gate (lib/session.ts).

// Local API of `catalog-scraper api`; production sets SCRAPER_API_URL (required there).
const DEVELOPMENT_BASE_URL = "http://127.0.0.1:8000/api/v1";

export class ApiError extends Error {
  readonly status: number;
  readonly code: string | null;
  // `error.details` of the API (e.g. `job_id`: the job that blocks a request).
  readonly details: Record<string, unknown>;

  constructor(status: number, message: string, code: string | null = null, details: Record<string, unknown> = {}) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

// Clearer wording for error codes the UI can hit; other codes keep the API message.
const ERROR_MESSAGES: Record<string, string> = {
  matching_reference: "Antalis is the reference catalog: its products are not matched.",
  reference_catalog_required: "The Antalis catalog has not been fully synced yet: run an Antalis catalog sync first.",
  reference_missing: "The Antalis catalog is not in the database yet.",
  matching_not_configured: "Matching is not configured on the server (no Voyage API key).",
  match_not_found: "This product has not been matched yet.",
  invalid_antalis_product: "The chosen product is not an Antalis product.",
  antalis_product_required: "There is no proposal to validate: choose an Antalis product.",
  job_not_restartable: "Only interrupted, failed or cancelled jobs can be restarted.",
  nothing_to_retry: "This run has no failed pages left to retry.",
  task_unsupported: "This task does not exist for this competitor.",
  pricing_unavailable: "Prices cannot be computed: no competitor is sold in the shop (options.shop_export).",
};

type QueryValue = string | number | boolean | null | undefined | Array<string | number>;

export type ApiRequest = {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  query?: Record<string, QueryValue>;
  body?: unknown;
};

async function readConfig() {
  try {
    await requireSession();
  } catch (error) {
    if (error instanceof SessionRequiredError) throw new ApiError(401, error.message, "session_required");
    throw error;
  }
  const apiKey = process.env.SCRAPER_API_KEY;
  if (!apiKey) {
    throw new ApiError(500, "SCRAPER_API_KEY is not configured on the server.", "config");
  }
  const configured = process.env.SCRAPER_API_URL;
  if (!configured && process.env.NODE_ENV === "production") {
    throw new ApiError(500, "SCRAPER_API_URL is not configured on the server.", "config");
  }
  const baseUrl = (configured || DEVELOPMENT_BASE_URL).replace(/\/+$/, "");
  return { apiKey, baseUrl };
}

function buildQueryString(query: ApiRequest["query"]): string {
  const params = new URLSearchParams();
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value === undefined || value === null || value === "") continue;
    if (Array.isArray(value)) {
      for (const item of value) params.append(key, String(item));
    } else {
      params.set(key, String(value));
    }
  }
  const serialized = params.toString();
  return serialized ? `?${serialized}` : "";
}

type ErrorInfo = { message: string; code: string | null; details?: Record<string, unknown> };

function extractMessage(payload: unknown, fallback: string): ErrorInfo {
  if (payload && typeof payload === "object") {
    const p = payload as Record<string, unknown>;
    if (p.error && typeof p.error === "object") {
      const e = p.error as Record<string, unknown>;
      return {
        message: typeof e.message === "string" ? e.message : fallback,
        code: typeof e.code === "string" ? e.code : null,
        details: e.details && typeof e.details === "object" ? (e.details as Record<string, unknown>) : undefined,
      };
    }
    if (Array.isArray(p.detail)) {
      const first = p.detail[0] as { msg?: string; loc?: unknown[] } | undefined;
      const where = first?.loc?.filter((x) => x !== "body").join(".");
      return {
        message: first?.msg ? (where ? `${where}: ${first.msg}` : first.msg) : fallback,
        code: "validation_error",
      };
    }
    if (typeof p.detail === "string") return { message: p.detail, code: null };
  }
  return { message: fallback, code: null };
}

export async function apiFetch<T>(path: string, request: ApiRequest = {}): Promise<T> {
  const { apiKey, baseUrl } = await readConfig();
  const method = request.method ?? "GET";
  const headers: Record<string, string> = {
    Accept: "application/json",
    "X-API-Key": apiKey,
  };
  const hasBody = request.body !== undefined;
  if (hasBody) headers["Content-Type"] = "application/json";

  let response: Response;
  try {
    response = await fetch(`${baseUrl}${path}${buildQueryString(request.query)}`, {
      method,
      headers,
      body: hasBody ? JSON.stringify(request.body) : undefined,
      cache: "no-store",
      signal: AbortSignal.timeout(20_000),
    });
  } catch {
    throw new ApiError(502, "The scraper API is unreachable right now.", "unreachable");
  }

  const text = await response.text();
  let payload: unknown = undefined;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = undefined;
    }
  }

  if (!response.ok) {
    const { message, code, details } = extractMessage(payload, `API request failed (${response.status}).`);
    throw new ApiError(response.status, (code && ERROR_MESSAGES[code]) || message, code, details);
  }

  return payload as T;
}

export function isApiError(error: unknown): error is ApiError {
  return error instanceof ApiError;
}

// Lets a page render other sections when one request fails.
export async function settle<T>(
  work: Promise<T>,
): Promise<{ data: T; error: null } | { data: null; error: string }> {
  try {
    return { data: await work, error: null };
  } catch (error) {
    return {
      data: null,
      error: isApiError(error) ? error.message : "Unexpected error while loading this section.",
    };
  }
}


// Opens a server-sent events stream of the API (no timeout: it lives as long as `signal`).
export async function apiEventStream(path: string, signal: AbortSignal): Promise<Response> {
  const { apiKey, baseUrl } = await readConfig();
  return fetch(`${baseUrl}${path}`, {
    headers: { Accept: "text/event-stream", "X-API-Key": apiKey },
    cache: "no-store",
    signal,
  });
}
