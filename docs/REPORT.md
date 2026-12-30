# Frigate notification engine: design report

Branch built from `dev`, the newest branch (Jan 2026, which already
contains `main`). The old event-based processor (rules → MQTT alert topic,
Gemini/Ollama vision) is replaced. Its model is `frigate/events` + its own
alert topic, while this rebuild is `frigate/reviews` + Ticker. The
`migrate-to-detections` / `groups` / `refactor-mqtt` branches only contributed
the idea of reviews and camera groups, both of which are in the new design.

## Design

- **Core vs shell.** `core/` is the portable part: incident tracking, rules,
  dedupe, throttle, notification payloads and the LLM prompt. It uses only
  stdlib + asyncio and talks to the world through four small ports
  (`HomeState`, `Notifier`, `Frigate`, `Describer`) plus a `Clock`.
  `adapters/` and `__main__.py` are the Docker shell: aiomqtt, httpx, YAML.
  A Home Assistant integration would replace only the shell.
- **Incidents.** One per camera group (or ungrouped camera). Reviews in the
  same group that start while one is open, or within `merge_window_seconds`
  (30 s) after it ended, join it. An incident stops absorbing reviews 5 min
  after its first push, so a busy group cannot hide a new event forever. All
  pushes of an incident share one tag, `frigate-<first pushed review id>`.
- **Trigger label.** The trigger label is the highest `priority` label that
  may notify at the review's severity. Each priority level is decided once per
  incident, and only the incident's first push alerts. A higher label later in
  the incident updates the same notification silently. The exception is the
  first person joining an incident that alerted for a vehicle: that push
  alerts. More cars do nothing.
- **Gates** (in order): paused → silenced → dedupe → debounce → throttle. The
  LLM call comes after the gates and only if the notifier delivers. Pause and
  silence are re-checked before the LLM call and before every send.
- **Dedupe by identity.** The engine also consumes `frigate/events`. That
  topic carries `stationary`, `box`, `position_changes`, `sub_label` and zones
  for every tracked object, which the review API does not expose. Rules:
  - an object already pushed is a duplicate (same tracked object in a later
    review) unless it moved away from where it was, or where it parked
    (`realert_on_move`, off for person);
  - a new object whose first box lands in a parked spot that was occupied
    before it started (IoU ≥ 0.5) and that has not left it is the same parked
    thing, re-tracked (`stationary_dedupe`, off for person);
  - car and bicycle are also ignored when they are stationary where Frigate
    first saw them (`require_movement`). This covers the first re-track after
    a restart with no spot memory. Packages are exempt because they are first
    seen where they were put down;
  - a dedupe-suppressed incident wakes up if one of its objects then moves:
    that is a departure.
- **Image.** The alert carries the per-object `thumbnail.jpg`
  (`first_image`) and the update that follows the per-object `snapshot.jpg`,
  both via HA's Frigate notification proxy. The object is chosen as: matches the trigger label →
  judged novel → has a snapshot → newest `start_time` → best score. With no
  object known yet the image is `review_preview.gif`. Objects missing from the
  MQTT store are looked up via `GET /api/events/<id>`.
- **Persistence.** The state file (`/data/state.json`, saved every 30 s and on
  shutdown) holds parked spots, notified objects and reviews, debounce times
  and throttle windows. A restart therefore does not re-push a review or
  forget a parked car.

## LLM choice: engine-owned call, not Frigate's genai

The engine calls OpenRouter itself (OpenAI-compatible
`/chat/completions`, `openai/gpt-5-mini`, `reasoning.effort: minimal`) with the
object's cropped snapshot from Frigate's API, reusing the prompts from
`frigate.yml`. Reasons:

1. **Cost rule is enforceable.** The call happens only after the gates pass
   and right before a send. Frigate's genai runs on its own triggers
   (`tracked_object_end`, `after_significant_updates: 3`) for every object,
   paused or not.
2. **Timing.** Every push, person included, carries the text and goes out
   within `alert_budget_seconds` (5 s) of the trigger, including the call. Frigate's description arrives at object end, often
   after the review ended. The HA automation polled for it for 2 minutes and
   timed out on cars.
3. **Right object.** The text describes the same object as the picture. The
   HA automation polled `detections[-1]`, which is often a parked car.
4. The regenerate API (`POST /api/events/<id>/description/regenerate`) would
   still need `objects.genai.enabled` per camera, is asynchronous (poll for
   the result), and writes descriptions into Frigate's search index, which
   Ryan does not use.

Frigate changes to make at cut-over (not done; Ryan approves):
`objects.genai.enabled: false` and `review.genai.enabled: false`. The
`genai` provider block can stay for chat. `semantic_search` could also be
turned off if Explore search really is unused.

## What is ported from the HA automation

| HA rule | engine |
|---|---|
| `frigate/reviews`, severity == alert only | `min_severity: alert` per label (default for all) |
| fire on new alert | yes; also on detection→alert upgrade (HA missed it) |
| fire when a person is newly added to an alert | kept: the first person after a vehicle alert alerts; any other higher label updates silently |
| camera groups carport/porch/yard; ungrouped key = camera | `engine.groups`, same lists |
| global pause `input_boolean.camerapushnotifications` | read from HA, must be `on` |
| silence button `SILENCE_<key>` → `sensor.frigate_silenced_cameras.until` | read from HA; the HA silence automation stays |
| title sub-labels else objects `on <Camera>`; message with zones | same format |
| tag `frigate-<review_id>`, url/clickAction, actions, category Frigate, `when` | same |
| Ticker delivery; images via HA notification proxy | same (`ticker.notify`, `/api/frigate/notifications/...`) |
| throttle notice once per overflow, person exempt | same, as a safety net |
| person 60 s cooldown / non-person 10 min cooldown / 8 per hour | replaced (see below) |

## What changed or is new

### Fixes from the 2026-12-08 shadow evaluation

- **One alerting push per incident.** The USPS delivery would have buzzed
  three times (car, USPS after the van moved, person). Later labels now update
  the same notification silently. Only the first person after a vehicle alert
  alerts (`person_alerts_after_vehicle`). Movement inside an incident that
  already pushed never re-alerts; a parked object leaving later starts a new
  incident.
- **Titles.** A title comes from the label that caused the push, with no
  lumped `Car, Usps` titles. Sub-labels are used as-is (`Rivian R1S`, not
  `Rivianr1S`) and only on their own object's push, so the person next to the
  Rivian is `Person on Carport`. When the AI confirms a car and names a
  carrier, the title says `USPS van on Carport Side`, while car's rules still
  decide (`refines`).
- **Slow snapshots.** All 3 budget misses were snapshot fetches of
  2.5–4.0 s (the Frigate VM is short on memory). The snapshot now gets 1 s
  (`frigate_timeout_seconds`), the thumbnail is fetched in parallel, and the
  first image within 1.5 s goes to the AI. The AI gets at least 2.5 s
  (`ai_min_seconds`), so in the worst case a push lands at about 6 s with
  text. The object lookup API uses the same 1 s timeout.
- **Street pass-bys.** On `carport_side` and `carport_side_wide`
  (`cameras.<cam>.passby_check`), the AI is also asked whether the vehicle is
  entering, leaving, parked or just passing on the street, and is sent the
  whole frame. A confident `passing` retracts the alert (`suppressed_passby`;
  before push-first it suppressed the push); anything else keeps it. This would have removed the 4 carport_side pushes
  between 4:52 and 5:38 pm, provided the model sees them as clearly on the
  street.
- **Location words.** Each camera has a plain-language `location` that goes
  into the prompt ("the carport, the covered parking area beside the
  house"), with an instruction not to name places that are not in view.

### Hold the first alert up to 5 s for the AI (2026-12-29)

At the cabin, alerts the AI rejected still showed "(withdrawn)": the clear
went out 0.2 s after the withdrawal (Dec 28, 22:06 and 23:45), and iOS
dropped it, as it may with any background push. So the first alert now
waits up to `alert_budget_seconds` (5 s, the old key, which had been
ignored since push-first) for the settle, snapshot and AI. An answer in
time decides: a veto sends nothing (no alert, withdrawal or clear), an
approval sends one alert with the AI text. Without an answer by 5 s the
push-first flow below takes over: alert now, silent update later, and a
late veto withdraws and clears. There is no wait when the AI is off for the
label, there is no LLM, or the AI failed twice in a row (an expired hold, a
failed call and an unparsable answer each count; a usable answer resets it),
so a broken or hung AI costs at most two 5 s delays. The late update keeps
the 20 s total and the retry. A person arriving during a held car's wait
takes over the incident; if the person is then vetoed or gated and nothing
was sent, the car gets its turn as a fresh held alert instead of being lost.

### Push first, update passively (2026-12-09)

Ryan wants the buzz as soon as Frigate says something is there; the AI is
for the details, not a gate. The first push now goes out the moment the
engine decides to notify, for every label, with Frigate's label and camera in
the title and the object's `thumbnail.jpg` through HA's proxy
(`first_image`; the phone fetches it, so the engine never waits on it). Then:

1. settle (person 0 s, others 2 s or review end);
2. if every object the alert was for is now stationary in place, the alert
   is cleared (a parked car Frigate re-tracked);
3. snapshot (1 s, thumbnail fallback at 1.5 s) and the AI call
   (`ai_timeout_seconds`, 8 s);
4. one passive update on the same tag with the snapshot and the AI text
   (`push.interruption-level: passive`, `sound: none`, `critical: false`).
   A relabel retitles it there.

An AI veto (label not there, relabel to a label that does not notify, street
pass-by) retracts the alert. It first replaces the alert silently on its tag
("... (withdrawn)"), then sends `clear_notification` with the tag through
`ticker.notify`, the companion app's clear command. iOS delivers that clear
as a background push it may delay or drop, so the replacement is what makes
the retraction reliable (`retract_mode: clear` skips it). Ticker's own
`ticker.clear_notification` service only knows Ticker's tags
(`ticker_<category>` or a title hash), so it cannot clear `frigate-<review>`.
The retraction undoes what the alert used up (notified objects, incident
priority), so a later re-check or a real departure can still alert.

Silent updates (higher label later, person thread, re-check after a
retraction) stay verify-first: the AI runs before them and a veto skips the
update. Retracting those would clear the earlier, valid alert that shares the
tag. A re-check after a retraction alerts only once the AI confirms, so one
event never buzzes twice for nothing. `max_updates_per_incident` (6) caps the
silent updates per incident.

From the 2026-12-09 log (24 alerts on the budgeted build):
- trigger-to-first-push was median 2.28 s, max 5.02 s; it is now the HA call
  alone (0 s in the engine);
- trigger-to-AI-text (settle + image + LLM) would be median 2.25 s, max
  5.0 s. The 3 alerts whose LLM hit the old 3 s budget will now take as long
  as the model needs, up to 8 s, instead of going out without text.

Trade-off: a parked car that Frigate re-tracks, in a spot the engine has no
memory of (first time after a restart), used to be caught by the settle
before any push. Now it can buzz and then be cleared about 2 s later.
Parked-spot memory still stops it before the push in the usual case.

### Fix from the 2026-12-09 shadow log: one person, one alert

That day had 24 alerting pushes for about 11 real moments. Merging worked
inside a camera group (15 silent merges) but not across groups: a person
walking from the front door (porch group) to the carport (carport group)
alerted in each. People are now followed house-wide. A person push while
another incident pushed a person last seen at most 120 s ago
(`person_thread_seconds`) updates that notification silently and adds the
place: `Person on Front Door, then Carport`.

Why 120 s: in the log, the longest gap inside one walk was 76 s between
review starts (22:49:31 carport → 22:50:47 back on the porch), and measured
from the end of the earlier review it is shorter. The shortest gap between
moments Ryan counts as separate was about 5.3 min between starts
(22:50:53 → 22:56:11), and 7.5 min from 21:53:32 to 22:01:06. 120 s after
the last activity covers every walk with margin, and stays well clear of
separate events unless a review runs for more than about 3 minutes.

The whole day is replayed in `tests/test_person_thread.py`, assuming a 30 s
review length because the log has no end times. It gives **16 alerts
instead of 24**:
- 6 car alerts;
- 2 driver alerts (the vehicle exception at 17:11 and 21:52);
- 8 person alerts (16:20, 16:38, 16:45, 22:01, 22:13, 22:49, 22:56, 23:45).

The second person push of each walk becomes a silent update.

There is no cheap, reliable signal that a second person is a different
person. Tracked-object ids differ on every camera, and the AI only sees one
image. A possible later refinement is to treat two person objects active
*at the same time* in different groups as two people. It was not done,
because review overlap during an ordinary walk would trigger it.

### Earlier changes

- **AI checks Frigate's label and can overrule it.** The one LLM call (JSON
  schema output, same 5 s budget) returns the description, whether the
  reported label is visible, which configured label is actually in the image
  (or `none`), and a short reason. Frigate's detector is the weaker
  classifier, so:
  - not visible and none of the labels: the alert is retracted (since
    push-first; it used to be no push), logged as
    `suppressed_by_ai` with reason, snapshot object and review id, counted;
  - not visible but another label (person → deer, car → ups): the AI label
    gives the title and its rules decide (notify, severity, priority, dedupe);
    both labels are logged. A label with no rule of its own (e.g. deer by
    default) stays silent;
  - unsure, timeout, error or unparsable: push as Frigate said (fail open);
  - skipped for Frigate-confirmed objects (recognised face, known plate).

  A suppressed event is not used up: one re-check (`ai_verify.rechecks`) when
  a new object joins or Frigate's best snapshot improves. On for every label,
  `*` included, active by default (`ai_verify.mode: enforce`); `log_only`
  records what it would have done and still pushes.
- **One push per event, with the AI text in it.** No label sends a first push
  without text, and there is no follow-up update. The 5 s budget
  (`alert_budget_seconds`) starts when the engine decides to alert, that is
  when the triggering review arrives:
  - Person (`settle_seconds: 0`): snapshot fetch and LLM call start at once.
  - Other labels (`settle_seconds: 2`): settle up to 2 s for a better snapshot
    (less if the review ends), then the LLM call.

  The LLM gets whatever budget is left after the settle and the image fetch,
  but at least 2.5 s (see above). Without an answer the push is sent without
  text and no follow-up is sent. On 2026-12-08, gpt-5-mini via OpenRouter measured
  0.9–1.55 s model time on a real snapshot (median ≈ 1.0 s, 8 samples). A
  person push should therefore land about 1–1.5 s after the trigger and a car
  push about 3–3.5 s after.
- **Late reviews fold in silently.** A review or camera that joins after the
  push refreshes the same tag passively, with no new LLM call (≤ 3 per
  incident). Its objects are marked as notified, so they stay duplicates later.
- **Per-push timing** (`budget`, `wait`, `image`, `llm`, `llm_outcome`,
  `since_trigger`, `since_review_start`) is in the decision log and a
  `TIMING` log line.
- **Correct image and text object**, never `detections[-1]`.
- **Dedupe by identity** instead of the 10-min non-person cooldown and the
  60 s person cooldown. Debounce exists per label (`debounce_seconds`) but
  defaults to 0.
- **Throttle kept as a safety net:** rolling hour per group, default **20**
  (HA used 8), person exempt, one notice.
- **AI for every label, car included.** Car was excluded from Frigate genai
  for cost. With one call per push actually sent, that reason goes away.
- **`person-verified` handled.** Frigate 0.18 reports recognised faces as
  `person-verified`. The HA check `'person' in objects` misses those, so a
  recognised person never triggered the "person added" path and was treated as
  non-person (10-min cooldown, throttle). The engine normalises the label.
- **Merged cross-camera alerts** in a group (one tag), plus shadow mode with a
  JSONL decision log and `--replay` of MQTT captures.

## Default label behaviour (matches today's Frigate alert labels)

AI verification (`ai_verify`) is on for every label.

| label | priority | mode | AI | dedupe |
|---|---|---|---|---|
| person | 100 | no settle; one push with text ≤ 5 s | yes | same tracked object only; throttle-exempt |
| package, amazon, ups, usps, fedex, dhl | 80 | settle 2 s; one push with text ≤ 5 s | yes | same object / parked spot; may be first seen stationary |
| car | 50 | settle 2 s; one push with text ≤ 5 s | yes | parked-spot + must have moved; re-alert on departure |
| bicycle | 40 | settle 2 s | yes | like car |
| anything else (`*`) | 10 | settle 2 s | yes | parked spot |

Everything notifies only at `alert` severity, so the animals and other
detection-level labels stay silent. Enable one with e.g.
`deer: {min_severity: detection}`.

## Shadow mode

1. Deploy with `shadow.enabled: true` (the default) next to Frigate. The
   HA automation keeps notifying as today.
2. Compare `/data/decisions.jsonl` with HA's `FRIGATE_NOTIF` system-log
   lines. For each review the log shows push, update or suppress, with the
   reason, title, message and image URL, plus `timing` (wait, image fetch, LLM
   time and outcome, seconds since the review started) and the `ai` record
   (Frigate label, AI label, visible, reason, action). `shadow.call_llm: true`
   (default) calls the LLM in shadow mode too, one call per alert that would
   have been pushed, so latency and AI suppressions/relabels are real.
3. Optional: set `shadow.test_service: notify.mobile_app_<test device>` to get
   the shadow pushes, with AI text, on a test phone.
4. Cut-over (separate approval): disable HA automation `2026033001`, keep the
   silence and snooze automations, set `shadow.enabled: false`, turn off
   Frigate genai.

## Testing

`pytest` runs 123 tests (11 replay the 2026-12-09 person walks). 26 are for AI verification: parsing, judging,
suppress, relabel to configured and unconfigured labels, fail-open paths,
confirmed skips, bounded re-checks, and log-only and off modes. 24 are for the
shadow-evaluation fixes: one alert per incident, the person-after-vehicle
exception, no re-alert on movement, titles and sub-labels, AI refinement,
pass-by suppress (never for a relabel to a person), fail-open, log-only and camera scope, and location in the
prompt. 5 more cover the slow-Frigate image fallback. Engine scenarios on Frigate 0.18.3-shaped payloads
cover every rule above: silence, pause, mid-wait pause, re-decision after unpause, groups, merge, late reviews folded silently after the push (including within the merge window after the end), fold cap, no fold while silenced, alert at once with the AI text as a silent update, AI timeout, slow Frigate only delaying the update, retraction of a parked re-track, the update cap, timing records, a new car joining a parked-car incident,
escalation, parked re-track, departure, throttle notice and roll, debounce,
detection-level opt-in, shadow without LLM, LLM failure, restart state and
the API fallback. There are also adapter tests on httpx mock transports and a
replay test. CI runs pytest and a Docker build that validates the example
config.

Payload shapes were taken from the Frigate v0.18.3 source
(`frigate/review/maintainer.py`, `frigate/track/tracked_object.py`). A live
read-only capture was requested through asb but had not been approved when
this was written; once one exists, `--replay` runs it end to end.

## Open questions for Ryan

1. **HA token for the engine.** It needs a long-lived HA token at runtime
   (states read + `ticker.notify`). A dedicated HA user is suggested. The
   asb credential cannot be used by a container.
2. **Test device** for `shadow.test_service`, if you want the shadow pushes on
   a phone.
3. **Frigate URL** from the Komodo stack: `http://frigate:5000` assumes the
   same compose network. Auth is disabled in frigate.yml, so no token is
   needed.
4. **carport_side_wide car.** It is in `detections` because of the
   spider-web re-tracking. With parked-spot dedupe it could go back to
   `alerts` once the shadow log shows the dedupe works there.
5. **Defaults to confirm:** throttle 20/h, merge window 30 s, alert budget
   5 s, non-person settle 2 s, person settle 0. A person's snapshot is taken
   at the first moment, so it may be weaker than a later one. Because there
   is no follow-up update, that first image is final. If the shadow log shows
   poor first images, a person `settle_seconds` of 0.5–1 s trades latency for
   a better image.
6. **One more update for non-person?** If a better image appears after the
   single push (e.g. the review keeps going), today it is not re-sent. A
   passive second update is easy to enable if wanted.
7. **AI verification defaults.** Shadow mode now calls the LLM for every
   would-be push (`shadow.call_llm: true`), which costs about one gpt-5-mini
   call per alert during shadow. Also to confirm: the extra labels the AI may
   name (`ai_verify.extra_labels`: common animals, bicycle, motorcycle) and one
   re-check per suppressed event. If the shadow log shows wrong suppressions,
   switch to `ai_verify.mode: log_only` before cut-over.
8. **Camera locations.** The default `location` texts are guesses from the
   camera names (e.g. "the side of the carport, looking down the driveway
   toward the street"). Please correct any that are wrong in
   `engine.cameras`; they steer the AI's wording.
9. **Pass-by check from one still.** The model judges entering vs passing
   from one uncropped frame. If the shadow log shows real arrivals marked
   `passing` (or pass-bys still pushing), the Frigate-side fix (require the
   driveway zone for car alerts on carport_side) is the more reliable option.
