"""恢复包里的 data/secrets（凭据加密密钥）随库一起换入；包里没有的文件保留现有。"""
import os
import stat
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from django.core.management import call_command, CommandError
from django.test import SimpleTestCase, override_settings

from kb import restore


def _package(path, entries):
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in entries.items():
            archive.writestr(name, data)


class RestorePackageTests(SimpleTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        override = override_settings(DATA_ROOT=self.root, DATA_DIR=self.root / 'data')
        override.enable()
        self.addCleanup(override.disable)
        for name, data in (('secrets/feed-credentials.key', b'OLD-KEY'), ('chroma/old/records', b'old'),
                           ('doc_meta/d1', b'{}'), ('keyword.db', b'old kw'), ('keyword.db-wal', b'old wal')):
            target = self.root / 'data' / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        (self.root / 'db.sqlite3').write_bytes(b'old db')

    def _apply(self, entries, keyword=b'new kw'):
        package = self.root / 'db.zip'
        files = {'db/db.sqlite3': b'new db', **entries}
        if keyword is not None:
            files['db/keyword.db'] = keyword
        _package(package, files)
        restore._apply_db_zip(package)
        restore._swap_db_stage()

    def test_key_in_the_package_replaces_the_local_one(self):
        self._apply({'data/chroma/new/records': b'new', 'data/doc_meta/d2': b'{"page": 1}',
                     'data/secrets/feed-credentials.key': b'NEW-KEY'})
        data = self.root / 'data'
        self.assertEqual((data / 'secrets' / 'feed-credentials.key').read_bytes(), b'NEW-KEY')
        self.assertEqual((data / 'chroma' / 'new' / 'records').read_bytes(), b'new')
        self.assertFalse((data / 'chroma' / 'old').exists())
        self.assertEqual([p.name for p in (data / 'doc_meta').iterdir()], ['d2'])
        old = self.root / 'restore' / 'old_db'
        self.assertEqual((old / 'secrets' / 'feed-credentials.key').read_bytes(), b'OLD-KEY')
        self.assertEqual((old / 'doc_meta' / 'd1').read_bytes(), b'{}')

    def test_fresh_destination_accepts_the_database_and_keyword_index(self):
        destination = self.root / 'fresh-data'
        with override_settings(DATA_DIR=destination):
            self._apply({})
        self.assertEqual((destination / 'keyword.db').read_bytes(), b'new kw')

    def test_restart_after_partial_swap_keeps_backup_and_finishes_restore(self):
        package = self.root / 'db.zip'
        _package(package, {'db/db.sqlite3': b'new db', 'db/keyword.db': b'new kw'})
        restore._apply_db_zip(package)
        rename = Path.rename
        def fail_keyword_install(path, dest):
            if path == self.root / 'restore/stage_db/keyword.db':
                raise OSError('locked destination')
            return rename(path, dest)

        with patch.object(Path, 'rename', fail_keyword_install), self.assertRaises(CommandError):
            call_command('finalize_restore', verbosity=0)
        self.assertTrue((self.root / 'restore/PENDING_db').exists())
        call_command('finalize_restore', verbosity=0)
        self.assertFalse((self.root / 'restore/PENDING_db').exists())
        self.assertEqual((self.root / 'restore/old_db/db.sqlite3').read_bytes(), b'old db')
        self.assertEqual((self.root / 'restore/old_db/keyword.db').read_bytes(), b'old kw')
        self.assertEqual((self.root / 'data/keyword.db').read_bytes(), b'new kw')

    def test_package_without_data_keeps_local_index_and_key(self):
        self._apply({})
        data = self.root / 'data'
        self.assertEqual((data / 'secrets' / 'feed-credentials.key').read_bytes(), b'OLD-KEY')
        self.assertEqual((data / 'chroma' / 'old' / 'records').read_bytes(), b'old')
        self.assertEqual((data / 'doc_meta' / 'd1').read_bytes(), b'{}')
        self.assertFalse((self.root / 'restore' / 'old_db' / 'secrets').exists())

    def test_keyword_index_in_the_package_takes_its_old_wal_with_it(self):
        self._apply({})
        data = self.root / 'data'
        self.assertEqual((data / 'keyword.db').read_bytes(), b'new kw')
        self.assertFalse((data / 'keyword.db-wal').exists())  # 旧 WAL 回放到新库上会写坏它
        self.assertEqual((self.root / 'restore' / 'old_db' / 'keyword.db-wal').read_bytes(), b'old wal')

    def test_database_only_package_keeps_the_local_keyword_index(self):
        self._apply({}, keyword=None)
        data = self.root / 'data'
        self.assertEqual((data / 'keyword.db').read_bytes(), b'old kw')
        self.assertEqual((data / 'keyword.db-wal').read_bytes(), b'old wal')
        self.assertFalse((self.root / 'restore' / 'old_db' / 'keyword.db').exists())

    def test_key_only_package_swaps_the_key_and_nothing_else(self):
        backup = self.root / 'restore' / 'old_db'
        backup.mkdir(parents=True)
        (backup / 'db.sqlite3').write_bytes(b'backup of an earlier restore')
        package = self.root / 'key.zip'
        _package(package, {'data/secrets/feed-credentials.key': b'NEW-KEY'})
        restore._apply_db_zip(package)
        restore._swap_db_stage()
        data = self.root / 'data'
        self.assertEqual((data / 'secrets' / 'feed-credentials.key').read_bytes(), b'NEW-KEY')
        self.assertEqual((self.root / 'db.sqlite3').read_bytes(), b'old db')
        self.assertEqual((data / 'keyword.db').read_bytes(), b'old kw')
        self.assertEqual((data / 'keyword.db-wal').read_bytes(), b'old wal')
        self.assertEqual((data / 'chroma' / 'old' / 'records').read_bytes(), b'old')
        self.assertEqual((data / 'doc_meta' / 'd1').read_bytes(), b'{}')
        self.assertEqual((backup / 'db.sqlite3').read_bytes(), b'backup of an earlier restore')
        self.assertEqual((backup / 'secrets' / 'feed-credentials.key').read_bytes(), b'OLD-KEY')
        restore._apply_db_zip(package)  # 同一个包再换一次：上一把钥匙的备份让位
        restore._swap_db_stage()
        self.assertEqual((data / 'secrets' / 'feed-credentials.key').read_bytes(), b'NEW-KEY')
        self.assertEqual((backup / 'db.sqlite3').read_bytes(), b'backup of an earlier restore')

    def test_package_with_neither_database_nor_key_is_rejected(self):
        package = self.root / 'index-only.zip'
        _package(package, {'data/chroma/new/records': b'new'})
        with self.assertRaises(RuntimeError):
            restore._apply_db_zip(package)
        self.assertFalse((self.root / 'restore' / 'PENDING_db').exists())

    @unittest.skipIf(os.name != 'posix', '权限位只在 POSIX 上有意义')
    def test_restored_key_is_readable_by_its_owner_only(self):
        self._apply({'data/secrets/feed-credentials.key': b'NEW-KEY'})
        secrets = self.root / 'data' / 'secrets'
        self.assertEqual(stat.S_IMODE(secrets.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((secrets / 'feed-credentials.key').stat().st_mode), 0o600)
