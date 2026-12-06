"use client";

import Link from "next/link";
import { useState, useTransition } from "react";
import { useRouter } from "next/navigation";
import { MoreHorizontalIcon, PauseIcon, PencilIcon, PlayIcon, Trash2Icon, ZapIcon } from "lucide-react";
import { toast } from "sonner";
import { deleteSchedule, runScheduleNow, setScheduleEnabled } from "@/app/actions";
import { useConfirm } from "@/components/confirm";
import { StatusBadge, ToneBadge } from "@/components/kit";
import { ScheduleDialog, type ScheduleCompetitor } from "@/components/schedule-dialog";
import { Button } from "@/components/ui/button";
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { cn } from "@/lib/utils";
import { formatDateTime, formatDuration, formatRelative } from "@/lib/format";
import { OUTCOME_LABELS, OUTCOME_TONES, TASK_COLORS, optionsSummary } from "@/lib/schedules";
import { TASK_LABELS } from "@/lib/tasks";
import type { Schedule } from "@/lib/types";

export function ScheduleList({ schedules, competitors }: { schedules: Schedule[]; competitors: ScheduleCompetitor[] }) {
  const router = useRouter();
  const [editing, setEditing] = useState<Schedule | null>(null);
  const [pending, startTransition] = useTransition();
  const [confirm, confirmDialog] = useConfirm();

  function act(work: () => Promise<{ ok: boolean; message?: string; redirectTo?: string }>, success: string) {
    startTransition(async () => {
      const result = await work();
      if (!result.ok) {
        toast.error((result as { message: string }).message);
        return;
      }
      const href = result.redirectTo;
      toast.success(success, href ? { action: { label: "Open job", onClick: () => router.push(href) } } : undefined);
      router.refresh();
    });
  }

  return (
    <>
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead className="pl-4">Recurring job</TableHead>
            <TableHead>Competitor</TableHead>
            <TableHead>Next run</TableHead>
            <TableHead>Last run</TableHead>
            <TableHead className="text-right">Duration</TableHead>
            <TableHead className="w-12" />
          </TableRow>
        </TableHeader>
        <TableBody>
          {schedules.map((s) => {
            const summary = optionsSummary(s.task, s.options);
            return (
              <TableRow key={s.id} className={cn(!s.enabled && "opacity-60")}>
                <TableCell className="pl-4">
                  <div className="flex items-center gap-2">
                    <span className={cn("size-2.5 shrink-0 rounded-full", TASK_COLORS[s.task].dot)} aria-hidden />
                    <button type="button" className="text-left font-medium hover:text-primary" onClick={() => setEditing(s)}>
                      {s.name}
                    </button>
                    {!s.enabled ? <ToneBadge>Paused</ToneBadge> : null}
                  </div>
                  <p className="mt-0.5 pl-4.5 text-xs text-muted-foreground">
                    {TASK_LABELS[s.task]} · {s.description}
                    {summary ? ` · ${summary}` : ""}
                  </p>
                </TableCell>
                <TableCell>
                  <Link href={`/competitors/${s.competitor_key}`} className="hover:text-primary">
                    {s.competitor_name}
                  </Link>
                </TableCell>
                <TableCell>
                  {s.next_run_at ? (
                    <>
                      <p className="tabular-nums">{formatDateTime(s.next_run_at)}</p>
                      <p className="text-xs text-muted-foreground">{formatRelative(s.next_run_at)}</p>
                    </>
                  ) : (
                    <span className="text-muted-foreground">—</span>
                  )}
                </TableCell>
                <TableCell className="max-w-72">
                  {s.last_job ? (
                    <div className="flex flex-wrap items-center gap-1.5">
                      <Link href={`/jobs/${s.last_job.id}`} className="text-sm hover:text-primary">
                        #{s.last_job.id}
                      </Link>
                      <StatusBadge status={s.last_job.status} />
                      <span className="text-xs text-muted-foreground">{formatRelative(s.last_job.created_at)}</span>
                    </div>
                  ) : null}
                  {s.last_outcome && s.last_outcome !== "enqueued" ? (
                    <p className="mt-1 flex items-start gap-1.5 text-xs">
                      <ToneBadge tone={OUTCOME_TONES[s.last_outcome]}>{OUTCOME_LABELS[s.last_outcome]}</ToneBadge>
                      <span className="line-clamp-2 text-muted-foreground" title={s.last_message ?? undefined}>
                        {s.last_message}
                      </span>
                    </p>
                  ) : null}
                  {!s.last_job && !s.last_outcome ? <span className="text-xs text-muted-foreground">Not run yet</span> : null}
                </TableCell>
                <TableCell className="text-right text-muted-foreground tabular-nums">{s.estimated_seconds != null ? `~${formatDuration(s.estimated_seconds)}` : "—"}</TableCell>
                <TableCell className="pr-3 text-right">
                  <DropdownMenu>
                    <DropdownMenuTrigger asChild>
                      <Button variant="ghost" size="icon" aria-label={`Actions of ${s.name}`} disabled={pending}>
                        <MoreHorizontalIcon />
                      </Button>
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                      <DropdownMenuItem onSelect={() => act(() => runScheduleNow({ id: s.id }), `${s.name}: started now`)}>
                        <ZapIcon /> Run now
                      </DropdownMenuItem>
                      <DropdownMenuItem onSelect={() => setEditing(s)}>
                        <PencilIcon /> Edit
                      </DropdownMenuItem>
                      <DropdownMenuItem onSelect={() => act(() => setScheduleEnabled({ id: s.id, enabled: !s.enabled }), s.enabled ? `${s.name} paused` : `${s.name} resumed`)}>
                        {s.enabled ? <PauseIcon /> : <PlayIcon />} {s.enabled ? "Pause" : "Resume"}
                      </DropdownMenuItem>
                      <DropdownMenuSeparator />
                      <DropdownMenuItem
                        variant="destructive"
                        onSelect={async () => {
                          const ok = await confirm({ title: `Delete “${s.name}”?`, message: "Its past jobs are kept. Nothing more will be planned.", confirmLabel: "Delete", tone: "danger" });
                          if (ok) act(() => deleteSchedule({ id: s.id }), "Recurring job deleted");
                        }}
                      >
                        <Trash2Icon /> Delete
                      </DropdownMenuItem>
                    </DropdownMenuContent>
                  </DropdownMenu>
                </TableCell>
              </TableRow>
            );
          })}
        </TableBody>
      </Table>
      {editing ? <ScheduleDialog key={editing.id} open onOpenChange={(open) => !open && setEditing(null)} competitors={competitors} schedule={editing} /> : null}
      {confirmDialog}
    </>
  );
}
