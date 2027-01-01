# Klipper support: assumptions that only real hardware can confirm

Everything below was built against a simulated Moonraker and against the sources named in
each line (OrcaSlicer `main`, QIDI's published config). Tick each item on the real device.

## Any Klipper printer (Sovol SV08 Max, QIDI Plus5)
- [ ] `GET /server/info` on the printer answers without an API key (Mario believes there is none); if not, the key goes into the printer's "API key" field.
- [ ] Bambuddy shows the printer as connected and the state changes IDLE / RUNNING / PAUSE / FINISH with a real print.
- [ ] Progress, layer numbers and remaining time plausible (remaining time is extrapolated from duration and progress; layer info needs `SET_PRINT_STATS_INFO` in the slicer's start G-code).
- [ ] After a finished print Klipper stays in `complete`: the queue must wait for "plate cleared" and then start exactly one job.
- [ ] Pause, resume, cancel via `/printer/print/*` work on the printer (macros `PAUSE`, `RESUME`, `CANCEL_PRINT` exist?).

## Gateway, classic Orca "Klipper" host (SV08 Max)
- [ ] Orca: printer with host type Klipper/Moonraker, host = Bambuddy address and the printer's `gateway_port`: "Test connection" succeeds.
- [ ] Upload, Upload and Print in mode `forward`, `review` (job appears held, release starts it) and `queue`.
- [ ] Orca does not call `/printer/print/start` after "Upload and Print" (answer has `print_queued=true`).
- [ ] Files over ~100 MB upload fine through the gateway.

## QIDI Plus5 (profile uses Orca's `printer_agent: qidi`)
- [ ] Orca's QIDI agent connects through the gateway (websocket `/websocket`, `/server/info`, `/printer/objects/list|query`).
- [ ] Upload with `path=` sub-directory: agent accepts the answer (`item.path == path/filename`).
- [ ] Box mapping script (`SAVE_VARIABLE VARIABLE=enable_box|value_tN ...`) passes the gateway's filter and the printer uses the chosen slots.
- [ ] The Orca agent's print start (`/printer/print/start` with `plateindex` for 3MF) works in `forward` mode; in `review`/`queue` the job is held/queued instead and started later with the same plate index.
- [ ] Moonraker in QIDI firmware needs the file under the same name: QIDI "copies" the upload on print start (Orca comment for Max 4 / Q2) - check the Plus5.
- [ ] Newer QIDI firmware changed the slot data format (hex colour list, string filament ids): compare `GET /printer/objects/query?save_variables=variables&multi_color_controller=box,extra` with `backend/app/services/moonraker/qidi.py`.
- [ ] Bambuddy's `GET /klipper-jobs/printers/{id}/filament-units` shows the right material and colour for every Box slot and the external spool, and `polar_cooler_enabled` follows the touchscreen setting.
- [ ] Polar Cooler: Orca's live status uses `notify_proc_stat_update` -> `printing.polar_cooler` (from Orca PR #18638); Bambuddy does not read or control it yet.
- [ ] Gateway whitelist: anything the Orca agent needs that is refused with 403 (look at Bambuddy's log) must be added to `moonraker_gateway/passthrough.py` deliberately.

## Printer card controls (SV08 Max, Plus5)
Checked against `scripts/klipper_simulator.py`, not against real printers.
- [ ] Light: `GET /printer/objects/list` on the printer shows which light object exists (`output_pin ...`, `led ...`, `neopixel ...`). Auto-detection picks a single match by type and name (light / lamp / led / illum / chamber); with several candidates the card shows a grey light button that opens the edit dialog, where the object name is set (field "Light object").
- [ ] Light on/off really switches the lamp. `led`/`neopixel`: Bambuddy sets RED, GREEN, BLUE and (only if `color_data` shows 4 channels) WHITE, so RGB-only strips light white too; if the channels are unknown it tries with WHITE and repeats without it when Klipper refuses. `output_pin`: `SET_PIN`; PWM lights with a `scale` other than 1 or lights behind a macro may need another value.
- [ ] Skip objects needs `[exclude_object]` in printer.cfg and "Label objects" enabled in Orca's print settings; without labels Bambuddy sees no objects and the button stays disabled. `EXCLUDE_OBJECT NAME=...` works on the printer and the skipped object drops out.
- [ ] Speed: M220 percent is applied (`gcode_move.speed_factor`), card shows the current percent; 50-200 % presets.
- [ ] Fan: part-cooling fan only (`[fan]`, M106/M107). Extra fans (`fan_generic`, `heater_fan`, chamber fans) are not offered.
- [ ] Nozzle and bed targets (M104 / M140) work from the card. No chamber temperature or control for Klipper.
- [ ] Jogging: Klipper's refusals ("Must home axis first", "Extrude below minimum temp") reach the card as text in the error toast (HTTP 400); check the wording on the real printers.
- [ ] Bambu-only controls (AMS, drying, air duct, plate detection, MQTT debug, diagnostics, firmware check) are not shown on Klipper cards.

## Build-plate gate (queue mode)
Checked against the simulator only (`backend/tests/integration/test_klipper_plate_gate.py`).
- [ ] The gate is Bambuddy's persistent "awaiting plate clear" flag, not Klipper's state. Every sign of a job raises it: `printing`/`paused` (every poll), `complete`/`cancelled`/`error` (when entered or first seen). Only "Build plate cleared" (or `POST /printers/{id}/clear-plate`) lowers it; the queue starts one job per confirmation and raises it again.
- [ ] On the real printer: finish a print, restart Klipper (`FIRMWARE_RESTART`), queue a job: it must wait; confirm: it starts.
- [ ] Same after a cancel from the touchscreen (Klipper reports `cancelled`), after an error shutdown and after a print started at the printer itself.
- [ ] Known limits: a print that ended while Bambuddy was not running and was never seen printing leaves the flag down if Klipper was restarted meanwhile. A fresh printer with a part already on the plate cannot be detected. Forward mode cannot be gated (the slicer talks to the printer directly); the flag is raised once the print is seen.
- [ ] After a Bambuddy restart with the printer still showing `complete`, the flag is raised again on purpose (one more click).

## Print end
- [ ] A finished Klipper print logs no Bambu FTP errors (no 3MF download, no SD cleanup, no finish photo unless an external camera is set). Archives of Klipper prints have no 3MF/thumbnail yet.

## Uploads as queue items (klipper-queue)

Only tested against the simulator and synthetic G-code headers.

- Orca's G-code header of a real slice: does the queue row show print time, weight, material and the preview image? The parser reads `estimated printing time (normal mode)`, `total filament weight [g]`, `filament_type`, `filament_colour`, `layer_height`, `nozzle_diameter` and the `thumbnail` block. Other slicers or firmware-specific headers (QIDI Studio, Creality Print) may name these differently; a missing value only leaves that field empty.
- A `.gcode.3mf` from the QIDI agent is stored as a library file without header data (no time/weight in the row).
- Cancelling a print on the printer: the item must close as "cancelled" within a few seconds (Klipper reports idle, the dispatcher reads the raw state).
- Klipper restart during a print: the item closes as "failed" after 30 s of "standby".

## Not covered
- Creality CFS and Anycubic ACE (no device available); QIDI Box control (load/unload) from Bambuddy.
