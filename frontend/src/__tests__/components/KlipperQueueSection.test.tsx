import { describe, it, expect, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { server } from '../mocks/server';
import { KlipperQueueSection } from '../../components/KlipperQueueSection';

const job = (over: Record<string, unknown>) => ({
  id: 1, printer_id: 7, filename: 'cube.gcode', size_bytes: 10, print_requested: true,
  status: 'queued', error: null, printer_name: 'SV08 Max', waiting_reason: 'next_in_line', awaiting_plate_clear: false,
  ...over,
});

describe('KlipperQueueSection', () => {
  beforeEach(() => server.use());

  it('renders nothing without open jobs', async () => {
    server.use(http.get('/api/v1/klipper-jobs/', () => HttpResponse.json([job({ status: 'sent', waiting_reason: null })])));
    render(<KlipperQueueSection />);
    await waitFor(() => expect(screen.queryByTestId('klipper-queue-section')).not.toBeInTheDocument());
  });

  it('shows printer, status and the reason a job waits for the plate, with the confirm button', async () => {
    let confirmed: string | null = null;
    server.use(
      http.get('/api/v1/klipper-jobs/', () => HttpResponse.json([job({ waiting_reason: 'waiting_for_plate_clear', awaiting_plate_clear: true })])),
      http.post('/api/v1/klipper-jobs/printers/:id/plate-cleared', ({ params }) => {
        confirmed = String(params.id);
        return HttpResponse.json({ status: 'ok' });
      }),
    );
    render(<KlipperQueueSection />);
    expect(await screen.findByText('cube.gcode')).toBeInTheDocument();
    expect(screen.getByText(/SV08 Max/)).toBeInTheDocument();
    expect(screen.getByText('Waiting for "Build plate cleared"')).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole('button', { name: 'Build plate cleared' }));
    await waitFor(() => expect(confirmed).toBe('7'));
  });

  it('held jobs can be released and deleted', async () => {
    let released = false;
    server.use(
      http.get('/api/v1/klipper-jobs/', () => HttpResponse.json([job({ status: 'held', waiting_reason: 'waiting_for_release' })])),
      http.post('/api/v1/klipper-jobs/:id/release', () => {
        released = true;
        return HttpResponse.json(job({ status: 'queued' }));
      }),
    );
    render(<KlipperQueueSection />);
    await userEvent.setup().click(await screen.findByRole('button', { name: 'Release' }));
    await waitFor(() => expect(released).toBe(true));
    expect(screen.getByRole('button', { name: 'Delete' })).toBeInTheDocument();
  });
});
