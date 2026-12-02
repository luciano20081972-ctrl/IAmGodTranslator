# I Am God Translator design

Professional UX R1 builds on PR #10 at `bf39445e14156b200ad026360f053de1ad91229d` (tree `094b77b0f7f6d0ede0299331c4f25a77687037ed`). The owner approved the Reader's Windows browser appearance. Its reading surface and controls are the reference for future design changes.

## Reading surface

Use the full page as the reading surface. The chapter, toolbar, footer, and surrounding page agree on the active reading tone. The text has no background panel, border, or shadow. Reader menus use the active tone's tokens. Keep source selection, chapter navigation, bookmarks, and preferences within reach, without crowding the chapter. Preserve the existing progress locator and offline reopening behavior. Substantial visual changes here require separate owner acceptance.

The site themes are OLED Black, Obsidian, Midnight, Forest, Burgundy, and Paper. The Reader also supports Sepia. Accent is independently selectable in red, teal, blue, purple, amber, and green. Reading width, font, and spacing remain user preferences. The selected radio must agree with the persisted value and with the active surface.

## Shared patterns

| Element | Contract |
| --- | --- |
| Color | Use `--bg` for the page, `--panel` and `--panel-2` for secondary surfaces, `--text` and `--muted` for text, and `--accent` and `--accent-on` as a pair. Borders and focus indicators use role tokens. |
| Typography | Reuse the existing application and reading font stacks. Let novel titles wrap, including titles with unbroken words. Keep title, author, and reading state in that order. |
| Layout | Use flexible gaps and allow control groups to wrap. Fixed chrome must not obscure content. Use space to separate major sections and avoid extra ornament around reading content. |
| Actions | Give resume, start, or import a clear primary action where available. Keep browse, first chapter, and copy actions secondary. Keep technical counts discoverable in disclosure elements. |
| Covers | Preserve the full image on catalog and detail surfaces. Decorative fallback art replaces missing or failed covers, while links keep their title-based names. |
| States | Distinguish loading, an empty result, an empty catalog, and failed requests. Provide a retry where there is a recoverable request. Place sign-in feedback near the form. |
| Controls | Name selects and dialogs. Preserve keyboard focus after an in-place update and return it to the opener after modal dismissal. Aim for 44 CSS pixels on touch controls. |

## Change workflow

Capture the pinned baseline with synthetic data. Document an observed problem, reuse a shared pattern, and verify the result in both light and dark themes and at small widths. Compare reader surface screenshots and run build and release checks. Preserve product boundaries, the active release branch, and any earlier evidence.
