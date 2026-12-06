import Link from "next/link";
import { buttonVariants } from "@/components/ui/button";
import { Card } from "@/components/ui/card";

export default function NotFound() {
  return (
    <Card className="mx-auto mt-16 max-w-lg items-center px-8 py-8 text-center">
      <p className="text-sm font-semibold tracking-wide text-muted-foreground uppercase">Not found</p>
      <h1 className="text-xl font-semibold">This page does not exist</h1>
      <p className="text-sm text-muted-foreground">The item may have been deleted, or the link is wrong.</p>
      <Link href="/" className={buttonVariants({ size: "lg" })}>
        Back to the overview
      </Link>
    </Card>
  );
}
