import { ApiUnavailable, PageHeader } from "@/components/kit";
import { PricingWorkbench } from "@/components/pricing-workbench";
import { apiFetch, settle } from "@/lib/api";
import type { PricingPreview, PricingSettingsOut } from "@/lib/types";

export const metadata = { title: "Pricing" };

export default async function PricingPage() {
  const [settings, preview] = await Promise.all([
    settle(apiFetch<PricingSettingsOut>("/pricing/settings")),
    settle(apiFetch<PricingPreview>("/pricing/preview", { method: "POST", body: { limit: 50 } })),
  ]);

  return (
    <>
      <PageHeader
        title="Pricing"
        description="How the shop prices are computed. Change the rule or write a formula: every product is priced again as you type. Save it, then send the prices to the shop, now or on a schedule."
      />
      {settings.error ? <ApiUnavailable message={settings.error} /> : null}
      {preview.error ? <ApiUnavailable message={preview.error} /> : null}
      {settings.data ? (
        <PricingWorkbench initialSettings={settings.data} initialPreview={preview.data} referenceKey={settings.data.reference_competitor} />
      ) : null}
    </>
  );
}
