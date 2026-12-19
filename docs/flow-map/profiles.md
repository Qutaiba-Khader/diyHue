# Flow map — area `profiles`

Files covered: `local/hue-strips/hue_strips.py` (class Profiles, profile_name, Box.put profile branch). Tests: `tests/test_hue_strips_profiles.py`. Run: `python3 tools/flow/flowmap.py check`.

## Paths

| ID | Entry | Conditions | Expected | Checks | If it fails |
|---|---|---|---|---|---|
| P-PROF-01 | service start | no colour-profiles.json | profile "1" of every type = the values in use, exactly; file written; colour-types.json untouched | state, file bytes | Profiles.load: the `not raw` branch |
| P-PROF-02 | service start | file with several profiles | list, order and the one in use kept | state | Profiles.load row loop |
| P-PROF-03 | PUT profile use | another profile named | its values on the lights at once, types version moves, in use + both files updated | values, files | Profiles.op use branch, Types.put |
| P-PROF-04 | PUT types then PUT profile save | values changed live | changed lists the names until Save; Save changes no light | state.changed, file | Profiles.state diff; op save |
| P-PROF-05 | PUT profile save (other name) | Save here | live values kept in that profile, it becomes the one in use, the old one untouched | file | op save: active moves |
| P-PROF-06 | PUT profile revert | changes not saved | lights back to the profile as saved | values | op revert |
| P-PROF-07 | PUT profile new | no name / a name | lowest free number or the tidied name; holds the live values; in use | list, file | Profiles._free, profile_name |
| P-PROF-08 | PUT profile rename | good, same name other case, bad names | renamed, in-use follows; duplicate and bad names refused | list | op rename checks |
| P-PROF-09 | PUT profile copy | to another type, twice | added there under a free name; no light and no in-use changes; unknown type refused | both types | op copy; _free with want |
| P-PROF-10 | PUT profile delete | not in use, not the last | removed from memory and file; other types untouched | list | op delete |
| P-PROF-11 | PUT profile delete | the last one | refused | list | G-PROF-last |
| P-PROF-12 | TV reports another type | hdr10 has its own profile in use | the playing type's block is its own in-use values; SDR never sees them; Dolby Vision plays with HDR10's | tv_spec_now type block | Types.block, tv_type_gate |
| P-PROF-13 | restart | changes not saved before it | still on the lights, still listed as changed; revert works | state | load order: types then profiles |
| P-PROF-14 | service start | file cut short / not an object / empty | put aside as .unusable, never written over; profile 1 from live; page told; lights unchanged | files, error | Profiles.load err branch |
| P-PROF-15 | service start | rubbish rows, missing types, 19 rows | bad rows out, values clamped, missing made from live, 12 at most | state | Profiles.load row checks |
| P-PROF-16 | two pages at once | 6 threads adding, saving, renaming | no error, one whole file, memory = file, 12 at most | file | Profiles.lock around op |
| P-PROF-16b | a page with an old list | profile deleted elsewhere | every op on it refused, nothing changed; later save wins whole | state | op: row None check |
| P-PROF-17 | HTTP GET/PUT /box | page calls | profiles in every answer; refusal = 400 with the text | HTTP | Box.put profile branch; full() |
| P-PROF-18 | disk refuses | profiles file / values file / cannot put aside | said in the answer and status; works in memory | error texts | _save; use keeps going on types error |
| P-PROF-19 | PUT profile | wrong type, op, name | refused, file bytes unchanged, values beside it not taken | file | op header checks |
| P-PROF-20 | type switch off/on | with profiles | the switch is not part of a profile | params | check_types keeps on apart |
| P-PROF-21 | Reset / Copy from type | page's whole-type PUT | counted as changes like any other | state.changed | Profiles.state |
| P-PROF-22 | PUT with profile and types | one body | profile first, then the values over it | state | Box.put order |
| P-PROF-23 | before load | no data yet | change refused; no path = memory only | error | op: not loaded |
| G-PROF-last | delete | only the count changes | 1 profile: refused; 2: goes | list | `len(rows) < 2` |
| G-PROF-inuse | delete | only which one is in use changes | in use: refused; after use of another: goes | list | `one["active"] == row["name"]` |
| G-PROF-max | new / copy | 12 there | refused; after a delete it goes | list | PROFILE_MAX checks |
| G-PROF-dupname | new | same name, other case | refused; another type may use it | list | lower() compare |

## Not exercised — justified

Written by `flowmap.py justify FILE:LINE CLASS "REASON"`.

| Location | Anchor | Class | Reason |
|---|---|---|---|
