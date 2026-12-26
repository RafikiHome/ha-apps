# Core Journal Log Counter documentation

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `poll_interval_seconds` | `30` | Seconds between recounts of the open 6-hour period. |
| `handshake_poll_seconds` | `5` | Seconds between checks of `input_text.ha_log_journal_close_request`. |
| `log_lines` | `20000` | Most recent Core journal lines read per recount. |
| `timezone` | `Asia/Dubai` | Time zone for period boundaries and log timestamps. |
| `log_verbosity` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` or `QUIET`. |
| `log_format` | `json` | `json` (JSON Lines) or `text`. |
| `log_file_path` | `/share/estate_logs/estate.ndjson` | Shared NDJSON file written in addition to stdout; empty means stdout only. |
| `log_max_bytes` | `10485760` | Rotation size of the shared log file. |
| `log_backup_count` | `5` | Rotated log files kept. |

## Helpers read and written

Written: `counter.ha_system_log_warnings`, `counter.ha_system_log_errors`, `counter.ha_log_warn_slot_1..3`, `input_text.ha_log_warn_slot_1..3_key`, `input_text.ha_log_warn_slot_1..3_msg`, `input_text.ha_log_error_1..5`, `input_text.ha_log_journal_close_ready`.

Read: `input_text.ha_log_journal_close_request`.

## Handshake

1. Period close writes `boundary=<ISO>|log_id=<log_id>` to `input_text.ha_log_journal_close_request`.
2. The app counts the ended period `[boundary-6h, boundary)`, writes those counters and slots, and sets `input_text.ha_log_journal_close_ready` to `boundary=<ISO>|log_id=<log_id>|W=<n>|E=<n>`.
3. Period close checks the reply, snapshots, resets and clears both handshake helpers.
4. The app resumes recounting the new open period.

## App log events

`START`, `JOURNAL fetched` (debug), `RECOUNT open period` (debug), `WRITE changed` (debug), `COVERAGE partial` (warning), `HANDSHAKE_FROZEN` (info, includes `log_id`), `HANDSHAKE close_request malformed` (error), `WRITE failed` (error), `CYCLE failed` (error), `STOP`.

See `EXTERNAL_LOG_MAINTENANCE.md` for the shared log file, schema, rotation and backup notes.
