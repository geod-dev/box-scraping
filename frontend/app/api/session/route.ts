import { hasSession } from "@/lib/session";

// 200 while the browser holds a valid session, 401 otherwise (the live stream checks it when
// it is refused, to send the user back to the sign-in page).
export const dynamic = "force-dynamic";

export async function GET() {
  const ok = await hasSession();
  return Response.json({ ok }, { status: ok ? 200 : 401, headers: { "Cache-Control": "no-store" } });
}
