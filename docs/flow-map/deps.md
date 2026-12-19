# Flow map — area `deps`

Files covered: `local/hue-strips/hue_strips.py`, `tv_colour.py`, `page.html` marks(). Tests: `tests/test_hue_strips_marks.py`. Run: `python3 tools/flow/flowmap.py check`.

## Paths

| ID | Entry | Conditions | Expected | Checks | If it fails |
|---|---|---|---|---|---|
| G-DEP-typeoff | frame | only the type's switch changes | on: settings applied; off: as sent | Box.apply | tv_spec_now syncTypes gate |
| G-DEP-tvsilent | frame | only the TV app answering changes | silent: as sent | Box.apply | tv_spec_now `s is None` |
| G-DEP-assent-switch | frame | TV app sends; only the switch changes | on: as sent | Box.apply | tv_spec_now appAsSent |
| G-DEP-assent-sender | frame | switch on; only the sender changes | Sync Box or nobody: settings applied | Box.apply | app_sends |
| G-DEP-follow-lift | stream 12 s | only Follow changes | off: lift number decides; on (order 0): it does not | strip output | LiftFollow.step order 0 |
| G-DEP-order-lift | stream 12 s | Follow on; order 1 / 2 | lift number decides again | strip output | LiftFollow.step order branch |
| G-DEP-stale-lift | stream 12 s | TV level cannot be read | fixed lift used, follow number decides nothing | strip output | LiftFollow.frame `fresh` |
| G-DEP-apl-order | stream 12 s | Follow off vs on | off: order changes nothing; on: three results | strip output | Box.apply apl branch |
| G-DEP-warm-kw | one colour | warmth 6500 vs 4000 | 6500: Keep white changes nothing | tv_colour.run | prepare P.wp |
| G-DEP-boards-bri | factor | briSync x boards read | on + not read: untouched | philips_bri_factor | BOARD_BRI pct None |
| G-DEP-measure | numbers | Measure switch | Philips numbers only while on | Measure.philips | Measure.on |

## Settings that cancel or depend on each other (sweep 2026-12-19)

| Setting | Cancelled / needs | Mark on the page |
|---|---|---|
| every value of a type | the type's switch off | rows grey, "Off: colours go out as the box sent them" |
| every value of every type | TV app not answering | rows grey, "TV app not answering ... these values wait" (new) |
| every value of every type | "TV app: colours as it sends them" on AND the TV app is the sender | rows grey with that reason (new) |
| "colours as it sends them" | no effect while the Sync Box or nobody sends | the switch's own text; tile "Applied here" |
| Lift dim colours | Follow on with order 0 | row grey + closed |
| Lift dim colours | used again while the TV level cannot be read | row live, Follow row says so (new) |
| Follow the TV picture | TV level not read for 3 s | hint "TV level not read now" (new) |
| order | nothing while Follow is off | no control on the page (owner: not as numbers) |
| Keep white | no effect at 6500 K | row grey + closed (new) |
| Follows the boards | no board read | tile says "boards not read: brightness untouched" (new) |
| Keep the PC app connected | diyHue not answering | switch closed, "diyHue not answering" |
| Show the numbers (Philips part) | Measure off | "measuring is off" |
| Copy the numbers | Show the numbers off | hidden |
| Dolby Vision | plays with HDR10's values | tile closed, "Not on this TV" |
| a profile | live edits | "changed: ..." + yellow Save; use / back to saved ask first |
| Delete profile | last one / in use | closed with the reason |

## Not exercised — justified

Written by `flowmap.py justify FILE:LINE CLASS "REASON"`.

| Location | Anchor | Class | Reason |
|---|---|---|---|
