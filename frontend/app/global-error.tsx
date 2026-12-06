"use client";

import "./globals.css";
import { ErrorPanel } from "@/components/error-panel";

// Last resort: an error in the root layout itself (it replaces the whole document).
export default function GlobalError(props: { error: Error & { digest?: string }; reset: () => void }) {
  return (
    <html lang="en">
      <body className="bg-background font-sans antialiased">
        <ErrorPanel {...props} />
      </body>
    </html>
  );
}
