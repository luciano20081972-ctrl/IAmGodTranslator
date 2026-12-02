# Professional UX references

The review uses public guidance and product documentation. It does not reuse proprietary assets, layouts, or text.

- USWDS guidance on search and design tokens informed descriptive search labels, a familiar search trigger, and consistent color roles across the only surfaces we changed. [USWDS Search](https://designsystem.digital.gov/components/search/) · [USWDS Design tokens](https://designsystem.digital.gov/design-tokens/)
- GOV.UK guidance informed the first-focus skip link and persistent, actionable sign-in feedback next to the form. [GOV.UK Skip link](https://design-system.service.gov.uk/components/skip-link/) · [GOV.UK Error message](https://design-system.service.gov.uk/components/error-message/)
- WCAG 2.2 guided reflow, text resizing, names and roles, contrast, visible focus, and targets. Browser geometry, calculated contrast, and automated scans are complementary evidence. [WCAG 2.2](https://www.w3.org/TR/WCAG22/)
- Nielsen Norman Group’s status visibility, recognition over recall, and recovery heuristics informed separate load/empty/error states, descriptive actions, and retained keyboard focus. [Ten usability heuristics](https://www.nngroup.com/articles/ten-usability-heuristics/)
- Playwright’s accessibility guidance informed scoped axe scans with additional keyboard and view tests. [Playwright accessibility testing](https://playwright.dev/docs/accessibility-testing)
- Material 3’s color roles page was reachable, but its client-rendered guidance was unavailable to the text capture. The candidate uses the existing IAGT semantic roles and USWDS token guidance. [Material 3 Color roles](https://m3.material.io/styles/color/roles)
- Apple Books documents reading progress and separate appearance controls. IAGT keeps a strong resume action and retains reading-specific preferences. [Apple Books](https://www.apple.com/apple-books/) · [Apple Books User Guide](https://support.apple.com/guide/books/welcome/mac)
- Kobo’s help documentation shows that saved marks are revisitable from reading controls. IAGT keeps chapter bookmarks in the Reader menu and in its linked bookmarks surface. The category and font-specific targets did not return usable font guidance. [Kobo Help Centre](https://help.kobo.com/)
- Readwise Reader presents library organization and reading as distinct tasks. IAGT keeps catalog actions in the Library and leaves the chapter surface uninterrupted. The Reader FAQ target returned HTTP 404. [Readwise Reader](https://readwise.io/read)
- Kindle’s Amazon product page returned HTTP 503 and the supplementary article target returned HTTP 404. Kindle was excluded as evidence for implementation decisions. [Kindle apps](https://www.amazon.com/kindle-dbs/fd/kcp)

The qualification evidence preserves the requests, response titles, excerpts and failed lookups.
