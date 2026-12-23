# Flow map — area `white`

Files covered: `local/hue-strips/tv_colour.py` run() (the "White brightness" cut and the middle channel of Colour strength). Tests: `tests/test_hue_strips_white_only.py`. Run: `python3 tools/flow/flowmap.py check`.

## Paths

| ID | Entry | Conditions | Expected | Checks | If it fails |
|---|---|---|---|---|---|
| P-WHITE-01 | one colour | grey, White 40 / 50 | full white 102 / 128, faint white hardly cut | tv_colour.run | run `pale`, prepare P.white |
| P-WHITE-02 | one colour | skin, cream, pink, pale yellow / blue / green, White 40 | over 94 % kept | tv_colour.run | WHITE_NONE |
| P-WHITE-03 | white to colour, 1/255 a step | White 40 | no step over 5.5, always rising | tv_colour.run | WHITE_ALL, WHITE_NONE too close |
| P-WHITE-04 | one colour | White 100 | unchanged | tv_colour.run | prepare P.white |
| P-WHITE-05 | one colour | Colour strength 170, two equal weaker channels | they stay equal | tv_colour.run | run `lead` |
| P-WHITE-06 | 721 colours, 1/255 a step | Colour strength 170 | no step of 3.5 or more | tv_colour.run | run `lead`, _MID_LEAD |
| P-WHITE-07 | one colour | Colour strength 170: red, orange, yellow, skin, purple, grey | as before 2026-12-23 | tv_colour.run | run `lead` reaches too far |
