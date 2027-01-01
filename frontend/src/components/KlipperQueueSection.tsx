import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { api } from '../api/client';
import type { KlipperJob } from '../api/client';
import { Card } from './Card';
import { useToast } from '../contexts/ToastContext';

// Fallback texts for the reasons the backend reports (klipper_jobs.waiting_reason).
const REASONS: Record<string, string> = {
  waiting_for_release: 'Waiting for release',
  waiting_for_plate_clear: 'Waiting for "Build plate cleared"',
  printer_busy: 'Printer is printing',
  printer_offline: 'Printer not connected',
  printer_state_unknown: 'Printer state unknown',
  waiting_in_line: 'Waiting for the earlier job of this printer',
  next_in_line: 'Next: starts when the printer is ready',
};

/**
 * Jobs that slicers uploaded to Klipper printers (gateway modes "review" / "queue"), shown on the
 * queue page next to the Bambu queue. They live in their own table and are sent by their own
 * dispatcher; this block lists them across all printers with the reason each one still waits,
 * and offers release, delete and the build-plate confirmation. Renders nothing without open jobs.
 */
export function KlipperQueueSection() {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const queryKey = ['klipper-jobs', 'all'];

  const { data: jobs = [] } = useQuery({ queryKey, queryFn: () => api.getKlipperJobs(), refetchInterval: 5000 });
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ['klipper-jobs'] });
    queryClient.invalidateQueries({ queryKey: ['printerStatus'] });
  };
  const onError = (error: Error) => showToast(error.message, 'error');
  const release = useMutation({ mutationFn: (id: number) => api.releaseKlipperJob(id), onSuccess: refresh, onError });
  const remove = useMutation({ mutationFn: (id: number) => api.deleteKlipperJob(id), onSuccess: refresh, onError });
  const plateCleared = useMutation({
    mutationFn: (printerId: number) => api.confirmKlipperPlateCleared(printerId),
    onSuccess: () => {
      showToast(t('klipperJobs.plateClearedDone', { defaultValue: 'Plate confirmed, next job may start.' }), 'success');
      refresh();
    },
    onError,
  });

  const open = jobs.filter((j: KlipperJob) => j.status !== 'sent').sort((a, b) => a.id - b.id);
  if (open.length === 0) return null;

  const statusLabel = (status: string) =>
    t(`klipperJobs.status.${status}`, { defaultValue: { held: 'Waiting for release', queued: 'Queued', sending: 'Sending', failed: 'Failed' }[status] ?? status });
  const reasonLabel = (reason: string) => t(`klipperJobs.reason.${reason}`, { defaultValue: REASONS[reason] ?? reason });

  return (
    <Card className="mb-4 p-0" data-testid="klipper-queue-section">
      <div className="border-b border-bambu-dark-tertiary px-4 py-2 text-sm font-medium text-white">
        {t('klipperJobs.queueTitle', { defaultValue: 'Klipper printers: uploads from the slicer' })}
      </div>
      <ul className="divide-y divide-bambu-dark-tertiary">
        {open.map((job: KlipperJob) => (
          <li key={job.id} className="flex items-center justify-between gap-3 px-4 py-2 text-sm" data-testid={`klipper-queue-job-${job.id}`}>
            <div className="min-w-0">
              <div className="truncate text-white" title={job.filename}>{job.filename}</div>
              <div className="text-xs text-bambu-gray">
                {job.printer_name ?? `#${job.printer_id}`} · {statusLabel(job.status)}
              </div>
              {job.status === 'failed' && job.error ? (
                <div className="text-xs text-red-400">{job.error}</div>
              ) : job.waiting_reason ? (
                <div className={`text-xs ${job.awaiting_plate_clear ? 'text-orange-400' : 'text-bambu-gray'}`}>{reasonLabel(job.waiting_reason)}</div>
              ) : null}
            </div>
            <div className="flex shrink-0 gap-2">
              {job.awaiting_plate_clear && (
                <button
                  type="button"
                  onClick={() => plateCleared.mutate(job.printer_id)}
                  disabled={plateCleared.isPending}
                  className="rounded-lg bg-bambu-green px-3 py-1 text-xs text-white disabled:opacity-40"
                >
                  {t('klipperJobs.plateCleared', { defaultValue: 'Build plate cleared' })}
                </button>
              )}
              {(job.status === 'held' || job.status === 'failed') && (
                <button
                  type="button"
                  onClick={() => release.mutate(job.id)}
                  disabled={release.isPending}
                  className="rounded-lg bg-bambu-green px-3 py-1 text-xs text-white disabled:opacity-40"
                >
                  {job.status === 'failed' ? t('klipperJobs.retry', { defaultValue: 'Retry' }) : t('klipperJobs.release', { defaultValue: 'Release' })}
                </button>
              )}
              {job.status !== 'sending' && (
                <button
                  type="button"
                  onClick={() => remove.mutate(job.id)}
                  disabled={remove.isPending}
                  className="rounded-lg border border-bambu-dark-tertiary px-3 py-1 text-xs text-bambu-gray hover:text-white disabled:opacity-40"
                >
                  {t('klipperJobs.delete', { defaultValue: 'Delete' })}
                </button>
              )}
            </div>
          </li>
        ))}
      </ul>
    </Card>
  );
}
