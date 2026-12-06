"use client";

import Link from "next/link";
import { Fragment, useEffect, useRef, useState, useTransition, type ReactNode } from "react";
import { useRouter } from "next/navigation";
import { CalendarClockIcon, ChevronDownIcon, ChevronRightIcon, RotateCcwIcon, SaveIcon, SearchIcon, SendIcon, SigmaIcon, SlidersHorizontalIcon } from "lucide-react";
import { toast } from "sonner";
import { previewPricing, savePricing, startWorker } from "@/app/actions";
import { ActionErrorNotice, Notice, StatCard, type Tone } from "@/components/kit";
import { FormulaEditor } from "@/components/formula-editor";
import { ProductThumb } from "@/components/product-thumb";
import { Button, buttonVariants } from "@/components/ui/button";
import { Card } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { InputGroup, InputGroupAddon, InputGroupInput } from "@/components/ui/input-group";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { cn } from "@/lib/utils";
import { formatDateTime, formatNumber, formatPrice, formatRelative } from "@/lib/format";
import type { PriceQuote, PricingPreview, PricingRule, PricingSettings, PricingSettingsOut } from "@/lib/types";

// The pricing rule on the left, the prices it gives on the right. Every change of the rule
// recomputes the preview (nothing is saved until "Save the rule"); the shop price update job
// uses the saved rule.

const PAGE = 50;
const DELAY_MS = 450;

export const RULE_LABELS: Record<PricingRule, string> = {
  competitor: "Follows the competitors",
  formula: "Formula",
  min_margin: "Minimum margin",
  max_margin: "Maximum margin",
  list_cap: "Capped at Antalis price",
  fallback: "No competitor",
  no_price: "No price",
};

const RULE_TONES: Record<PricingRule, Tone> = {
  competitor: "success",
  formula: "success",
  min_margin: "warning",
  max_margin: "violet",
  list_cap: "info",
  fallback: "neutral",
  no_price: "danger",
};

const SORTS = [
  { value: "reference", label: "Reference" },
  { value: "margin", label: "Lowest margin first" },
  { value: "vs_list", label: "Cheapest vs Antalis first" },
  { value: "change", label: "Biggest change vs shop" },
] as const;

type Sort = (typeof SORTS)[number]["value"];

function rulePart(settings: PricingSettingsOut): PricingSettings {
  return {
    mode: settings.mode,
    formula: settings.formula,
    reference: settings.reference,
    adjust_percent: settings.adjust_percent,
    competitors: settings.competitors,
    include_auto_matched: settings.include_auto_matched,
    max_price_age_days: settings.max_price_age_days,
    max_price_ratio: settings.max_price_ratio,
    unknown_tax_is_incl: settings.unknown_tax_is_incl,
    use_api_cost: settings.use_api_cost,
    list_discount_percent: settings.list_discount_percent,
    min_margin_percent: settings.min_margin_percent,
    max_margin_percent: settings.max_margin_percent,
    fallback_margin_percent: settings.fallback_margin_percent,
    cap_at_list_price: settings.cap_at_list_price,
    round_to: settings.round_to,
    vat_percent: settings.vat_percent,
  };
}

// "−3" for "-3.00", as typed by a person.
function clean(value: string | null): string {
  if (value === null) return "";
  const n = Number(value);
  return Number.isFinite(n) ? String(n) : value;
}

function percent(value: string | null | undefined, signed = false): string {
  if (value === null || value === undefined) return "—";
  const n = Number(value);
  return `${signed && n > 0 ? "+" : ""}${n.toLocaleString("en-GB", { maximumFractionDigits: 1 })} %`;
}

export function PricingWorkbench({ initialSettings, initialPreview, referenceKey }: { initialSettings: PricingSettingsOut; initialPreview: PricingPreview | null; referenceKey: string | null }) {
  const router = useRouter();
  const [saved, setSaved] = useState<PricingSettings>(() => normalize(rulePart(initialSettings)));
  const [draft, setDraft] = useState<PricingSettings>(() => normalize(rulePart(initialSettings)));
  const [meta, setMeta] = useState({ updatedAt: initialSettings.updated_at, updatedBy: initialSettings.updated_by });
  const [search, setSearch] = useState("");
  const [rule, setRule] = useState<PricingRule | null>(null);
  const [sort, setSort] = useState<Sort>("reference");
  const [offset, setOffset] = useState(0);
  const [preview, setPreview] = useState<PricingPreview | null>(initialPreview);
  const [loading, setLoading] = useState(false);
  const [previewError, setPreviewError] = useState<string | null>(null);
  const [error, setError] = useState<{ message: string; jobId?: number } | null>(null);
  const [expanded, setExpanded] = useState<number | null>(null);
  const [pending, startTransition] = useTransition();
  const requestId = useRef(0);
  const first = useRef(true);

  const dirty = JSON.stringify(draft) !== JSON.stringify(saved);
  const queryKey = JSON.stringify({ draft, search, rule, sort, offset });

  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    const id = ++requestId.current;
    setLoading(true);
    const timer = window.setTimeout(async () => {
      const q = JSON.parse(queryKey) as { draft: PricingSettings; search: string; rule: PricingRule | null; sort: Sort; offset: number };
      const result = await previewPricing({ settings: q.draft, search: q.search, rule: q.rule ?? undefined, sort: q.sort, offset: q.offset, limit: PAGE });
      if (id !== requestId.current) return;
      setLoading(false);
      if (result.ok) {
        setPreview(result.data ?? null);
        setPreviewError(null);
      } else {
        setPreviewError(result.message);
      }
    }, DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [queryKey]);

  function set<K extends keyof PricingSettings>(key: K, value: PricingSettings[K]) {
    setDraft((d) => ({ ...d, [key]: value }));
    setOffset(0);
  }

  function save() {
    setError(null);
    startTransition(async () => {
      const result = await savePricing({ settings: draft });
      if (!result.ok) {
        setError({ message: result.message });
        return;
      }
      const next = result.data ? normalize(rulePart(result.data)) : draft;
      setSaved(next);
      setDraft(next);
      setMeta({ updatedAt: result.data?.updated_at ?? null, updatedBy: result.data?.updated_by ?? null });
      toast.success("Pricing rule saved: the next shop price update uses it");
    });
  }

  function sendToShop() {
    if (!referenceKey) return;
    setError(null);
    startTransition(async () => {
      const result = await startWorker({ key: referenceKey, task: "shop_price_update", options: {} });
      if (!result.ok) {
        setError({ message: result.message, jobId: result.jobId });
        return;
      }
      const href = result.redirectTo;
      toast.success("Shop price update started", href ? { action: { label: "Open job", onClick: () => router.push(href) } } : undefined);
    });
  }

  const formulaError = draft.mode === "formula" && previewError?.startsWith("formula:") ? previewError : null;
  const otherError = formulaError ? null : previewError;
  const summary = preview?.summary;
  const pages = preview ? Math.max(1, Math.ceil(preview.total / PAGE)) : 1;

  return (
    <div className="grid items-start gap-6 xl:grid-cols-[22rem_minmax(0,1fr)]">
      {/* ---------------------------------------------------------------- the rule */}
      <Card className="gap-0 py-0 xl:sticky xl:top-24">
        <div className="space-y-5 p-5">
          <div className="space-y-1.5">
            <p className="text-sm font-semibold">How the price is set</p>
            <ToggleGroup type="single" variant="outline" value={draft.mode} onValueChange={(v) => v && set("mode", v as PricingSettings["mode"])} className="w-full">
              <ToggleGroupItem value="rule" className="flex-1 data-[state=on]:bg-primary data-[state=on]:text-primary-foreground">
                <SlidersHorizontalIcon />
                Simple rule
              </ToggleGroupItem>
              <ToggleGroupItem value="formula" className="flex-1 data-[state=on]:bg-primary data-[state=on]:text-primary-foreground">
                <SigmaIcon />
                Formula
              </ToggleGroupItem>
            </ToggleGroup>
          </div>

          <Section
            title={draft.mode === "formula" ? "1. Your formula" : "1. Follow the competitors"}
            hint={draft.mode === "formula" ? "Write the price from the cost, the Antalis price and the competitor prices." : "Which competitor price the shop aligns on."}
          >
            {draft.mode === "formula" ? (
              <FormulaEditor value={draft.formula} onChange={(v) => set("formula", v)} competitors={initialSettings.competitors_available} error={formulaError} checking={loading} />
            ) : (
              <>
            <div className="space-y-1.5">
              <p className="text-sm">Reference price</p>
              <ToggleGroup type="single" variant="outline" size="sm" value={draft.reference} onValueChange={(v) => v && set("reference", v as PricingSettings["reference"])} className="w-full">
                {(["cheapest", "median", "average"] as const).map((r) => (
                  <ToggleGroupItem key={r} value={r} className="flex-1 capitalize data-[state=on]:bg-primary data-[state=on]:text-primary-foreground">
                    {r}
                  </ToggleGroupItem>
                ))}
              </ToggleGroup>
            </div>
            <NumberRow id="adjust" label="Adjustment" suffix="%" value={draft.adjust_percent} onChange={(v) => set("adjust_percent", v)} hint={adjustHint(draft.adjust_percent, draft.reference)} />
              </>
            )}
          </Section>

          <Section title="2. Which competitor prices count" hint="Prices left out are listed, with the reason, under each product.">
            {initialSettings.competitors_available.length > 0 ? (
              <div className="space-y-1.5">
                <p className="text-sm">Competitors followed</p>
                <div className="flex flex-wrap gap-x-4 gap-y-1.5">
                  {initialSettings.competitors_available.map((c) => {
                    const all = draft.competitors.length === 0;
                    const checked = all || draft.competitors.includes(c.key);
                    return (
                      <label key={c.key} className="inline-flex items-center gap-1.5 text-sm">
                        <Checkbox
                          checked={checked}
                          onCheckedChange={(v) => {
                            const current = all ? initialSettings.competitors_available.map((x) => x.key) : draft.competitors;
                            const next = v === true ? [...new Set([...current, c.key])] : current.filter((k) => k !== c.key);
                            set("competitors", next.length === initialSettings.competitors_available.length ? [] : next);
                          }}
                        />
                        {c.name}
                      </label>
                    );
                  })}
                </div>
              </div>
            ) : null}
            <Check id="auto" checked={draft.include_auto_matched} onChange={(v) => set("include_auto_matched", v)} label="Also use automatic matches (not only validated ones)" />
            <Advanced title="More filters">
              <NumberRow id="age" label="Ignore prices older than" suffix="days" value={String(draft.max_price_age_days)} onChange={(v) => set("max_price_age_days", Number.parseInt(v || "0", 10))} />
              <NumberRow id="ratio" label="Ignore prices more than … × the Antalis price" suffix="×" value={draft.max_price_ratio} onChange={(v) => set("max_price_ratio", v)} hint="Above or below: usually another pack size (a box of 50 matched with a single piece)." />
              <Check id="ttc" checked={draft.unknown_tax_is_incl} onChange={(v) => set("unknown_tax_is_incl", v)} label="Competitor prices of unknown tax mode include VAT" />
            </Advanced>
          </Section>

          <Section title="3. Our cost" hint="The base of the margins.">
            <Check id="api" checked={draft.use_api_cost} onChange={(v) => set("use_api_cost", v)} label="Use our Antalis customer price (pricing API) when there is one" />
            <NumberRow id="discount" label="Purchase discount" suffix="%" value={draft.list_discount_percent} onChange={(v) => set("list_discount_percent", v)} hint="Without customer price: cost = Antalis web price minus this discount." />
          </Section>

          <Section title="4. Safety limits" hint={draft.mode === "formula" ? "Applied to the result of the formula." : "Applied after the competitor price."}>
            <NumberRow id="min" label="Never below cost +" suffix="%" value={draft.min_margin_percent} onChange={(v) => set("min_margin_percent", v)} />
            <NumberRow id="max" label="Never above cost +" suffix="%" value={draft.max_margin_percent ?? ""} placeholder="no limit" onChange={(v) => set("max_margin_percent", v.trim() === "" ? null : v)} />
            <NumberRow id="fallback" label="Fallback: cost +" hint={draft.mode === "formula" ? "When the formula gives no price." : "When no competitor price is kept."} suffix="%" value={draft.fallback_margin_percent} onChange={(v) => set("fallback_margin_percent", v)} />
            <Check id="cap" checked={draft.cap_at_list_price} onChange={(v) => set("cap_at_list_price", v)} label="Never above the Antalis web price" />
          </Section>

          <Section title="5. Rounding and VAT">
            <div className="grid grid-cols-2 gap-3">
              <div className="space-y-1.5">
                <Label className="font-normal">Round to</Label>
                <Select value={clean(draft.round_to)} onValueChange={(v) => set("round_to", v)}>
                  <SelectTrigger className="w-full">
                    <SelectValue>{formatPrice(clean(draft.round_to))}</SelectValue>
                  </SelectTrigger>
                  <SelectContent>
                    {["0.01", "0.05", "0.1", "0.5", "1"].map((step) => (
                      <SelectItem key={step} value={step}>
                        {formatPrice(step)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="vat" className="font-normal">
                  VAT
                </Label>
                <InputGroup>
                  <InputGroupInput id="vat" inputMode="decimal" value={draft.vat_percent} onChange={(e) => set("vat_percent", e.target.value)} />
                  <InputGroupAddon align="inline-end">%</InputGroupAddon>
                </InputGroup>
              </div>
            </div>
          </Section>
        </div>

        <div className="space-y-3 border-t bg-muted/30 p-5">
          {error ? <ActionErrorNotice title="Not done" error={error} /> : null}
          <div className="flex flex-wrap gap-2">
            <Button onClick={save} disabled={!dirty || pending || Boolean(formulaError)} title={formulaError ? "Fix the formula first" : undefined}>
              {pending ? <Spinner /> : <SaveIcon />}
              Save the rule
            </Button>
            <Button variant="outline" onClick={() => setDraft(saved)} disabled={!dirty || pending}>
              <RotateCcwIcon />
              Undo changes
            </Button>
          </div>
          <p className="text-xs text-muted-foreground">
            {dirty ? (
              <span className="font-medium text-amber-700">Unsaved changes: the preview shows them, the shop does not have them.</span>
            ) : meta.updatedAt ? (
              `Saved ${formatRelative(meta.updatedAt)}${meta.updatedBy ? ` by ${meta.updatedBy}` : ""}.`
            ) : (
              "Default rule, never saved."
            )}
          </p>
          <div className="flex flex-wrap gap-2 border-t pt-3">
            <Button variant="secondary" onClick={sendToShop} disabled={dirty || pending || !referenceKey} title={dirty ? "Save the rule first" : undefined}>
              <SendIcon />
              Send prices to the shop
            </Button>
            {referenceKey ? (
              <Link href={`/planning?new=shop_price_update&competitor=${referenceKey}`} className={buttonVariants({ variant: "ghost" })}>
                <CalendarClockIcon />
                Schedule it
              </Link>
            ) : null}
          </div>
        </div>
      </Card>

      {/* ---------------------------------------------------------------- the prices */}
      <div className="min-w-0 space-y-4">
        {summary ? (
          <div className="grid gap-3 sm:grid-cols-2 2xl:grid-cols-4">
            <StatCard label="Products priced" value={`${formatNumber(summary.priced)} / ${formatNumber(summary.products)}`} hint={`${formatNumber(summary.with_competitors)} with a competitor price`} />
            <StatCard label="Median margin" value={percent(summary.median_margin_percent)} hint="on cost" />
            <StatCard label="Median vs Antalis price" value={percent(summary.median_vs_list_percent, true)} tone={summary.median_vs_list_percent && Number(summary.median_vs_list_percent) > 0 ? "warning" : "default"} />
            <StatCard label="Prices to update" value={formatNumber(summary.changes)} hint="would change a price already in the shop" />
          </div>
        ) : null}

        {summary ? (
          <div className="flex flex-wrap gap-1.5" role="group" aria-label="Filter by rule">
            <RuleChip active={rule === null} onClick={() => (setRule(null), setOffset(0))} label="All" count={summary.products} />
            {(Object.keys(RULE_LABELS) as PricingRule[]).map((r) =>
              summary.by_rule[r] ? <RuleChip key={r} active={rule === r} tone={RULE_TONES[r]} onClick={() => (setRule(rule === r ? null : r), setOffset(0))} label={RULE_LABELS[r]} count={summary.by_rule[r]} /> : null,
            )}
          </div>
        ) : null}

        <div className="flex flex-wrap items-center gap-2">
          <InputGroup className="max-w-sm">
            <InputGroupAddon>
              <SearchIcon />
            </InputGroupAddon>
            <InputGroupInput value={search} onChange={(e) => (setSearch(e.target.value), setOffset(0))} placeholder="Reference or title" aria-label="Search products" />
          </InputGroup>
          <Select value={sort} onValueChange={(v) => (setSort(v as Sort), setOffset(0))}>
            <SelectTrigger className="w-60" aria-label="Sort">
              <SelectValue>{SORTS.find((s) => s.value === sort)?.label}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              {SORTS.map((s) => (
                <SelectItem key={s.value} value={s.value}>
                  {s.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {loading ? (
            <span className="inline-flex items-center gap-1.5 text-xs text-muted-foreground">
              <Spinner /> Computing…
            </span>
          ) : null}
        </div>

        {otherError ? <Notice tone="danger" title="Preview failed">{otherError}</Notice> : null}

        {preview ? (
          <Card className={cn("py-0 transition-opacity", loading && "opacity-60")}>
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="w-8" />
                  <TableHead>Product</TableHead>
                  <TableHead className="text-right">Our cost</TableHead>
                  <TableHead className="text-right">Competitors</TableHead>
                  <TableHead className="text-right">Our price</TableHead>
                  <TableHead className="text-right">Margin</TableHead>
                  <TableHead className="pr-4 text-right">In shop</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {preview.items.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={7} className="py-10 text-center text-muted-foreground">
                      No product matches.
                    </TableCell>
                  </TableRow>
                ) : (
                  preview.items.map((q) => <QuoteRow key={q.product_id} quote={q} open={expanded === q.product_id} onToggle={() => setExpanded(expanded === q.product_id ? null : q.product_id)} />)
                )}
              </TableBody>
            </Table>
            {pages > 1 ? (
              <div className="flex items-center justify-between border-t px-4 py-2 text-sm text-muted-foreground">
                <span>
                  {formatNumber(offset + 1)}–{formatNumber(Math.min(offset + PAGE, preview.total))} of {formatNumber(preview.total)}
                </span>
                <div className="flex gap-2">
                  <Button variant="outline" size="sm" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>
                    Previous
                  </Button>
                  <Button variant="outline" size="sm" disabled={offset + PAGE >= preview.total} onClick={() => setOffset(offset + PAGE)}>
                    Next
                  </Button>
                </div>
              </div>
            ) : null}
          </Card>
        ) : null}
      </div>
    </div>
  );
}

function normalize(s: PricingSettings): PricingSettings {
  return {
    ...s,
    adjust_percent: clean(s.adjust_percent),
    max_price_ratio: clean(s.max_price_ratio),
    list_discount_percent: clean(s.list_discount_percent),
    min_margin_percent: clean(s.min_margin_percent),
    max_margin_percent: s.max_margin_percent === null ? null : clean(s.max_margin_percent),
    fallback_margin_percent: clean(s.fallback_margin_percent),
    round_to: clean(s.round_to),
    formula: s.formula ?? "",
    vat_percent: clean(s.vat_percent),
  };
}

function adjustHint(value: string, reference: string): string {
  const n = Number(value);
  if (!Number.isFinite(n) || n === 0) return `Exactly the ${reference} competitor price.`;
  return `${Math.abs(n)} % ${n < 0 ? "below" : "above"} the ${reference} competitor price.`;
}

function QuoteRow({ quote: q, open, onToggle }: { quote: PriceQuote; open: boolean; onToggle: () => void }) {
  const used = q.offers.filter((o) => o.used);
  const differs = q.shop_price !== null && q.price !== null && Number(q.shop_price) !== Number(q.price);
  return (
    <Fragment>
      <TableRow className="cursor-pointer" onClick={onToggle} aria-expanded={open}>
        <TableCell className="pl-3">
          {open ? <ChevronDownIcon className="size-4 text-muted-foreground" /> : <ChevronRightIcon className="size-4 text-muted-foreground" />}
        </TableCell>
        <TableCell className="max-w-64 min-w-48">
          <div className="flex items-center gap-2.5">
            <ProductThumb src={q.image_url} />
            <div className="min-w-0">
              <Link href={`/products/${q.product_id}`} className="block truncate font-medium hover:text-primary" onClick={(e) => e.stopPropagation()} title={q.title ?? undefined}>
                {q.title ?? q.reference}
              </Link>
              <p className="truncate text-xs text-muted-foreground">
                {q.reference}
                {q.category ? ` · ${q.category}` : ""}
              </p>
            </div>
          </div>
        </TableCell>
        <TableCell className="text-right tabular-nums">
          {formatPrice(q.cost)}
          <p className="text-[11px] whitespace-nowrap text-muted-foreground">
            {q.cost_source === "api" ? `API · web ${formatPrice(q.list_price)}` : q.list_price !== null && q.cost !== null && Number(q.cost) !== Number(q.list_price) ? `web ${formatPrice(q.list_price)}` : q.cost_source ? "= web price" : "no Antalis price"}
          </p>
        </TableCell>
        <TableCell className="text-right tabular-nums">
          {q.offers.length === 0 ? (
            <span className="text-xs text-muted-foreground">none matched</span>
          ) : (
            <>
              {used.length ? formatPrice(q.reference_price) : <span className="text-muted-foreground">—</span>}
              <p className="text-[11px] text-muted-foreground">
                {used.length} of {q.offers.length} kept
              </p>
            </>
          )}
        </TableCell>
        <TableCell className="text-right tabular-nums">
          <p className="font-semibold" title={q.gross_price ? `${formatPrice(q.gross_price)} incl. VAT` : undefined}>
            {formatPrice(q.price)}
          </p>
          <p className="flex items-center justify-end gap-1 text-[11px] whitespace-nowrap text-muted-foreground">
            <span className={cn("size-1.5 rounded-full", DOTS[RULE_TONES[q.rule]])} aria-hidden />
            {RULE_LABELS[q.rule]}
          </p>
        </TableCell>
        <TableCell className={cn("text-right tabular-nums", q.margin_percent !== null && Number(q.margin_percent) < 5 && "text-rose-700")}>
          {percent(q.margin_percent)}
          {q.vs_list_percent !== null ? <p className="text-[11px] whitespace-nowrap text-muted-foreground">{percent(q.vs_list_percent, true)} vs web</p> : null}
        </TableCell>
        <TableCell className="pr-4 text-right tabular-nums">
          {q.shop_price !== null ? (
            <span className={cn(differs && "text-amber-700")}>{formatPrice(q.shop_price)}</span>
          ) : (
            <span className="text-xs text-muted-foreground">not sent</span>
          )}
        </TableCell>
      </TableRow>
      {open ? (
        <TableRow className="bg-muted/30 hover:bg-muted/30">
          <TableCell />
          <TableCell colSpan={6} className="py-3 whitespace-normal">
            <p className="text-sm">
              <span className="font-medium">How: </span>
              {q.explanation}.
              {q.gross_price ? <span className="text-muted-foreground"> {formatPrice(q.gross_price)} incl. VAT.</span> : null}
            </p>
            {q.cost_note ? <p className="mt-1 text-xs text-amber-700">{q.cost_note}</p> : null}
            {q.shop_price_at ? <p className="mt-1 text-xs text-muted-foreground">Last sent to the shop {formatDateTime(q.shop_price_at)}.</p> : null}
            {q.offers.length ? (
              <table className="mt-3 w-full max-w-3xl text-xs">
                <thead className="text-muted-foreground">
                  <tr>
                    <th className="py-1 text-left font-medium">Competitor product</th>
                    <th className="py-1 text-right font-medium">Price excl. VAT</th>
                    <th className="py-1 text-left font-medium pl-4">Observed</th>
                    <th className="py-1 text-left font-medium pl-4">Used?</th>
                  </tr>
                </thead>
                <tbody>
                  {q.offers.map((o) => (
                    <tr key={o.product_id} className="border-t border-border/60">
                      <td className="py-1.5 pr-2">
                        <span className="font-medium">{o.competitor_name}</span> ·{" "}
                        <Link href={`/products/${o.product_id}`} className="hover:text-primary">
                          {o.title ?? `#${o.product_id}`}
                        </Link>
                        {o.match_status !== "validated" ? <span className="text-muted-foreground"> (auto match)</span> : null}
                      </td>
                      <td className="py-1.5 text-right tabular-nums">{formatPrice(o.net_price)}</td>
                      <td className="py-1.5 pl-4 text-muted-foreground">{o.observed_at ? formatRelative(o.observed_at) : "—"}</td>
                      <td className={cn("py-1.5 pl-4", o.used ? "text-emerald-700" : "text-muted-foreground")}>{o.used ? "yes" : `no: ${o.excluded_reason}`}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            ) : (
              <p className="mt-1 text-xs text-muted-foreground">No competitor product is matched with it yet.</p>
            )}
          </TableCell>
        </TableRow>
      ) : null}
    </Fragment>
  );
}

function RuleChip({ active, onClick, label, count, tone }: { active: boolean; onClick: () => void; label: string; count: number; tone?: Tone }) {
  return (
    <button
      type="button"
      onClick={onClick}
      aria-pressed={active}
      className={cn(
        "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium transition",
        active ? "border-primary bg-primary text-primary-foreground" : "bg-background hover:bg-muted",
      )}
    >
      {tone && !active ? <span className={cn("size-2 rounded-full", DOTS[tone])} aria-hidden /> : null}
      {label}
      <span className={cn("tabular-nums", active ? "opacity-80" : "text-muted-foreground")}>{formatNumber(count)}</span>
    </button>
  );
}

const DOTS: Record<Tone, string> = {
  neutral: "bg-slate-400",
  info: "bg-sky-500",
  success: "bg-emerald-500",
  warning: "bg-amber-500",
  danger: "bg-rose-500",
  violet: "bg-violet-500",
};

function Section({ title, hint, children }: { title: string; hint?: string; children: ReactNode }) {
  return (
    <section className="space-y-3">
      <div>
        <h2 className="text-sm font-semibold">{title}</h2>
        {hint ? <p className="text-xs text-muted-foreground">{hint}</p> : null}
      </div>
      {children}
    </section>
  );
}

function Advanced({ title, children }: { title: string; children: ReactNode }) {
  return (
    <details className="group rounded-md border px-3 py-2">
      <summary className="flex cursor-pointer list-none items-center justify-between text-xs font-medium text-muted-foreground">
        {title}
        <ChevronDownIcon className="size-3.5 transition group-open:rotate-180" />
      </summary>
      <div className="mt-3 space-y-3">{children}</div>
    </details>
  );
}

function NumberRow({ id, label, suffix, value, onChange, hint, placeholder }: { id: string; label: string; suffix: string; value: string; onChange: (value: string) => void; hint?: string; placeholder?: string }) {
  return (
    <div className="space-y-1">
      <div className="flex items-center justify-between gap-3">
        <Label htmlFor={id} className="font-normal">
          {label}
        </Label>
        <InputGroup className="w-28 shrink-0">
          <InputGroupInput id={id} inputMode="decimal" value={value} placeholder={placeholder} onChange={(e) => onChange(e.target.value.replace(",", "."))} className="text-right tabular-nums" />
          <InputGroupAddon align="inline-end">{suffix}</InputGroupAddon>
        </InputGroup>
      </div>
      {hint ? <p className="text-xs text-muted-foreground">{hint}</p> : null}
    </div>
  );
}

function Check({ id, checked, onChange, label }: { id: string; checked: boolean; onChange: (checked: boolean) => void; label: string }) {
  return (
    <div className="flex items-start gap-2">
      <Checkbox id={id} checked={checked} onCheckedChange={(v) => onChange(v === true)} className="mt-0.5" />
      <Label htmlFor={id} className="font-normal leading-snug">
        {label}
      </Label>
    </div>
  );
}
