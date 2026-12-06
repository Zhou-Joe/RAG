"""浏览器启动参数：显式指定的可执行文件优先，容器里不启用 Chromium 的沙箱。"""
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from django.test import SimpleTestCase
from playwright.async_api import Error

from kb.browser_runtime import BrowserSession, _launch_chromium, launch_options


class LaunchOptionsTests(SimpleTestCase):
    # clear=True：本机自己设的 FOS_BROWSER_* 不能漏进用例
    def test_explicit_executable_is_used_and_the_sandbox_stays_on_for_an_ordinary_user(self):
        with patch.dict(os.environ,{'FOS_BROWSER_EXECUTABLE':'/usr/bin/chromium'},clear=True), patch('kb.browser_runtime.running_as_root',return_value=False):
            options=launch_options()
        self.assertEqual(options['executable_path'],'/usr/bin/chromium')
        self.assertNotIn('channel',options)
        self.assertNotIn('--no-sandbox',options['args'])

    def test_root_or_the_flag_disables_the_sandbox(self):
        for environment,root in (({},True),({'FOS_BROWSER_NO_SANDBOX':'1'},False)):
            with self.subTest(environment=environment,root=root), patch.dict(os.environ,environment,clear=True), \
                 patch('kb.browser_runtime.running_as_root',return_value=root):
                self.assertIn('--no-sandbox',launch_options()['args'])

    async def test_missing_playwright_builds_use_installed_chrome_in_the_same_call(self):
        missing = Error("Executable doesn't exist at /cache/browser")
        browser = object()
        chromium = Mock(launch=AsyncMock(side_effect=[missing, missing, browser]))
        with patch('kb.browser_runtime.launch_options', return_value={'headless': True, 'args': ['--test-argument']}):
            self.assertIs(await _launch_chromium(chromium), browser)
        calls = chromium.launch.await_args_list
        self.assertEqual([call.kwargs.get('channel') for call in calls], [None, 'chromium', 'chrome'])
        self.assertTrue(all(call.kwargs['args'] == ['--test-argument'] for call in calls))

    async def test_distro_chromium_is_used_when_browser_channels_are_missing(self):
        missing = Error("Chromium distribution 'chrome' is not found at /opt/google/chrome")
        browser = object()
        chromium = Mock(launch=AsyncMock(side_effect=[missing] * 4 + [browser]))
        with patch('kb.browser_runtime.launch_options', return_value={'headless': True}), \
             patch('kb.browser_runtime.shutil.which', side_effect=['/usr/bin/chromium', None]):
            self.assertIs(await _launch_chromium(chromium), browser)
        self.assertEqual(chromium.launch.await_args.kwargs['executable_path'], '/usr/bin/chromium')

    async def test_explicit_missing_path_and_other_launch_errors_are_reported(self):
        chromium = Mock(launch=AsyncMock(side_effect=Error("Executable doesn't exist at /pinned/browser")))
        with patch('kb.browser_runtime.launch_options', return_value={'executable_path': '/pinned/browser'}):
            with self.assertRaisesMessage(ValueError, 'FOS_BROWSER_EXECUTABLE'):
                await _launch_chromium(chromium)
        chromium.launch.assert_awaited_once()
        chromium.launch = AsyncMock(side_effect=Error('Missing a shared library'))
        with patch('kb.browser_runtime.launch_options', return_value={'headless': True}):
            with self.assertRaisesMessage(Error, 'Missing a shared library'):
                await _launch_chromium(chromium)
        chromium.launch.assert_awaited_once()

    async def test_missing_browsers_release_the_driver_before_a_retry(self):
        chromium = Mock(launch=AsyncMock(side_effect=Error("Executable doesn't exist at /cache/browser")))
        driver = Mock(stop=AsyncMock(), chromium=chromium)
        session = BrowserSession.__new__(BrowserSession)
        session.page = session.context = session.browser = session.playwright = None
        with patch('playwright.async_api.async_playwright', return_value=Mock(start=AsyncMock(return_value=driver))), \
             patch('kb.browser_runtime.launch_options', return_value={'headless': True}), \
             patch('kb.browser_runtime.shutil.which', return_value=None):
            for _ in range(2):
                with self.assertRaisesMessage(ValueError, 'python -m playwright install chromium'):
                    await session._open()
                self.assertIsNone(session.playwright)
        self.assertEqual(driver.stop.await_count, 2)

    @unittest.skipUnless(os.name=='nt','Edge 只在 Windows 上')
    def test_windows_without_an_override_keeps_using_edge_and_its_sandbox(self):
        with patch.dict(os.environ,{},clear=True), patch('kb.browser_runtime.running_as_root',return_value=False):
            options=launch_options()
        self.assertEqual(options['channel'],'msedge')
        self.assertNotIn('executable_path',options)
        self.assertNotIn('--no-sandbox',options['args'])
