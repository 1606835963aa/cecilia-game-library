"""用 Edge 加载两套皮肤，在独立设置和数据库中打开设置页。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit


@unittest.skipUnless(os.getenv("CECILIA_UI_TEST") == "1", "需要启用 Edge 页面检查")
class BrowserThemeTests(unittest.TestCase):
    def test_home_and_settings_in_each_theme(self):
        from fastapi.testclient import TestClient
        from playwright.sync_api import sync_playwright
        import auto_extract
        import game_manager as manager
        import library

        base = Path(__file__).resolve().parents[1] / "tmp"
        if not base.exists():
            base.mkdir()
            self.addCleanup(base.rmdir)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=base)))
        self.enterContext(patch.object(library, "DB_PATH", root / "library.db"))
        self.enterContext(patch.object(auto_extract, "CONFIG_PATH", root / "config.json"))
        library.init_db()
        client = self.enterContext(TestClient(manager.app, base_url="http://localhost"))
        browser = self.enterContext(sync_playwright()).chromium.launch(channel="msedge")
        self.addCleanup(browser.close)
        colors = set()
        for theme in manager.THEMES:
            with self.subTest(theme=theme), patch.object(manager, "load_config", return_value={"theme": theme}):
                page = browser.new_page(viewport={"width": 1280, "height": 800})
                errors = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))

                def serve(route):
                    request = route.request
                    url = urlsplit(request.url)
                    if url.netloc != "localhost":
                        route.abort()
                        return
                    response = client.request(request.method, request.url, headers=request.headers,
                                              content=request.post_data_buffer)
                    route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

                try:
                    page.route("**/*", serve)
                    page.goto("http://localhost/")
                    page.locator("#view > *").first.wait_for()
                    self.assertEqual(page.locator("html").get_attribute("data-theme"), theme)
                    colors.add(page.locator("body").evaluate("el => getComputedStyle(el).backgroundColor"))
                    page.locator('[data-nav="settings"]').click()
                    radio = page.locator(f'input[name="theme"][value="{theme}"]')
                    radio.wait_for(state="attached")
                    self.assertTrue(radio.is_checked())
                    page.screenshot(path=root / f"{theme}.png")
                    self.assertFalse(errors, errors)
                finally:
                    page.close()
        self.assertEqual(len(colors), len(manager.THEMES))
