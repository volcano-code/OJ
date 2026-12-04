"""Exercise the real AlgoNote frontend with an isolated, in-memory API.

Run from any directory with Python and Playwright already installed::

    python3 verification/random_practice_browser.py

ALGONOTE_BROWSER_ARTIFACTS selects the result/screenshot directory; otherwise a
new temporary directory is created. ALGONOTE_BROWSER_EXECUTABLE can select an
existing Chromium binary. No model credentials, Docker, database, or extra
runtime dependencies are used. A local static server is started automatically;
ALGONOTE_TEST_BASE_URL can instead point to an existing static server.
"""

from __future__ import annotations

import functools
import json
import os
from pathlib import Path
import re
import shutil
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import tempfile
import threading
import time
import unittest
from urllib.parse import parse_qs, urlparse

from playwright.sync_api import expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
ARTIFACTS = Path(os.environ.get("ALGONOTE_BROWSER_ARTIFACTS") or
                 tempfile.mkdtemp(prefix="algonote-random-browser-"))
ARTIFACTS.mkdir(parents=True, exist_ok=True)


def problem(pid, title, *, source="leetcode", mastery="new", tags=None,
            language="python", mode="function"):
    return {
        "id": pid, "revision": 1, "title": title, "source": source,
        "source_url": "", "difficulty": "medium", "tags": tags or [],
        "statement": "给定一个整数数组，完成练习。请先独立思考，再查看答案。",
        "mode": mode, "mastery": mastery, "notes": "练习笔记",
        "references": {language: f"SECRET_REFERENCE_{pid}"},
        "templates": {language: (f"# TEMPLATE_{pid}\npass\n" if language == "python"
                                  else f"// TEMPLATE_{pid}\nint main() {{}}\n")},
        "signature": {"name": "solve", "class_name": "Solution",
                      "parameters": [{"name": "nums", "type": "int[]"}],
                      "returns": "int"},
        "comparison": "exact",
        "tests": [{"name": "样例", "input": [[1, 2]], "expected": 3,
                   "sample": True}],
        "created_at": "2026-12-04T01:00:00Z",
        "updated_at": "2026-12-04T01:00:00Z",
    }


def fixtures():
    return [
        problem("alpha", "两数之和", tags=["数组", "哈希表"]),
        problem("beta", "二叉树层序遍历", mastery="review", tags=["树", "广度优先"]),
        problem("gamma", "数组区间和", source="nowcoder", mastery="mastered",
                tags=["数组", "前缀和"], language="cpp", mode="stdin"),
    ]


class MockAPI:
    """Routes can be held and released explicitly to reproduce stale responses."""

    def __init__(self):
        self.items = fixtures()
        self.requests = []
        self.drafts = {}
        self.hold_queries = set()
        self.pending_queries = {}
        self.hold_details = False
        self.pending_details = []
        self.fail_next_list = False
        self.unexpected = []

    @staticmethod
    def reply(route, body, status=200):
        route.fulfill(status=status, content_type="application/json",
                      body=json.dumps(body, ensure_ascii=False))

    def listing(self, params):
        value = lambda name: params.get(name, [""])[0]
        q, source, mastery, tag = map(value, ("q", "source", "mastery", "tag"))
        selected = []
        for item in self.items:
            text = " ".join([item["title"], *item["tags"], item["notes"]]).casefold()
            if q.casefold() not in text or (source and item["source"] != source):
                continue
            if (mastery and item["mastery"] != mastery) or (tag and tag not in item["tags"]):
                continue
            selected.append({k: item[k] for k in (
                "id", "revision", "title", "source", "source_url", "difficulty",
                "tags", "mode", "mastery", "created_at", "updated_at"
            )} | {"languages": list(item["references"]), "test_count": len(item["tests"])})
        return {"items": selected, "total": len(selected)}

    def route(self, route):
        request = route.request
        parsed = urlparse(request.url)
        path, params = parsed.path, parse_qs(parsed.query)
        self.requests.append((request.method, path, params))
        if path == "/api/health":
            return self.reply(route, {"runner": {"available": True},
                                     "ai": {"configured": False}, "auth_required": False})
        if path == "/api/problems" and request.method == "GET":
            body = self.listing(params)
            query = params.get("q", [""])[0]
            if self.fail_next_list:
                self.fail_next_list = False
                return self.reply(route, {"detail": "临时读取失败，请重试"}, 503)
            if query in self.hold_queries:
                self.pending_queries.setdefault(query, []).append((route, body))
                return
            return self.reply(route, body)
        parts = path.strip("/").split("/")
        if len(parts) >= 3 and parts[:2] == ["api", "problems"]:
            pid = parts[2]
            item = next((p for p in self.items if p["id"] == pid), None)
            if item is None:
                return self.reply(route, {"detail": "题目不存在"}, 404)
            if len(parts) == 3 and request.method == "GET":
                if self.hold_details:
                    self.pending_details.append((route, item))
                    return
                return self.reply(route, item)
            if len(parts) == 5 and parts[3] == "drafts":
                key = (pid, parts[4])
                if request.method == "PUT":
                    data = request.post_data_json
                    self.drafts[key] = {
                        "problem_id": pid, "language": parts[4],
                        "code": data["code"], "problem_revision": data["problem_revision"],
                        "updated_at": "2026-12-04T02:00:00Z",
                    }
                return self.reply(route, self.drafts.get(key, {
                    "problem_id": pid, "language": parts[4], "code": "",
                    "problem_revision": 1, "updated_at": None,
                }))
            if len(parts) == 4 and parts[3] in {"explanations", "attempts"}:
                return self.reply(route, {"items": []})
        self.unexpected.append(f"{request.method} {path}")
        self.reply(route, {"detail": "Unexpected mock request"}, 501)

    def release_query(self, query):
        for route, body in self.pending_queries.pop(query, []):
            self.reply(route, body)

    def release_details(self):
        self.hold_details = False
        for route, body in self.pending_details:
            self.reply(route, body)
        self.pending_details.clear()


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


class RandomPracticeBrowser(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.base = os.environ.get("ALGONOTE_TEST_BASE_URL", "").rstrip("/")
        if not cls.base:
            handler = functools.partial(QuietHandler, directory=str(ROOT / "algonote"))
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            cls.addClassCleanup(server.server_close)
            cls.addClassCleanup(server.shutdown)
            cls.base = f"http://127.0.0.1:{server.server_port}"
        cls.pw = sync_playwright().start()
        cls.addClassCleanup(cls.pw.stop)
        configured = os.environ.get("ALGONOTE_BROWSER_EXECUTABLE")
        candidates = ([configured] if configured else
                      [None, *filter(None, (shutil.which("chromium"),
                                            shutil.which("chromium-browser"),
                                            shutil.which("google-chrome")))])
        errors = []
        for executable in candidates:
            try:
                options = {"headless": True}
                if executable:
                    options["executable_path"] = executable
                cls.browser = cls.pw.chromium.launch(**options)
                cls.addClassCleanup(cls.browser.close)
                print(f"Browser: Chromium {cls.browser.version}", flush=True)
                break
            except Exception as error:
                errors.append(f"{executable or 'Playwright Chromium'}: {error}")
        else:
            raise RuntimeError("No usable Chromium binary. Set ALGONOTE_BROWSER_EXECUTABLE "
                               "to an installed binary or provision Playwright Chromium.\n" +
                               "\n".join(errors))

    def setUp(self):
        self.context = self.browser.new_context(viewport={"width": 1440, "height": 1080})
        self.addCleanup(self.context.close)
        # Exercise no-immediate-repeat even when the random value repeats.
        self.context.add_init_script("Math.random = () => 0;")
        self.api = MockAPI()
        self.context.route("**/api/**", self.api.route)
        self.page = self.context.new_page()
        self.page.set_default_timeout(6000)
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))

    def tearDown(self):
        self.assertEqual(self.errors, [], "Browser JavaScript errors")
        self.assertEqual(self.api.unexpected, [], "Unmocked API calls")

    @property
    def random_button(self):
        return self.page.get_by_role("button", name="随机练一题 →", exact=True)

    @property
    def hint(self):
        return self.page.locator("#random-practice-hint")

    def open_library(self):
        self.page.goto(self.base + "/static/index.html")
        expect(self.random_button).to_be_visible()

    def wait_until(self, condition, message):
        deadline = time.monotonic() + 6
        while not condition() and time.monotonic() < deadline:
            self.page.wait_for_timeout(15)
        self.assertTrue(condition(), message)

    def draw(self):
        self.random_button.click()
        expect(self.page).to_have_url(re.compile(r"#practice/[^/]+$"))
        expect(self.page.get_by_role("textbox", name="练习代码", exact=True)).to_be_visible()
        pid = urlparse(self.page.url).fragment.split("/")[1]
        self.assertIn(pid, {p["id"] for p in self.api.items})
        expect(self.page.locator(".answer-reveal")).to_have_js_property("open", False)
        self.assertFalse(any(path.endswith("/explanations") for _, path, _ in self.api.requests))
        self.assertNotIn("SECRET_REFERENCE", self.page.locator("body").inner_text())
        return pid

    def return_to_library(self):
        self.page.locator("#nav-library").click()
        expect(self.random_button).to_be_visible()
        expect(self.random_button).to_be_enabled()

    def test_empty_library_disables_random(self):
        self.api.items = []
        self.open_library()
        expect(self.random_button).to_be_disabled()
        expect(self.page.get_by_role("button", name="录入第一道题", exact=True)).to_be_visible()
        self.assertTrue(self.hint.inner_text().strip())

    def test_single_problem_uses_template_and_hides_answer(self):
        self.api.items = self.api.items[:1]
        self.open_library()
        expect(self.random_button).to_be_enabled()
        self.assertEqual(self.draw(), "alpha")
        expect(self.page.get_by_role("textbox", name="练习代码", exact=True)).to_have_value(
            self.api.items[0]["templates"]["python"])
        self.return_to_library()
        self.assertEqual(self.draw(), "alpha")

    def test_existing_cpp_draft_is_restored(self):
        self.api.items = self.api.items[2:]
        code = "// 我的上次草稿\nint main() { return 0; }\n"
        self.api.drafts[("gamma", "cpp")] = {
            "problem_id": "gamma", "language": "cpp", "code": code,
            "problem_revision": 1, "updated_at": "2026-12-04T01:20:00Z",
        }
        self.open_library()
        self.assertEqual(self.draw(), "gamma")
        expect(self.page.get_by_role("textbox", name="练习代码", exact=True)).to_have_value(code)

    def test_whole_library_does_not_repeat_previous_problem(self):
        self.open_library()
        expect(self.hint).to_contain_text("3 道题")
        previous = None
        for _ in range(5):
            current = self.draw()
            self.assertNotEqual(current, previous)
            previous = current
            self.return_to_library()

    def test_filters_constrain_pool_and_survive_return(self):
        self.open_library()
        source = self.page.get_by_label("按来源筛选", exact=True)
        mastery = self.page.get_by_label("按掌握状态筛选", exact=True)
        tag = self.page.get_by_label("按标签筛选", exact=True)
        search = self.page.get_by_label("搜索题目", exact=True)
        source.select_option("nowcoder")
        mastery.select_option("mastered")
        tag.fill("数组")
        search.fill("区间")
        expect(self.random_button).to_be_enabled()
        expect(self.page.locator(".problem-card")).to_have_count(1)
        expect(self.hint).to_contain_text("当前筛选的 1 道题")
        self.assertEqual(self.draw(), "gamma")
        self.return_to_library()
        expect(source).to_have_value("nowcoder")
        expect(mastery).to_have_value("mastered")
        expect(tag).to_have_value("数组")
        expect(search).to_have_value("区间")
        self.assertEqual(self.draw(), "gamma")

    def test_edited_draft_survives_return_and_another_random_draw(self):
        self.api.items = self.api.items[:1]
        self.open_library()
        self.assertEqual(self.draw(), "alpha")
        code = "# 独立练习的新草稿\nresult = 42\n"
        self.page.get_by_role("textbox", name="练习代码", exact=True).fill(code)
        self.return_to_library()
        self.assertEqual(self.api.drafts[("alpha", "python")]["code"], code)
        self.assertEqual(self.draw(), "alpha")
        expect(self.page.get_by_role("textbox", name="练习代码", exact=True)).to_have_value(code)

    def test_no_filter_matches_disables_random_without_fallback(self):
        self.open_library()
        self.page.get_by_label("搜索题目", exact=True).fill("没有任何匹配的题目")
        self.assertTrue(self.random_button.is_disabled(), "Must disable during debounce")
        expect(self.page.get_by_role("button", name="清除筛选", exact=True)).to_be_visible()
        expect(self.random_button).to_be_disabled()
        self.assertEqual(self.page.locator(".problem-card").count(), 0)

    def test_stale_response_during_debounce_cannot_enable_old_pool(self):
        self.open_library()
        search = self.page.get_by_label("搜索题目", exact=True)
        self.api.hold_queries.update({"数组", "层序"})
        search.fill("数组")
        self.wait_until(lambda: "数组" in self.api.pending_queries, "Old query not observed")
        search.fill("层序")
        self.assertTrue(self.random_button.is_disabled())
        self.api.release_query("数组")
        self.page.wait_for_timeout(35)
        self.assertTrue(self.random_button.is_disabled(), "Old reply re-enabled random during debounce")
        self.wait_until(lambda: "层序" in self.api.pending_queries, "Latest query not observed")
        self.api.release_query("层序")
        expect(self.random_button).to_be_enabled()
        self.assertEqual(self.draw(), "beta")

    def test_out_of_order_responses_leave_newest_pool_active(self):
        self.open_library()
        search = self.page.get_by_label("搜索题目", exact=True)
        self.api.hold_queries.update({"数组", "层序"})
        search.fill("数组")
        self.wait_until(lambda: "数组" in self.api.pending_queries, "First query not observed")
        search.fill("层序")
        self.wait_until(lambda: "层序" in self.api.pending_queries, "Second query not observed")
        self.api.release_query("层序")
        expect(self.random_button).to_be_enabled()
        self.api.release_query("数组")
        self.page.wait_for_timeout(35)
        expect(self.page.locator(".problem-card")).to_have_count(1)
        self.assertEqual(self.draw(), "beta")

    def test_slow_initial_list_does_not_lock_filtered_practice(self):
        self.api.hold_queries.add("")
        self.open_library()
        self.wait_until(lambda: "" in self.api.pending_queries, "Initial list not observed")
        self.page.get_by_label("搜索题目", exact=True).fill("层序")
        expect(self.random_button).to_be_enabled()
        self.assertEqual(self.draw(), "beta")
        self.api.release_query("")
        self.page.wait_for_timeout(35)
        expect(self.page).to_have_url(re.compile(r"#practice/beta$"))
        expect(self.page.locator(".answer-reveal")).to_have_js_property("open", False)

    def test_double_click_starts_only_one_practice_navigation(self):
        self.open_library()
        expect(self.random_button).to_be_enabled()
        self.api.hold_details = True
        self.random_button.evaluate("button => { button.click(); button.click(); }")
        self.wait_until(lambda: bool(self.api.pending_details), "Practice request not observed")
        self.page.wait_for_timeout(35)
        self.assertEqual(len(self.api.pending_details), 1)
        self.api.release_details()
        expect(self.page.get_by_role("textbox", name="练习代码", exact=True)).to_be_visible()

    def test_late_list_response_does_not_replace_new_page(self):
        self.open_library()
        self.api.hold_queries.add("数组")
        self.page.get_by_label("搜索题目", exact=True).fill("数组")
        self.wait_until(lambda: "数组" in self.api.pending_queries, "List query not observed")
        self.page.locator("#nav-new").click()
        expect(self.page).to_have_url(re.compile(r"#new$"))
        self.api.release_query("数组")
        self.page.wait_for_timeout(35)
        expect(self.page).to_have_url(re.compile(r"#new$"))
        expect(self.random_button).to_have_count(0)

    def test_failed_list_load_can_retry(self):
        self.api.fail_next_list = True
        self.open_library()
        expect(self.random_button).to_be_disabled()
        retry = self.page.get_by_role("button", name="重新加载", exact=True)
        expect(retry).to_be_visible()
        retry.click()
        expect(self.random_button).to_be_enabled()
        self.draw()

    def test_desktop_and_mobile_layout(self):
        self.open_library()
        expect(self.random_button).to_be_enabled()
        for label, width, height in (("desktop", 1440, 1080), ("mobile", 390, 844)):
            self.page.set_viewport_size({"width": width, "height": height})
            self.page.wait_for_timeout(60)
            dimensions = self.page.evaluate("""() => ({
                viewport: window.innerWidth,
                document: document.documentElement.scrollWidth,
                body: document.body.scrollWidth
            })""")
            self.assertLessEqual(max(dimensions["document"], dimensions["body"]),
                                 dimensions["viewport"] + 1, dimensions)
            bounds = self.random_button.bounding_box()
            self.assertIsNotNone(bounds)
            self.assertGreaterEqual(bounds["x"], 0)
            self.assertLessEqual(bounds["x"] + bounds["width"], width + 1)
            self.page.screenshot(path=str(ARTIFACTS / f"random-practice-{label}.png"),
                                 full_page=True)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(RandomPracticeBrowser)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    report = {
        "tests_run": result.testsRun, "success": result.wasSuccessful(),
        "failures": [{"test": str(test), "detail": detail} for test, detail in result.failures],
        "errors": [{"test": str(test), "detail": detail} for test, detail in result.errors],
        "artifacts": str(ARTIFACTS),
        "api": "mocked; no live AI or Docker calls",
    }
    (ARTIFACTS / "browser-results.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Artifacts: {ARTIFACTS}", flush=True)
    raise SystemExit(0 if result.wasSuccessful() else 1)
