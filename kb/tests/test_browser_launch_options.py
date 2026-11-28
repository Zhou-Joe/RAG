"""浏览器启动参数：显式指定的可执行文件优先，容器里不启用 Chromium 的沙箱。"""
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from kb.browser_runtime import launch_options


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

    @unittest.skipUnless(os.name=='nt','Edge 只在 Windows 上')
    def test_windows_without_an_override_keeps_using_edge_and_its_sandbox(self):
        with patch.dict(os.environ,{},clear=True), patch('kb.browser_runtime.running_as_root',return_value=False):
            options=launch_options()
        self.assertEqual(options['channel'],'msedge')
        self.assertNotIn('executable_path',options)
        self.assertNotIn('--no-sandbox',options['args'])
