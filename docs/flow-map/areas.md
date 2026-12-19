# Flow map — area `areas`

Files covered: `local/hue-strips/hue_strips.py` (class Profiles: areas, set_area, areas(); area_name, area_follow, area_loop, switch_area, area_switch_state, tv_set_area, SyncBox.call / set_area, Box.put area branch). Tests: `tests/test_hue_strips_areas.py`, and in the simulator (`tests/hue_strips_sim.py`: the real service and its /box server against a stand-in Sync Box, TV app and stream) `tests/test_hue_strips_sim.py`. Run: `python3 tools/flow/flowmap.py check`.

Owner 2026-12-19: profiles are kept for each entertainment area and content type; the area in use is the one the sender streams to; the page can tell the sender to stream to the other area (a short cut of the light is accepted).

## Paths

| ID | Entry | Conditions | Expected | Checks | If it fails |
|---|---|---|---|---|---|
| P-AREA-01 | service start | only colour-profiles.json, as the earlier code kept it (no areas file) | its lists go to both areas; live values, colour-types.json and colour-profiles.json not one byte different; the areas are written to colour-profiles-areas.json | state of both areas, md5 of both files | Profiles.load: `made` branch, _copy |
| P-AREA-02 | service start | no file | profile "1" of every type in both areas; profiles file = {"types"}, areas file = {"area", "others"} | state, file keys | Profiles.load |
| P-AREA-03 | service restart | another area's values changed, area in use moved and back | area in use, each area's profile in use and values in use come back | areas() | Profiles._save / load `others` + work |
| P-AREA-04 | PUT profile with "area" = the area not in use | new, reset, save, use, reset neutral, revert, rename, delete | all work there; no live value and no byte of colour-types.json changes; the area in use's list untouched | values, md5, lists | Profiles._work / _set_work |
| P-AREA-05 | PUT profile reset | area in use | values in use = today's defaults (neutral: true = no effect at all); saved profiles untouched, revert brings them back | values | Profiles.op reset |
| P-AREA-06 | PUT profile copy | toArea, toType, both, own list | a copy in each target under the name or "name 2"; no target's profile in use and no light changes | lists, values | Profiles.op copy |
| P-AREA-07 | PUT profile copy with use: true | target not in use; target in use | the copy is the target's profile in use with its values; on the live target the light changes | state, values | Profiles.op copy use |
| P-AREA-13 | PUT profile copy with "as" | a name; one taken there | the copy carries that name, or "name 2" | list | Profiles.op copy as |
| P-AREA-08 | stream arrives in the other area (area_follow) | same values; then different values | area in use moves; with equal values colour-types.json bytes are the same; each area's unsaved values come back when its stream does | values, md5, file | Profiles.set_area |
| P-AREA-09 | change in the other area, then the stream moves there | | the formula in use is rebuilt only when the area in use changes | Types.version, block | Profiles._set_work / set_area |
| P-AREA-10 | stream into an area never seen | | it starts as a copy (not the same list) of the area in use | lists | Profiles.set_area new area |
| P-AREA-11 | GET /box | | "profiles" = the area in use (the page of before), "areas" = in use, list, each area's state and values | status | Box.status, Profiles.areas |
| P-AREA-14 | the earlier code ran for a while (it rewrote colour-profiles.json its own way), then this code starts | another area was in use | every area keeps its lists and unsaved values; what the earlier code added is in the area that was in use | areas() | the areas file is never touched by the earlier code |
| P-AREA-15 | the power goes while the area in use changes | after the 1st, 2nd, 3rd of the four file writes | the next start ends the change: new area in use with its own lists and values, the last area's unsaved values kept, the note gone | areas(), values, files | Profiles.set_area order, load `next` |
| P-AREA-12 | area_loop | one look fails | said on stderr, the next look still runs | calls | area_loop |
| P-SW-01 | PUT /box {"area"} | sender = Sync Box | GET /hue for the area's id, PUT /execution {"hueTarget": id}; the profiles do not move yet | calls | SyncBox.set_area |
| P-SW-02 | PUT /box {"area"} | the box refuses /execution | PUT /hue {"groupId": id}; both refused: said | calls, text | SyncBox.set_area fallback |
| P-SW-03 | PUT /box {"area", "profile"} | the switch is refused | the rest of the request is not done | list | Box.put area branch |
| P-SW-04 | SyncBox.call / set_area against an HTTP server | no token; token | bearer token sent, JSON body, an error answer comes back as text | requests seen | SyncBox.call |
| P-SW-08 | the box / the TV app answers a write with 200 and no JSON | "OK", a list | taken as done, no second way tried; a light count that is no number is not passed on | calls, value | SyncBox.call, tv_set_area, read_once |
| P-SW-05 | tv_set_area | TV app streaming to a bridge | POST /api/do (X-Ambient) hue-area with that bridge's host and the area's id; already there: nothing sent; its error passed on; no answer: said | form, texts | tv_set_area |
| P-SW-06 | PUT /box {"area"} | sender = TV app | the TV way, nothing to the Sync Box | calls | switch_area kind tv |
| P-SW-07 | GET /box "areaSwitch" | Sync Box, TV app, another sender, nobody | can / why / sender / area / areas | value | area_switch_state |
| S-AREA-01 | simulator: Sync Box streams, PUT /box {"area"} over HTTP, back and forth 3 times | values tuned in each area, not saved | during the cut nothing moves; each area's values come back with its stream, every time; the box was told each switch once; light counts from the box's list | lights(), calls | set_area, switch_area, area_follow |
| S-AREA-02 | simulator: TV app streams | switch both ways; the app refuses | its hue-area action is used; its refusal is the answer (400) | calls, text | tv_set_area |
| S-AREA-03 | simulator: the stream stops in the middle of a switch | never returns; later starts in the new area | area in use, values and files stay; the page is told nobody streams; when it starts again the new area is loaded | lights(), file bytes | area_follow |
| S-AREA-04 | simulator: the Sync Box refuses | both calls; an unknown area; only /execution refused | 400 with the reason, nothing changed on disk or in use; the older call works | file bytes, calls | SyncBox.set_area |
| S-AREA-05 | simulator: the page's copy, undo and both resets on both areas | source in the other area too | new profile in the open (area, type) and in use; undo leaves the list and light as before; back-to-saved and neutral change only the open area | lists, lights() | Profiles.op |
| S-AREA-06 | simulator: start on files from before the areas, then a first switch there and back | | colour-types.json, box-params.json and colour-profiles.json not one byte different; values and formula blocks equal to a start with no profiles file | file bytes, lights() | Profiles.load, set_area |

## Guards

| ID | Entry | Conditions | Expected | Checks | If it fails |
|---|---|---|---|---|---|
| G-AREA-file | service start | area names empty, too long, padded, not an object; more than AREA_MAX; "area" not text | left out; at most AREA_MAX areas; first areas made again | areas list | Profiles.load, area_name |
| G-AREA-typesfile | service start | colour-types.json holds no object | said, today's values used, the areas still made | types error | Types._read |
| G-AREA-heal | start with a note of an unfinished change | values in use are neither the last area's nor the new one's; the note names no area kept | the values in use stay | values | load heal condition |
| G-AREA-sidefile | service start | the areas file cannot be read; cannot be put aside | put aside as .unusable and said, the lists of the profiles file go to every area; or said "until the next restart" | error, files | Profiles._aside |
| G-AREA-for | PUT /box with "forArea" | it is not the area in use any more | the whole request is refused with the area in use named; nothing changes | text, values, params | Box.put forArea |
| G-AREA-unknown | PUT profile | "area" / "toArea" not kept, or not text | refused, nothing changes | text, state | Profiles.op area checks |
| G-AREA-last | PUT profile delete in the other area | one profile | refused | text | op delete |
| G-AREA-inuse | PUT profile delete in the other area | the one in use there | refused | text | op delete |
| G-AREA-copy-target | PUT profile copy | neither toType nor toArea; toType unknown | refused | text | op copy |
| G-AREA-copy-max | PUT profile copy (also with use) | target list full | refused, list unchanged | text, count | op copy |
| G-AREA-copy-as | PUT profile copy | "as" empty, too long or not text | refused | text | op copy as |
| G-AREA-nostream | area_follow | no stream, stale file, unreadable file, no usable area name | the area in use stays | area | area_follow, set_area |
| G-AREA-max | stream into new areas past AREA_MAX | | no new area, the area in use stays | list | set_area |
| G-SW-same | PUT /box {"area"} | already streaming there | ok, nothing sent | calls | switch_area |
| G-SW-nostream | PUT /box {"area"} | nobody streams | refused, nothing sent | text | switch_area |
| G-SW-name | PUT /box {"area"} | not a usable name | refused | text | switch_area |
| G-SW-other | PUT /box {"area"} | sender neither Sync Box nor TV app | refused, nothing sent | text | switch_area |
| G-SW-box-area | PUT /box {"area"} | the Sync Box has no such area (or a broken list) | refused, no PUT | text, calls | SyncBox.set_area |
| G-SW-box-silent | PUT /box {"area"} | the Sync Box does not answer | said | text | SyncBox.set_area |
| G-SW-box-there | PUT /box {"area"} | the box is already on that area | ok, no PUT | calls | SyncBox.set_area |

## Combinations

| ID | Entry | Conditions | Expected | Checks | If it fails |
|---|---|---|---|---|---|
| C-AREA-01 | area_follow flipping between areas in one thread while profile changes run in another | 60 rounds | no error but the stated guards; every list keeps a profile in use; the disk equals the memory | all | Profiles.lock order |

## Not exercised — justified

| Location | Anchor | Class | Reason |
|---|---|---|---|
| `local/hue-strips/hue_strips.py:1968` | `2920f786da` | external | start-up under __main__: the thread that runs area_loop is started only when the service runs on the Pi; area_loop itself is tested (P-AREA-12) |
| `local/hue-strips/hue_strips.py:1969` | `f30b861aeb` | external | start-up under __main__ (the try around start_box_server): runs only when the service runs on the Pi; it was already an accepted gap, its key moved with the line added above |
