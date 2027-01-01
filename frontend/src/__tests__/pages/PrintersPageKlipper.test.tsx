/**
 * Printer card for Klipper printers: only controls Moonraker can serve are
 * rendered (light only with a detected light object, skip objects only with
 * exclude_object, speed as percent, no air duct / plate detection).
 * The Bambu card stays untouched; PrintersPageSpeed.test.tsx covers it.
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

const klipperPrinter = {
  id: 1,
  name: 'SV08 Max',
  ip_address: '192.168.4.20',
  serial_number: 'klipper-1',
  access_code: '',
  backend_type: 'klipper',
  backend_port: 7125,
  gateway_port: 7201,
  gateway_mode: 'forward',
  model: null,
  enabled: true,
  location: null,
  auto_archive: true,
  is_active: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

const baseStatus = {
  connected: true,
  state: 'RUNNING',
  progress: 10,
  layer_num: 1,
  total_layers: 10,
  temperatures: { nozzle: 210, bed: 60 },
  remaining_time: 600,
  filename: 'cube.gcode',
  current_print: 'cube.gcode',
  subtask_name: 'cube',
  wifi_signal: null,
  vt_tray: [],
  speed_level: 2,
  speed_percent: 100,
  backend_type: 'klipper',
  cooling_fan_speed: 50,
  printable_objects_count: 2,
  features: {
    light: 'output_pin chamber_light',
    light_candidates: ['output_pin chamber_light'],
    exclude_object: true,
    part_fan: true,
    heated_bed: true,
    chamber_sensor: false,
  },
};

function serveStatus(status: Record<string, unknown>) {
  server.use(http.get('/api/v1/printers/:id/status', () => HttpResponse.json(status)));
}

describe('PrintersPage - Klipper printer card', () => {
  beforeEach(() => {
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([klipperPrinter])),
      http.get('/api/v1/queue/', () => HttpResponse.json([])),
    );
  });

  it('shows the light, skip objects and speed controls when Klipper offers them', async () => {
    serveStatus(baseStatus);
    render(<PrintersPage />);

    await waitFor(() => expect(screen.getByTestId('speed-control')).toBeEnabled());
    expect(screen.getByTitle('Turn on chamber light')).toBeInTheDocument();
    expect(screen.getByTitle('Skip objects')).toBeInTheDocument();
  });

  it('hides light and skip objects when the printer has neither', async () => {
    serveStatus({
      ...baseStatus,
      features: { ...baseStatus.features, light: null, light_candidates: [], exclude_object: false },
    });
    render(<PrintersPage />);

    await waitFor(() => expect(screen.getByTestId('speed-control')).toBeInTheDocument());
    expect(screen.queryByTitle('Turn on chamber light')).not.toBeInTheDocument();
    expect(screen.queryByTitle('Skip objects')).not.toBeInTheDocument();
  });

  it('leaves out Bambu-only controls', async () => {
    serveStatus(baseStatus);
    render(<PrintersPage />);

    await waitFor(() => expect(screen.getByTestId('speed-control')).toBeInTheDocument());
    expect(screen.queryByTitle(/Plate check/)).not.toBeInTheDocument();
    expect(screen.queryByTitle(/Air duct|Airduct/i)).not.toBeInTheDocument();
  });

  it('offers speed in percent and sends percent= to the API', async () => {
    const user = userEvent.setup();
    let captured: URLSearchParams | null = null;
    serveStatus(baseStatus);
    server.use(
      http.post('/api/v1/printers/:id/print-speed', ({ request }) => {
        captured = new URL(request.url).searchParams;
        return HttpResponse.json({ success: true, message: 'ok' });
      }),
    );
    render(<PrintersPage />);

    await waitFor(() => expect(screen.getByTestId('speed-control')).toBeEnabled());
    await user.click(screen.getByTestId('speed-control'));
    expect(screen.queryByText('Silent (50%)')).not.toBeInTheDocument();
    await user.click(await screen.findByText('150 %'));

    await waitFor(() => expect(captured).not.toBeNull());
    expect(captured!.get('percent')).toBe('150');
    expect(captured!.get('mode')).toBeNull();
  });

  it('asks to confirm the build plate after a print even when the plate-clear setting is off', async () => {
    // Klipper queue items only start onto a confirmed plate, so the button must always be there.
    const user = userEvent.setup();
    let cleared = false;
    serveStatus({ ...baseStatus, state: 'IDLE', awaiting_plate_clear: true });
    server.use(
      http.get('/api/v1/settings/', () => HttpResponse.json({ require_plate_clear: false })),
      http.post('/api/v1/printers/:id/clear-plate', () => {
        cleared = true;
        return HttpResponse.json({ success: true, message: 'ok' });
      }),
    );
    render(<PrintersPage />);

    await user.click(await screen.findByRole('button', { name: /Mark plate as cleared|Plate cleared|Build plate cleared/i }));
    await waitFor(() => expect(cleared).toBe(true));
  });
});
