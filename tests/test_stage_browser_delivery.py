"""Stage task controls in the real prebuilt dashboard, using an isolated local project."""
import unittest

from synodx.orchestration.scheduler.feature_lifecycle import read_feature
from tests import test_frontend_f3_workbench_tasks_e2e as workbench


class StageDeliveryTests(unittest.TestCase, workbench._SandboxServerMixin, workbench._BrowserHelpersMixin):
    @classmethod
    def setUpClass(cls):
        workbench.FrontendF3WorkbenchTasksE2ETests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        workbench.FrontendF3WorkbenchTasksE2ETests.tearDownClass.__func__(cls)

    def setUp(self):
        self._init_sandbox(register_two=True)
        self.addCleanup(self._cleanup_sandbox)
        self.base = self._start_server(enable_device_pairing=True, secure_transport=False)

    def test_reconnect_preserves_five_distinct_events(self):
        from playwright.sync_api import expect
        _, page = self._new_page()
        self._open_app(page)
        self._open_tasks(page)

        def control(name):
            return page.get_by_test_id("f3-feature-" + name)

        def query():
            control("toggle-btn").click()
            control("task-id-input").fill("feature-journey")
            control("query-btn").click()

        query()
        control("create-btn").click()
        expect(control("event-row")).to_have_count(1)
        control("plan-sha-input").fill("c" * 64)
        control("bind-btn").click()
        expect(control("event-row")).to_have_count(2)
        control("pause-btn").click()
        expect(control("resume-btn")).to_be_visible()
        control("resume-btn").click()
        expect(control("event-row")).to_have_count(4)
        control("request-acceptance-btn").click()
        expect(control("event-row")).to_have_count(5)
        current = read_feature(self.root_a, task_id="feature-journey")
        self.assertEqual(current["snapshot"]["state"], "acceptance_requested")
        self.assertEqual(current["revision"], 5)
        for width in (390, 1280):
            page.set_viewport_size(dict(width=width, height=840))
            control("content").wait_for()
            page.wait_for_function("() => document.fonts.status === 'loaded' && "
                                   "document.documentElement.scrollWidth <= window.innerWidth")
        page.reload()
        if not control("toggle-btn").count():
            self._open_tasks(page)
        query()
        expect(control("event-row")).to_have_count(5)
        self.assertEqual(read_feature(self.root_a, task_id="feature-journey")["revision"], 5)
