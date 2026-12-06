import { NextResponse, type NextRequest } from "next/server";
import { SESSION_COOKIE, gateMode, verifySessionToken } from "@/lib/auth";

// Password gate of the whole console (DASHBOARD_PASSWORD; see lib/auth.ts for the modes).
// Pages without a valid session are redirected to /login, /api/* routes answer 401. The API
// client checks the session again on the server (lib/session.ts), so this is not the only lock.

export async function proxy(request: NextRequest) {
  const { pathname } = request.nextUrl;
  if (pathname === "/healthz") return NextResponse.next();

  const mode = gateMode();
  if (mode === "open") return NextResponse.next();
  if (mode === "closed") {
    return new NextResponse("The console is locked: set DASHBOARD_PASSWORD (or DASHBOARD_AUTH=off behind another gate).", {
      status: 503,
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    });
  }

  if (pathname === "/login") return NextResponse.next();
  if (await verifySessionToken(request.cookies.get(SESSION_COOKIE)?.value)) return NextResponse.next();

  if (pathname.startsWith("/api/")) {
    return NextResponse.json({ ok: false, message: "Sign in first." }, { status: 401 });
  }
  const login = new URL("/login", request.url);
  login.searchParams.set("next", pathname + request.nextUrl.search);
  return NextResponse.redirect(login);
}

export const config = {
  matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"],
};
