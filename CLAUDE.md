# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

GeoVic is a Python automation system that performs attendance check-in/check-out on the GeoVictoria portal (`clients.geovictoria.com`) using Playwright browser automation. It supports multiple employees, respects Colombia's holiday calendar, and runs as a long-lived scheduler process.

## Setup & Commands

```bash
# Install dependencies (Python 3.8+ required)
pip install -r requirements.txt
playwright install chromium

# Configure credentials
cp .env.example .env          # then edit .env with real credentials
# OR: copy config/employees.example.json → config/employees.json for multi-employee

# Run a one-off manual marking (uses current available button)
python src/geovictoria.py

# Start the automatic scheduler (blocking, long-lived process)
python src/programador.py

# View Colombia holidays for the current year
python src/festivos_colombia.py

# Run all tests
pytest

# Run a specific test file
pytest tests/test_festivos.py
pytest tests/test_empleados.py
```

**Windows convenience scripts** (in `scripts/`):
- `iniciar_programador.bat` — start the scheduler (window "Programador GeoVictoria")
- `reiniciar_programador.bat` / `detener_programador.bat` — restart / stop it; they kill only `programador.py` processes, never other Python
- `detener_monitor.bat` — stop only the monitor (its process and its console window); never touches the scheduler
- `ejecutar_manual.bat` — one-off marking
- `ver_estado.bat` — show current scheduler state (calls `scripts/verificar_estado.py`)
- `diagnostico_sistema.bat` — scheduler instances, lock, registry, recent logs and today's alerts per user
- `probar_login.bat [id|name]` — test ONE employee's login without marking (works for disabled employees too) and explain the failure (bad credentials, locked account, password change, 2FA…); logic lives in `src/diagnostico_login.py`
- `cifrar_credenciales.bat` — encrypt the plaintext passwords in `config/employees.json` with Windows DPAPI (`"password": "dpapi:<base64>"`, `src/credenciales.py`). **Run it ON THE SERVER**, after deploying the code that understands it: a blob only decrypts on the machine where it was made (LocalMachine scope, chosen so that a reset of the Windows account password cannot lock everyone out). Idempotent, verifies the round trip, atomic write, keeps every other field, never leaves a plaintext copy; `--revisar` only reports. Plaintext still works (replacements are added by hand), but the scheduler warns at startup. Passwords are decrypted only where used (`get_credentials`, `probar_login` via `con_password_en_claro`, the monitor's log censoring), never in `cargar_empleados`; an unreadable blob fails only that employee's login. Afterwards delete plaintext backups (`respaldo_*\config\employees_*.json`)
- `cambiar_password.bat [id|name]` — when someone changes their GeoVictoria password: asks for the new one twice without echoing it, tests the login with it (no marking; `--sin-probar` skips), and only then stores it **already encrypted** (DPAPI) in that employee's `password`, atomic write, every other field kept, never on disk in plaintext (`scripts/cambiar_password.py`, tests in `tests/test_cambiar_password.py`). Run ON THE SERVER, then restart the scheduler away from a marking time (passwords are loaded at startup). Until updated, that employee's logins fail every scheduled/hourly attempt (alert in the monitor; repeated failures may lock the account)
- `ver_log_en_vivo.bat` — follow the scheduler log live (the monitor page also has a "Log en vivo" panel with usernames and passwords censored, so this window is optional)
- `monitor.bat` — live web monitor (`http://127.0.0.1:8765`): per-employee status, scheduler heartbeat, instance count, alerts, "Log en vivo" panel, Reiniciar/Detener/Iniciar buttons for the scheduler, and "Marcar pendientes" (lists who is VENCIDA/NO confirmada; launches `scripts/marcar_pendientes.py emp:accion…`, which only clicks if the portal offers that button, skips anyone another process is handling, and confirms with a second login). Page style follows IBM Carbon (`design-md/ibm/DESIGN.md` from VoltAgent/awesome-design-md): black top bar, square corners, no shadows, light weight-300 big numbers, one blue action colour, Carbon g100 in dark mode; all of it is CSS variables at the top of the `<style>` block in `PAGINA`. Logic in `src/estado_monitor.py` (pure, tested); server in `scripts/monitor.py`; process control in `src/control_programador.py`. Never serves credentials. The only acting route is `POST /api/accion` (actions `iniciar`, `detener`, `reiniciar`, `marcar_pendientes`, `novedad`): loopback clients only, custom header `X-GeoVic-Accion`, token if set, and it refuses restart/stop near a marking (`bloqueo_por_marcaje`) unless forced. Without a token every route (GET too) also requires a local `Host` header (`127.0.0.1`/`localhost`/`::1`, `_host_valido`): this blocks DNS rebinding, where a malicious page opened on the server points its own domain at 127.0.0.1 and would pass the loopback, custom-header and Origin checks. With a token (network mode) the token is the defence and is compared with `hmac.compare_digest`. Every response carries `X-Frame-Options: DENY` and `Content-Security-Policy: frame-ancestors 'none'` (anti-clickjacking: its buttons stop the scheduler). **Optional token also for local use**: `python scripts/monitor.py --crear-token` writes `config/monitor_token.txt` (random, gitignored, excluded from the zip, kept by `actualizar_servidor.bat` `/XF`); `resolver_token` picks `--token`, then env `GEOVICTORIA_MONITOR_TOKEN`, then that file, rejects tokens < 16 chars (never degrades silently to "no token"). With a token, another account that has a session on the server (the RDP group has several) can reach `127.0.0.1:8765` but cannot stop/restart the scheduler without the key; `--abrir` opens the page with `?t=`. Prefer the file over `--token` (other accounts can read a process command line). After creating it, restart the monitor (`detener_monitor.bat`, `monitor.bat`)
- `inicio_con_windows.bat` — toggle: creates/removes a Startup-folder shortcut (`iniciar_al_inicio.bat`) that launches scheduler + monitor in console windows at logon and opens the monitor page (no Scheduled Task, no admin; only fires when that user logs on). There is no "hidden mode": it was removed (consoles are always visible)
- `actualizar_servidor.bat` (project root) — update an installed server from the extracted zip. It first closes the running scheduler and monitor **including their console windows** (a plain `Stop-Process` on python left an empty `cmd /k` window per update, and old ones pile up; it also closes those), then starts one console each and opens the monitor page in the browser

## Architecture

### Source Modules (`src/`)

**`geovictoria.py`** — Core browser automation layer. Key functions:
- `run(accion_esperada, empleado)` — Opens Chromium, logs in, clicks the available marking button. If `accion_esperada` is set ("Entrada"/"Salida"), validates that the expected button matches before clicking.
- `verificar_estado(empleado)` — Same login flow but only checks which button is visible, without clicking. Used by the scheduler to sync state.
- `Config` class — Tune timeouts and headless mode here; `HEADLESS = False` keeps the browser visible. `MAX_NAVEGADORES` (env `GEOVICTORIA_MAX_NAVEGADORES`, default 3) caps simultaneous Chromium instances: extra jobs wait for a slot instead of failing login under load. `LOGIN_TIMEOUT` is 25 s.
- CSS selectors are loaded from `config/selectors.json` at import time (falls back to hardcoded defaults if file is missing).
- `verificar_boton_disponible` waits for Entrada **or** Salida at once (10 s total, Entrada wins if both), and `marcar_asistencia(accion=…)` waits only for the expected button. Waiting for Entrada first used to cost +5 s per state check and +10 s per salida (measured in production: 13 s vs 7 s, 19 s vs 10 s after login).

**`programador.py`** — APScheduler-based scheduler. Key behaviors:
- Uses `BlockingScheduler` with `CronTrigger` in `America/Bogota` timezone.
- Schedules 4–5 jobs per employee: entrada L-V, salida L-V, entrada sábado, salida sábado, plus an hourly `verificar_pendientes_emp` that catches missed markings (e.g., PC started late).
- Enforces a **single instance per machine** via `src/control_concurrencia.py` (named Windows mutex; `flock` on POSIX). Deleting the lock file does not allow a second instance, and the exclusion is released automatically if the process dies, so no manual cleanup is needed after a crash or reboot. A second launch exits with "Programador ya en ejecución". `src/logs/programador.lock` only holds the PID, for information.
- The thread pool has 20 workers and jobs get `misfire_grace_time=300`, so jobs waiting for a browser slot are not dropped as missed.
- **Independent confirmation**: after every successful marking it schedules `confirmar_marcaje_emp` (~90 s later, `GEOVICTORIA_CONFIRMAR_DEMORA`), which logs in a second time and checks that the portal no longer offers that action's button (`confirmacion_de`). If the portal still offers it, it writes an alert ("NO CONFIRMADO por el portal"). `GEOVICTORIA_CONFIRMAR=0` disables it.
- **Safe retry**: when the portal still offers the button (confirmation `False`, or `run()` could not confirm its own click), the local record is voided (`anular_registro`: `ejecutado: false` + `anulado`) and `_programar_reintento` schedules up to `GEOVICTORIA_REINTENTOS` retries (default 2; `0` disables) every `GEOVICTORIA_REINTENTO_DEMORA` s (default 180), only between 30 min before and 120 min after the scheduled time (`src/reintentos.py`, pure, tested). `reintentar_marcaje_emp` calls `run(accion_esperada=…)`, which only clicks if the portal offers that exact button, so it cannot duplicate: the **portal is the truth, not the local record**. The alert is written only when retries are exhausted. A void record no longer counts for the cooldown or for the monitor. The confirmation is an in-memory job, so on startup `_reconciliar_confirmaciones` re-schedules it (staggered 10 s) for today's marks made by the scheduler that have no conclusive confirmation event (`marcajes_sin_confirmar`): restarts no longer lose it.
- **Heartbeat**: a thread writes `src/logs/latido.json` every 20 s (process alive) and an interval job updates `tick_scheduler` (scheduler responding), plus the real scheduled times (`plan`). `src/bitacora.py` appends structured events (login, marcaje, registro, confirmacion, alerta…) to `eventos_YYYYMMDD.jsonl`; recording never raises and never stores credentials.
- Salida jobs check that the corresponding entrada was already registered; if not, they call `verificar_estado` to detect entries made outside the scheduler (manual or via portal).
- `HorarioConfig.COOLDOWN_ENTRE_MARCAJES = 300` — minimum seconds between two markings for the same employee.
- Validation window for scheduled jobs: ±30 minutes around the configured time; markings outside that window are skipped.

**`empleados.py`** — Configuration loader. Priority:
1. **Multi-employee**: `config/employees.json` — list of employee dicts with `id`, `nombre`, `usuario`, `password`, `activo`, `horario`.
2. **Single-employee fallback**: `GEOVICTORIA_USER` / `GEOVICTORIA_PASSWORD` environment variables (from `.env`).
- Missing `horario` fields are filled with defaults (Mon-Fri 7:00/17:00, Saturday 7:00/13:00, `trabaja_sabados: true`).
- Set `"activo": false` in the JSON to disable an employee without removing the entry (permanent; needs a scheduler restart).
- **Absences (vacation, leave)**: optional per-employee `"ausencias": [{"desde": "2026-11-10", "hasta": "2026-11-21", "motivo": "vacaciones"}]` (ISO dates, both ends inclusive; `hasta` and `motivo` optional — no `hasta` = open-ended leave). On those days nothing is marked, retried or checked for that employee (`ausencia_en`/`ausencia_vigente` in `empleados.py`, guarded by `_ausente_hoy` in `programador.py`), they come back by themselves the day after `hasta`, and the monitor shows them as "ausente (motivo)" (never VENCIDA, not offered by "Marcar pendientes") plus an "Ausentes hoy" line so a wrong date is visible. `ausencia_vigente` re-reads `employees.json` on every check, so **adding or removing an absence needs no restart**. A malformed entry is ignored (warning at startup + `aviso` event): marking too much is safer than leaving someone unmarked. Does not affect `marcar_forzado.py` (explicit manual force).
- **Novedades from the monitor** (`src/novedades.py`, tested in `tests/test_novedades.py`): each employee row has "+ Novedad" (vacation/leave with dates, "Desactivar desde hoy", "Retiro" = last day that marks) and "Quitar"/"Reactivar". They are stored in `config/novedades.json` (sibling of `employees.json`, path computed at call time, **no credentials**; the monitor never writes `employees.json`) and merged as ausencias in `ausencia_vigente` and in the monitor's `leer_estado`, so they apply **without restart**. Validated on save (ISO dates, `hasta >= desde`, not already over, ≤400 days ahead, no overlap per employee, motivo ≤60 chars). "Quitar" deletes a novedad that starts today or later; one already running is closed with `hasta = ayer` (never `hasta < desde`). Anything affecting **today** asks for confirmation (409 + `forzar`): deactivating someone who already marked entrada leaves their salida unmarked; reactivating after their entrada time lets the hourly check mark it (until 12:00). An unreadable `novedades.json` is **not** treated as "no novedades": last good read is kept, the monitor goes CRÍTICO and the scheduler warns at startup; saving is refused until fixed. The file is gitignored, excluded from the zip (`exportar_exclude.txt`) and never overwritten by `actualizar_servidor.bat` (`/XF`). Each change is a `novedad` event in the bitácora.
- **Full names editable from the monitor** (`src/nombres.py`, tests in `tests/test_nombres.py`): each employee row has "Editar nombre" (and "Restablecer" to go back to the `employees.json` name). Stored in `config/nombres.json` (`{"nombres": {"emp7": "Nombre Completo"}}`, **no credentials**, gitignored, excluded from the zip, kept by `actualizar_servidor.bat` `/XF`); the monitor never writes `employees.json`. Only a label: marking, retries and confirmation use id/usuario/password. The monitor re-reads it on every read, so a rename shows in seconds with **no restart of anything**; the scheduler reads it at startup (`cargar_empleados`), so its logs/alerts/job names use the new name from its next restart (lines already written keep the old name, and today's alerts counted "por usuario" keep the old name). Validated on save (1–80 chars, spaces collapsed, no control/newline characters, id must exist); an unreadable `nombres.json` keeps the last good read, shows an aviso, refuses to save, and never stops the scheduler from starting. Action `nombre` of `POST /api/accion` (ops `guardar`, `restablecer`) has the same guards as the others (loopback, custom header, token if set); each change is a `nombre` event in the bitácora. The monitor also shows each employee's id under the name.
- **Temporary replacements** (someone not otherwise in the system covers another's shift for some days): add them to `employees.json` by hand with **their own** credentials plus `"reemplazo": {"cubre_a": "<id>", "desde": "YYYY-MM-DD", "hasta": "YYYY-MM-DD"}` (both dates required), then restart once (jobs are created at startup). Inside the period they mark with the covered person's `horario` (copied by `resolver_reemplazos` in `cargar_empleados`, unless they define their own `horario`) and the covered person is absent ("cubierto por …"); outside it the replacement does not mark. These are deduced absences (`ausencias_por_reemplazo`) merged in `ausencia_vigente` (re-reads the whole file, so changing the dates needs no restart; if unreadable it uses the last good list) and in the monitor (which also shows "reemplaza a … / cubierto por …"). A malformed block means the replacement **never** marks and the covered person keeps marking (warning at startup + monitor aviso). Test their login beforehand with `probar_login.bat <id>`. Logic and tests: `src/empleados.py`, `tests/test_reemplazos.py`.

**`festivos_colombia.py`** — Holiday calendar. Uses the Meeus/Jones/Butcher algorithm for Easter and applies Ley Emiliani (moveable feasts shift to the next Monday). Computes 18 legal holidays per year automatically; no manual updates needed for those. Additionally loads `config/festivos_adicionales.json` (via `cargar_festivos_adicionales`) to support one-off holidays decreed outside the standard legal calendar — edit that JSON and restart `programador.py` to pick up new entries.

**`cache_estado.py`** — Thread-safe in-memory cache (60 s TTL) for the portal button state, keyed per employee (`estado_{emp_id}`). Avoids redundant browser sessions when multiple jobs check state in quick succession. Call `cache.invalidar(key)` before any marking to ensure a fresh read.

### Configuration Files (`config/`)

- **`employees.json`** (gitignored, create from `employees.example.json`) — per-employee credentials and schedule overrides.
- **`selectors.json`** — CSS selectors for the GeoVictoria portal login form and attendance buttons. **Update this file if the portal changes its DOM** instead of modifying `geovictoria.py`.
- **`festivos_adicionales.json`** (tracked in git) — list of `{"fecha": "YYYY-MM-DD", "nombre": "..."}` entries for holidays decreed outside Colombia's standard legal calendar (e.g. a special one-off holiday). Loaded by `festivos_colombia.py` and merged into `obtener_festivos_colombia()`. The scheduler checks `es_festivo(hoy)` before every marking (`programador.py`), so a date listed here is skipped the same way as a normal holiday — but the running `programador.py` process must be restarted after editing this file for the change to take effect.

### Logs & State (`src/logs/`)

- `geovictoria_YYYYMMDD.log` — per-day browser automation log.
- `programador_YYYYMMDD.log` — scheduler event log; `errores_programador_YYYYMMDD.log` — its stderr (uncaught tracebacks).
- All text logs use `src/log_diario.py` (`ArchivoDiario`): one file per calendar day, switching at midnight, **never renamed**. Do not go back to `RotatingFileHandler`: on Windows it cannot rename a log someone has open (the scheduler's own redirected stderr, the monitor, `ver_log_en_vivo.bat`), and in production from 5 MB on (~3 days) every line failed with WinError 32 and dumped a traceback instead (440 MB of logs, real lines buried). Real volume is ~1.8 MB/day, so there is no size cap. Logs older than 14 days are deleted at startup and on every day switch.
- `registro_{emp_id}.json` / `registro_ejecuciones.json` — JSON registry tracking which markings were executed today (last 30 days). Used to prevent double-markings.
- `alertas.log` — append-only file written when a marking fails; useful for external monitoring.
- `eventos_YYYYMMDD.jsonl` — structured event journal (one JSON per line, fsync'd); source of truth for the monitor. `latido.json` — heartbeat + today's real schedule. Each mark in `registro_{emp_id}.json` carries `"origen"`: `"programador"` (it clicked) or `"portal"` (already done, detected from the portal).
- `programador.lock` — PID of the running scheduler (informational). Stale locks are harmless: the real single-instance guard is the OS-level lock.

### Key Constraints

- `apscheduler` is pinned to `<4.0` due to a breaking API change in v4.
- The scheduler is **not async**; it calls `asyncio.run(...)` inside sync job functions (APScheduler's `BlockingScheduler` is synchronous). Do not mix with async schedulers.
- `HEADLESS = False` is the default — the browser window is visible. **Do not enable headless in production** (`GEOVICTORIA_HEADLESS`): on 2026-10-26 the clicks of the first 3 real salidas made in headless were not saved by the live portal (it kept offering "Salida"), so it is not validated. The scheduler logs a warning and an `aviso` event when it is on. Keep the browser visible. Any future headless test must be controlled (one employee, watched, with the monitor) and never done on everyone's real markings.
- All times are in `America/Bogota` (Colombia, UTC-5, no DST).
