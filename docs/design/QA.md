# Professional UX QA

Use disposable synthetic data and the source revision being verified. These checks supplement the existing release profiles.

| Area | Required check |
| --- | --- |
| Responsive layout | Check 320, 390, 768, 1280, and 1440 CSS pixels at default and 200% root text scale. Inspect controls and mobile navigation bounds. Check long unbroken titles, missing covers, empty lists, errors, and recovery. |
| Keyboard and focus | Tab to the skip link, open and dismiss search, select controls with the keyboard, verify visible focus and return, pin filtered results, and keep typing while chapter results update. |
| Themes and accents | Scan all site themes and test seven Reader tones against the actual page, toolbar, and footer styles. Verify checked controls and appearance after reload. |
| Reader | Compare the full-page surface against the pinned baseline. Verify bookmarks, font/viewport changes with saved progress, search, chapter paging, source access, and offline cache reopening. |
| Regression | Run source, qualified regression, PostgreSQL fixture, dependency, and build integrity profiles. Preserve raw outputs and unavailable checks. |
| Device checks | Check the physical iPhone with Safari, actual browser text zoom, OS reduced motion, dynamic safe areas, and VoiceOver. Check Windows keyboard and screen reader. Browser geometry and axe evidence do not cover these devices. |

The evidence archive includes paired Chromium screenshots using matching synthetic content. The browser test is `IAmGodTranslator_Render_Deploy/tools/browser_professional_ux.py`. It takes a loopback base URL, the browser executable, and the path to the pinned axe bundle. The included preview fixture supplies the books. To run the repository build check from the website directory, use `python tools/frontend_build.py`. Use `--write` only when regenerating after deliberate source changes, then run the check again.

Recheck the evidence on the exact revision before making a release decision. To roll back the isolated experiment, close the draft and return the local review checkout to the pinned base after preserving evidence. There is no database migration. The usual app-shell build identifier drives cache replacement when testing builds in separate browser profiles.
