import "server-only";

import { cookies } from "next/headers";
import { SESSION_COOKIE, gateMode, verifySessionToken } from "@/lib/auth";

// Server-side check of the password gate, independent of proxy.ts: lib/api.ts calls it before
// every request with the API key, so no page, server action or route handler can reach the API
// without a valid session, whatever the proxy matcher lets through.

export class SessionRequiredError extends Error {
  constructor() {
    super("Your session has expired: sign in again.");
    this.name = "SessionRequiredError";
  }
}

export async function hasSession(): Promise<boolean> {
  const mode = gateMode();
  if (mode === "open") return true;
  if (mode === "closed") return false;
  const jar = await cookies();
  return verifySessionToken(jar.get(SESSION_COOKIE)?.value);
}

export async function requireSession(): Promise<void> {
  if (!(await hasSession())) throw new SessionRequiredError();
}
