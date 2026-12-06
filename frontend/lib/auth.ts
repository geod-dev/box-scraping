// Password gate helpers shared by proxy.ts (edge-compatible: Web Crypto only), the login
// actions and the server-side session check (lib/session.ts).
//
// A session cookie is "<issued at, ms>.<HMAC-SHA256 of it>": it expires on the server after
// SESSION_MAX_AGE, and it never contains the password. The HMAC key is SESSION_SECRET when set
// (recommended: then a stolen cookie cannot be used to guess the password), else a key derived
// from DASHBOARD_PASSWORD. Changing either one signs everybody out.

export const SESSION_COOKIE = "dashboard_session";
export const SESSION_MAX_AGE = 60 * 60 * 24 * 7; // seconds

const encoder = new TextEncoder();

export type GateMode = "open" | "password" | "closed";

// "password" when DASHBOARD_PASSWORD is set. Without it the console is open in development, and
// closed in production (fail closed) unless DASHBOARD_AUTH=off says it is protected elsewhere.
export function gateMode(): GateMode {
  if (process.env.DASHBOARD_PASSWORD) return "password";
  if (process.env.NODE_ENV === "production" && process.env.DASHBOARD_AUTH !== "off") return "closed";
  return "open";
}

async function hmacKey(): Promise<CryptoKey> {
  const secret = process.env.SESSION_SECRET || `dashboard-session-key:${process.env.DASHBOARD_PASSWORD ?? ""}`;
  return crypto.subtle.importKey("raw", encoder.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
}

function hex(buffer: ArrayBuffer): string {
  return Array.from(new Uint8Array(buffer), (byte) => byte.toString(16).padStart(2, "0")).join("");
}

async function sign(value: string): Promise<string> {
  return hex(await crypto.subtle.sign("HMAC", await hmacKey(), encoder.encode(value)));
}

export async function createSessionToken(now = Date.now()): Promise<string> {
  const issued = String(now);
  return `${issued}.${await sign(issued)}`;
}

export async function verifySessionToken(token: string | undefined, now = Date.now()): Promise<boolean> {
  if (!token) return false;
  const [issued, signature, extra] = token.split(".");
  if (!issued || !signature || extra !== undefined || !/^\d{1,16}$/.test(issued)) return false;
  const age = now - Number(issued);
  if (age < -60_000 || age > SESSION_MAX_AGE * 1000) return false;
  return constantTimeEqual(signature, await sign(issued));
}

// Both sides are hashed first, so the comparison always runs on equal-length strings.
export async function passwordMatches(input: string, expected: string): Promise<boolean> {
  const digest = async (value: string) => hex(await crypto.subtle.digest("SHA-256", encoder.encode(`dashboard-password:${value}`)));
  return constantTimeEqual(await digest(input), await digest(expected));
}

export function constantTimeEqual(a: string, b: string): boolean {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

// Only same-site relative paths are allowed, so the login redirect cannot send anyone away.
export function safeRedirectPath(value: unknown): string {
  if (typeof value !== "string" || value.length > 2000) return "/";
  // Browsers drop tabs and newlines from URLs ("/\t/evil.com" would become "//evil.com").
  if (/[\u0000-\u001f\u007f\\]/.test(value)) return "/";
  if (!value.startsWith("/") || value.startsWith("//")) return "/";
  let url: URL;
  try {
    url = new URL(value, "http://console.invalid");
  } catch {
    return "/";
  }
  if (url.origin !== "http://console.invalid" || url.pathname === "/login") return "/";
  return `${url.pathname}${url.search}${url.hash}`;
}
