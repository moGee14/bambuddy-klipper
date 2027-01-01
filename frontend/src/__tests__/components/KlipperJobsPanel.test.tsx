import { describe, it, expect, vi, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { KlipperJobsPanel } from '../../components/KlipperJobsPanel';
import { api } from '../../api/client';
import type { Printer } from '../../api/client';

const printer = { id: 7, name: 'SV08', backend_type: 'klipper', gateway_mode: 'queue' } as Printer;
const held = { id: 1, printer_id: 7, filename: 'part.gcode', size_bytes: 10, print_requested: true, status: 'held', error: null } as const;

describe('KlipperJobsPanel', () => {
  beforeEach(() => vi.restoreAllMocks());

  it('lists a held job and releases it', async () => {
    vi.spyOn(api, 'getKlipperJobs').mockResolvedValue([held]);
    const release = vi.spyOn(api, 'releaseKlipperJob').mockResolvedValue({ ...held, status: 'queued' });
    render(<KlipperJobsPanel printer={printer} />);
    expect(await screen.findByText('part.gcode')).toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Release' }));
    await waitFor(() => expect(release).toHaveBeenCalledWith(1));
  });

  it('confirms the plate is cleared in queue mode', async () => {
    vi.spyOn(api, 'getKlipperJobs').mockResolvedValue([]);
    const cleared = vi.spyOn(api, 'confirmKlipperPlateCleared').mockResolvedValue({ status: 'ok' });
    render(<KlipperJobsPanel printer={printer} />);
    await userEvent.click(await screen.findByRole('button', { name: 'Build plate cleared' }));
    await waitFor(() => expect(cleared).toHaveBeenCalledWith(7));
  });
});
