# CCX Bridge Home Assistant add-on

An ingress-only dashboard for the C6 bridge gateway. The browser talks only to this add-on; the gateway bearer token remains in `/data/options.json` and is sent by the Python proxy. The proxy accepts requests only from the Home Assistant ingress peer (`172.30.32.2`) and forwards a fixed set of API routes to the configured gateway origin.

## Setup

Add `https://github.com/thetimetraveler/c6-live-bridge` through the Home Assistant app store's **Repositories** menu, then install **CCX Bridge**. Set `gateway_host` to the gateway's HTTP(S) origin (default `http://lutron-bridge.local:8080`, no path/query), and set `gateway_token` to its bearer token. A background poller archives events even when the dashboard is closed. The add-on writes bounded daily snapshots to `/share/c6-management/events`, includes HA receive time, and prunes files older than seven days.

The dashboard targets one-second live refreshes and shows a topology strip from Thread through the endpoint, UART, gateway and N4, with the report-return path. Flow pulses are tied to observed event stages; the diagram never infers a successful PUT or report from connectivity alone. It shows event cursor gaps, requested and confirmed endpoint values separately, gateway-uptime-based freshness (stale after 120 seconds), a read-only programming snapshot on page 0, mapping configuration, and endpoint firmware upload. Firmware uploads are capped at 786,432 bytes. No demo device data is bundled.

## Home Assistant data

The add-on uses Home Assistant API access (`homeassistant_api`). It makes one kind of change: for a zone whose mapping group is `ha:light.<name>`, it calls `light.turn_on` or `light.turn_off` on that light (see "Home Assistant lights as Lutron zones" below). Everything else is read-only. Through the Supervisor it renders one fixed template that lists the lights of the integrations in `lutron_integrations` (default `lutron_caseta` and `lutron`), with their Lutron zone ID, device serial number, name, area and current state, plus `sun.sun` sunrise and sunset and the Home Assistant time zone. Results are cached for 15 seconds. The Supervisor token never reaches the browser, and no request data is ever placed in the template.

Zones are matched to Lutron lights by Lutron zone ID first (the `zone_id` attribute that the Lutron Caséta/RA3 integration puts on each light), then by serial number (decimal, or hex such as `0x5397FB1`), then by a unique name. Matches add names, areas, live Lutron state and a link to the device in Home Assistant across the dashboard. The mapping editor suggests known serials and can fill empty zone names. The schedule chart shades night and uses the gateway show time zone for "Now" when available. Without API access the dashboard works as before.

## Proxy surface

Activity schema 2 adds nullable `command_seq`, `report_seq`, `reported`,
`reason`, and `endpoint_ts_ms` to each event, preserving the legacy fields.
On report events, legacy `requested` is a report counter and `confirmed` is
the reported level. The dashboard renders these as separate report sequence
and reported brightness values in expanded activity steps, including on older gateways. Levels are
hundredths of a percent (10000 = 100%); missing values display as “—”. Command
and report counters are independent and can wrap. Endpoint time is endpoint
uptime; the event's original `ts_ms` remains gateway uptime. A sent report
establishes local send success, not acceptance or displayed state in Lutron.
The cache and seven-day archive preserve new fields without extra polling.

## Home Assistant lights as Lutron zones

A zone in the mapping whose group is `ha:light.<name>` has no Ketra lamp. Lutron still sees a Ketra lamp for that zone (the gateway presents it as usual), and the add-on drives the named Home Assistant light instead:

- The gateway pushes the zone's latest command on the live feed (`event: zone_commands`). The add-on waits out the command's delay, then calls `light.turn_on` with brightness, `xy_color` or `color_temp_kelvin` and the fade as `transition`, or `light.turn_off` at level 0.
- A light without a colour mode (a tunable-white bulb) gets the nearest white temperature for a colour, limited to the light's own range. A colour sent while the zone is off is kept and joins the next turn-on. Vibrancy is not used.
- The current gateway receives service acceptance and observed brightness separately at `POST /api/zones/feedback`. The add-on reads the light on connection, on backend changes and after the fade plus a two-second settling interval. It reports the actual level and flags a brightness mismatch without repeating the command. A compatible gateway supplies the remaining wait and target if the app restarts during a fade. Older gateways use `POST /api/zones/applied` for service acceptance.
- When the feed disconnects, unsent commands wait for the gateway to confirm they are still current. Temporary read and feedback errors retry with increasing waits up to 30 seconds. A light call that may already have reached Home Assistant is checked by reading state.
- One zone drives one entity. For several bulbs, make a light group in Home Assistant and map the zone to the group.
- N4 fallback skips these zones, including any older seed mapping for the same ID. Manual HA changes are visible at the next scheduled observation. The add-on does not continuously mirror them.
- Needs gateway firmware with the `zone_commands` feed frame; older firmware ignores the mapping prefix and treats the group as an N4 group name.

- `GET /api/status`, `/api/devices`
- `GET /api/events?after=N`
- `GET /api/program?zone=N&page=N`
- `GET /api/config`, `PUT /api/config` (transactional mapping configuration)
- `GET /api/timezone`, `PUT /api/timezone` (gateway show time zone, when supported)
- `POST /api/endpoint/update` (binary firmware, maximum 786,432 bytes)
- `GET /api/ketra`, `PUT /api/ketra` (Ketra lamp inventory for direct Zigbee output, when supported)
- `POST /api/zigbee/enroll`, `POST /api/zigbee/update` (gateway-hosted Zigbee node: enrollment and signed firmware, maintenance only)
- `GET /api/sidecar/status`, `POST /api/sidecar/update` (shared cached status and signed B1 firmware, maximum 720,896 bytes)
- `GET /api/ha` (read-only Home Assistant lookup described above; served by the add-on, not the gateway)
- `GET /api/ccx/events?after=N&boot_id=N` (CCX live-feed cache, served by the app)
- `GET /api/ccx/status`, `GET /api/ccx/clock`, `GET /api/ccx/rules`, `PUT /api/ccx/rules` (gateway listener, clock and local rules when supported)
- `GET /api/zones` (per-zone sync summary served by the add-on: Lutron state, the bridge's last command,
  the lamp's confirmed state, the current Natural Show target, and the checks behind each verdict; built
  from cached data and never adds gateway requests). Lutron's level is the reference: it is the zone
  level the processor last commanded, and lamp reports to the processor never change it, so a lamp that
  differs from Lutron is flagged for the bridge to correct rather than expected to sync back.

`/api/status` is forwarded as the gateway reports it, including `output_backend`,
`direct_zigbee` and `zigbee_uart` on gateways that have them (see below).

Only these methods and paths are accepted. Gateway responses are capped at 1 MiB; ordinary connections have finite timeouts, while firmware and programming transfers use up to five minutes (ten minutes for Zigbee node and sidecar firmware). Firmware is forwarded byte-for-byte with a SHA-256 digest computed by the proxy and sent in `X-SHA256`. Query values are parsed as bounded integers. Dashboard reads resume after a gateway timeout or disconnect; uploads are never automatically retried. Event polling resumes from the latest delivered event ID, rewinds on a gateway boot ID change, and surfaces reported cursor gaps.

Configuration writes must contain exactly `generation`, `hash`, and `zones`; the gateway owns validation and transaction semantics. Each zone mapping can include `zone_id`, `name`, `n4_group`, `serial`, and `warm_dim_curve`. Keep firmware images within the endpoint's supported format and size; the add-on does not transform firmware bytes.

The add-on deliberately has no third-party Python dependencies. It lives in its own Git repository and does not replace the passive recorder app.

Run the add-on checks with `python3 -m unittest -v test_app.py` and `node test_ui.js` from this directory.

## CCX events and local rules (0.16.0)

The Activity tab has a CCX event inspector separate from lighting-command
activity. It shows the listener connection, missed events, the source, decoded
fields, the rule decision and the original event JSON, including raw CBOR. The
inspector keeps up to 500 recent events in the browser. The app keeps 2,048 in
memory; these are live observations, not an archive. Gateway firmware without
this feature is shown as unsupported and the rest of the dashboard continues to
work.

In Setup, **CCX local rules** reads and edits the gateway's rules. A rule matches
an event kind, CCX message type, source serial and/or source zone; a blank field
matches any value, and a completely blank match accepts every event. The gateway
can apply up to 16 rules: set a target zone to the event's level or a constant
from 0 to 10000 (0 is off), or select a Natural Show with an optional level.
The target is a Lutron zone ID, not the app's bridge-zone index. New rules start
disabled. Reading rules never changes an existing rule; applying a change saves
the whole list, and enabled rules may change lighting immediately. Rule actions
run on the gateway without the app or MQTT.

One independent authenticated stream from the gateway feeds the app's cache;
browser tabs and MQTT subscribers do not open their own gateway streams. The
stream begins with an empty baseline at its current cursor, so reconnecting or
starting the app does not turn old events into fresh triggers. Cursor resets,
ring gaps and app publisher drops are reported. The app's ingress-only
`/api/ccx/events` accepts an exclusive `after` cursor and optional `boot_id`.
Its response contains `events`, `cursor` (last examined event ID), `next` and
`producer_next` (the gateway's next event ID), plus `reset` and `lost`. Continue
from `cursor`, not `next`, and restart the cursor on boot change. The gateway
also has authenticated `/api/ccx/events` and `/api/ccx/stream` endpoints;
the app consumes the latter in one dedicated worker.

With the existing Supervisor-discovered MQTT broker, the app publishes each new
event as nonretained QoS 0 JSON on **`ccx_bridge/ccx/events`**, independently of
the `show_sensors` setting. The separate retained **`ccx_bridge/ccx/status`**
is `online` or `offline` for the MQTT publisher connection; it does not prove
the gateway stream is current. Subscribers use their existing broker access;
the app does not open another listening port. Ordinary CCX event JSON includes
`gateway_boot_id`, `id` and `source_event` for correlation. `ccx.stream_gap`
messages identify detected feed gaps, and `app_mqtt_dropped` is the app's
cumulative count of events discarded when the broker or bounded queue could not
accept them. `app_mqtt_queue_us` measures time inside the app's publish queue.
The `sent_to_socket` counter is not a delivery receipt. MQTT publication is
best effort: disconnected subscribers miss events, failed sends can be lost,
and queued events are discarded on a broker disconnect rather than replayed.
An event that has spent over one second in the app's publish queue is dropped
and counted, even while connected. This does not bound an in-progress send or
time spent at the broker or subscriber.
Subscribers that act on events should account for missing or duplicate records.

The inspector shows source-side and gateway-side durations separately. A
source-to-gateway duration is shown only when the gateway provides a mapped
measurement and its uncertainty. Gateway-to-app latency is unknown without an
app-to-gateway clock mapping; MQTT queue and browser cache-fetch durations are
separate. When a current gateway UTC anchor covers an event, its gateway time
is shown; otherwise the row labels its app receipt time. Submission means that the gateway accepted a rule action, not that a
lamp physically responded. Correlated action-stage events provide later
observations when available.

## Lighting-first monitoring (0.4.0)

A single collector reads the gateway; every browser tab reads the app cache.
Opening more tabs does not add gateway requests. The event archive uses the same
collector. New gateway firmware supplies one combined snapshot per second;
older firmware is polled serially and upgraded snapshot support is detected
within 60 seconds. Configuration refresh uses a collection slot every 30 seconds.
Timeouts back off to 30 seconds, honoring longer gateway Retry-After values.
The dashboard shows snapshot age and monitoring delays separately from actual
network disconnects. The gateway's link (Ethernet or Wi-Fi) comes from its
`network_link` status; firmware that does not report one is shown as
"Network" rather than assumed to be Wi-Fi. Existing HA Lutron labels and schedule charts are preserved.

Programming snapshots are cached until the mapping generation or boot changes.
Select **Load snapshot** to force a refresh; a busy gateway can defer inspection
so lighting commands run first. The gateway also limits management connections,
request rate, memory use and HTTP timeouts independently of the app.

Mapping writes and endpoint firmware uploads require **Enter maintenance** in
Setup. Entry warns that lighting output pauses; the newest commands are retained.
Use **End maintenance** when finished. The idle session expires after five minutes;
a bounded active transfer retains its lease until completion. Older firmware must
be updated before these maintenance operations are available. A failed output
attempt is distinguished from a superseded command or exhausted delivery retries.

The app keeps the existing read routes. Cached status, devices and configuration
responses add a `monitoring` object containing `age_s`, `delayed` and `error`.
`POST /api/maintenance` forwards exactly an `enabled` boolean. Programming reads
accept `refresh=1`. The private gateway bearer token remains server-side.

## Endpoint control and startup (0.8.0–0.8.1)

Setup has an **Endpoint control** card for the gateway's endpoint protection
(S3 gateway firmware with `/api/endpoint/power`; older firmware shows the card
as unavailable).

- **Disable endpoint** sets the gateway's operator choice to disabled. Without a
  physical power switch (the default wiring), this is a software kill switch: the
  gateway stops admitting commands and answers every endpoint HELLO with a radio
  stop. It does not cut power and relies on the endpoint firmware honouring the
  stop. Disable is offered even while monitoring is stale or backing off.
- **Enable endpoint** needs a current snapshot. The endpoint then runs its full
  startup sequence before it carries commands.
- **Clear fault latch** appears only when a current snapshot shows the endpoint
  disabled and reporting `fault-latched`, with no recovery already running. The
  gateway waits for a fresh fault report, sends one clear and leaves the endpoint
  disabled until it is enabled again. Failed clears are reported on the card.

The Overview's **Startup sequence** group shows the gateway startup hold, the
endpoint's minimum start delay (both as countdowns), the receive-only stability
window, the child attach and whether command admission is open. The endpoint
does not report the window's progress, so the panel shows a generic 5-minute
estimate from the endpoint's uptime next to the router-advert count. It starts
when listening is first seen and restarts when the endpoint reboots or its
advert count drops. Opened mid-window, it shows "Up to" because the true start
is unknown. Other restarts (partition or leader change, lost frames) are not
visible, so the endpoint can take longer than the estimate. Regating,
operator stop and fault latch are named explicitly. A stale snapshot shows no
endpoint progress. The endpoint-safety group also lists the R1/R3/interrupted
fault bits, partition, leader, routers heard and blocked transmissions.

`PUT /api/endpoint/power` forwards exactly an `enabled` boolean and
`POST /api/endpoint/safety/clear` exactly `{"confirm":"clear-r1-latch"}`; both
need `application/json` and, like maintenance, bypass the monitoring backoff.

## Layout (0.23.0)

The dashboard has five destinations: a left sidebar from 1000 px wide, a
bottom tab bar below. It follows the system light or dark setting. Each
destination answers one question:

| Destination | Question | What's there |
|---|---|---|
| **Home** | Is my lighting working? What needs me? | One status sentence with the checks behind it; **Needs attention** (what, since when, and a link to where it is fixed); **Rooms**; the command path |
| **Activity** | What just happened, and how fast? | Command timeline (default), **Listener events** and **CCA packets** behind one segmented control; response times |
| **Devices** | Which box is unhealthy, and what is it running? | One card per board: gateway, Thread endpoint, Zigbee node, CCX listener, CCA radio, Ketra hub. Each has a status, a few vitals, **All readings**, its firmware update and its own controls |
| **Automation** | What makes the lights change? | Gateway rules (viewed here, edited in a side sheet), Lutron programming sync and zone programming, CCA targets, presets, shade feedback, presence and **Try a command** |
| **Settings** | What do I configure rarely? | Zone mapping, Ketra lamps, show time zone, maintenance mode, and a **Danger zone** (disable the endpoint, clear the safety latch) |

Devices opens with one line naming the boards that have readings to check;
those cards sort first and explain their readings in plain words. Durations
use one format everywhere (45 s, 31 min, 2 h 5 min).

Older tab names still work: links or calls to `overview`, `diagnostics`,
`programming`, `local`, `cca` and `setup` open Home, Devices, Automation,
Automation, Automation and Settings. Explanations sit behind each card's
**i** control; developer detail (exact JSON, boot and cursor, raw readings)
sits under **Advanced** or **All readings**.

The Thread endpoint card shows the board's own health from
`endpoint_health` (restart reason, uptime, memory, link errors and timing)
and the link counters (`uart_framing_errors`, `uart_overflows`,
`endpoint_cmd_frames`, `endpoint_cmd_lost`, `endpoint_cmd_duplicates`). A
restart after a brownout, crash or watchdog, and any lost command, appear in
Needs attention. Gateways that omit these fields show "Not reported".

**Lights.** One compact row per lamp: the lamp's glow, name, its reading and
whether it is **in sync** with Lutron (or a running Natural Show). In sync
means within 2 percentage points of brightness and 10 mired of colour
temperature (about 70 K at 2700 K); colour is compared only when both Lutron
and the lamp report it, so a Lutron zone without colour is compared on
brightness. A lamp that is out of step shows both levels in its row. Select a
row for the details: one bar from off to full (fill: lamp; ▼ Lutron; thin
line: the bridge's last command; ◆ the show target), Lutron → bridge → lamp
side by side, the show chart (hover or drag to read the show at any time) and
the checks. Readings through the N4 hub are current for 2 minutes; direct
Zigbee readings for 7, because the gateway reads each lamp after a command and
every 5 minutes (30 s during a show).

**Direct Zigbee events.** Gateways with the native Ketra engine start a
command with `native-requested` and log the engine and Zigbee node steps
(`native-pickup`, `selection-get`/`-ready`, `native-stream`, `native-queued`,
`ketra-dispatch`, `ketra-uart`, then `applied`, `confirmed`). Activity groups
them into one command with readable step names; `epoch-dropped`,
`endpoint-safety-dropped`, `update-dropped` and `config-busy` end it as a
problem.

**Programming sync** follows a Designer transfer step by step:

1. *Lutron Designer → endpoint*: the newest `program-installed` or
   `program-rejected` event per zone. The add-on remembers them for seven days
   (from its event archive, so across restarts); `/api/zones` reports them as
   `programming.events`.
2. *Zone mapping on both boards*: `config_match`.
3. *Gateway's copy of each zone*: when the gateway last read each zone's
   programming (`zones[].program`: `programmed`, `selected`, `shows`,
   `age_s`). A copy older than the zone's last transfer is "re-reading"; the
   gateway reads one zone every 30 seconds.
4. *Ketra lamps*: on direct Zigbee, whether the lamp table is synced and
   Lutron's scenes are stored on every lamp (`/api/ketra/native`). On N4 there is
   nothing to sync.

Select a zone row to show its programming below.

**Zone programming** shows the endpoint's copy of a zone's Designer
programming. **Answers to** lists `members`, the Lutron object IDs the lamp
listens to (its zone, its load, and areas or groups that include it), named
where the mapping or Home Assistant knows them. The app also reads the
Lutron Caséta/RA3 integration's diagnostics
(`/api/diagnostics/config_entry/<entry>` through the Supervisor, cached for
10 minutes, retried after 30 minutes on failure) for the processor's area tree,
zones and keypads, served in `/api/ha` as `leap` (`areas` with their path,
`zones` with area, fixture type, tuning range and warm dim, `keypads`). Areas
are named with their path (*Second Floor › Office*); IDs within five after the
lamp's zone are its own device or load. Lutron preset (scene) names are not
available through Home Assistant, so scenes stay numbered. **Scenes** lists `presets` by
what they do: type 1 *Unaffected*; type 72 sets brightness (`value`, Lutron's
16-bit level), colour (`cct` or `xy`), vibrancy (`field2`) and warm-dim curve
(`field5`: 1 Halogen, 2 Finiré 2700, 3 Finiré 3000, 4 Generic Daylight,
5 Modified Halogen); type 73 starts the Natural Show in `value`, optionally at
`show_level`. Fade and delay are in quarter-seconds (default fade 2 s).

Firmware updates live on each board's card in **Devices**: the Thread
endpoint (an ESP32 app image up to 768 KB), the Zigbee node (a signed image up
to 1.5 MB, shown only on gateways that host the node), the CCX listener and the
CCA node.

**Sidecar firmware** is a separate card for the passive B1 with its external
antenna. After the one-time USB bootstrap, signed images of 8,192–720,896 bytes
in 4,096-byte blocks can be
sent over the existing three-wire connection. The card displays the MAC, running
version, slot, full ELF hash, confirmation and transfer progress. Sidecar input
and actions pause during the update; other bridge lighting continues without
entering maintenance. The add-on checks the image header and size; B1 verifies
the signed image. The file's transfer SHA-256 is distinct from the running ELF
hash. If a response is lost, the card waits for fresh status and never resends
automatically; a manual retry requires the gateway to permit it. USB remains the
recovery path if the sidecar cannot run its updater. Older gateways show the
feature as unsupported. One background reader shares status across browser tabs
and coordinates its short reads with the normal snapshot collector, while the
upload itself does not hold the collector's lock. The CCX event reader
closes during an explicit sidecar update and reconciliation to free a management
connection, then resumes from a live baseline; missed observations are not
replayed. The MQTT publisher stays running throughout.

**Response times.** Per-hop latency, as the median, p95 and maximum of recent
commands (up to 60), from the event feed's gateway timestamps:

- *Lutron → hub accepted*: `requested` to `applied`. On direct Zigbee,
  *Lutron → sent to lamps*: `requested` or `native-requested` to
  `ketra-dispatch` (the frame handed to the Zigbee node);
- *Lutron → lamp reading*: to the zone's first `observed` reading (or
  `correction`) within 15 s on N4. On direct Zigbee, to `applied`, which there
  means every lamp in the zone read the commanded level back (else the first
  reading within 30 s);
- *Round trip back to Lutron*: `requested` to `report-sent`.

Only measurements with data are shown. When nothing can be timed, the card says
why from what the feed holds (no events, no command from Lutron, every command
held, or commands with no later step). On direct Zigbee the N4-only figures
below are left out and a **Direct Zigbee delivery** figure shows the gateway's
routing counters (`direct_routing.applied`, `sends`, `observed`, `unrouted`).

The gateway's own timers add *Hub API response* (`acceptance_last_ms`, with
`acceptance_p95_ms` and `acceptance_max_ms` over its last 64 writes, and a
sparkline of the writes seen while the dashboard is open), *Gateway queue →
hub* (`last_command_ms`, `max_command_ms`) and the share of hub writes accepted
first time (`puts_ok` against `puts_failed`). Each figure is green, orange or
red against a stated threshold (for example under 500 ms / over 2 s for hub
acceptance). A waterfall shows the last ten commands hop by hop, with failed,
held and replaced commands marked. Thread transit into the endpoint is not
included: the endpoint stamps events with its own clock.

**Components** (Health tab, formerly Diagnostics). Counters are grouped into five sections in the order a command
travels: Thread & endpoint, Endpoint ↔ gateway link (UART), Gateway (network,
configuration, memory, sockets, stacks, restart cause), Lighting output (N4
delivery and WebSocket, direct Zigbee routing and output, optional Zigbee UART monitor)
and Home Assistant. Every flagged value is listed at the top with its section,
each section's header says how many values to check, and a section with
something flagged opens itself unless you closed it. A missing physical hold is
flagged only when one is configured.

## Activity (0.5.2)

Gateway availability/configuration events have readable labels. Endpoint
disconnects and configuration mismatches appear under **Problems only**;
recovery events are healthy. Updated gateway firmware emits these only when
state changes, while periodic heartbeats continue updating the health display.
Older gateways can still emit an activity row for each heartbeat.

The Activity tab shows one row per lighting command: what was asked, where it
got to (from Lutron → to hub → lights → to Lutron) and how it ended. Select a
row to see each step. Every step names who sent it and who received it
(Lutron → Bridge, Bridge → Ketra hub, Ketra hub → Bridge, Bridge → Lutron; the
last updates the processor's record of the lamp, not the zone level Lutron shows) and
shows only the level that step carried; its grey line holds the event number,
the technical path (Thread, UART, N4), gateway uptime and the raw `requested`
and `confirmed` fields alongside the typed report metadata. Commands are grouped
by zone and `command_seq` on schema-2 gateways (`seq` on older gateways);
otherwise each `requested` event starts a new command for its zone. Report
counters are independent and never used to correlate commands. Query replies
and other explicitly uncorrelated reports cannot complete a lighting command.
Each report names its reason and shows its reported brightness, report counter,
and endpoint uptime in the expanded details. A command ends when it is reported, dropped, undeliverable or
replaced. Reports after that are not part of it and are listed as a zone's
status updates, merged into one row until the next command. Repeated identical
N4 readings collapse into one row, and **Problems only** hides healthy rows.

The gateway has no wall clock, so the collector records the boot time
(host clock minus `gateway_uptime_ms`) and stamps each event with `wall_ms`
when it first sees it. The archive keeps `wall_ms`, and `/api/events` returns
the boot time as `boot_epoch_ms`. Times are shown in Home Assistant's time zone,
or in Pacific time (`America/Los_Angeles`) when that is unavailable.

Levels are `level_x100` (0–10000, so 5000 is 50 %). `-1` means not known yet
and is left out. Any other value is shown exactly as received with a `?` marker.

## Natural Show sensors (0.6.0)

With an MQTT broker app (such as Mosquitto) running, the app publishes six
sensors for every bridged zone (a mapped zone with a Lutron zone ID and a
serial number) through MQTT discovery. Each zone is one device, **CCX Bridge
<zone name>**:

| Sensor | Source |
|---|---|
| Active show | Show ID the endpoint has selected, or `not_selected` |
| Show target color temperature / brightness | That show evaluated now, with the endpoint's integer interpolation, in the gateway's show time zone |
| Requested color temperature / brightness | The latest command the bridge sent to N4 |
| Confirmed brightness | N4 readback |

N4 confirms brightness only. No confirmed color temperature exists, so
**Requested color temperature** is what the bridge actually sent for each show
tick. A lamp that follows its show has a requested color temperature equal to
the target, apart from the endpoint's five-second sampling and its pause while
an N4 command is in flight. A brightness override replaces the target
brightness, while the show's color temperature keeps running. A lamp that is
off sends no color, so its requested color temperature is unknown.

The Active show sensor's attributes add the selection, installed shows,
brightness override, target and requested vibrancy, requested XY, command
sequence, confirmation source and the time zone used. The gateway show time zone is read by the collector, so target values follow
its setting even when Home Assistant is configured differently. Older gateways
that do not expose a time zone use Home Assistant's time zone as before.

The selection comes from the zone's programming snapshot. While the sensors are
connected to MQTT, the collector reads one zone's snapshot per 30-second slot,
and each zone at most every two minutes, with a 20-second limit. A busy gateway
defers the read without affecting monitoring. The dashboard reuses these
snapshots. Show values become unknown when a snapshot is more than ten minutes
old. All sensors become unavailable when the gateway snapshot is more than two
minutes old or the app stops (MQTT last will). Messages are retained, and state
is published only when it changes. A zone removed from the mapping has its
sensors removed.

The same setting publishes health sensors, so Home Assistant keeps a history
of each link and board: uptime, last reset, lowest free heap and link error
counts for the gateway, the CCX endpoint, the CCX sniffer, the Zigbee node and
the CCA node, the endpoint's Thread role, safety phase and faults, and the CCA
node's restarts and radio presence. They are diagnostic sensors on the devices
**CCX Bridge Gateway**, **CCX Bridge CCX endpoint**, **CCX Bridge CCX sniffer**,
**CCX Bridge Zigbee node** and **CCX Bridge CCA node**. A sensor appears the
first time the gateway reports its value. The Zigbee restart sensor also appears
when an older gateway reports its reset diagnostic. A reading the gateway stops
reporting becomes unknown. The Zigbee node's **Restarts seen by the gateway** counts boot
changes observed since the gateway started, including ordinary node restarts.
Resets requested by the gateway are a separate diagnostic. Older gateways
without `zigbee_link.restart_count` report it as unknown. The CCX sniffer's
**UART frames received** counts frames on its link to the gateway.
Health values are sent at most once a minute to `ccx_bridge/health/state`.

Turn this off with `show_sensors: false`. The app reads broker settings from
the Supervisor (`services: mqtt:want`) and still has no third-party Python
dependencies.

To flag a lamp that has drifted from its show, create a Template binary sensor
helper (Settings → Devices & services → Helpers → Template), for example:

```jinja
{% set show = states('sensor.ccx_bridge_office_active_show') %}
{% set target = states('sensor.ccx_bridge_office_show_target_color_temperature') | float(none) %}
{% set sent = states('sensor.ccx_bridge_office_requested_color_temperature') | float(none) %}
{{ show not in ['not_selected', 'unknown', 'unavailable'] and target is not none
   and sent is not none and (sent - target) | abs > 25 }}
```

Check your entity IDs; they follow the gateway's zone names.


## Gateway show time zone (0.6.1)

Setup displays the gateway's current show time zone and Home Assistant's when
they differ. Choose a supported zone and select **Apply time zone** to update
the gateway without a reboot or maintenance. The confirmation warns that show
timing and show-driven lighting can change within seconds. Zone mappings and
endpoint programming are not changed. Older gateways show that the setting is
unavailable. The collector reads the gateway setting every 30 seconds and the
show sensors and programming chart use it, including daylight-saving changes.
If a gateway reports an unrecognized legacy POSIX rule, target values remain
unknown instead of silently using a different time zone.


## Direct Zigbee output and the Zigbee member link (0.9.0)

The gateway firmware is gaining a direct Zigbee output, so it can drive the
Ketra lamps itself instead of writing to the N4 hub over WSS/TLS. The app reads
what the gateway reports in `/api/status` and never decides on its own that
the direct output is usable.

**Lighting output.** `output_backend` is `n4` or `direct_zigbee`. Gateways
that omit it write to N4, as before. With `direct_zigbee`, the output is in use
only when `direct_zigbee.output_admitted` is `true`. Current firmware keeps it
closed (`reason: production_contract_unavailable`): the gateway records each
Lutron command, holds the newest one per zone in its mailbox and sends nothing.
While output is held:

- the Overview headline reads "Lighting output held: direct Zigbee output is
  not admitted", the **Lighting output** tile shows **Held**, and the topology's
  output node is labelled **Zigbee output · held · not admitted**;
- each lamp card's middle column is **Bridge holding** with "Not sent", its
  verdict is the held output, and the Lamp column shows no reading. The
  gateway does not forward N4 observations as Zigbee readings, so the app
  never compares the lamp against old N4 values;
- the Activity tab shows the gateway's `ketra-held` step as
  "Held · direct Zigbee output not admitted". It groups with the command's
  `requested` step, appears under **Problems only**, and is not turned into
  "No progress" after two minutes;
- **Health → Components → Lighting output → Direct Zigbee output (reported)** lists admission and its
  reason, the deployment, security-continuity, authenticated-readback and
  endpoint-cache-epoch readiness flags, and the receive-only diagnostic UART
  counters (HELLOs, frames, CRC errors). The HELLO role is shown as an
  unverified claim.

An unrecognised `output_backend` is shown as unknown and never as healthy.

**Optional Zigbee UART monitor.** A gateway built with the optional read-only
UART2 monitor for a separate Zigbee member C6 reports `zigbee_uart`. Direct
Zigbee output can be active while the monitor is disabled. When `enabled`
is `true`, the Overview adds an **Optional Zigbee UART monitor** tile
(**Responding** when the link is `online` and `bidirectional`) and Health adds
the monitor's request, response, timeout and error counters and the
member's claims: device, board, base MAC, IEEE address, build digest, boot ID,
role, state and radio. These are unauthenticated serial claims; the gateway
reports `identity_authenticated` and `rf_membership_verified` as `false`, and
the app labels them that way. A responding link does not show that the member
is on the Ketra network or that lamps are reachable. A silent link is listed as
a warning on the Overview.

**`/api/zones`** adds `output` (`backend`, `admitted`, `reason`), and each zone
adds `output`. With a held output a zone carries an `output` check, its `sent`
record has `held: true`, and `lamp` is `null`.

**MQTT.** With show sensors enabled, a **CCX Bridge Gateway** device adds two
diagnostic sensors:

| Sensor | States |
|---|---|
| Lighting output | `n4`, `n4_fallback`, `direct_zigbee_held`, `direct_zigbee` |
| Optional Zigbee UART monitor | `online`, `offline`, `not_enabled`, `unknown` (gateway does not report the link) |

Their attributes hold admission, its reason, the direct Zigbee readiness flags
and a subset of the member's claims and counters (no addresses). Each zone's
Active show sensor adds `output_backend` and `output_held`. While output is
held, a zone's **Requested** sensors show what Lutron asked the bridge for,
which was not sent. To be told when lighting output is held, trigger an
automation on **Lighting output** changing to `direct_zigbee_held`.


## Direct Zigbee routing and N4 fallback (0.10.0)

Gateways built for direct Zigbee routing report two more objects in
`/api/status`: `backend` (`mode` n4, direct or hybrid; the owning `phase`;
`switches`) and `direct_routing` (session readiness and its reason, node,
lease and lamp-table state, lamp counts and the reserved frame-counter range).
A **hybrid** gateway prefers direct Zigbee and falls back to N4 by itself.
While N4 carries output for it, the Lighting output tile reads **N4 fallback**
and the Overview names the direct path's reason; with direct Zigbee in
control the tile reads **Direct Zigbee**. Health shows the details under
**Lighting output → Direct Zigbee routing**.

**Ketra lamps** (Setup) edits the gateway's lamp inventory: for each Lutron
zone, its Ketra group (pan and logical address, or none for per-lamp sends
only) and its lamps (16-hex `eui_wire` and Ketra logical address), plus the
gateway's own Ketra address as `source`. Each lamp shows its live state from
the gateway: on/off and level, whether its Zigbee address is resolved, and
whether it is uncertain (being read back after an unconfirmed send),
unreachable, or was changed outside the bridge. **Import a lab inventory**
converts a `ketra-lab-inventory-v1` file, matching its zone names to the
mapping; unmatched zones are listed. **Apply lamps** needs maintenance mode
and sends the current generation and hash, so a concurrent edit is refused.
Gateways without the inventory show the card as not supported.

The MQTT **Lighting output** sensor reports `n4_fallback` while a hybrid
gateway is on N4, so an automation can notify you when direct Zigbee drops
out.

## Zigbee node session and firmware (0.11.0)

Gateways that host the Zigbee node's session (it is powered from the gateway
and has no USB in service) re-arm it after every restart. **Zigbee node** in
Setup shows its state. After the one supervised USB install and first join,
enter maintenance and press **Enroll node** while the node has just started;
the gateway then keeps its own journal of the node's record. If the Overview
reports a **record mismatch**, the node is held: find out why (for example a
restored or replaced board) before enrolling again. **Update node firmware**
sends a signed node image through the gateway; direct lighting pauses while it
transfers (a hybrid gateway uses N4), and the node rolls back unless the
gateway resumes the new image.

## CCA controls and end-device firmware (0.19.0)

The CCA tab reads the gateway's command catalogue, so its guided controls match
the installed firmware. Save the separate CCA C6's MAC, named targets and
presets in Settings within that tab. The advanced console accepts the same
native JSON commands, including OTA commands. Raw commands accept a complete
pre-CRC frame; the TDMA scheduler sets its sequence byte on transmission.

Activity shows received frames, local transmit attempts and correlated command
stages. Received and transmitted frames are shown one row per event, in plain
language: copies of a frame fold into the sender's latest row, counted as sent
by the device or repeated by the processor, and a short acknowledgement joins
the command before it. Names come from the CCA targets, then Home Assistant's
Lutron data. `sequence_finished` means the local sequence ended; it does not confirm
that a Lutron device received or applied it. Gaps remain visible when a bounded
history overflows or a connection restarts. The existing CCX SSE connection
carries CCA events too; opening this tab does not create another gateway feed.

When the CCA firmware advertises shade feedback, the command catalogue also
offers `shade_level`, `feedback_map`, `feedback_remove` and `feedback_list`.
Mappings are stored on the CCA node, not in the add-on's targets or presets:
`device_id` is the motor serial, `target_id` is the shade group, and `subnet`
and `link_index` identify the RF link and motor ACK source. Only component 3 is
supported and it is the default. Listing mappings produces
`cca.feedback_mapping` activity records. For a
shade move, local sequence completion and feedback are separate results;
`cca.feedback` reports per-motor activity and an overall result with serial 0.
`quantized_target` is the ACK byte shifted left eight bits, not a measured
position. The overall final count is sent feedback reports / expected motors. Feedback
transmission does not confirm RA3 state or measure shade position. Qualifying
mapped absolute-level raw commands use the same automatic feedback path.

The verified Office example uses RF subnet 44530, group 16639 and two motors.
In the guided controls or advanced JSON, send each mapping object separately
and use `feedback_list` to inspect the stored mappings:

```json
{"cmd":"feedback_map","device_id":72740540,"target_id":16639,"subnet":44530,"link_index":32}
{"cmd":"feedback_map","device_id":141956735,"target_id":16639,"subnet":44530,"link_index":10}
{"cmd":"feedback_list"}
```

An absolute move can then be sent as follows; this example sends an RF command
and sets Office to 50%:

```json
{"cmd":"shade_level","target_id":16639,"subnet":44530,"level_pct":50}
```

`fade_qs` is optional and is measured in quarter seconds. `raw_repeat` defaults
to six. Existing CCA commands and CCX dimmers retain their existing behavior.

For end-device firmware, explicitly select LDF or extracted body format. LDF
removes the first 128 bytes; the remaining body must be 1–112640 bytes. Select
**Stage** to replace the C6's staged bytes, or **Resume** to compare the staged
prefix SHA-256 before continuing. After staging, choose the destination and
subnet and explicitly start transmission. Staging continues after closing the
browser; app restart requires another explicit action. The app keeps one upload
file and its CCA settings under `/data`. This flow updates Lutron end devices;
the separate passive B1 firmware card updates B1.

## CCA node firmware (0.20.0)

The **CCA node firmware** card updates the dedicated CCA C6 itself. It requires
compatible gateway firmware and a one-time MAC-verified USB bootstrap of that C6
before updates can run over I²C. Save the CCA board's MAC, as verified at the
USB bootstrap, as the expected CCA MAC in the CCA tab; the node update is
offered only when the gateway reports that same MAC. Older firmware remains
usable and shows the node updater as unavailable. The OTA and rollback path is
prepared but has not yet been qualified on physical hardware.

Choose a signed CCA node `.bin` image, 8,192–1,048,576 bytes in 4,096-byte
blocks, then select **Update CCA node firmware** once. The gateway stages the
image; the node verifies it, activates it and reports confirmation or rollback.
The card displays transfer progress, boot, slot, running and candidate ELF
hashes, and any failure reason. CCA radio and controls pause during the update;
CCX and the existing shared event feed continue. This card is separate from the
Lutron end-device RF firmware workflow above.

If the response is lost, wait for fresh status and reconcile the reported
phase and image before any manual retry. Refreshing or reopening the app only
reads status and never resends an image. Use USB recovery if the updater cannot
return.

### Local programming tab

**Local** shows what runs on the gateway and CCA node without the app. Each
CCX local rule is a When → Then card: the event kind, the source keypad (named
from Home Assistant's Lutron data by serial) or zone, and the zone it sets or
the Natural Show it selects. Disabled rules are dimmed, and a rule with a blank
match is marked because it matches every event. Edit rules in Setup. The CCA
node's shade feedback mappings appear by shade group with their motors;
**List mappings** sends `feedback_list`, which reads the node and transmits
nothing over RF.

### Shade and dimmer targets

A target whose `target_id` is a Lutron shade zone is drawn as a shade (the
fabric covers the window from the top; 100 is open), with Open, Close and Send
level. It sends `shade_level` with the target's `subnet` and `target_id`, and
lists the feedback motors from the latest `feedback_list` for that group. A
target set to **Light (dimmer)** is drawn as a bulb and sends `bridge_level`
with the target's addresses. Choose either under **Device** when it is not
detected. Each control sends one command; it does not read the device's level.

### Pico targets

A target whose device ID is a Pico's serial is drawn as that Pico. The layout
comes from Home Assistant's Lutron Caséta/RA3 diagnostics (`model`, such as
`PJ2-4B-XXX-L31`, or `type`, such as `Pico4Button`). When no Lutron Pico has
that serial, or Lutron data is unavailable, choose the layout under **Device**
on the target; that choice is saved as `layout` (`pj2-2b`, `pj2-2brl`,
`pj2-3b`, `pj2-3brl`, `pj2-4b` or `none`). **Add a Pico from Lutron** creates a
target from a Pico the processor knows about.

Select a button to see its programming: the preset it runs (saved as
`buttons`, a map from `on`, `off`, `fav`, `raise`, `lower` or `1`–`4` to a
preset ID), what the command sends and its JSON. **Send now** sends that
preset once. This programming lives in the add-on: it does not change what a
physical press of the Pico does in the Lutron system.

### Packet activity (0.22.1)

CCA activity uses the shared protocol decoder to show packet names, serials,
decoded fields and remaining undecoded bytes. Configured target names appear
when their device ID matches the packet source. The filter searches decoded
values as well as raw events. CRC-verified format 0x0E occupancy sensor frames read as occupied or vacant and
set a Home Assistant occupancy binary sensor per sensor (MQTT discovery, on the
CCX Bridge CCA device); the Occupancy sensors card lists them. Other sensor
formats and flags with unconfirmed meanings stay as hex values. The original event
and CRC status remain visible, and downloads retain the original events.
No gateway or C6 firmware update is required.

The checked-in browser decoder is generated from `lutron-protocols` with
`node scripts/build-cca-decoder.mjs /path/to/lutron-protocols` from the app
repository. It needs that checkout's Node dependencies only when regenerating;
the installed app uses the bundled asset without a build step.

With the MQTT broker service available, send nonretained QoS 0 requests to
`ccx_bridge/cca/command`:

```json
{"id":"desk-1","command":{"cmd":"bridge_level","device_id":123,"target_id":456,"level_pct":50,"fade_qs":0}}
```

A saved preset can be invoked with
`{"id":"desk-2","preset_id":"evening"}`. Results appear on
`ccx_bridge/cca/results` with the caller ID and gateway request ID; local stages
and packets appear on `ccx_bridge/cca/events`, including shade feedback and
mapping records when supported. IDs are suppressed in a bounded
process-local cache; retained requests are ignored and commands are not retried.
State and availability are retained under the same prefix, and Home Assistant
discovers one diagnostic device. Broker outages do not block dashboard controls.

`ccx_bridge/cca/presence/set` accepts
`{"serial":123,"state":"occupied"}` (also `vacant` or `unavailable`). This
updates the presence model only. Native LRF2 occupancy encoding/enrollment is
unavailable and sends no occupancy RF packets.

## App fallback through N4 (0.26.0)

The gateway normally owns the whole lamp path. While it is unreachable, the app
can drive the bridged Ketra lamps itself through the Ketra N4 hub's local API,
and hand control back when the gateway returns. This is for outages and
hardware work on the gateway; it is not a second, parallel output.

```yaml
n4_fallback: auto            # auto | off | force
n4_host: 192.168.1.50
n4_password: "KETRA_ACCESS_TOKEN"
n4_verify_tls: true
n4_seed_zones:
  - zone_id: 30861
    name: Office lamp
    n4_group: office
    warm_dim_curve: 3
```

Without `n4_host` and `n4_password` the feature is unconfigured and never acts.
The password is the Ketra access token the hub accepts over HTTP Basic; it stays
in `/data/options.json` and is never logged or shown. Fallback writes go to the
N4 hub only. Nothing is sent to the gateway, the endpoint or the CCX network.

**Who drives the lamps.** In `auto` the app takes over only when all of these hold:

- no gateway request has been answered for 120 seconds (300 seconds for the
  30 minutes after a hand-back, so a flapping gateway doesn't pass control back and forth);
- a gateway request failed without any HTTP answer in the last 90 seconds;
- maintenance was not active in the gateway's last status, including the status
  saved before an app restart;
- at least one zone mapping is cached or seeded.

Any HTTP answer from the gateway, whatever its status, counts as the gateway
being there: a 401, 403 or 5xx never causes a takeover, and while the app is
driving, the first answer releases control at once. Releasing drops every queued
write. A write already on the wire at that instant may still complete; nothing is
sent after it. `force` drives the lamps whatever the gateway does; use it only
while the gateway is powered off. Every takeover and hand-back is logged with its reason.

If the gateway is running but the Home Assistant host cannot reach it, both
would write to the hub. Set `n4_fallback: off` if that can happen on your network.

**Zones.** The app saves the gateway's last `/api/config` zone mapping, each
zone's programming snapshot, the show time zone and the maintenance flag in
`/data/n4-fallback.json`. `n4_seed_zones` supplies zones the gateway has not
reported yet, for a first start with the gateway already down; a seed row is
ignored once the gateway has reported that zone. `warm_dim_curve` uses the
gateway's numbers: 0 default, 1 halogen, 2 Finiré 2700, 3 Finiré 3000,
4 generic daylight, 254 none. Each zone is matched to its Lutron light by zone
ID, then serial, then name.

**Input.** Lutron keeps reporting a bridged zone's commanded level and colour
while the bridge is down. The app subscribes to `state_changed` on Home
Assistant's websocket through the Supervisor, reconnects with backoff, and reads
the mapped lights every 5 seconds while the websocket is down. On takeover and
on every reconnect it brings every mapped zone to Lutron's current state.
An event received during a state read takes precedence over that read. While
enabled zones are unmatched, the app retries discovery every minute even when
the websocket stays connected. It synchronises newly matched lights only.

**Output.** One `PUT /Groups/{group}/State` per change, in the gateway's body shape:

| Lutron reports | Sent to the N4 group |
|---|---|
| off | `PowerOn: false` |
| on, colour mode `color_temp` | level and that colour temperature |
| on, colour mode `hs` | level and Lutron's `xy_color` as chromaticity, so a saturated colour stays saturated |
| on, colour mode `white` | level and Lutron's warm-dim evaluation of the zone's curve |
| on, level only | level and the zone's warm-dim curve; brightness only for curve 254 |
| unavailable or unknown | nothing; the lamp is left alone |

The warm-dim arithmetic is a port of the gateway firmware's and is tested
against values from it. Each N4 group holds one pending state, so the newest
command wins and a burst collapses to its last value. Writes to one group are at
least 1.5 seconds apart (Ketra's documented limit) and any two writes 250 ms
apart. A failed write retries after 1, 2, 4 … 30 seconds; a rejected token
retries after 5 minutes.

**Natural Show.** Home Assistant does not show a show being selected, so the
app goes by the cached programming. A zone whose cached programming had a show
selected, and whose Lutron state is at one of that show's keyframes, follows the
show: the app evaluates it as the endpoint does and re-applies it every 30
seconds. Lutron stepping to the next keyframe keeps the show. A brightness-only
change overrides the show's level while its colour keeps running. A colour
temperature, colour, warm-dim or off command ends the show. A show selected
again while the gateway is down is not detected. Zones known only from the seed
have no cached programming and never follow a show.

**Where it shows.** Home lists "App fallback: driving N4 since …" under Needs
attention. Devices has an **App fallback** card with the hub's reachability, who
is driving the lamps and the last write. Each room card, and `/api/zones`, says
when the app, not the gateway, is driving that lamp. `GET /api/n4` returns the
full state. With show sensors enabled, MQTT discovery adds the binary sensor
**CCX Bridge N4 fallback active** (`binary_sensor.ccx_bridge_n4_fallback_active`)
with the reason and start time as attributes. It refreshes every minute and
turns unavailable three minutes after the app stops.

This is separate from the gateway's own **N4 fallback** from direct Zigbee,
described above, which the gateway decides for itself.

## Bridged occupancy sensors (0.25.0)

A Home Assistant binary sensor can stand in for a Lutron Radio Powr Savr occupancy
sensor. Add one entry per sensor to the add-on's `occupancy_bridges` option:

```yaml
occupancy_bridges:
  - name: Hall motion
    entity_id: binary_sensor.hall_motion_occupancy
    serial: 0A1B2C3D          # the sensor serial activated on the Lutron processor
    on_unavailable: hold      # or vacant, applied after 10 minutes unavailable
    mqtt_topic: zigbee2mqtt/Hall motion   # optional: act on the sensor's own message at once
```

The serial must already be activated on the processor as an occupancy sensor; the app
does not activate it. When the entity turns on or off, the CCA radio sends that sensor's
occupied or vacant report (12 copies). The current state is repeated every 15 minutes.
Changes are limited to one every 2 seconds per sensor. The entity is read once a second
through the Home Assistant API, so a change is sent up to a second after it happens.
The CCA expected MAC must be set, as for any other CCA command. Up to 16 entries.
