from unittest.mock import patch

from django.db import OperationalError
from django.test import SimpleTestCase

from kb.db_retry import BUSY_MESSAGE, is_lock_error, retry_on_db_lock


def _locked() -> OperationalError:
    return OperationalError('database is locked', None, None)


class DbLockRetryTests(SimpleTestCase):
    def test_only_lock_errors_are_retried(self):
        self.assertTrue(is_lock_error(_locked()))
        self.assertTrue(is_lock_error(OperationalError('database is busy')))
        self.assertFalse(is_lock_error(OperationalError('FOREIGN KEY constraint failed')))

    def test_transient_lock_is_retried_and_result_returned(self):
        calls = {'n': 0}

        @retry_on_db_lock(attempts=4, base_delay=0)
        def work():
            calls['n'] += 1
            if calls['n'] < 3:
                raise _locked()
            return 'created'

        with patch('kb.db_retry.time.sleep') as sleep:
            self.assertEqual(work(), 'created')
        self.assertEqual(calls['n'], 3)
        self.assertEqual(sleep.call_count, 2)   # 前两次失败各退避一次

    def test_exhausted_retries_become_a_readable_message_not_a_500(self):
        @retry_on_db_lock(attempts=3, base_delay=0)
        def work():
            raise _locked()

        with patch('kb.db_retry.time.sleep'):
            with self.assertRaises(ValueError) as ctx:
                work()
        self.assertEqual(str(ctx.exception), BUSY_MESSAGE)

    def test_non_lock_operational_error_propagates_immediately(self):
        calls = {'n': 0}

        @retry_on_db_lock(attempts=4, base_delay=0)
        def work():
            calls['n'] += 1
            raise OperationalError('UNIQUE constraint failed: kb_document.id')

        with patch('kb.db_retry.time.sleep') as sleep:
            with self.assertRaises(OperationalError):
                work()
        self.assertEqual(calls['n'], 1)         # 不重试
        self.assertEqual(sleep.call_count, 0)

    def test_upload_helper_is_guarded_so_folder_uploads_survive_a_busy_db(self):
        from kb import views

        self.assertTrue(hasattr(views._create_manual_document, '__wrapped__'),
                        '上传必须走 retry_on_db_lock，否则锁冲突直接 500')

    def test_busy_timeout_is_long_enough_for_a_batch_of_indexing_writes(self):
        from django.conf import settings

        self.assertGreaterEqual(settings.DATABASES['default']['OPTIONS']['timeout'], 60)
