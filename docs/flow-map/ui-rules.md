# UI and owner rules

| ID | Rule | Where it came from | Checks | If it fails |
|---|---|---|---|---|
| U-PROF-01 | every change the page asks for is one the service takes; the page's limits are the service's | build 2026-12-19 | op names from page.html against Profiles.op, PROFILE_MAX, PROFILE_NAME_MAX | pf() calls in page.html |
| U-PROF-02 | delete asks first; closed for the last profile and the one in use | coordinator 2026-12-19: "Delete asks for confirmation on the page and can never delete the last profile" | confirm text, disabled rule | pfClick, drawPf |
| U-PROF-03 | a name the owner types is shown as text, never run as page code | build 2026-12-19 | every name in the list goes through esc() | drawPf |
| U-DEP-01 | every grey mark comes from marks() and carries a reason starting with the cross | owner 2026-12-19: "الخيارات الي تتاثر ببعضها او تعمل disable لبعضها ... لفة شاملة"; rule: dead options marked | draw() wiring strings, 7 reasons | draw(), marks() |
| U-DEP-02 | switches that need something else say so | same order | keepalive, numbers, as-sent tile, Dolby Vision tile | show() |
| U-DEP-03 | the follow mark shows only for the type playing while a stream runs | sweep 2026-12-19 | marks() for another type / no stream | marks() stale rule |
| U-AREA-01 | a copy always goes INTO the area and type open now, as a new profile that is used at once; the open profile is never a source; filters start at All / the open type | owner 2026-12-19: "نسخ بروفايل ووضعه على الاشارة وال area الحالية ... يصير بروفايل جديد عندي" + approved design | the page's copy call and filter code; the replaced parts and the menu's "Copy to another type" (owner: "احذفه") are gone; one copy call in the page | cpCopy, drawCp |
| U-AREA-02 | what drops unsaved changes asks first; Undo after a copy brings back the profile and the unsaved values; a closed button says why | owner rules: dead options marked; design "Undo" | confirm texts, the undo's two calls, the service's order profile-then-values | cpCopy, cpBack, cpClick |
| U-AREA-03 | area and profile names are shown as text, never run as page code | build 2026-12-19 | every name in the new parts goes through esc() | drawCp, drawAs |
| U-AREA-04 | the area sheet warns that the light cuts; the switch is closed with its reason when nobody streams or the sender cannot be told; "now sending" only once the stream is there; the page's undo list is emptied when the area changes | approved design 2026-12-19 | sheet code | drawAs, asSwitch, show |
| U-AREA-05 | everything the page sends is meant for the area it showed: if the stream moved meanwhile (a question was open), nothing is done and the page says so; a call that hangs ends after 30 s; an undo is one request | review 2026-12-19 | api() adds forArea, the service refuses a stale one | api, Box.put |
