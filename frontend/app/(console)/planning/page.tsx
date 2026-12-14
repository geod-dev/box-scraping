import Link from "next/link";
import { ApiUnavailable, EmptyState, PageHeader, Panel } from "@/components/kit";
import { LiveRefresh } from "@/components/live";
import { PlanningTimeline } from "@/components/planning-timeline";
import { NewScheduleButton, type ScheduleCompetitor } from "@/components/schedule-dialog";
import { ScheduleList } from "@/components/schedule-list";
import { cn } from "@/lib/utils";
import { apiFetch, settle } from "@/lib/api";
import { oneOf, text, type SearchParams } from "@/lib/params";
import type { Competitor, TaskName, Timeline } from "@/lib/types";

export const metadata = { title: "Planning" };

// Window of the timeline: hours before and after now.
const RANGES = {
  day: { label: "2 days", before: 12, after: 36 },
  week: { label: "2 weeks", before: 3 * 24, after: 11 * 24 },
  month: { label: "6 weeks", before: 10 * 24, after: 32 * 24 },
} as const;
const RANGE_KEYS = ["day", "week", "month"] as const;
const TASKS = ["catalog_sync", "price_refresh", "api_price_refresh", "matching", "ai_review", "shop_export", "shop_price_update", "shop_stock_update"] as const;

// The timeline window around now, as API query values.
function windowOf(range: keyof typeof RANGES): { start: string; end: string } {
  const now = Date.now();
  return {
    start: new Date(now - RANGES[range].before * 3600_000).toISOString(),
    end: new Date(now + RANGES[range].after * 3600_000).toISOString(),
  };
}

export default async function PlanningPage({ searchParams }: { searchParams: Promise<SearchParams> }) {
  const sp = await searchParams;
  const range = oneOf(sp.range, RANGE_KEYS) ?? "week";
  const newTask = oneOf(sp.new, TASKS) as TaskName | undefined;
  const newCompetitor = text(sp.competitor, 64);
  const { start, end } = windowOf(range);

  const [timeline, competitors] = await Promise.all([
    settle(apiFetch<Timeline>("/schedules/timeline", { query: { start, end } })),
    settle(apiFetch<Competitor[]>("/competitors")),
  ]);
  const choices: ScheduleCompetitor[] = (competitors.data ?? []).filter((c) => c.enabled).map((c) => ({ key: c.key, name: c.name, tasks: c.worker.tasks ?? {} }));
  const schedules = timeline.data?.schedules ?? [];
  const active = schedules.filter((s) => s.enabled).length;

  return (
    <>
      <LiveRefresh on={["job.status"]} />
      <PageHeader
        title="Planning"
        description="The recurring jobs of the worker (catalog syncs, price refreshes, shop updates) and when they run. Times are in Paris time."
        actions={<NewScheduleButton competitors={choices} initial={{ competitor: newCompetitor, task: newTask }} autoOpen={Boolean(newTask)} />}
      />

      {timeline.error ? <ApiUnavailable message={timeline.error} /> : null}

      {timeline.data ? (
        <div className="space-y-6">
          <Panel
            title="Timeline"
            description="One line per competitor, which runs one job at a time. Hover a bar for details, click a job to open it."
            actions={
              <nav aria-label="Period" className="inline-flex rounded-lg border p-0.5">
                {RANGE_KEYS.map((key) => (
                  <Link
                    key={key}
                    href={`/planning?range=${key}`}
                    aria-current={key === range ? "page" : undefined}
                    className={cn("rounded-md px-2.5 py-1 text-xs font-medium transition", key === range ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:text-foreground")}
                  >
                    {RANGES[key].label}
                  </Link>
                ))}
              </nav>
            }
          >
            <PlanningTimeline timeline={timeline.data} competitors={(competitors.data ?? []).map((c) => ({ key: c.key, name: c.name }))} />
          </Panel>

          <Panel
            flush
            title="Recurring jobs"
            description={schedules.length ? `${active} active, ${schedules.length - active} paused` : undefined}
          >
            {schedules.length === 0 ? (
              <div className="p-4">
                <EmptyState title="No recurring job yet">
                  For example: refresh the prices of every competitor each night, sync the catalogs once a month, then
                  update the shop prices after the refreshes.
                </EmptyState>
              </div>
            ) : (
              <ScheduleList schedules={schedules} competitors={choices} />
            )}
          </Panel>
        </div>
      ) : null}
    </>
  );
}
