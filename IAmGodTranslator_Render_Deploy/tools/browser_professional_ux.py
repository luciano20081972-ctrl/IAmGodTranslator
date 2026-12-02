"""Verify Professional UX R1 on the real website with a loopback-only synthetic fixture.

The preview fixture must provide last-lighthouse with at least twelve paragraphs
and four chapters, and atlas-of-fog by Mira Solen. Run with pinned Playwright.
"""

import argparse
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

WIDTHS = (320, 390, 768, 1280, 1440)
THEMES = ("oled", "obsidian", "midnight", "forest", "burgundy", "paper")
ACCENTS = ("red", "teal", "blue", "purple", "amber", "green")
READER = "#/reader/last-lighthouse/1/english"
PARAGRAPHS = ".reader-text [data-paragraph-index]"
SURFACES = (
    ("#/home", ".home-novel-tile"),
    ("#/library", ".novel-card"),
    ("#/novel/last-lighthouse", ".novel-hero"),
    ("#/chapters/last-lighthouse", ".chapter-row"),
    ("#/settings", ".settings-root"),
    ("#/settings/appearance", ".palette-grid"),
    ("#/settings/reader", ".palette-grid"),
    ("#/settings/account", ".account-landing"),
    ("#/admin", "#loginForm"),
    (READER, PARAGRAPHS),
)
WCAG = ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa", "wcag22aa"]


def visit(page, base, path, selector):
    page.set_default_timeout(8000)
    page.goto(f"{base}/{path}", wait_until="domcontentloaded")
    page.locator(selector).first.wait_for()


def palette(page, container, pref, choice):
    option = page.locator(f'{container} input[data-pref="{pref}"][value="{choice}"]')
    option.locator("..").click()
    expect(option).to_be_checked()
    attribute = "reader-tone" if pref == "readerTone" else pref
    expect(page.locator("body")).to_have_attribute(f"data-{attribute}", choice)


def layout(page, width):
    geometry = page.evaluate("""width => {
        const selectors = 'main :is(input:not([type=radio]), select, button, a.button, h1), #mobileBottomNav :is(a, button)';
        const nodes = Array.from(document.querySelectorAll(selectors)).filter(node => node.getClientRects().length);
        const clipped = nodes.filter(node => {
            const r = node.getBoundingClientRect();
            return r.left < -1 || r.right > width + 1;
        }).map(node => ({id:node.id, text:node.textContent.trim().slice(0, 52),
                        x:node.getBoundingClientRect().x, width:node.getBoundingClientRect().width}));
        const nav = document.querySelector('#mobileBottomNav');
        const margin = document.querySelector('main').getBoundingClientRect().top - nav.getBoundingClientRect().bottom;
        return {full: document.documentElement.scrollWidth, clipped,
                nav: nav.getClientRects().length ? {kind: getComputedStyle(nav).position, margin} : null};
    }""", width)
    assert geometry["full"] <= width + 1 and not geometry["clipped"], (width, page.url, geometry)
    nav = geometry["nav"]
    if nav:
        assert nav["kind"] == "static" and nav["margin"] >= -1, (width, page.url, nav)
    return geometry


def reader_surfaces(page):
    colors = page.evaluate("""() => {
        const style = selector => getComputedStyle(document.querySelector(selector));
        return {page: style('body').backgroundColor, panel: style('.reader-panel').backgroundColor,
                toolbar: style('.reader-toolbar').backgroundColor, footer: style('.reader-bottom-nav').backgroundColor,
                chapter: style('.reader-text').backgroundColor, chapterShadow: style('.reader-text').boxShadow,
                chapterBorder: style('.reader-text').borderTopWidth};
    }""")
    transparent = "rgba(0, 0, 0, 0)"
    assert colors["page"] == colors["toolbar"] == colors["footer"], colors
    assert colors["panel"] in (transparent, colors["page"]), colors
    assert colors["chapter"] == transparent and colors["chapterShadow"] == "none" and colors["chapterBorder"] == "0px", colors
    return colors


def require_rejection(check, label):
    try:
        check()
    except AssertionError:
        return label
    raise AssertionError(f"Broken fixture passed: {label}")


def check_width(browser, base, width):
    with browser.new_context(viewport={"width": width, "height": 900}, service_workers="block",
                             reduced_motion="reduce") as context:
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        for route, ready in SURFACES:
            visit(page, base, route, ready)
            layout(page, width)
            page.locator("html").evaluate("""node => {
                const base = parseFloat(getComputedStyle(node).fontSize);
                node.style.setProperty("transition", "none", "important");
                node.style.fontSize = `${base * 2}px`;
                if (parseFloat(getComputedStyle(node).fontSize) !== base * 2) throw new Error("Text scale did not apply");
            }""")
            page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
            layout(page, width)
            page.locator("html").evaluate("node => node.style.removeProperty('font-size')")
            page.wait_for_function("getComputedStyle(document.documentElement).fontSize === '16px'")
        assert not errors, errors
        checks = []
        for tone in (*THEMES, "sepia"):
            page.locator("#readerMenuToggle").click()
            palette(page, "#readerMenuPanel", "readerTone", tone)
            page.keyboard.press("Escape")
            expect(page.locator("#readerMenuToggle")).to_be_focused()
            reader_surfaces(page)
            checks.append(tone)
        return {"width": width, "responsive_surfaces": len(SURFACES), "root_font_200_surfaces": len(SURFACES),
                "reader_tones": checks, "page_errors": errors}


def check_interactions(browser, base):
    with browser.new_context(viewport={"width": 390, "height": 844}, service_workers="block") as context:
        page = context.new_page()
        errors = []
        console = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on("console", lambda message: console.append(message.text) if message.type == "error" else None)
        visit(page, base, "#/home", ".home-novel-tile")
        page.keyboard.press("Tab")
        skip = page.get_by_role("link", name="Skip to content")
        expect(skip).to_be_focused()
        assert skip.bounding_box()["y"] >= 0
        assert skip.evaluate("node => getComputedStyle(node).outlineStyle") != "none"
        page.keyboard.press("Enter")
        expect(page.locator("main")).to_be_focused()
        assert page.url.endswith("#/home")
        opener = page.locator("#globalSearchBtn")
        opener.focus()
        page.keyboard.press("Enter")
        dialog = page.get_by_role("dialog", name="Search and commands")
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role("searchbox")).to_be_focused()
        page.keyboard.press("Escape")
        expect(dialog).not_to_be_visible()
        expect(opener).to_be_focused()

        visit(page, base, "#/library", ".novel-card")
        page.get_by_role("searchbox", name="Search novels").fill("Mira Solen")
        expect(page.locator(".novel-card h2")).to_have_text(["Atlas of Fog"])
        pin = page.locator('[data-pin="atlas-of-fog"]')
        pin.focus()
        page.keyboard.press("Space")
        expect(pin).to_have_attribute("aria-pressed", "true")
        expect(pin).to_be_focused()
        page.locator("#clearLibrarySearch").click()
        expect(page.locator("#librarySearch")).to_be_focused()
        expect(page.locator(".novel-card")).to_have_count(4)
        page.locator("#libraryFilter").select_option("pinned")
        expect(page.locator(".novel-card h2")).to_have_text(["Atlas of Fog"])
        pin.focus()
        page.keyboard.press("Space")
        expect(page.locator("#librarySearch")).to_be_focused()
        expect(page.locator(".library-empty")).to_contain_text("No novels match")
        page.locator("#resetLibraryFilters").click()
        expect(page.locator(".novel-card")).to_have_count(4)

        visit(page, base, "#/novel/last-lighthouse", ".novel-hero")
        expect(page.locator(".hero-copy .primary")).to_have_text("Start Reading")
        page.get_by_text("Chapter and translation statistics", exact=True).click()
        expect(page.locator(".novel-coverage .metric-grid")).to_be_visible()
        page.get_by_role("link", name="Browse chapters").click()
        expect(page.get_by_role("combobox", name="Novel")).to_be_visible()
        expect(page.get_by_role("combobox", name="Show")).to_be_visible()
        chapter_search = page.get_by_role("searchbox", name="Search chapters")
        chapter_search.fill("2")
        expect(page.locator(".chapter-row")).to_have_count(1)
        expect(chapter_search).to_be_focused()
        expect(page.locator(".chapter-row")).to_contain_text("Chapter 2")
        page.keyboard.press("Escape")
        expect(page.locator(".chapter-row")).to_have_count(4)
        expect(chapter_search).to_be_focused()

        page.locator(".chapter-row").nth(1).click()
        expect(page.locator("#readerChapterHeading")).to_have_text("Chapter 2")
        page.locator("#readerMenuToggle").click()
        page.locator("#menuBookmark").click()
        expect(page.locator("#menuBookmark")).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("Escape")
        visit(page, base, "#/home", ".continue-card .primary")
        expect(page.locator(".continue-card .primary")).to_have_attribute("href", "#/reader/last-lighthouse/2/english")
        visit(page, base, "#/novel/last-lighthouse", ".novel-hero")
        expect(page.locator(".hero-copy .primary")).to_have_attribute("href", "#/reader/last-lighthouse/2/english")
        visit(page, base, "#/bookmarks", 'main a[href="#/reader/last-lighthouse/2/english"]')

        visit(page, base, "#/settings", ".settings-root")
        page.locator('.settings-root-list a[href="#/settings/appearance"]').click()
        for accent in ACCENTS:
            palette(page, "main", "accent", accent)
        palette(page, "main", "theme", "paper")
        palette(page, "main", "accent", "red")
        page.reload(wait_until="domcontentloaded")
        expect(page.locator('input[data-pref="theme"][value="paper"]')).to_be_checked()
        expect(page.locator('input[data-pref="accent"][value="red"]')).to_be_checked()
        page.locator(".settings-back").click()
        page.locator('.settings-root-list a[href="#/settings/reader"]').click()
        expect(page.locator('input[data-pref="readerTone"]').first).to_be_visible()
        page.locator(".settings-back").click()
        page.locator('.settings-root-list a[href="#/settings/appearance"]').click()
        expect(page.locator('input[data-pref="theme"][value="paper"]')).to_be_checked()

        visit(page, base, READER, PARAGRAPHS)
        page.locator(PARAGRAPHS).nth(5).evaluate("""p => {
            const r = p.getBoundingClientRect();
            scrollTo(0, scrollY + r.top + r.height * .25 - Math.min(120, Math.round(innerHeight / 4)));
        }""")
        page.wait_for_function("""() => JSON.parse(localStorage.getItem(
            'gt-reader-position-v1:guest:last-lighthouse:1:english'))?.locator?.paragraph_index === 5""")
        page.reload(wait_until="domcontentloaded")
        at_anchor = """() => {
            const r = document.querySelector('.reader-text [data-paragraph-index="5"]')?.getBoundingClientRect();
            return r && Math.abs((Math.min(120, Math.round(innerHeight / 4)) - r.top) / r.height - .25) < .09;
        }"""
        page.wait_for_function(at_anchor)
        page.locator("#readerMenuFontSize").evaluate("""input => {
            input.value = 27;
            input.dispatchEvent(new Event('input', {bubbles:true}));
        }""")
        page.wait_for_function(at_anchor)
        page.set_viewport_size({"width": 1280, "height": 780})
        page.wait_for_function(at_anchor)
        reader_surfaces(page)
        broken = page.add_style_tag(content=".reader-text {background: hotpink !important; border: 3px solid !important;}")
        negatives = [require_rejection(lambda: reader_surfaces(page), "boxed Reader / wrong background")]
        broken.evaluate("node => node.remove()")

        page.set_viewport_size({"width": 390, "height": 844})
        visit(page, base, "#/library", ".novel-card")
        broken = page.add_style_tag(content="#mobileBottomNav {position: fixed !important; top: 0 !important;}")
        negatives.append(require_rejection(lambda: layout(page, 390), "fixed mobile navigation"))
        broken.evaluate("node => node.remove()")
        layout(page, 390)
        assert not errors and not console, {"page": errors, "console": console}
        return {"scenarios": ["skip link", "keyboard search dialog and focus return", "Library search, pin and focus",
                              "novel actions and statistics", "chapter search and focus", "guest bookmarks and resume",
                              "settings routing and persisted appearance", "R1 restoration after typography and resize"],
                "negative_controls": negatives, "page_errors": errors, "console_errors": console}


def edge_states(browser, base):
    with browser.new_context(viewport={"width": 320, "height": 844}, service_workers="block") as context:
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        scenario = "data"

        def novels(route):
            response = route.fetch()
            data = response.json()
            if scenario == "error":
                route.fulfill(status=500, json={"detail": "Synthetic catalog request failed"})
                return
            if scenario == "empty":
                data["novels"] = []
            else:
                first, second = data["novels"][:2]
                first["title"] = "UnbrokenTitle" * 14
                first["cover_url"] = "/ux-fixture-covers/does-not-exist.jpg"
                second["cover_url"] = ""
            route.fulfill(response=response, json=data)

        page.route("**/api/novels", novels)
        visit(page, base, "#/library", ".novel-card")
        broken = page.locator('.novel-card:has(img[src$="does-not-exist.jpg"])')
        broken.locator(".cover").scroll_into_view_if_needed()
        expect(broken.locator(".cover-fallback-art")).to_be_visible()
        expect(broken.locator("img")).to_be_hidden()
        expect(page.locator(".novel-card:not(:has(img)) .cover-fallback-art")).to_be_visible()
        layout(page, 320)

        scenario = "empty"
        page.evaluate("localStorage.clear()")
        page.reload(wait_until="domcontentloaded")
        page.locator(".library-empty").wait_for()
        expect(page.locator(".library-empty")).to_contain_text("Your library is empty")
        scenario = "error"
        page.evaluate("localStorage.clear()")
        page.reload(wait_until="domcontentloaded")
        page.locator("#retryLibrary").wait_for()
        expect(page.locator(".state-card")).to_contain_text("Something needs attention")
        scenario = "data"
        page.locator("#retryLibrary").click()
        expect(page.locator(".novel-card")).to_have_count(4)

        visit(page, base, "#/settings/account", ".account-landing")
        expect(page.get_by_role("heading", name="Account sign-in unavailable")).to_be_visible()
        expect(page.locator("#authForm")).to_have_count(0)
        health = page.request.get(f"{base}/api/desktop/health")
        assert health.status == 200
        responses = []
        page.on("response", lambda response: responses.append(response.status)
                if response.url.endswith("/api/admin/login") else None)
        visit(page, base, "#/admin", "#loginForm")
        page.locator("#loginForm button").click()
        expect(page.locator("#adminLoginStatus")).to_have_text("Administrator sign-in is unavailable on this server.")
        assert responses == [503]
        assert page.request.get(f"{base}/api/admin/session").json()["admin"] is False
        assert not errors, errors
        return {"scenarios": ["broken and missing covers", "very long unbroken book title", "empty and failed catalog",
                              "retry recovery", "guest account state", "HTTP 200 health / 503 admin"],
                "page_errors": errors}


def scan_themes(browser, base, axe):
    rows = []
    with browser.new_context(viewport={"width": 390, "height": 844}, service_workers="block") as context:
        page = context.new_page()
        for theme in THEMES:
            visit(page, base, "#/settings/appearance", ".palette-grid")
            palette(page, "main", "theme", theme)
            for route, ready in SURFACES:
                visit(page, base, route, ready)
                page.add_script_tag(path=str(axe))
                scan = page.evaluate("(tags) => axe.run({runOnly:{type:'tag',values:tags}})", WCAG)
                rows.append({"theme": theme, "route": route, "passes": len(scan["passes"]),
                             "manual_review": [i["id"] for i in scan["incomplete"]],
                             "violations": [{"rule": i["id"], "nodes": [n["target"] for n in i["nodes"]]}
                                            for i in scan["violations"]]})
        assert rows, "No accessibility checks ran"
        return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True)
    parser.add_argument("--chromium", required=True)
    parser.add_argument("--axe", type=Path, required=True)
    parser.add_argument("--skip-axe", action="store_true", help="run focused interaction and geometry checks only")
    args = parser.parse_args()
    if urlsplit(args.base).hostname != "127.0.0.1":
        parser.error("Use a disposable loopback-only website")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium)
        results = {"chromium": browser.version}
        print("Checking keyboard, search, Reader, and persistence", file=sys.stderr, flush=True)
        results["interactions"] = check_interactions(browser, args.base)
        print("Checking synthetic edge states", file=sys.stderr, flush=True)
        results["edge_states"] = edge_states(browser, args.base)
        print("Checking responsive and scaled text geometry", file=sys.stderr, flush=True)
        results["responsive"] = [check_width(browser, args.base, width) for width in WIDTHS]
        if not args.skip_axe:
            results["accessibility"] = scan_themes(browser, args.base, args.axe.resolve())
        print(json.dumps(results, indent=2))
        if any(row["violations"] for row in results.get("accessibility", [])):
            raise SystemExit("Automated accessibility violations found")


if __name__ == "__main__":
    main()
