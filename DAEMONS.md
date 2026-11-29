# Background daemons — inventory & provisioning

**Read this before provisioning a new Sophia instance.** The daemons below are
NOT part of the `truesight_autopilot` app deploy: the code can be present on a
box while **every unit is disabled**, and nothing complains. That is exactly
what happened — a box was provisioned, the repo was cloned, and transcription /
archive / gallery work silently never ran because no unit was enabled.

## The one command

```bash
# Verify (never changes anything; exits non-zero if any unit is not enabled)
./scripts/install_daemons.sh --check

# Install / refresh everything, enable, and start
sudo ./scripts/install_daemons.sh
```

`--check` is the authoritative answer to *"are the background jobs actually
running on this box?"*. Run it after every provisioning, and after any deploy
that touches this repo.

## Inventory

| Unit | Kind | Schedule | What it does |
|---|---|---|---|
| `farm-media-daemon.service` | worker | long-running | YouTube upload worker — drains the queue, attaches captions. |
| `farm-media-archive.service` | worker | long-running | S3 archive worker — raws + previews. Sources `/opt/truesight_autopilot/.env` for AWS creds. |
| `farm-media-intake.service` + `.timer` | oneshot | 5 min | Picks up dropped zips from `to_process`, extracts, writes context cards. |
| `farm-media-publisher.service` + `.timer` | oneshot | 15 min | Gallery reconcile — derives `galleries/<collection>.json` via the Contents API. Idempotent; never rewrites `<farm_id>.json`. |
| `farm-media-describe.service` + `.timer` | oneshot | hourly | **Transcription (EN/ZH/PT) + per-frame object index.** Bounded batch of 25 items/run. |

Timers are enabled; their `.service` is pulled in by the timer. Do **not**
enable the `.service` of a timer-driven unit as well or it double-runs.

## `farm-media-describe` — the transcriber

Two independent passes over the committed manifests (`farm_media_manifests`):

**1. `transcribe`** — whisper over each video's audio track.

- Uses `transcribe_bilingual()`, **not** `transcribe_en()`. Whisper's
  `task="translate"` *discards the source words*, and this corpus mixes
  **English, Mandarin and Portuguese**. So we keep both:
  - `transcription` → native script (Portuguese stays Portuguese, Chinese stays 中文)
  - `transcription_en` → English rendering, only when it differs
  - `transcription_language` → per-clip detection (`--language auto` default)
- English clips get **no** duplicate `transcription_en` field.
- Legacy English-only transcripts lost the original speech for PT/ZH footage.

**2. `index`** — Gemini vision, 3 sampled frames per clip → per-frame rows,
then flattened into one queryable artifact `frame_index.json`:

```json
{"farm_id","file","t_s","cacao_visible","cacao_stage","objects":[],"caption","raw_url"}
```

```bash
# retrieve footage by what is IN a frame
python farm_media_describe.py --search "drying bed" --cacao-only --search-farm fazenda-clara-bahia
```

### Idempotency — why it is safe to leave on a timer

- Re-runs never re-bill Gemini and never re-transcribe a `done` row.
- Terminal statuses skipped: `done`, `no_speech`, `silent`, `missing`.
- A non-empty `transcription` counts as done even if the status field was never
  backfilled (the 513 legacy items).
- `visual_one(force=True)` exists **only** for the frame-index backfill: legacy
  entries carry a `visual_description` but no `frame_index`, and the plain
  guard would skip them forever.
- Failures record `transcription_error` / `visual_attempts` and retry up to
  `VISUAL_MAX_ATTEMPTS`, then stop.

### Cost / throughput

`faster-whisper` `base` int8 on a **t3.medium (2 vCPU)** is ~35–60 s per video;
the timer is `Nice=15`, `CPUSchedulingPolicy=batch`, `IOSchedulingClass=idle`
and capped at 25 items/run so Edgar and the shop stay responsive. A 744-item
backlog is therefore tens of hours of background work by design — **do not**
raise `--limit` on a t3.medium. Check Gemini quota before enabling the `index`
pass on a large backlog.

## Provisioning checklist (new instance)

1. Clone this repo to `/opt/truesight_autopilot/farm_media_daemon`.
2. Ensure the venv exists at `/opt/truesight_autopilot/.venv` with
   `faster-whisper`, `boto3`, `Pillow`.
3. Ensure `/opt/truesight_autopilot/.env` carries the AWS + Gemini creds.
4. `sudo ./scripts/install_daemons.sh`
5. `./scripts/install_daemons.sh --check` → **must exit 0**.
6. `systemctl list-timers | grep farm-media` → every timer listed.

## Adding a new daemon — checklist

1. Code in this repo; CLI subcommand or standalone script.
2. Unit file in `systemd/` (**not** `deploy/` — `systemd/` is the convention).
3. Add it to `TIMERS`/`SERVICES` in `scripts/install_daemons.sh`.
4. Add a row to the inventory table above.
5. Tests in `tests/`; make the run idempotent and bounded.
