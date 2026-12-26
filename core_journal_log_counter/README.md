# Core Journal Log Counter

Counts Home Assistant Core `WARNING` and `ERROR` log header lines directly from the Supervisor Core journal and stores the counts in the existing System Log helpers.

The Core journal is the single source of truth: it keeps one continuous stream across Core restarts, including warnings written before `system_log` is set up and warnings written before automation triggers are armed.

## What it does

- Reads `GET http://supervisor/core/logs?lines=<log_lines>&format=plain` with the injected `SUPERVISOR_TOKEN`.
- Counts only `WARNING` and `ERROR` header lines in the open 6-hour period (`00/06/12/18:00`, Asia/Dubai, half-open `[start, start+6h)`). Continuation, traceback, s6 banner and `CRITICAL` lines are ignored.
- Writes `counter.ha_system_log_warnings`, `counter.ha_system_log_errors`, the three warning slots (`logger|<short normalised message>` keys, first-seen order) and the last-5 error texts, only when a value changed.
- Boundary handshake: when `input_text.ha_log_journal_close_request` holds `boundary=<ISO>|log_id=<log_id>`, freezes the ended period `[boundary-6h, boundary)` and answers in `input_text.ha_log_journal_close_ready` with `<close_request>|W=<n>|E=<n>`. While the request stays set, the new open period is not written.
- Partial coverage guard: if the fetched journal starts after the period start, logs a warning to the app log and does not overwrite a higher stored counter with the partial recount.

## Logging

All app logging goes through `app/external_logger.py`, a generic, Home Assistant independent standard-library logger that writes JSON Lines (default) or text. The app writes every line to stdout (the Supervisor app log) and to the shared estate log file `/share/estate_logs/estate.ndjson`. See `EXTERNAL_LOG_MAINTENANCE.md`.

## Permissions

`hassio_api`, `hassio_role: homeassistant`, `homeassistant_api`, Protection mode on, custom AppArmor profile, no ports, no host mounts.
