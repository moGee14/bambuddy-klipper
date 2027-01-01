import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { api } from '../api/client';
import type { KlipperJob, Printer } from '../api/client';
import { useToast } from '../contexts/ToastContext';

/**
 * Uploads that a Klipper printer's gateway holds (mode "review") or queues (mode "queue"):
 * shows them, lets an operator release or delete a job, and confirm that the build
 * plate is empty so the queue may start the next job after a finished print.
 */
export function KlipperJobsPanel({ printer }: { printer: Printer }) {
  const { t } = useTranslation();
  const { showToast } = useToast();
  const queryClient = useQueryClient();
  const queryKey = ['klipper-jobs', printer.id];

  const { data: jobs = [] } = useQuery({
    queryKey,
    queryFn: () => api.getKlipperJobs(printer.id),
    refetchInterval: 5000,
  });

  const refresh = () => queryClient.invalidateQueries({ queryKey });
  const onError = (error: Error) => showToast(error.message, 'error');
  const release = useMutation({ mutationFn: (id: number) => api.releaseKlipperJob(id), onSuccess: refresh, onError });
  const remove = useMutation({ mutationFn: (id: number) => api.deleteKlipperJob(id), onSuccess: refresh, onError });
  const plateCleared = useMutation({
    mutationFn: () => api.confirmKlipperPlateCleared(printer.id),
    onSuccess: () => showToast(t('klipperJobs.plateClearedDone', { defaultValue: 'Plate confirmed, next job may start.' }), 'success'),
    onError,
  });

  // Finished jobs are history; show only what still needs attention.
  const open = jobs.filter((j: KlipperJob) => j.status !== 'sent');
  if (open.length === 0 && printer.gateway_mode !== 'queue') return null;

  const statusLabel = (status: string) =>
    t(`klipperJobs.status.${status}`, { defaultValue: { held: 'Waiting for release', queued: 'Queued', sending: 'Sending', failed: 'Failed' }[status] ?? status });

  return (
    <div className="border-t border-bambu-dark-tertiary px-4 py-3" data-testid={`klipper-jobs-${printer.id}`}>
      <div className="mb-2 flex items-center justify-between">
        <span className="text-sm font-medium text-white">{t('klipperJobs.title', { defaultValue: 'Uploads from the slicer' })}</span>
        {printer.gateway_mode === 'queue' && (
          <button
            type="button"
            onClick={() => plateCleared.mutate()}
            disabled={plateCleared.isPending}
            className="rounded-lg border border-bambu-dark-tertiary px-3 py-1 text-xs text-bambu-gray hover:text-white disabled:opacity-40"
          >
            {t('klipperJobs.plateCleared', { defaultValue: 'Build plate cleared' })}
          </button>
        )}
      </div>
      {open.length === 0 ? (
        <p className="text-xs text-bambu-gray">{t('klipperJobs.empty', { defaultValue: 'No jobs waiting.' })}</p>
      ) : (
        <ul className="space-y-2">
          {open.map((job: KlipperJob) => (
            <li key={job.id} className="flex items-center justify-between gap-2 text-sm">
              <div className="min-w-0">
                <div className="truncate text-white" title={job.filename}>{job.filename}</div>
                <div className={`text-xs ${job.status === 'failed' ? 'text-red-400' : 'text-bambu-gray'}`}>
                  {statusLabel(job.status)}
                  {job.error ? `: ${job.error}` : ''}
                </div>
              </div>
              <div className="flex shrink-0 gap-2">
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
      )}
    </div>
  );
}
