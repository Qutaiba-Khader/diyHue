# diyHue local changes on the Pi (192.168.1.172) — inventory 2026-12-12

Base: upstream master 64d7cb3 (merged 2026-12-18 as e1c2638, on the Pi since 2026-12-18 00:12; before: 361d7a1). Fork: https://github.com/Qutaiba-Khader/diyHue (public, clone in `repo/`, remote `upstream`).
Backup: `backup-20261212/diyhue-pi-20261212_154726.tar.gz` (code + libs + hue-strips + units), `all-local-changes.diff` (all code changes vs 361d7a1).

## Useful to everyone (PR candidates)
| # | File | Change | Why |
|---|---|---|---|
| G1 | flaskUI/core/views.py | `os.closerange(3, …)` before `os.execl` in restart() and remove_cert() | Issue #1193: after an update or a web "Restart", ports 80/443 stay bound and dead | **Upstream since fcc52ce (#1203): the same line is theirs now, no local patch left here (2026-12-18).**
| G2 | HueEmulator3.py | TLS handshake per connection thread (`_LazyHandshakeContext`) | One client that stalls mid-handshake blocks port 443 for everyone |
| G3 | HueObjects/Light.py | v2 view accepts `state.gradient` stored as a plain list | A stream leaves a list there; GET /clip/v2/resource/light crashes, newer code drops the light as "corrupt". Real fix belongs where the stream writes it + in the loader |
| G4 | services/entertainment.py | native lights: UDP port from `ip:port` (was always 2100) | Several native devices on one host; matches feature request #850 |
| G5 | lights/protocols/hue.py + entertainment.py | HTTPS to a real Hue bridge | Hue Bridge Pro answers only HTTPS. Upstream-ready version needs http fallback / option, not blanket `verify=False` |
| G7 | services/eventStreamer.py | keepalive from config `eventstream_keepalive` (1-60 s, default 15 = stock); 4 keeps the Hue Sync desktop app connected (likely #1084). Live 2026-12-12 16:00, off by default |
| G8 | services/entertainment.py | forwarding to a real bridge per channel: each segment of a gradient light gets the colour the box sampled at that segment (was one colour per light). Needs the mirrored light's real gradient modelid (light 4 set to LCX002 in config). Live 2026-12-12 16:08 |
| G9 | services/entertainment.py | forwarding to a real bridge keeps the client's 16-bit colour (v1 and v2 packets), was cut to 8 bits (`c >> 8`) then doubled; the hue-strips 8-bit adjust path is used only when it is on. Live 2026-12-12 20:02 |
| G6 | services/entertainment.py | Forward to a real bridge with Entertainment API v2 (area id, application-id as PSK identity) | Pro and new firmware; v1 forwarding gives one colour per light |

## Ours only
| # | File | Change |
|---|---|---|
| O1 | HueObjects/EntertainmentConfiguration.py | channel positions for lights with `type: hue-strips` (our two strips) |
| O2 | services/entertainment.py | `_BoxColours`: colour adjust read from the hue-strips page (:8098), imports /opt/hue-strips |
| O3 | services/entertainment.py | inverse-distance blend of forwarded colours per Pro channel (our design choice inside G6) |
| O5 | /opt/hue-strips (page + server) | "Bridge" card: switch "Keep the Hue Sync PC app connected" → PUT diyHue config 4/15 + /save |
| O6 | services/entertainment.py + /opt/hue-strips | our hue-strips lights get the client's 16-bit colour (UDP 'H16' packet); hue-strips sends DDP 0x0C (16-bit) to a board whose /status says leds16, else 8-bit as before. Live 2026-12-12 20:26 |
| O4 | services/updateManager.py | `githubInstall()` blocked |

## Leftovers to clean
| # | File | Change |
|---|---|---|
| L1 | services/entertainment.py | DONE 2026-12-12 16:08 (removed): openssl s_server `-msg -state` + every stderr line logged at INFO (debug from the DTLS hunt; noisy) |
| L2 | services/entertainment.py | `-no_ticket` on s_server — check whether it is still needed before keeping |

## Planned but never reached the Pi
~~eventStreamer.py keepalive~~ now G7. mdns.py (Philips-style name "Hue Bridge - XXXXXX", port 443) and eventStreamer.py (keepalive 4 s) were patched only in the old Docker copy on proxmox2.

## Review 2026-12-12 23:01 (signal walk; backups `*.bak_fable_20261212_230132`; harness `scratchpad/fable-pi/harness/`)
| # | File | Change | Why |
|---|---|---|---|
| R1 | services/entertainment.py | `_BoxColours.refresh`: GET /box runs in its own thread (`_fetch`); the frame loop only reads the last answer | It was an HTTP request inside the frame loop once a second (measured: frame-path stalls of 38-175 ms each minute; up to 1 s with a slow hue-strips) |
| R2 | services/entertainment.py | `HueConnection`: reconnect to the real bridge in a thread, at most every 5 s (`_reconnect`, `_busy`, `_stop`); the first PUT in `connect()` guarded | A lost session reconnected inside the frame loop on every frame (1-2 s wait each); an unreachable bridge raised out of `send()` and ended the Sync Box stream |
| R3 | services/entertainment.py | `finish_entertainment`: a replaced stream's old relay gets `kill()`; `_stop` set at the stream's end | The old `openssl s_client` (-quiet ignores EOF) was never killed when a new stream had replaced the worker's |
| R4 | services/entertainment.py + /opt/hue-strips/hue_strips.py | a TV spec that gives NaN/inf: colours go out as sent (`apply_f`, `Box.apply`), the spec is refused in `tv_spec_loop`; `udp_loop` catches any frame error | NaN raised in `send()` (stream ended) and in `Strip.push` (the strip's receive thread died for good) |
| R5 | /opt/hue-strips/hue_strips.py | `tv_spec_loop` takes a new spec by content, not only by its version number | The TV app's version starts again after its restart (live: version 3): the same number with another spec (HDR now) was never taken |
| R6 | /opt/hue-strips/hue_strips.py | `leds16_loop`: asks every 3 s until each board answered once, then every 30 s | Pi started before the network: 16-bit boards got 8-bit frames for the first 30-60 s |
| R7 | /opt/hue-strips/hue_strips.py | `diyhue_keepalive()` kept for 5 s (reset by the page's switch) | Every GET /box made a request back into diyHue and a log line: 204 a minute while streaming, now 12 |

## Flow fixes 2026-12-13 01:53 (backups on the Pi `*.bak_flowfix_20261213_015255`; tests `tests/test_hue_forward_resilience.py`, `tests/test_hue_strips_tv_spec.py`)
| # | File | Change | Why |
|---|---|---|---|
| F1 | services/entertainment.py | Mirrored Philips lights (protocol hue) never go to the REST path while streaming. Real bridge refuses DTLS at the start: the lights stay with the relay, `HueConnection.send` reconnects in its thread every 5 s. Real bridge unreadable at the start (no plan): `_LateHueForward` reads it again in its own thread (every 5 s, every 30 s after a minute; channels of the running stream are not changed) and hands the relay over | The lights fell to `updateNonUdpLight`: blocking REST requests (3 s timeout, https then http) inside the frame loop, our strips stuttered for the whole stream, and nothing reconnected |
| F2 | /opt/hue-strips/hue_strips.py | `tv_spec_poll` keeps the time of the TV app's last good answer; `tv_spec()` gives no spec and no type 6 s after it (`TV_SPEC_HOLD_S`). /box has `tvAnswering`; the page shows "TV app not answering" | A TV app that stopped answering left its last spec in use for good (old HDR decode on SDR) and the page said "playing now" |
| F3 | /opt/hue-strips/page.html + hue_strips.py | "Picture level" tile marked "✖ Not used" (red); the unreachable old formula block after `return out` in `Box.apply` removed | The tile stayed at 100 %: nothing updates it |
| F4 | /opt/hue-strips/hue_strips.py + page.html | Dolby Vision tile "✖ Not used — this TV has no Dolby Vision" (disabled). A type the Pi does not know (or HDR without a type) is "unknown" (`tvtype`), the deciding tile is in `tvgate`: HDR10 tile in the formula's HDR mode, else SDR | Unknown type + HDR mode was shown as HDR10 as if read |
| F5 | services/entertainment.py + /opt/hue-strips/hue_strips.py | `_BoxColours.take`: the last spec is kept only while hue-strips answers with no spec, no type and `uptimeS` under 10 s (new field in /box = hue-strips just restarted). Any other answer without a spec (tile off, or hue-strips dropped a quiet TV app after 6 s) is off at once | A hue-strips restart during a stream flashed the Philips lights to the raw colours for ~3 s. (First version, 01:53, kept it 10 s after any loss: 16 s with F2; corrected 02:18) |
| F6 | services/entertainment.py | `_BoxColours.apply` (no caller) and `from hue_strips import adjust_point` removed; only /opt/hue-strips stays on the path, for tv_colour | Importing hue_strips opened two UDP sockets inside diyHue for a dead method. `philips`, `followBox`, `active`, `pull_from_tv_once` left as they are |
| F7 | services/entertainment.py | `_HueRestWorker` (02:18): a mirrored light that is not in the real bridge's entertainment area is sent over REST from its own thread: one pending value per light (newest wins), at most one request per light every 0.22 s, timeouts 0.5/1 s, unchanged values skipped, 5 s pause for a bridge that does not answer. Not used while the real bridge is still being looked for (F1) | F1 as first deployed dropped such a light's colours: dark for the whole stream. Backups `*.bak_flowfix_20261213_021457` |
| F8 | services/entertainment.py | `_HueRestWorker` (02:37): `stop()` sets the flag, clears what waits and joins the thread (at most 2 s) before the after-stream preference is applied; the flag is checked again right before each request; a waiting value is taken and removed in one step under a lock | A request on its way landed after the preference "off" and turned the light on again in the stream colour; a newer value written between reading and removing was lost |
| F9 | /opt/hue-strips/hue_strips.py | `spec_key`: two answers of the TV app are the same spec when the version and the content without volatile fields (`tvPictureAgeMs`, any age / time field) are equal. /box has `tvspecTaken` (different specs since the start) | The TV app added `tvPictureAgeMs`, which moves on every poll; the whole answer was compared, so every 2 s was a "new spec" (three test runs of tv_colour each). diyHue only stores the spec from /box, it re-processes nothing. Backups `*.bak_flowfix_20261213_023703` |

## Picture level, white and area brightness, 2026-12-13 20:31 (tests `tests/test_area_light_brightness.py`)
| # | File | Change | Why |
|---|---|---|---|
| P1 | /opt/hue-strips/tv_colour.py, hue_strips.py, page.html | Per type: `lift` (faint colours raised), `apl` (the lift follows the TV's own picture level, 5 readings a second, glides 0.65 s), `white` (strong white comes down to this %, colours untouched). Page rows "White brightness" and "Follow the TV picture" | The box sends Xbox HDR far too dark and HDR10+ white at full beside dim colours |
| P2 | services/entertainment.py + hue_strips.py | The same on the forwarded Philips lights: hue-strips takes the box colours from /run/diyhue-lastframe.json when our strips get no stream, writes its goal to /run/hue-strips-live.json; `_BoxColours.live` glides to it (silent 3 s = the type's fixed lift). Frame file 5x a second (was 2x) | P1 acted on our strips only |
| P3 | HueObjects/EntertainmentConfiguration.py, flaskUI/v2restapi.py, services/entertainment.py, hue_strips.py | `equalization_factor` per light kept in the area (groups.yaml `equalization`), returned, changed by PUT also while streaming; sent to hue-strips in the 'H17' packet and applied to the value after the colours, gliding. Our own strips only; a mirrored light gets its factor from the real bridge | diyHue reported a fixed 1 and stored nothing |

## Old hand-set formulas deleted, 2026-12-17, on the Pi since 23:53 (backup on the Pi `/root/backups/hue-strips-20261217_235338/`; tests `tests/test_hue_strips_old_keys.py`)
| # | File | Change | Why |
|---|---|---|---|
| D1 | /opt/hue-strips/hue_strips.py | Deleted: `gamma_lut`, `hue_weight`, `adjust_point`, `SET_KEYS` and the two sets, `Box._derive` / `_live` / `dimmer`, the params `enabled`, `philips`, `fromTv`, `active`, `followBox`, `lightBri`, `minLevel`, `sdr`, `hdr` and the live scale, `pull_from_tv_once`, the Sync Box loop's followBox step, `status.live` / `status.light` | Nothing read them since 2026-12-12: the colours are the TV app's own processing (`tv_spec_now`) with each type's values. Owner 2026-12-17: unused code is deleted |
| D2 | /opt/hue-strips/hue_strips.py | `OLD_KEYS`: a PUT or a saved file that still names a deleted key is taken and the key dropped (never a 400) | A TV app older than 2026-12-17 sends `active` and `live` every few seconds; the Pi's own box-params.json holds them until its next real change |
| D3 | /opt/hue-strips/page.html | The card "Strip brightness" (marked "Not used" since 2026-12-12) and its script lines removed | Owner 2026-12-17, from his screenshot of that card |

Installed 2026-12-17 23:53 on the owner's word: the two files copied, `systemctl restart hue-strips` only (diyHue kept running, same PID). Way back: copy `hue_strips.py` and `page.html` from the backup folder, restart hue-strips.

## A priority with every frame to the boards, 2026-12-18 (NOT on the Pi yet; test `tests/test_hue_strips_frame_prio.py`)
| # | File | Change | Why |
|---|---|---|---|
| P1 | /opt/hue-strips/hue_strips.py | `ddp_header()` / `FRAME_PRIO = 10`: every DDP frame to a board (`Strip.push`, `push_gradient`) carries priority 10 in the header's 4-byte timecode (`'P'`, 10, `~10`, `'R'`; header 14 bytes, flag 0x51) | Owner's design 2026-12-18: the boards show one sender at a time and decide by this number (0 the best, 20 the last). The TV app sends 5 with its picture and 20 with the black it sends while the picture is withheld, so the Sync Box colours get the strips then. Boards on firmware before 2026-12-18 skip the timecode: the same colours as before |

## Sender, area and the Philips lights' colours on the page, 2026-12-19, on the Pi since 04:55 (backup on the Pi `/root/backups/measure-20261219_045524/`, full copy `Shared1Tb/projects/ambilight-tv/backups/pi-before-philips-measure-20261219-045048/`; test `tests/test_hue_strips_measure.py`)
| # | File | Change | Why |
|---|---|---|---|
| M1 | flaskUI/v2restapi.py, flaskUI/restful.py | the address that starts a stream is kept on the area object (`_stream_from`, not saved) | The page says who sends: Sync Box, TV app or somebody else |
| M2 | services/entertainment.py | `_raw_tap` (the box frame kept five times a second in /run/diyhue-lastframe.json) also writes `t`, `area`, `owner`, `ip`, `frames` | "Sender" and "Area" tiles, frames a second, with no new work on a frame |
| M3 | services/entertainment.py | `_measure[0]`: true while hue-strips' flag file `/run/hue-strips-measure` is there (looked at five times a second in `_raw_tap`). While true, the forward keeps each channel's colour before the TV colour settings and counts sent frames; `_fwd_tap` then writes five a second with `measure` = {area, ip, sent}. Off: as before (twice a second, no extra work) | Philips lights in / out like the strips, behind a switch |
| M4 | /opt/hue-strips/hue_strips.py | class `Measure`; GET /box has `sender`, `measure`, `philips`; PUT /box `{"measure": true/false}` (memory only, off at every start, the kept settings file is not written) | The page's data |
| M5 | /opt/hue-strips/page.html | NOW card: tiles Sender, Area, TV colour settings, Brightness. "Where the colours go": the Philips card shows in / out and the rate while measuring; switches "Measure the Philips lights" and "Show the numbers", button "Copy these numbers" | Owner 2026-12-19: compare the Philips lights with our strips |

Installed 2026-12-19 04:55 on the owner's word: five files copied, hue-strips restarted, diyHue stopped and started. Way back: copy the five files from the backup folder on the Pi, `systemctl restart hue-strips diyhue`.

## The TV app's own stream as sent (trial "the same data on every path"), 2026-12-19

Measured 2026-12-19: with the TV app as the sender the colour settings ran twice (the app's own, then the same ones
here: green 255 -> 239, blue 255 -> 228, SDR white 255 -> 128), so the Philips lights got other numbers than the
strips the app drives itself.

| # | File | Change | Why |
|---|---|---|---|
| A1 | /opt/hue-strips/hue_strips.py | param `appAsSent` (PUT /box, kept in box-params.json, default false); `app_sends()` reads the sender's address from diyHue's last frame twice a second; `tv_spec_now()` hands out no spec while the switch is on and the TV app sends | One place decides for our strips (Box.apply) and for the Philips lights (diyHue reads "tvspec" from GET /box once a second). The Sync Box's stream keeps the settings. Off = as before |
| A2 | /opt/hue-strips/page.html | switch "TV app: colours as it sends them"; the "TV colour settings" tile says "Off · as the TV app sent" while it acts | The off switch the owner asks of every automatic step |

Tests: tests/test_hue_strips_app_as_sent.py (5); test_hue_strips_old_keys.py follows the new param.

## hue-strips page: Testing section and "back to default" (2026-12-19)

- P1. The test controls (Measure the Philips lights, Show the numbers with its copy button, Record every
  box frame) sit in one section at the end of the page, "🧪 Testing", closed until tapped. A move only.
- P2. Every step row whose value is not its default (the yellow value) shows a small ↺ button: it puts that
  one value back to the default (`tv_colour.TYPE_KEYS`); on a colour row it also clears the lean. It goes
  through the same save and Undo as the − / + buttons. Test: `tests/test_hue_strips_page_reset.py`.
- P3. A section "Dim colours" for each type: "Lift dim colours" (the type's `lift`, 30-100, 3 a step so 61 and
  100 are both on the way; it had no control before), with "Follow the TV picture" and "Faint light off" moved
  there from "Whole picture". One line under them says what the lift does now: an example in numbers, or that
  the TV's level sets it while "Follow the TV picture" is on (`order` 0). No value changes by itself.
- P4. A control another setting overrides is greyed with its reason: the "Lift dim colours" row is disabled
  while "Follow the TV picture" is on (`order` 0: the TV's level sets the lift, `LiftFollow.step`), and every
  value of a type that is switched off is greyed (still editable, used once the type is on).

## hue-strips: profiles for each type, and one place for "overridden" marks (2026-12-19)

- Q1. Profiles (owner's design, board 4). A profile is a kept copy of one content type's values; each type has
  its own list (12 at most) and always at least one. The values in use stay in `colour-types.json` and change
  live as before; `colour-profiles.json` (new, beside it; `HUE_STRIPS_PROFILES_FILE`) holds the profiles and
  which one each type uses. The first start writes it with profile "1" of every type = the values in use then,
  untouched. `PUT /box {"profile": {"type", "op", "name", "to", "toType"}}`, op = use | save | revert | new |
  rename | copy | delete; `GET /box` answers `profiles` (in use, the names of the values that differ from it,
  the list) and `profilesError`. Delete never takes the last profile of a type nor the one in use, and the page
  asks first. The type's on/off switch is not part of a profile. A profiles file that cannot be read is put
  aside as `colour-profiles.json.unusable`, never written over. Start-up reading is one function, `load_saved`.
- Q2. Page: section "Profiles for <type>" under the type tiles: tap a profile = on the lights at once (asks when
  changes are not saved), "Save" / "Save here", "Back to saved", "New profile from the current values", and
  per profile Rename, Delete ("Copy to another type" removed 2026-12-19 on the owner's word: a copy only goes into the open one). The type tiles show the profile in use (`*` = not saved).
- Q3. Sweep of settings that cancel or need each other (table in `docs/flow-map/deps.md`). The page decides
  every grey mark in one function, `marks()`, and the tests run that very function with Node against the
  service for every mix. New marks: a type's values grey with the reason while the TV app is silent or while
  its own stream goes out as sent; "Keep white" closed at 6500 K; "Follows the boards" says when no board is
  read; the lift row is live again (and "Follow" says so) while the TV's level cannot be read.
- Q4. Flow map (skill `flowmap`, level quick: the code from before today is in `docs/flow-map/ledger.json`):
  `python3 tools/flow/flowmap.py check`. Needs a Python with `coverage` (here `/root/.cache/hue-strips-flow/venv`,
  set in `flowmap.json`) and Node for the page tests. Tests: `tests/test_hue_strips_profiles.py`,
  `tests/test_hue_strips_marks.py`.

## hue-strips: profiles for each entertainment area, the area switch, copy-into-here (2026-12-19)

Owner: "tie the profiles to the area"; "make the Entertainment area switchable, a short cut of the signal is fine";
"copy a profile and put it on the current signal and area: it becomes a new profile for me".

- R1. Profiles are kept for each entertainment area and content type. The area in use is the one the stream goes
  to (`area_loop`, once a second, reads the area name from diyHue's frame file); its values in use are the live
  ones (`colour-types.json`, unchanged). Two files: `colour-profiles.json` stays `{"types": the lists of the
  area in use}`, exactly what the earlier code reads and writes; `colour-profiles-areas.json` (new, beside it)
  holds `{"area": the name in use, "others": {area: {type: {active, list, work}}}}`. The earlier code never
  touches the second file, so going back to it and forward again loses no area. First start without the areas
  file: the lists go to both first areas (`HUE_STRIPS_AREAS`, default "Philips,Esp32 strips"); no live value and
  no byte of the two older files changes. A change of area writes the areas file first with a note of what is
  about to happen ("from", "next") and last without it; a start that finds the note ends the change (a power cut
  between the writes). `PUT /box` with `forArea` is refused when that is not the area in use any more (the page
  sends it with everything). An area seen later starts as a copy
  of the one in use (at most 8). The types' on/off switches, "Follows the boards" and "as sent" are not per area.
- R2. `PUT /box {"profile": ...}` gains `area` (default: in use), copy gains `toArea`, `as` (the copy's name) and
  `use: true` (the copy is the target's profile in use at once), and a new op `reset` (the values in use to
  today's defaults, or with `neutral: true` to no effect at all; saved profiles untouched). `GET /box` adds
  `areas` (in use, list, each area's profiles state and values) and `areaSwitch` (can, why, sender, areas with
  the number of lights the Sync Box lists); `profiles` stays the area in use.
- R3. `PUT /box {"area": name}` tells the sender to stream to that area: Sync Box `PUT /execution {"hueTarget":
  id}` (id from its own `GET /hue`; older firmware `PUT /hue {"groupId"}`), TV app `POST /api/do
  action=hue-area`. Refused when nobody streams, the sender is neither, or the area is unknown to it. The
  profiles move only when the stream arrives in the new area. Owner approved this one write to the Sync Box.
- R4. Page: the Area tile opens a sheet (areas, lights, IN USE, the warning that the light cuts, Switch / Cancel,
  closed with its reason when it cannot be done); "Profiles for <type> · <area>"; "Copy and reset" = filters
  (area, signal) over every profile of every area, tap one -> name -> "Copy here" makes a new profile in the open
  (area, type) and uses it, with Undo; reset = back to the saved profile / neutral values. The old "copy the
  values from another type" and "reset to today's values" buttons are gone (the design replaced them).
- Tests: `tests/test_hue_strips_areas.py`, simulator `tests/hue_strips_sim.py` + `tests/test_hue_strips_sim.py`
  (stand-in Sync Box, TV app and stream; never a real device). Map: `docs/flow-map/areas.md`.

## Upstream update 2026-12-23 (12a3be2, 10 changes since 64d7cb3)
- `flaskUI/restful.py`: upstream's v1 stream start (#1212) takes the area's last owner or the Sync Box's user before the caller. Ours: a caller with its
  own client key streams as itself, only a caller without one (the web page) gets upstream's choice. For apps that start over v1; our TV app starts over v2 (`/clip/v2/…/entertainment_configuration`), which upstream did not change.
- Native gradient (#1220) is for lights of protocol `wled` only; there are none here. Our strips take gradient points through hue-strips already.
- Web page files: diyHueUI v2.0.4 installed by hand 2026-12-23 07:38 (sha256 59fa62eb…). Old ones: Pi `/root/backups/ui-before-2.0.4/`.
- `/opt/hue-strips/tv_colour.py`: White brightness dims white only (band 0.09-0.22), live since 2026-12-23 07:38.
- 2026-12-26: `/opt/hue-strips/page.html` + `hue_strips.py`: the section "Where the colours go" is deleted with its cost line (`costUs`, the timer around `Box.apply`); "Around the TV" draws the box's 8 measured places (side bands 25 % deep, corners 35 % x 38 % as elbows).
