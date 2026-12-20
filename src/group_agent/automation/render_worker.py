"""One disposable browser for an administrator-installed local template."""

import sys


def main():
    from playwright.sync_api import sync_playwright

    html = sys.stdin.buffer.read(131073)
    if len(html) > 131072:
        raise ValueError
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="msedge" if sys.platform == "win32" else None,
            chromium_sandbox=True,
            timeout=5000,
        )
        try:
            page = browser.new_page(
                java_script_enabled=False,
                offline=True,
                service_workers="block",
                device_scale_factor=2,
                viewport={"width": 600, "height": 600},
            )
            page.route("**/*", lambda route: route.abort())
            page.set_default_timeout(3500)
            page.set_content(
                """<!doctype html><meta http-equiv="Content-Security-Policy"
                content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">"""
                + html.decode("utf8")
            )
            body = page.locator("body")
            box = body.bounding_box()
            if not box or box["height"] > 2048 or box["width"] > 1024:
                raise ValueError
            sys.stdout.buffer.write(body.screenshot(type="png", omit_background=True))
        finally:
            browser.close()


if __name__ == "__main__":
    main()
