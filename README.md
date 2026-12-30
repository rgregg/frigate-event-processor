# Frigate Event Processor

![Python Tests](https://github.com/rgregg/frigate-event-processor/actions/workflows/python-tests.yml/badge.svg)

A notification engine for [Frigate](https://frigate.video) 0.18. It listens to
`frigate/reviews` and `frigate/events` over MQTT and sends **one good push per
real-world event**: the right picture plus an AI description, delivered through
Home Assistant (`ticker.notify` by default). It replaces the "Frigate: Mobile
Alert Notifications" HA automation.

- Hold the first alert briefly for the AI. The first alert of an incident
  waits up to `alert_budget_seconds` (5 s) for the AI: settle (person 0 s,
  others about 2 s, `settle_seconds`, less if the review ends), snapshot, AI
  call. If the AI answers in time, a veto (object not there, car only passing
  on the street, parked car) sends nothing at all, and an approval sends one
  alert with the snapshot and the AI text in it. If the AI is not back by
  5 s, the alert goes out with what is ready (Frigate's label and camera,
  the thumbnail, `first_image`), the AI text follows as a silent update on
  the same tag (passive, no sound), and a late veto withdraws it (see
  Retraction). No wait when the label has no AI, there is no LLM, or the AI
  failed twice in a row (until a call succeeds again);
  `alert_budget_seconds: 0` always alerts at once.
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
           first push of the incident ─► settle (person 0, others 2 s) ─► snapshot ─► AI
              ├─ AI back within 5 s (alert_budget_seconds):
              │     ├─ confirmed / unsure / relabel ─► ALERT with snapshot + AI text
              │     └─ not there / street pass-by / still parked ─► nothing sent
              └─ not back by 5 s ─► ALERT now (label + camera, thumbnail), then when it is:
                    ├─ confirmed / unsure ─► silent update: snapshot + AI text
                    ├─ relabel ─► silent update with the new title
                    └─ not there / street pass-by / still parked ─► withdraw + clear
           higher label later in the incident ─► AI first, then silent update, same tag
             (except the first person after a vehicle alert: alerts at once)
           later review/camera in the same incident ─► silent refresh, same tag
```

- **Severity.** Each label has `min_severity` (default `alert`), so
  detection-severity reviews stay silent. Per-camera label filtering stays in
  Frigate's `review.alerts.labels`. A review that Frigate upgrades from
  detection to alert triggers when it is upgraded.
- **One alert per incident.** Only the incident's first push alerts. A
  higher-priority label that shows up later (package after a car) updates the
  same notification silently: passive, same tag, with its own AI text. These
  silent updates ask the AI first and are skipped on a veto, since no buzz is
  at stake and clearing the tag would also remove the valid alert. At most
  `max_updates_per_incident` (6) silent updates go out per incident. The one
  exception is the old HA rule: the first person joining an incident that
  alerted for a vehicle (`vehicle_labels`) alerts
  (`person_alerts_after_vehicle: true`). If nothing has been pushed yet (the
  car was parked and suppressed), a person is simply the first alert.
- **One person, one alert, house-wide.** Groups only merge cameras that
  overlap, but a person walks from the front door to the carport. A person
  push while another incident pushed a person who was last seen at most
  `person_thread_seconds` (120 s) ago, in any group, does not alert. It
  updates that notification silently, with the new image and text and a
  trail: `Person on Front Door, then Carport`. This also covers the
  vehicle exception: the driver alerts once, and then their walk to the
  porch merges. A person review that is still open counts as "seen now",
  for at most 10 min. The other group's pause and silence still apply. Set
  the window to 0 to turn this off.
- **Movement.** Inside an incident that already pushed, an object moving never
  re-alerts. A parked object that drives off later shows up in a new review,
  which is a new incident and alerts when the object has left its parked spot.
- **Slow Frigate.** A slow Frigate delays the alert by at most
  `alert_budget_seconds`: past that it goes out with the HA proxy's
  thumbnail URL, which the phone loads itself. For the AI, the
  snapshot gets `frigate_timeout_seconds` (1 s); the thumbnail is fetched in
  parallel, and the first image available within `image_timeout_seconds`
  (1.5 s) goes to the AI, which has `ai_timeout_seconds` (20 s in total). One
  attempt gets `ai_attempt_timeout_seconds` (12 s); a timeout, HTTP 429/5xx or
  network error is retried once (`ai_retries`) if at least
  `ai_min_retry_seconds` (3 s) are left. A clean answer, even "no", is never
  retried. The first alert waits for this only up to
  `alert_budget_seconds`; after that it goes out and the retry only delays
  the silent AI update. Every missing description is logged at WARNING with its kind
  (`timeout`, `http_503`, `connection`, `parse_error`, `no_image`, ...), the
  attempt, the elapsed time and the model.
  `timing.image_source` and the `image_thumbnail` counter show when the
  fallback happened.
- **Parked after all.** If every object the alert was for turns out to be a
  parked one once the settle is over (Frigate marks it stationary), the
  alert is not sent (or, if it already went out after the hold, cleared)
  and the object is not used up.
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
- **Titles.** The title comes from the label that caused this push, never a
  list (`Car on Carport`, not `Car, Usps on Carport`). A sub-label (face name,
  known plate such as `Rivian R1S`) is used as-is, and only on its own
  object's push, so a person next to a known car is still `Person on Carport`.
  Carrier logos on a vehicle read `USPS van`. The AI text also uses each
  camera's `location` words (see `cameras`), so a carport is not called a
  porch or deck.

## AI verification

The model is far better at telling what is in a picture than Frigate's
local detector. The engine therefore makes one LLM call (structured JSON,
right after the alert went out) that returns the description plus two answers:
"is there a `<label>` in this image?" and which configured label is really
the main subject (or `none`).

| model answer | result |
|---|---|
| label visible | silent update with the AI text |
| not visible, sees none of the labels | retract: the alert is cleared from the phone (`retract`/`suppressed_by_ai`, reason, snapshot object and review id logged and counted) |
| not visible, sees another label (person → deer, car → ups) | relabel: silent update with that label's title; the incident is ranked as that label from then on, so a real person later still alerts. A label without its own rule (or with `notify: false`) is retracted (`ai_relabel_silent`) |
| label visible, names a more specific label (car → usps) | silent update; title from the AI label (`USPS van on Carport Side`) |
| vehicle just passing on the street (cameras with `passby_check`) | retract (`suppressed_passby`), counted as `ai_passby` |
| unsure, contradictory, unparsable, timeout, error | fail open: the alert stays |

Retracting (`retract_mode: replace_then_clear`, the default) first sends a
silent update on the alert's tag ("Person on West (withdrawn)", passive, no
sound) and then `clear_notification` as the message with that tag (the
companion app's clear command), both through the same service. On iOS the
clear is a background push that the phone may delay or drop; the same-tag
replacement is an ordinary push, so the false alert's text is replaced even
when the clear never lands. `retract_mode: clear` sends only the clear. Ticker's own
`ticker.clear_notification` only clears Ticker's own tags, so it cannot clear
`frigate-<review>`. For a silent update (escalation, person thread, re-check)
the AI runs first and a veto just skips it.

- **Street pass-bys.** On cameras with `passby_check` (carport_side and
  carport_side_wide by default), the call also asks whether the vehicle is
  entering, leaving, parked, or just passing on the public street, and gets
  the whole frame instead of the crop. Only a confident `passing` answer
  suppresses; `unsure` or no answer pushes.

- **Scope.** Every label is checked (`ai_verify: true` by default, including
  `*`). `verify_subject` phrases the question per label.
- **Frigate confirmed.** Verification is skipped when Frigate already
  confirmed the object (`person-verified` face, known plate sub-label).
- **Not used up.** An AI-retracted event can be re-checked
  `ai_verify.rechecks` times (default 1). A re-check happens when a new
  object joins the review, or when Frigate's best snapshot of an object
  improves (top score +0.05). A re-check asks the AI first and alerts, with
  the text, only if the AI confirms, so one event never buzzes twice for
  nothing.
- **Modes.** `ai_verify.mode` is `enforce` (default, since the engine runs
  in shadow mode first), `log_only` (record `would_suppress` /
  `would_relabel`, still push as Frigate said) or `off`.
- **Counters.** The health endpoint's `stats` count `ai_checked`,
  `ai_suppress`, `ai_relabel`, `ai_would_*`, `ai_failed_open`,
  `ai_skipped_confirmed`, `ai_rechecks`, `ai_passby` and `ai_would_passby`.

## Notification format (same as the HA automation)

| field | value |
|---|---|
| title | `<Subject> on <Camera>`: the pushing label (`Person`, `USPS van`) or its object's own sub-label as-is (`Rivian R1S`) |
| message | AI text, else `<Subject> detected on <Camera> in <Zones>.` |
| `data.tag` | `frigate-<review_id>`, fixed for the whole incident |
| `data.url` / `clickAction` | `https://frigate.dibbleapps.com/review?id=<review_id>` |
| `data.image` | `https://ha.dibbleapps.com/api/frigate/notifications/<object_id>/snapshot.jpg?cb=<ts>` (`review_preview.gif` if no object is known yet) |
| `data.when` | review start time |
| actions | `SILENCE_<key>` "Silence <Group> (30m)", `URI` "View in Frigate" |
| category | `Frigate` |
| updates | `data.push: {interruption-level: passive, sound: none}` and `critical: false` (Ticker would otherwise apply a critical category default); same tag, so the phone replaces the notification silently |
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

The log goes to stderr (the container log) and also to
`/data/logs/frigate-event-processor.log`
(`log_file`; rotates at 10 MB, 5 old files kept), so with `/data` on a volume
it survives a redeploy that replaces the container. Set `log_file: null` to
turn it off.

### Shadow mode (default)

`shadow.enabled: true` sends nothing to `ticker.notify`. Every decision is
logged and appended to `/data/decisions.jsonl`
(`{"action": "push|update|retract|suppress", "reason": ..., "title": ..., "image": ..., "timing": ...}`).
The alert's record has `reason: alert` and `llm_outcome: pending`; the update
that follows has `reason: ai_text` (or `snapshot`, `relabel`). Each record
carries `timing`, in seconds:
- `wait`: settle time;
- `image`: snapshot/thumbnail fetch, and `image_source`;
- `llm`: model call, all attempts; `llm_attempts`: how many;
- `llm_outcome`: `ok`, `timeout`, `error`, `shadow`, `pending`, ...;
- `since_trigger`: from the engine's decision to notify to this send
  (trigger-to-first-push on the alert, trigger-to-AI-text on the update);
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
| `settle_seconds` | 2 (person 0) | wait for a better snapshot before the AI call (the alert itself never waits) |
| `ai` / `prompt` | true / Frigate's prompts | AI description and its prompt (`{label}`, `{camera}`, `{location}`) |
| `title` / `vehicle_title` / `refines` | title-cased label; carriers `USPS` / `USPS van` / `[car, truck, package]` | names in titles; a carrier the AI sees on a car refines the title |
| `debounce_seconds` | 0 | optional per-group-per-label safety net |
| `throttle` | true | counts toward `throttle.max_per_hour` (person: false) |
| `stationary_dedupe` | true | ignore a re-tracked object in a known parked spot (person: false) |
| `realert_on_move` | true | a notified object that leaves its spot can alert again in a later incident (person: false) |
| `require_movement` | false | ignore objects stationary where first seen (car, bicycle: true) |

Per-camera fields (`engine.cameras.<camera>`, merged over the defaults for
the house's cameras):

| field | default | meaning |
|---|---|---|
| `location` | a short description per camera | where the camera looks; added to the AI prompt so places are named correctly |
| `passby_check` | true for carport_side, carport_side_wide | ask the AI whether a vehicle is just passing on the street, and suppress pass-bys |
| `skip_when` | none | `{entity_id: state}`: no push for this camera while any listed entity is in that state (e.g. an indoor camera while someone is home). Read at decision time like pause/silence; an unreadable entity does not skip |

MQTT over TLS: set `mqtt.tls: true` (and the TLS port, usually 8883). The
broker certificate is checked against the system CAs, or `mqtt.tls_ca_certs`,
and must match `mqtt.host`, so connect by the certificate's hostname.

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
