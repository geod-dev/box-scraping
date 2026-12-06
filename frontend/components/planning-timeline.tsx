"use client";

import Link from "next/link";
import { useMemo } from "react";
import { cn } from "@/lib/utils";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { TIME_ZONE, formatDuration, labelize } from "@/lib/format";
import { TASK_COLORS } from "@/lib/schedules";
import { TASK_LABELS } from "@/lib/tasks";
import type { Job, Schedule, Timeline } from "@/lib/types";

// Gantt-like view of the worker: one lane per competitor; the top row of a lane shows the jobs
// that ran (or run now) with their real duration, the bottom row the planned runs of the
// recurring jobs with their estimated duration. Bars are colored by task.

const ACTIVE = new Set(["queued", "running", "paused"]);
const MIN_BAR_PX = 8;

// Width of a bar: its duration, but never thinner than MIN_BAR_PX (a 4 s job stays visible).
function barWidth(percent: number): string {
  return `max(${MIN_BAR_PX}px, ${percent}%)`;
}

type Lane = { key: string; name: string };

function jobSpan(job: Job, now: number): [number, number] {
  const start = new Date(job.started_at ?? job.created_at).getTime();
  const end = job.finished_at ? new Date(job.finished_at).getTime() : ACTIVE.has(job.status) ? now : new Date(job.heartbeat_at ?? job.created_at).getTime();
  return [start, Math.max(end, start)];
}

function dayTicks(start: number, end: number, spanHours: number): { at: number; label: string; major: boolean }[] {
  const ticks: { at: number; label: string; major: boolean }[] = [];
  const stepHours = spanHours <= 48 ? 3 : spanHours <= 24 * 16 ? 24 : 24 * 7;
  const first = new Date(start);
  first.setMinutes(0, 0, 0);
  if (stepHours >= 24) first.setHours(0);
  else first.setHours(Math.ceil(first.getHours() / stepHours) * stepHours);
  const fmtDay = new Intl.DateTimeFormat("en-GB", { timeZone: TIME_ZONE, weekday: "short", day: "numeric", month: "short" });
  const fmtHour = new Intl.DateTimeFormat("en-GB", { timeZone: TIME_ZONE, hour: "2-digit", minute: "2-digit" });
  for (let t = first.getTime(); t <= end; ) {
    const d = new Date(t);
    if (t >= start) {
      const major = d.getHours() === 0;
      ticks.push({ at: t, label: stepHours >= 24 || major ? fmtDay.format(d) : fmtHour.format(d), major });
    }
    if (stepHours >= 24) {
      d.setDate(d.getDate() + stepHours / 24);
      t = d.getTime();
    } else {
      t += stepHours * 3600_000;
    }
  }
  return ticks;
}

export function PlanningTimeline({ timeline, competitors }: { timeline: Timeline; competitors: Lane[] }) {
  const start = new Date(timeline.start).getTime();
  const end = new Date(timeline.end).getTime();
  const now = new Date(timeline.now).getTime();
  const span = end - start;
  const pct = (t: number) => ((Math.min(Math.max(t, start), end) - start) / span) * 100;
  const schedules = useMemo(() => new Map(timeline.schedules.map((s) => [s.id, s])), [timeline.schedules]);

  const lanes = useMemo(() => {
    const used = new Set<string>([...timeline.jobs.map((j) => j.competitor_key), ...timeline.schedules.map((s) => s.competitor_key)]);
    return competitors.filter((c) => used.has(c.key));
  }, [competitors, timeline.jobs, timeline.schedules]);

  const ticks = dayTicks(start, end, span / 3600_000);
  const nowShown = now >= start && now <= end;
  const nearNow = (t: number) => nowShown && Math.abs(pct(t) - pct(now)) < 5;
  const fmt = new Intl.DateTimeFormat("en-GB", { timeZone: TIME_ZONE, weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const tasksShown = [...new Set([...timeline.jobs.map((j) => j.task), ...timeline.schedules.map((s) => s.task)])];

  if (lanes.length === 0) {
    return <p className="px-4 py-10 text-center text-sm text-muted-foreground">No job in this period and no recurring job yet.</p>;
  }

  return (
    <div className="space-y-3">
      <div className="overflow-x-auto">
        <div className="min-w-[760px]">
          {/* axis */}
          <div className="grid grid-cols-[11rem_1fr] border-b">
            <div />
            <div className="relative h-7">
              {nowShown ? (
                <span className="absolute top-1 z-10 -translate-x-1/2 rounded-full bg-primary px-2 py-0.5 text-[10px] font-semibold text-primary-foreground shadow-sm" style={{ left: `${pct(now)}%` }}>
                  Now
                </span>
              ) : null}
              {ticks.filter((tick) => !nearNow(tick.at)).map((tick) => (
                <span
                  key={tick.at}
                  className={cn("absolute top-1.5 -translate-x-1/2 text-[11px] whitespace-nowrap tabular-nums", tick.major ? "font-medium text-foreground/80" : "text-muted-foreground")}
                  style={{ left: `${pct(tick.at)}%` }}
                >
                  {tick.label}
                </span>
              ))}
            </div>
          </div>

          {/* lanes */}
          <div className="relative">
            {lanes.map((lane) => (
              <div key={lane.key} className="grid grid-cols-[11rem_1fr] border-b last:border-b-0">
                <div className="relative flex min-w-0 items-center py-2 pr-14 pl-1">
                  <Link href={`/competitors/${lane.key}`} className="truncate text-sm font-medium hover:text-primary" title={lane.name}>
                    {lane.name}
                  </Link>
                  <span className="absolute top-[13px] right-3 text-[10px] leading-none text-muted-foreground" aria-hidden>
                    ran
                  </span>
                  <span className="absolute right-3 bottom-[13px] text-[10px] leading-none text-muted-foreground" aria-hidden>
                    planned
                  </span>
                </div>
                <div className="relative h-16">
                  {nowShown ? <span className="absolute inset-y-0 left-0 bg-muted/60" style={{ width: `${pct(now)}%` }} aria-hidden /> : null}
                  <span className="absolute inset-x-0 top-1/2 h-px bg-border/50" aria-hidden />
                  {ticks.map((tick) => (
                    <span key={tick.at} className={cn("absolute inset-y-0 w-px", tick.major ? "bg-border" : "bg-border/40")} style={{ left: `${pct(tick.at)}%` }} aria-hidden />
                  ))}
                  {/* actual jobs: top row */}
                  {timeline.jobs
                    .filter((job) => job.competitor_key === lane.key)
                    .map((job) => {
                      const [a, b] = jobSpan(job, now);
                      if (b < start || a > end) return null;
                      const left = pct(a);
                      const width = pct(b) - left;
                      const failed = job.status === "failed" || job.status === "interrupted";
                      return (
                        <Tooltip key={`j${job.id}`}>
                          <TooltipTrigger asChild>
                            <Link
                              href={`/jobs/${job.id}`}
                              className={cn(
                                "absolute top-2 h-5 rounded-md shadow-xs outline-none transition hover:brightness-110 focus-visible:ring-2 focus-visible:ring-ring",
                                TASK_COLORS[job.task].bar,
                                failed && "ring-2 ring-rose-500 ring-offset-1",
                                job.status === "cancelled" && "opacity-40",
                                ACTIVE.has(job.status) && "animate-pulse",
                              )}
                              style={{ left: `${left}%`, width: barWidth(width) }}
                              aria-label={`${TASK_LABELS[job.task]} #${job.id}, ${job.status}`}
                            />
                          </TooltipTrigger>
                          <TooltipContent className="max-w-72">
                            <p className="font-medium">
                              {TASK_LABELS[job.task]} #{job.id} · {labelize(job.status)}
                            </p>
                            <p>
                              {fmt.format(new Date(a))} · {formatDuration((b - a) / 1000)}
                            </p>
                            {job.schedule_id ? <p>From the schedule “{schedules.get(job.schedule_id)?.name ?? `#${job.schedule_id}`}”</p> : null}
                            {job.error ? <p className="mt-1 line-clamp-3 opacity-80">{job.error}</p> : null}
                          </TooltipContent>
                        </Tooltip>
                      );
                    })}
                  {/* planned runs: bottom row */}
                  {timeline.planned
                    .filter((p) => schedules.get(p.schedule_id)?.competitor_key === lane.key)
                    .map((p) => {
                      const schedule = schedules.get(p.schedule_id) as Schedule;
                      const a = new Date(p.at).getTime();
                      const left = pct(a);
                      const width = pct(a + (p.estimated_seconds ?? 0) * 1000) - left;
                      const dot = width < 0.8;
                      return (
                        <Tooltip key={`p${p.schedule_id}-${p.at}`}>
                          <TooltipTrigger asChild>
                            <span
                              tabIndex={0}
                              className={cn(
                                "absolute outline-none transition hover:scale-125 focus-visible:ring-2 focus-visible:ring-ring",
                                dot ? "bottom-[13px] size-3 -translate-x-1/2 rounded-full border-2 bg-background" : "bottom-2 h-5 rounded-md border-[1.5px] border-dashed hover:scale-100 hover:brightness-95",
                                dot ? TASK_COLORS[schedule.task].ring : TASK_COLORS[schedule.task].outline,
                              )}
                              style={dot ? { left: `${left}%` } : { left: `${left}%`, width: barWidth(width) }}
                              aria-label={`Planned: ${schedule.name}, ${fmt.format(new Date(a))}`}
                            />
                          </TooltipTrigger>
                          <TooltipContent className="max-w-72">
                            <p className="font-medium">Planned · {schedule.name}</p>
                            <p>
                              {TASK_LABELS[schedule.task]} · {fmt.format(new Date(a))}
                            </p>
                            <p className="opacity-80">{p.estimated_seconds != null ? `about ${formatDuration(p.estimated_seconds)}` : "duration unknown"}</p>
                          </TooltipContent>
                        </Tooltip>
                      );
                    })}
                </div>
              </div>
            ))}
            {/* now */}
            {nowShown ? (
              <div className="pointer-events-none absolute inset-y-0 grid w-full grid-cols-[11rem_1fr]" aria-hidden>
                <div />
                <div className="relative">
                  <span className="absolute inset-y-0 w-0.5 -translate-x-1/2 bg-primary" style={{ left: `${pct(now)}%` }} />
                </div>
              </div>
            ) : null}
          </div>
        </div>
      </div>

      {/* legend */}
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 px-1 text-xs text-muted-foreground">
        {tasksShown.map((task) => (
          <span key={task} className="inline-flex items-center gap-1.5">
            <span className={cn("size-2.5 rounded-sm", TASK_COLORS[task].dot)} aria-hidden />
            {TASK_LABELS[task]}
          </span>
        ))}
        <span className="mx-1 h-3 w-px bg-border" aria-hidden />
        <span className="inline-flex items-center gap-1.5">
          <span className="h-3 w-5 rounded-[4px] bg-slate-500" aria-hidden />
          ran
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="size-3 rounded-full border-2 border-slate-500 bg-background" aria-hidden />
          <span className="h-3 w-5 rounded-[4px] border-[1.5px] border-dashed border-slate-500 bg-slate-100" aria-hidden />
          planned (short / long run)
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="h-3 w-5 rounded-[4px] bg-slate-500 ring-2 ring-rose-500 ring-offset-1" aria-hidden />
          failed
        </span>
        <span className="inline-flex items-center gap-1.5">
          <span className="h-3 w-5 rounded-[4px] bg-muted" aria-hidden />
          past
        </span>
      </div>
    </div>
  );
}
