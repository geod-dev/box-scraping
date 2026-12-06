"use client";

import { ErrorPanel } from "@/components/error-panel";

// Errors outside the console layout (sign-in page). Console pages have their own boundary,
// inside the layout, so the sidebar stays: app/(console)/error.tsx.
export default function RootError(props: { error: Error & { digest?: string }; reset: () => void }) {
  return <ErrorPanel {...props} />;
}
