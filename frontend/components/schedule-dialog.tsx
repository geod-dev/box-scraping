"use client";

import { TIME_ZONE } from "@/lib/format";

import { useEffect, useRef, useState, useTransition, type FormEvent, type ReactNode } from "react";
import { useRouter } from "next/navigation";
import { CalendarClockIcon, ChevronDownIcon } from "lucide-react";
import { toast } from "sonner";
import { createSchedule, estimateTask, loadCategoryOptions, previewRecurrence, updateSchedule, type RecurrenceInput } from "@/app/actions";
import { CategoryPicker } from "@/components/category-picker";
import { EstimateLine } from "@/components/job-progress";
import { ActionErrorNotice } from "@/components/kit";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { Textarea } from "@/components/ui/textarea";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import type { CategoryOption } from "@/lib/categories";
import { TASK_UNAVAILABLE_LABELS } from "@/lib/matching";
import { MATCHING_MODES } from "@/lib/matching";
import { TASK_COLORS, UNIT_LABELS, WEEKDAYS, taskOptionsOf } from "@/lib/schedules";
import { TASK_LABELS, type TaskOptions } from "@/lib/tasks";
import type { Estimate, MatchingMode, RecurrencePreview, Schedule, ScheduleUnit, TaskAvailability, TaskName } from "@/lib/types";

// Create or edit a recurring job: what (competitor, task, its main options) and when (every N
// hours/days/weeks/months, at a time, on weekdays or a day of the month). The next runs and the
// duration of one run are shown while the form is filled.

export type ScheduleCompetitor = { key: string; name: string; tasks: Record<string, TaskAvailability> };

const TASK_ORDER: TaskName[] = ["catalog_sync", "price_refresh", "api_price_refresh", "matching", "ai_review", "shop_export", "shop_price_update", "shop_stock_update"];
const CATEGORY_TASKS = new Set<TaskName>(["catalog_sync", "price_refresh", "api_price_refresh", "matching", "ai_review", "shop_export"]);
const DELAY_MS = 400;

const TASK_HINTS: Record<TaskName, string> = {
  catalog_sync: "Discovers new products and flags the ones removed from the site. Uses scraping credits: weekly or monthly is usually enough.",
  price_refresh: "Re-reads the prices of the products already scraped. Uses scraping credits.",
  api_price_refresh: "Asks the Antalis pricing API for our customer prices. No scraping credit.",
  matching: "Matches the new or changed products with Antalis. Run it after the catalog syncs.",
  ai_review: "Lets Jev review the matches waiting for a human.",
  shop_export: "Creates and updates the products in the shop.",
  shop_price_update: "Sends the prices of the pricing rule to the shop. Run it after the price refreshes.",
  shop_stock_update: "Sends the availability of the Antalis API to the shop as stock. Run it after the API prices.",
};

function parseReferences(text: string): string[] {
  return [...new Set(text.split(/[\s,;]+/).filter(Boolean))];
}

function numberField(value: string, integer = true): number | undefined {
  if (value.trim() === "") return undefined;
  const n = Number(value);
  return Number.isFinite(n) && n >= 0 && (!integer || Number.isInteger(n)) ? n : Number.NaN;
}

const str = (n: number | undefined | null) => (n === undefined || n === null ? "" : String(n));

// "2026-12-07T03:00" (local) from an ISO date.
function toLocalInput(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

export function ScheduleDialog({
  open,
  onOpenChange,
  competitors,
  schedule,
  initial,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  competitors: ScheduleCompetitor[];
  schedule?: Schedule;
  // New schedule: preselected competitor and task (e.g. from the Pricing page).
  initial?: { competitor?: string; task?: TaskName };
}) {
  const router = useRouter();
  const [pending, startTransition] = useTransition();
  const saved = schedule ? taskOptionsOf(schedule.task, schedule.options) : undefined;
  const firstCompetitor = schedule?.competitor_key ?? initial?.competitor ?? competitors[0]?.key ?? "";

  const [name, setName] = useState(schedule?.name ?? "");
  const [nameTouched, setNameTouched] = useState(Boolean(schedule));
  const [competitor, setCompetitor] = useState(firstCompetitor);
  const available = (key: string) => TASK_ORDER.filter((t) => competitors.find((c) => c.key === key)?.tasks?.[t] && competitors.find((c) => c.key === key)?.tasks[t].reason !== "matching_reference");
  const [task, setTask] = useState<TaskName>(schedule?.task ?? initial?.task ?? available(firstCompetitor)[0] ?? "price_refresh");
  // recurrence
  const [every, setEvery] = useState(str(schedule?.every ?? 1));
  const [unit, setUnit] = useState<ScheduleUnit>(schedule?.unit ?? "days");
  const [atTime, setAtTime] = useState(schedule?.at_time ?? "03:00");
  const [weekdays, setWeekdays] = useState<string[]>((schedule?.weekdays ?? [0]).map(String));
  const [dayOfMonth, setDayOfMonth] = useState(str(schedule?.day_of_month ?? 1));
  const [startsAt, setStartsAt] = useState(toLocalInput(schedule?.starts_at));
  // options
  const [categoryId, setCategoryId] = useState<number | null>(saved?.categoryId ?? null);
  const [categories, setCategories] = useState<CategoryOption[] | null>(null);
  const [skipFreshHours, setSkipFreshHours] = useState(str(saved?.skipFreshHours));
  const [resumeWithinHours, setResumeWithinHours] = useState(str(saved?.resumeWithinHours));
  const [limit, setLimit] = useState(str(saved?.limit));
  const [mode, setMode] = useState<MatchingMode>((saved?.mode as MatchingMode) ?? "incremental");
  const [threshold, setThreshold] = useState(str(saved?.threshold));
  const [dryRun, setDryRun] = useState(saved?.dryRun ?? false);
  const [referencesText, setReferencesText] = useState((saved?.references ?? []).join("\n"));
  const [activate, setActivate] = useState(saved?.activate ?? false);
  const [updatePrices, setUpdatePrices] = useState(saved?.updatePrices ?? false);
  const [force, setForce] = useState(saved?.force ?? false);
  const [error, setError] = useState<{ message: string; jobId?: number } | null>(null);
  const [preview, setPreview] = useState<{ key: string; data: RecurrencePreview | null; error: string | null } | null>(null);
  const [estimate, setEstimate] = useState<{ key: string; data: Estimate | null; error: string | null } | null>(null);
  const previewId = useRef(0);
  const estimateId = useRef(0);

  const competitorName = competitors.find((c) => c.key === competitor)?.name ?? competitor;
  const tasks = available(competitor);
  const availability = competitors.find((c) => c.key === competitor)?.tasks?.[task];
  const suggestedName = `${TASK_LABELS[task]} · ${competitorName}`;
  const shownName = nameTouched ? name : suggestedName;

  function readRecurrence(): RecurrenceInput | { invalid: string } {
    const n = numberField(every);
    if (!n || Number.isNaN(n)) return { invalid: "Every: a whole number, at least 1." };
    const day = numberField(dayOfMonth);
    if (unit === "months" && (!day || Number.isNaN(day) || day > 31)) return { invalid: "Day of the month: 1 to 31." };
    if (unit === "weeks" && weekdays.length === 0) return { invalid: "Choose at least one weekday." };
    return {
      every: n,
      unit,
      atTime: unit === "hours" ? null : atTime || null,
      weekdays: weekdays.map(Number),
      dayOfMonth: unit === "months" ? day : null,
      startsAt: startsAt ? new Date(startsAt).toISOString() : schedule ? schedule.starts_at : null,
      timezone: "Europe/Paris",
    };
  }

  function readOptions(): { options: TaskOptions } | { invalid: string } {
    const options: TaskOptions = {};
    if (CATEGORY_TASKS.has(task) && categoryId) options.categoryId = categoryId;
    const max = numberField(limit);
    if (Number.isNaN(max) || max === 0) return { invalid: "The number of products must be at least 1." };
    if (task === "catalog_sync") {
      const hours = numberField(resumeWithinHours, false);
      if (Number.isNaN(hours)) return { invalid: "Enter a number of hours or leave it empty." };
      return { options: { ...options, resumeWithinHours: hours } };
    }
    if (task === "price_refresh" || task === "api_price_refresh") {
      const hours = numberField(skipFreshHours, false);
      if (Number.isNaN(hours)) return { invalid: "Enter a number of hours or leave it empty." };
      return { options: { ...options, skipFreshHours: hours, limit: max } };
    }
    if (task === "matching") return { options: { ...options, mode } };
    if (task === "ai_review") {
      const certainty = threshold.trim() === "" ? undefined : Number(threshold);
      if (certainty !== undefined && !(certainty >= 0.5 && certainty <= 1)) return { invalid: "The certainty must be between 0.5 and 1." };
      return { options: { ...options, limit: max, threshold: certainty, dryRun } };
    }
    if (task === "shop_export") {
      const references = parseReferences(referencesText);
      if (references.length === 0 && !categoryId) return { invalid: "Give references or a category to export." };
      if (references.length > 5000) return { invalid: "At most 5000 references." };
      return { options: { ...options, references: references.length ? references : undefined, activate, updatePrices, limit: max } };
    }
    return { options: { force, limit: max } };
  }

  const recurrence = readRecurrence();
  const recurrenceKey = JSON.stringify(recurrence);
  const read = readOptions();
  const optionsKey = JSON.stringify([competitor, task, read]);

  useEffect(() => {
    if (!open || !CATEGORY_TASKS.has(task) || categories !== null) return;
    let cancelled = false;
    loadCategoryOptions({ key: competitor }).then((result) => {
      if (!cancelled) setCategories(result.ok ? (result.data ?? []) : []);
    });
    return () => {
      cancelled = true;
    };
  }, [open, task, competitor, categories]);

  useEffect(() => {
    if (!open) return;
    const current = JSON.parse(recurrenceKey) as ReturnType<typeof readRecurrence>;
    const id = ++previewId.current;
    if ("invalid" in current) return;
    const timer = window.setTimeout(async () => {
      const result = await previewRecurrence(current);
      if (id !== previewId.current) return;
      setPreview(result.ok ? { key: recurrenceKey, data: result.data ?? null, error: null } : { key: recurrenceKey, data: null, error: result.message });
    }, DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [open, recurrenceKey]);

  useEffect(() => {
    if (!open) return;
    const [key, taskName, current] = JSON.parse(optionsKey) as [string, TaskName, ReturnType<typeof readOptions>];
    const id = ++estimateId.current;
    if ("invalid" in current) return;
    const timer = window.setTimeout(async () => {
      const result = await estimateTask({ key, task: taskName, options: current.options });
      if (id !== estimateId.current) return;
      setEstimate(result.ok ? { key: optionsKey, data: result.data ?? null, error: null } : { key: optionsKey, data: null, error: result.message });
    }, DELAY_MS);
    return () => window.clearTimeout(timer);
  }, [open, optionsKey]);

  const shownPreview = preview?.key === recurrenceKey ? preview : null;
  const shownEstimate = estimate?.key === optionsKey ? estimate : null;
  const fmt = new Intl.DateTimeFormat("en-GB", { timeZone: TIME_ZONE, weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if ("invalid" in recurrence || "invalid" in read) {
      setError({ message: "invalid" in recurrence ? recurrence.invalid : (read as { invalid: string }).invalid });
      return;
    }
    setError(null);
    const input = { ...recurrence, name: shownName, competitor, task, options: read.options };
    startTransition(async () => {
      const result = schedule ? await updateSchedule({ ...input, id: schedule.id }) : await createSchedule({ ...input, enabled: true });
      if (!result.ok) {
        setError({ message: result.message, jobId: result.jobId });
        return;
      }
      onOpenChange(false);
      toast.success(schedule ? "Schedule saved" : `Scheduled: ${result.data?.description ?? shownName}`);
      router.refresh();
    });
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (!next) setError(null);
        onOpenChange(next);
      }}
    >
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>{schedule ? "Edit the recurring job" : "New recurring job"}</DialogTitle>
          <DialogDescription>The worker starts the job at each planned time. If the competitor is busy then, it waits until it is free.</DialogDescription>
        </DialogHeader>

        <form onSubmit={submit} className="space-y-5">
          <div className="grid gap-4 sm:grid-cols-2">
            <Field label="Competitor">
              <Select
                value={competitor}
                onValueChange={(value) => {
                  setCompetitor(value);
                  setCategories(null);
                  setCategoryId(null);
                  const next = available(value);
                  if (!next.includes(task)) setTask(next[0] ?? "price_refresh");
                }}
                disabled={Boolean(schedule)}
              >
                <SelectTrigger className="w-full" aria-label="Competitor">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {competitors.map((c) => (
                    <SelectItem key={c.key} value={c.key}>
                      {c.name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </Field>
            <Field label="Task">
              <Select
                value={task}
                onValueChange={(value) => {
                  setTask(value as TaskName);
                  setCategoryId(null);
                }}
              >
                <SelectTrigger className="w-full" aria-label="Task">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {tasks.map((t) => (
                    <SelectItem key={t} value={t}>
                      <span className={`size-2 rounded-full ${TASK_COLORS[t].dot}`} aria-hidden />
                      {TASK_LABELS[t]}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </Field>
          </div>
          <p className="-mt-2 text-xs text-muted-foreground">
            {TASK_HINTS[task]}
            {availability?.reason && availability.reason !== "worker_busy" ? (
              <span className="mt-1 block text-amber-700">Not possible right now: {TASK_UNAVAILABLE_LABELS[availability.reason] ?? availability.reason}. The planned runs will be refused until it is.</span>
            ) : null}
          </p>

          <Field label="When">
            <div className="space-y-3 rounded-lg border p-3">
              <div className="flex flex-wrap items-center gap-2 text-sm">
                <span>Every</span>
                <Input type="number" min={1} max={1000} inputMode="numeric" value={every} onChange={(e) => setEvery(e.target.value)} className="w-20" aria-label="Every" />
                <Select value={unit} onValueChange={(v) => setUnit(v as ScheduleUnit)}>
                  <SelectTrigger className="w-32" aria-label="Unit">
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {(Object.keys(UNIT_LABELS) as ScheduleUnit[]).map((u) => (
                      <SelectItem key={u} value={u}>
                        {UNIT_LABELS[u][every === "1" ? 0 : 1]}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
                {unit !== "hours" ? (
                  <>
                    <span>at</span>
                    <Input type="time" value={atTime} onChange={(e) => setAtTime(e.target.value)} className="w-28" aria-label="Time" />
                  </>
                ) : null}
              </div>
              {unit === "weeks" ? (
                <ToggleGroup type="multiple" variant="outline" size="sm" value={weekdays} onValueChange={setWeekdays} aria-label="Weekdays" className="flex-wrap">
                  {WEEKDAYS.map((day, i) => (
                    <ToggleGroupItem key={day} value={String(i)} className="px-2.5 data-[state=on]:bg-primary data-[state=on]:text-primary-foreground">
                      {day}
                    </ToggleGroupItem>
                  ))}
                </ToggleGroup>
              ) : null}
              {unit === "months" ? (
                <div className="flex items-center gap-2 text-sm">
                  <span>on day</span>
                  <Input type="number" min={1} max={31} inputMode="numeric" value={dayOfMonth} onChange={(e) => setDayOfMonth(e.target.value)} className="w-20" aria-label="Day of the month" />
                  <span className="text-xs text-muted-foreground">(the last day when the month is shorter)</span>
                </div>
              ) : null}
              <div className="flex flex-wrap items-center gap-2 text-sm">
                <Label htmlFor="starts-at" className="font-normal">
                  Starting
                </Label>
                <Input id="starts-at" type="datetime-local" value={startsAt} onChange={(e) => setStartsAt(e.target.value)} className="w-56" />
                <span className="text-xs text-muted-foreground">{unit === "hours" ? "the runs are counted from this time" : startsAt ? "" : "now"}</span>
              </div>
              <div className="rounded-md bg-muted/50 px-2.5 py-2 text-xs" aria-live="polite">
                {"invalid" in recurrence ? (
                  <span className="text-muted-foreground">{recurrence.invalid}</span>
                ) : shownPreview?.data ? (
                  <>
                    <p className="font-medium">{shownPreview.data.description} (Paris time)</p>
                    <p className="mt-0.5 text-muted-foreground">Next: {shownPreview.data.upcoming.slice(0, 4).map((d) => fmt.format(new Date(d))).join(" · ")}</p>
                  </>
                ) : shownPreview?.error ? (
                  <span className="text-rose-700">{shownPreview.error}</span>
                ) : (
                  <span className="inline-flex items-center gap-2 text-muted-foreground">
                    <Spinner /> Computing the next runs…
                  </span>
                )}
              </div>
            </div>
          </Field>

          <Collapsible className="rounded-lg border" defaultOpen={task === "shop_export" || Boolean(saved?.categoryId)}>
            <CollapsibleTrigger className="group flex w-full items-center justify-between gap-2 px-3 py-2 text-sm font-medium">
              Options of the job
              <ChevronDownIcon className="size-4 text-muted-foreground transition group-data-[state=open]:rotate-180" />
            </CollapsibleTrigger>
            <CollapsibleContent className="space-y-4 border-t px-3 py-3">
              {CATEGORY_TASKS.has(task) ? (
                <Field label={task === "shop_export" ? "Category to export (optional with references)" : "Only one category (optional)"}>
                  <CategoryPicker options={categories} value={categoryId} onChange={setCategoryId} />
                </Field>
              ) : null}
              {task === "catalog_sync" ? (
                <NumberField id="s-resume" label="Do not refetch products synced less than … hours ago" value={resumeWithinHours} onChange={setResumeWithinHours} placeholder="48" />
              ) : null}
              {task === "price_refresh" || task === "api_price_refresh" ? (
                <>
                  <NumberField id="s-fresh" label="Skip products priced less than … hours ago" value={skipFreshHours} onChange={setSkipFreshHours} placeholder="None" hint="Avoids paying twice for prices that are already fresh." />
                  <NumberField id="s-limit" label="At most … products" value={limit} onChange={setLimit} placeholder="All" />
                </>
              ) : null}
              {task === "matching" ? (
                <ToggleGroup type="single" variant="outline" size="sm" value={mode} onValueChange={(v) => v && setMode(v as MatchingMode)} aria-label="Matching mode">
                  {MATCHING_MODES.map((m) => (
                    <ToggleGroupItem key={m.mode} value={m.mode} className="px-2.5 data-[state=on]:bg-primary data-[state=on]:text-primary-foreground">
                      {m.label}
                    </ToggleGroupItem>
                  ))}
                </ToggleGroup>
              ) : null}
              {task === "ai_review" ? (
                <>
                  <NumberField id="s-threshold" label="Certainty Jev needs to decide alone (0.5 – 1)" value={threshold} onChange={setThreshold} placeholder="0.75" />
                  <NumberField id="s-limit" label="At most … matches" value={limit} onChange={setLimit} placeholder="All" />
                  <CheckField id="s-dry" checked={dryRun} onChange={setDryRun} label="Suggestions only: decide nothing" />
                </>
              ) : null}
              {task === "shop_export" ? (
                <>
                  <Field label="References (one per line)">
                    <Textarea value={referencesText} onChange={(e) => setReferencesText(e.target.value)} rows={4} className="font-mono text-sm" placeholder={"503623\n402704"} />
                  </Field>
                  <CheckField id="s-activate" checked={activate} onChange={setActivate} label="Publish the products that have a price: visible and buyable" />
                  <CheckField id="s-prices" checked={updatePrices} onChange={setUpdatePrices} label="Overwrite the shop price with the scraped Antalis price" />
                  {updatePrices ? <p className="text-xs text-amber-700">Use the shop price update instead if you follow the pricing rule: this would replace its prices.</p> : null}
                </>
              ) : null}
              {task === "shop_price_update" || task === "shop_stock_update" ? (
                <CheckField
                  id="s-force"
                  checked={force}
                  onChange={setForce}
                  label={`Also send the ${task === "shop_stock_update" ? "quantities" : "prices"} that did not change`}
                />
              ) : null}
            </CollapsibleContent>
          </Collapsible>

          <Field label="Name">
            <Input
              value={shownName}
              onChange={(e) => {
                setNameTouched(true);
                setName(e.target.value);
              }}
              maxLength={200}
            />
          </Field>

          <div className="min-h-9 rounded-lg bg-muted/50 px-3 py-2" aria-live="polite">
            {"invalid" in read ? (
              <p className="text-xs text-muted-foreground">{read.invalid}</p>
            ) : shownEstimate?.data ? (
              <>
                <p className="text-xs font-medium">One run:</p>
                <EstimateLine estimate={shownEstimate.data} />
              </>
            ) : shownEstimate?.error ? (
              <p className="text-xs text-muted-foreground">No estimate: {shownEstimate.error}</p>
            ) : (
              <p className="inline-flex items-center gap-2 text-xs text-muted-foreground">
                <Spinner /> Estimating one run…
              </p>
            )}
          </div>

          {error ? <ActionErrorNotice title="The schedule was not saved" error={error} /> : null}

          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>
              Cancel
            </Button>
            <Button type="submit" disabled={pending || "invalid" in read || "invalid" in recurrence}>
              {pending ? <Spinner /> : <CalendarClockIcon />}
              {pending ? "Saving…" : schedule ? "Save" : "Schedule"}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function Field({ label, hint, children }: { label: string; hint?: ReactNode; children: ReactNode }) {
  return (
    <div className="space-y-2">
      <p className="text-sm font-medium">{label}</p>
      {children}
      {hint ? <p className="text-xs text-muted-foreground">{hint}</p> : null}
    </div>
  );
}

function NumberField({ id, label, value, onChange, placeholder, hint }: { id: string; label: string; value: string; onChange: (value: string) => void; placeholder?: string; hint?: string }) {
  return (
    <div className="grid gap-1.5 sm:grid-cols-[minmax(0,1fr)_7rem] sm:items-center sm:gap-3">
      <Label htmlFor={id} className="font-normal">
        {label}
      </Label>
      <Input id={id} type="number" min={0} step="any" inputMode="decimal" value={value} onChange={(e) => onChange(e.target.value)} placeholder={placeholder} />
      {hint ? <p className="text-xs text-muted-foreground sm:col-span-2">{hint}</p> : null}
    </div>
  );
}

function CheckField({ id, checked, onChange, label }: { id: string; checked: boolean; onChange: (checked: boolean) => void; label: string }) {
  return (
    <div className="flex items-start gap-2">
      <Checkbox id={id} checked={checked} onCheckedChange={(v) => onChange(v === true)} className="mt-0.5" />
      <Label htmlFor={id} className="font-normal leading-snug">
        {label}
      </Label>
    </div>
  );
}

// Button opening the dialog for a new schedule.
export function NewScheduleButton({ competitors, initial, label = "New recurring job", autoOpen = false }: { competitors: ScheduleCompetitor[]; initial?: { competitor?: string; task?: TaskName }; label?: string; autoOpen?: boolean }) {
  const [open, setOpen] = useState(autoOpen);
  return (
    <>
      <Button onClick={() => setOpen(true)} disabled={competitors.length === 0}>
        <CalendarClockIcon />
        {label}
      </Button>
      {open ? <ScheduleDialog open={open} onOpenChange={setOpen} competitors={competitors} initial={initial} /> : null}
    </>
  );
}
