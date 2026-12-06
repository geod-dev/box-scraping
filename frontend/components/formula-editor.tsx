"use client";

import { useRef } from "react";
import { AlertCircleIcon, CheckCircle2Icon, SparklesIcon } from "lucide-react";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuLabel, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";

// Editor of the price formula (Pricing page, mode "formula"). The API checks and evaluates the
// formula (services/pricing_formula.py); the error of the last preview is shown under it.

export const VARIABLES: { name: string; label: string }[] = [
  { name: "cost", label: "Our cost excl. VAT (Antalis customer price, or web price minus the purchase discount)" },
  { name: "list_price", label: "Antalis web price excl. VAT" },
  { name: "api_cost", label: "Antalis customer price from the pricing API (missing when there is none)" },
  { name: "cheapest", label: "Cheapest kept competitor price" },
  { name: "median", label: "Median of the kept competitor prices" },
  { name: "average", label: "Average of the kept competitor prices" },
  { name: "highest", label: "Highest kept competitor price" },
  { name: "offers", label: "Number of kept competitor prices (0 when none)" },
];

const FUNCTIONS: { name: string; insert: string; label: string }[] = [
  { name: "min", insert: "min(, )", label: "min(a, b, …): the smallest present value" },
  { name: "max", insert: "max(, )", label: "max(a, b, …): the largest present value" },
  { name: "if", insert: "if(, , )", label: "if(condition, then, otherwise), e.g. if(offers > 0, cheapest, cost * 1.25)" },
  { name: "coalesce", insert: "coalesce(, )", label: "coalesce(a, b, …): the first present value, e.g. coalesce(cenpac_fr, median)" },
  { name: "round_to", insert: "round_to(, 0.05)", label: "round_to(x, 0.05): the nearest multiple" },
  { name: "round_up", insert: "round_up(, 0.10)", label: "round_up(x, 0.10): the next multiple up" },
  { name: "round_down", insert: "round_down(, 1)", label: "round_down(x, 1): the next multiple down" },
];

export const EXAMPLES: { label: string; formula: string }[] = [
  { label: "3 % below the cheapest competitor, at least cost + 10 %", formula: "if(offers > 0, max(cheapest * 0.97, cost * 1.10), cost * 1.25)" },
  { label: "Median of the competitors, never above the Antalis price", formula: "min(median, list_price)" },
  { label: "Follow one competitor first, else the cheapest", formula: "coalesce(cenpac_fr, cheapest) * 0.98" },
  { label: "Undercut by 0.10 € when 2+ competitors", formula: "if(offers >= 2, cheapest - 0.10, cost * 1.30)" },
  { label: "Cost + 20 %, ending in .90 (prices above 10 €)", formula: "if(cost * 1.2 > 10, round_up(cost * 1.2, 1) - 0.10, cost * 1.2)" },
];

export function FormulaEditor({
  value,
  onChange,
  competitors,
  error,
  checking,
}: {
  value: string;
  onChange: (value: string) => void;
  competitors: { key: string; name: string }[];
  error: string | null;
  checking: boolean;
}) {
  const ref = useRef<HTMLTextAreaElement>(null);

  // Insert at the cursor; the cursor lands on the first empty argument of an inserted function.
  function insert(snippet: string) {
    const el = ref.current;
    const start = el?.selectionStart ?? value.length;
    const end = el?.selectionEnd ?? value.length;
    const before = value.slice(0, start);
    const pad = before && !/[\s(,]$/.test(before) ? " " : "";
    const next = `${before}${pad}${snippet}${value.slice(end)}`;
    onChange(next);
    const hole = snippet.indexOf("(");
    const caret = before.length + pad.length + (hole >= 0 ? hole + 1 : snippet.length);
    requestAnimationFrame(() => {
      el?.focus();
      el?.setSelectionRange(caret, caret);
    });
  }

  return (
    <div className="space-y-3">
      <div className="flex items-center justify-between gap-2">
        <label htmlFor="formula" className="text-sm">
          Price excl. VAT per sales unit =
        </label>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" size="sm" className="h-7 px-2 text-xs">
              <SparklesIcon />
              Examples
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-80">
            <DropdownMenuLabel className="text-xs text-muted-foreground">Replace the formula with</DropdownMenuLabel>
            {EXAMPLES.map((example) => (
              <DropdownMenuItem key={example.formula} onSelect={() => onChange(example.formula)} className="flex-col items-start gap-0.5">
                <span className="text-sm">{example.label}</span>
                <code className="font-mono text-[11px] text-muted-foreground">{example.formula}</code>
              </DropdownMenuItem>
            ))}
          </DropdownMenuContent>
        </DropdownMenu>
      </div>

      <div className={cn("overflow-hidden rounded-lg border bg-background shadow-xs transition focus-within:ring-[3px]", error ? "border-destructive focus-within:ring-destructive/20" : "focus-within:border-ring focus-within:ring-ring/50")}>
        <textarea
          id="formula"
          ref={ref}
          value={value}
          onChange={(e) => onChange(e.target.value)}
          spellCheck={false}
          autoComplete="off"
          rows={4}
          maxLength={1000}
          aria-invalid={Boolean(error)}
          aria-describedby="formula-status"
          className="block w-full resize-y bg-transparent px-3 py-2.5 font-mono text-[13px] leading-relaxed outline-none placeholder:text-muted-foreground"
          placeholder="if(offers > 0, cheapest * 0.97, cost * 1.25)"
        />
        <div id="formula-status" className={cn("flex items-start gap-1.5 border-t px-3 py-1.5 text-xs", error ? "bg-destructive/5 text-destructive" : "bg-muted/40 text-muted-foreground")} aria-live="polite">
          {error ? (
            <>
              <AlertCircleIcon className="mt-px size-3.5 shrink-0" />
              <span>{error.replace(/^formula:\s*/, "")}</span>
            </>
          ) : checking ? (
            <span>Checking…</span>
          ) : (
            <>
              <CheckCircle2Icon className="mt-px size-3.5 shrink-0 text-emerald-600" />
              <span>Valid: the prices on the right use it.</span>
            </>
          )}
        </div>
      </div>

      <Palette title="Values">
        {VARIABLES.map((v) => (
          <Token key={v.name} label={v.label} onClick={() => insert(v.name)}>
            {v.name}
          </Token>
        ))}
      </Palette>
      {competitors.length ? (
        <Palette title="One competitor (its cheapest kept price)">
          {competitors.map((c) => (
            <Token key={c.key} label={`${c.name}: its cheapest kept price for the product (missing when none)`} onClick={() => insert(c.key)}>
              {c.key}
            </Token>
          ))}
        </Palette>
      ) : null}
      <Palette title="Functions">
        {FUNCTIONS.map((f) => (
          <Token key={f.name} label={f.label} onClick={() => insert(f.insert)} kind="function">
            {f.name}()
          </Token>
        ))}
      </Palette>
      <p className="text-xs leading-relaxed text-muted-foreground">
        Operators <Code>+ − * /</Code>, comparisons <Code>&lt; &gt; &lt;= &gt;= ==</Code>, <Code>and</Code> <Code>or</Code> <Code>not</Code>. A value can be missing (no competitor price): calculations with it are missing too, <Code>min</Code>/<Code>max</Code> skip it. When the formula gives no price, the fallback margin below applies.
      </p>
    </div>
  );
}

function Palette({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1.5">
      <p className="text-[11px] font-medium tracking-wide text-muted-foreground uppercase">{title}</p>
      <div className="flex flex-wrap gap-1">{children}</div>
    </div>
  );
}

function Token({ children, label, onClick, kind = "value" }: { children: React.ReactNode; label: string; onClick: () => void; kind?: "value" | "function" }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          onClick={onClick}
          className={cn(
            "rounded-md border px-1.5 py-0.5 font-mono text-[11px] transition hover:border-primary/50 hover:bg-primary/5 focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
            kind === "function" ? "text-violet-700" : "text-foreground",
          )}
        >
          {children}
        </button>
      </TooltipTrigger>
      <TooltipContent className="max-w-64">{label}</TooltipContent>
    </Tooltip>
  );
}

function Code({ children }: { children: React.ReactNode }) {
  return <code className="rounded bg-muted px-1 font-mono text-[11px] text-foreground">{children}</code>;
}
