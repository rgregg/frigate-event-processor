# Frigate Event Processor

![Python Tests](https://github.com/rgregg/frigate-event-processor/actions/workflows/python-tests.yml/badge.svg)

A notification engine for [Frigate](https://frigate.video) 0.18. It listens to
`frigate/reviews` and `frigate/events` over MQTT and sends **one good push per
real-world event**: the right picture plus an AI description, delivered through
Home Assistant (`ticker.notify` by default). It replaces the "Frigate: Mobile
Alert Notifications" HA automation.

- One alert per event, with the AI text already in it, within a 5 s budget
  (`alert_budget_seconds`) counted from when the engine decides to alert.
  For a person the engine fetches the snapshot and calls the LLM straight
  away. Other labels first settle about 2 s (`settle_seconds`, less if the
  review ends) so Frigate can find a better snapshot, then call the LLM. The
  LLM gets whatever budget is left. If the budget runs out, the push goes
  without text and no follow-up is sent.
- Right picture. The image is the tracked object that matches the trigger
  label, preferring new (not parked or already-notified) objects, then the most
  recently started one. Frigate's `detections` list is not in time order, so
  `detections[-1]` is never used.
- Duplicates removed by identity, not timers: updates of one review, the same
  tracked object in a later review, overlapping reviews across grouped
  cameras, and a parked car or bike that Frigate drops and re-tracks. It alerts
  again when a parked object actually moves away.
- LLM only for pushes that are actually sent: never while paused, silenced,
  throttled, deduplicated or in log-only shadow mode.
- Per-label behaviour (notify, severity, priority, wait, AI, prompt, safety
  nets) is config-driven, so detection-level labels can be turned on later
  without code changes.
- Shadow mode logs every decision (and optionally pushes to a test device) so
  it can run alongside the HA automation.

## How it decides

```
frigate/events ─► tracked-object store ─► parked-spot memory
frigate/reviews ─► incident per camera group ─► trigger label (highest priority)
                                             │
            gates: paused? silenced? duplicate / parked? debounce? throttle?
                                             │
           person (settle 0): snapshot ─► AI text ─► one push        ┐ within
           others (settle 2 s, or review end): snapshot ─► AI text ─► one push ┘ 5 s budget
           later review/camera in the same incident ─► silent refresh, same tag
```

- **Severity.** Each label has `min_severity` (default `alert`), so
  detection-severity reviews stay silent. Per-camera label filtering stays in
  Frigate's `review.alerts.labels`. A review that Frigate upgrades from
  detection to alert triggers when it is upgraded.
- **Escalation.** An incident runs once per priority level. A person (priority
  100) appearing in a car incident (50) pushes again, interrupting with the
  same tag, even if the car was suppressed. More cars do not.
- **Late arrivals.** A review or camera that joins the incident after its push
  (while it is still open, or within the 30 s merge window after it ended)
  refreshes the same notification silently. The refresh keeps the tag, is
  passive, makes no new LLM call and keeps the existing text. At most 3 such
  refreshes are sent per incident. Its tracked objects are remembered, so a
  later review of the same object is still a duplicate.
- **Groups.** `carport`, `porch` and `yard` (see config). Ungrouped cameras key
  by camera name. The key is used for merging, `SILENCE_<key>` and the
  throttle.
- **Recognised objects.** Frigate reports a recognised face as
  `person-verified`. It counts as `person`, and the title uses the name
  (`Ryan on Front Steps`).

## AI verification

The model is far better at telling what is in a picture than Frigate's
local detector. The engine therefore makes one LLM call (structured JSON,
inside the same 5 s budget) that returns the description plus two answers:
"is there a `<label>` in this image?" and which configured label is really
the main subject (or `none`).

| model answer | result |
|---|---|
| label visible | push as Frigate said |
| not visible, sees none of the labels | no push (`suppressed_by_ai`, reason, snapshot object and review id logged and counted) |
| not visible, sees another label (person → deer, car → ups) | relabel: that label's rules (notify, severity, priority, dedupe, throttle) and title apply; both labels are logged. A label without its own rule stays silent (`ai_relabel_silent`) |
| unsure, contradictory, unparsable, timeout, error | fail open: push as Frigate said |

- **Scope.** Every label is checked (`ai_verify: true` by default, including
  `*`). `verify_subject` phrases the question per label.
- **Frigate confirmed.** Verification is skipped when Frigate already
  confirmed the object (`person-verified` face, known plate sub-label).
- **Not used up.** An AI-suppressed event can be re-checked
  `ai_verify.rechecks` times (default 1). A re-check happens when a new
  object joins the review, or when Frigate's best snapshot of an object
  improves (top score +0.05).
- **Modes.** `ai_verify.mode` is `enforce` (default, since the engine runs
  in shadow mode first), `log_only` (record `would_suppress` /
  `would_relabel`, still push as Frigate said) or `off`.
- **Counters.** The health endpoint's `stats` count `ai_checked`,
  `ai_suppress`, `ai_relabel`, `ai_would_*`, `ai_failed_open`,
  `ai_skipped_confirmed` and `ai_rechecks`.

## Notification format (same as the HA automation)

| field | value |
|---|---|
| title | sub-labels if any, else objects: `Car, Person on Carport` |
| message | AI text, else `<Objects> detected on <Camera> in <Zones>.` |
| `data.tag` | `frigate-<review_id>`, fixed for the whole incident |
| `data.url` / `clickAction` | `https://frigate.dibbleapps.com/review?id=<review_id>` |
| `data.image` | `https://ha.dibbleapps.com/api/frigate/notifications/<object_id>/snapshot.jpg?cb=<ts>` (`review_preview.gif` if no object is known yet) |
| `data.when` | review start time |
| actions | `SILENCE_<key>` "Silence <Group> (30m)", `URI` "View in Frigate" |
| category | `Frigate` |
| updates | `data.push.interruption-level: passive` |
| throttle notice | `<Group> alerts throttled`, tag `frigate-throttle-<key>` |

## Pause and silence

The engine reads both from Home Assistant at decision time, again before the
LLM call, and again before each send:

- `input_boolean.camerapushnotifications` must be `on`. The existing "Camera
  Alerts: Snooze Timer" automation keeps handling auto-resume.
- `sensor.frigate_silenced_cameras` attribute `until` = `{key: epoch}`. The
  existing "Handle Silence Notification Action" automation keeps turning the
  `SILENCE_<key>` button into that sensor. The engine does not take over the
  action, so silence keeps working the same during shadow mode and after
  cut-over.

## Running

```bash
cp config.example.yaml config.yaml          # edit; secrets via ${ENV}
docker build -t frigate-event-processor .
docker run --rm -e MQTT_PASSWORD=... -e HA_TOKEN=... -e OPENROUTER_KEY=... \
  -v $PWD/config.yaml:/config/config.yaml:ro -v $PWD/data:/data \
  frigate-event-processor
```

See `docker-compose.example.yml` for a Komodo stack entry next to Frigate.
The health endpoint is `GET :8080/` and returns 200 once MQTT is connected.

### Shadow mode (default)

`shadow.enabled: true` sends nothing to `ticker.notify`. Every decision is
logged and appended to `/data/decisions.jsonl`
(`{"action": "push|update|suppress", "reason": ..., "title": ..., "image": ..., "timing": ...}`).
Each push and update carries `timing`, in seconds:
- `budget`: the alert budget;
- `wait`: settle time;
- `image`: snapshot fetch;
- `llm`: model call;
- `llm_outcome`: `ok`, `timeout`, `no_budget`, `error`, `shadow`, ...;
- `since_trigger`: from the engine's decision to alert to the send;
- `since_review_start`: from Frigate's review start to the send.

 The same values are in a `TIMING` log line. In
log-only shadow mode, `image` and `llm` are 0 with outcome `shadow` because
no call is made. Set a `test_service` to measure real LLM latency.
With `shadow.call_llm: true` (the default), shadow mode also calls the LLM,
so the log shows real latency and every AI suppression or relabel, at one
call per alert that would have been pushed. Set it to false for a free,
LLM-less shadow run.
Set `shadow.test_service: notify.mobile_app_<test_phone>` to also deliver
the shadow pushes to a test device. Flip `shadow.enabled: false` (and disable the HA automation) to cut over.

### Replay a capture

```bash
mosquitto_sub -h mqtt.lan -u frigate -P ... -v -F "%U %t %p" \
  -t frigate/reviews -t frigate/events > capture.log
PYTHONPATH=src python -m frigate_event_processor --config config.yaml --replay capture.log
```

This prints every decision on a virtual clock. Nothing is sent and the LLM is
not called.

## Configuration

All options are in [`config.example.yaml`](config.example.yaml), with
defaults. Per-label fields:

| field | default | meaning |
|---|---|---|
| `notify` | true | label may trigger a push |
| `min_severity` | alert | `alert` or `detection` |
| `priority` | 10 | person 100, package/carriers 80, car 50, bicycle 40 |
| `ai_verify` / `verify_subject` | true / "a `<label>`" | ask the model whether the label is really there; phrasing of the question |
| `settle_seconds` | 2 (person 0) | wait for a better snapshot before the AI call; counts against `alert_budget_seconds` (default 5) |
| `ai` / `prompt` | true / Frigate's prompts | AI description and its prompt (`{label}`, `{camera}`) |
| `debounce_seconds` | 0 | optional per-group-per-label safety net |
| `throttle` | true | counts toward `throttle.max_per_hour` (person: false) |
| `stationary_dedupe` | true | ignore a re-tracked object in a known parked spot (person: false) |
| `realert_on_move` | true | alert again when a notified object leaves its spot (person: false) |
| `require_movement` | false | ignore objects stationary where first seen (car, bicycle: true) |

## Code layout

```
src/frigate_event_processor/
  core/        portable logic, stdlib + asyncio only (future HA integration)
    engine.py        incidents, gates, push/update flow
    dedupe.py        notified objects + parked spots (IoU)
    limits.py        debounce, rolling hourly throttle
    notification.py  image choice, title/message/Ticker payload
    prompts.py       LLM prompt + clean-up
    config.py        groups, label rules, defaults
    ports.py         interfaces the engine needs (HomeState, Notifier, Frigate, Describer, Clock)
  adapters/    I/O shell: HA REST, Frigate API, OpenAI-compatible LLM, persistence
  settings.py  YAML + ${ENV} settings
  __main__.py  MQTT loop, health endpoint, --check, --replay
```

To port to a Home Assistant integration, implement the four ports with HA's
state machine, service calls and aiohttp session, and feed the MQTT payloads
from HA's MQTT integration into `NotificationEngine.handle_review_payload` and
`handle_event_payload`.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

The payload fixtures in `tests/helpers.py` mirror Frigate 0.18.3's
`ReviewSegment.get_data()` and `TrackedObject.to_dict()`.
