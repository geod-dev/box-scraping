"use server";

import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";
import { SESSION_COOKIE, SESSION_MAX_AGE, createSessionToken, gateMode, passwordMatches, safeRedirectPath } from "@/lib/auth";

// Wrong passwords per client address: after MAX_FAILURES within WINDOW_MS, sign-in is refused
// until the window ends. In memory: enough for the single console container.
const WINDOW_MS = 15 * 60 * 1000;
const MAX_FAILURES = 10;
const FAILURE_DELAY_MS = 600;
const failures = new Map<string, { count: number; since: number }>();

async function clientAddress(): Promise<string> {
  const h = await headers();
  return h.get("x-forwarded-for")?.split(",")[0]?.trim() || h.get("x-real-ip") || "unknown";
}

function blocked(address: string, now: number): boolean {
  const entry = failures.get(address);
  if (!entry || now - entry.since > WINDOW_MS) return false;
  return entry.count >= MAX_FAILURES;
}

function recordFailure(address: string, now: number) {
  const entry = failures.get(address);
  if (!entry || now - entry.since > WINDOW_MS) failures.set(address, { count: 1, since: now });
  else entry.count += 1;
  if (failures.size > 10_000) failures.clear(); // bounded memory
}

export async function login(formData: FormData) {
  const expected = process.env.DASHBOARD_PASSWORD;
  if (gateMode() !== "password" || !expected) redirect("/");

  const next = safeRedirectPath(formData.get("next"));
  const address = await clientAddress();
  const now = Date.now();
  if (blocked(address, now)) redirect(`/login?error=locked&next=${encodeURIComponent(next)}`);

  const password = formData.get("password");
  if (typeof password !== "string" || !(await passwordMatches(password, expected))) {
    recordFailure(address, now);
    await new Promise((resolve) => setTimeout(resolve, FAILURE_DELAY_MS));
    redirect(`/login?error=1&next=${encodeURIComponent(next)}`);
  }
  failures.delete(address);

  const jar = await cookies();
  jar.set(SESSION_COOKIE, await createSessionToken(), {
    httpOnly: true,
    secure: process.env.NODE_ENV === "production",
    sameSite: "lax",
    path: "/",
    maxAge: SESSION_MAX_AGE,
  });
  redirect(next);
}

export async function logout() {
  const jar = await cookies();
  jar.delete(SESSION_COOKIE);
  redirect("/login");
}
