# Estate log file: maintenance guide

Applies to: Core Journal Log Counter `v26.12.26a` and the shared logger module `app/external_logger.py`.

## 1. Location

| Item | Value |
| --- | --- |
| Current log file | `/share/estate_logs/estate.ndjson` |
| Rotated files | `/share/estate_logs/estate.ndjson.1` … `/share/estate_logs/estate.ndjson.5` (`.1` is the most recently rotated) |
| Format | JSON Lines (NDJSON): one compact UTF-8 JSON object per line |

The folder `/share/estate_logs/` is created automatically by the logger if it is missing.

How to reach it:

- **Other Home Assistant apps:** add `map: ["share:ro"]` (read) or `map: ["share:rw"]` (write) to that app's `config.yaml`. The folder then appears inside that app as `/share/estate_logs/`.
- **Samba app:** the `share` folder is exported; open `\\<home-assistant-host>\share\estate_logs\` from a computer on the LAN.
- **SSH / Terminal app:** with the `share` mapping enabled, the folder is `/share/estate_logs/`.
- **This app:** maps only `share:rw`, and its AppArmor profile allows writing only `/share/estate_logs/` and `/share/estate_logs/**` (plus reading `/share/`).

## 2. Record schema (stable)

Every line is one JSON object:

| Field | Type | Always present | Meaning |
| --- | --- | --- | --- |
| `timestamp` | string | yes | ISO-8601 with milliseconds and UTC offset, e.g. `2026-12-26T12:30:00.123+04:00` (Asia/Dubai by default) |
| `level` | string | yes | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `component` | string | yes | Name of the writing app or script, e.g. `core_journal_log_counter` |
| `version` | string | yes | Version tag of the writer, e.g. `v26.12.26a` |
| `message` | string | yes | Human-readable message |
| `log_id` | string | no | Trace id shared by a whole process |
| `run_id` | string | no | Trace id of one run |
| `fields` | object | no | Extra structured key=value context |

Example:

```json
{"timestamp":"2026-12-26T18:00:04.512+04:00","level":"INFO","component":"core_journal_log_counter","version":"v26.12.26a","message":"HANDSHAKE_FROZEN","log_id":"01ABC","run_id":"1798207204512-run-core_journal_log_counter-7","fields":{"boundary":"2026-12-26T18:00:00+04:00","W":34,"E":0}}
```

Emoji and other non-BMP characters are written as real UTF-8 characters (`ensure_ascii=False`), never as `\uXXXX` surrogate escapes, and lone surrogates are replaced before writing.

Aggregator use (no custom regex needed):

- `jq`: `jq -c 'select(.level=="ERROR")' /share/estate_logs/estate.ndjson`; follow with `tail -F … | jq …`.
- **Loki / Promtail:** `stage.json` with `expressions` for `timestamp`, `level`, `component`, then `stage.timestamp` (`source: timestamp`, `format: RFC3339`).
- **Vector:** `codec: json` (file source) or a `remap` transform parsing `.message`.
- **Fluent Bit:** parser `json` with `Time_Key timestamp` and `Time_Format %Y-%m-%dT%H:%M:%S.%L%z`.
- **Elasticsearch / OpenSearch, Splunk:** NDJSON / `_json` sourcetype ingest; map `timestamp` to the event time.

## 3. Options

| Option | Default | Meaning |
| --- | --- | --- |
| `log_file_path` | `/share/estate_logs/estate.ndjson` | Shared file written in addition to stdout. Empty = stdout only. |
| `log_max_bytes` | `10485760` (10 MB) | Rotate when the file reaches this size. |
| `log_backup_count` | `5` | Rotated files kept. |
| `log_format` | `json` | `json` (NDJSON) or `text`. Keep `json` for aggregators. |
| `log_verbosity` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`, `QUIET`. |

The same lines are always written to stdout, which Supervisor keeps as the app log.

## 4. Rotation, disk budget, retention

- Rotation is size based: when `estate.ndjson` reaches `log_max_bytes`, it becomes `.1`, older backups shift up, and the oldest beyond `log_backup_count` is deleted.
- Disk budget with defaults: 10 MB current + 5 × 10 MB backups = **60 MB maximum**.
- Retention is therefore "the most recent ~60 MB of log lines"; there is no time-based retention.
- To archive older lines, copy rotated files elsewhere before they are deleted.
- If the file path is unwritable, the app logs one `WARNING` line `LOG_FILE unavailable, continuing without file output` to stdout and keeps running with stdout only.

## 5. Home Assistant backups

`/share` is included in full Home Assistant backups unless `share` is excluded. The estate log folder is therefore backed up with full backups (up to 60 MB). Partial backups include it only if `share` is selected. Exclude `share` from backups if the log history is not needed there.

## 6. Concurrency caveat

`RotatingFileHandler` coordinates rotation only inside one process. If several apps or scripts write and rotate the same file directly, two processes can rotate at the same moment and lines can be lost or land in the wrong file. Appending single short lines from several processes is usually safe on a local filesystem, but rotation is not.

Until a central writer exists:

- Keep Core Journal Log Counter as the only writer that rotates `estate.ndjson`, or
- Give each additional writer its own file in the same folder, e.g. `/share/estate_logs/<component>.ndjson`, with the same schema.

## 7. Migration path to a future estate-wide Logging API

1. Run a Logging API service that is the **single writer**: it owns `/share/estate_logs/estate.ndjson`, appends records and performs rotation.
2. Apps and scripts send the **exact same NDJSON record** (same schema as section 2) as the body of a POST to the API instead of opening the file.
3. In `external_logger.py`, add an API destination next to stdout and file; switch writers one at a time by configuration.
4. Readers and aggregators keep reading the same file and schema, so nothing downstream changes.
5. After all writers use the API, remove `share:rw` from apps that only wrote logs.
