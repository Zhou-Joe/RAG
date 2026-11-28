"""SQLite 写锁在事务开始时取得：先读后写的事务遇到别的连接抢先提交时等它写完，而不是报 database is locked。"""
from pathlib import Path
import tempfile
import threading

from django.db import connections
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.db.utils import OperationalError
from django.test import SimpleTestCase


def session(settings, alias):
    """当前线程自己的连接。atomic() 和 transaction.atomic() 走同一条路：关 autocommit 时显式发 BEGIN <transaction_mode>。"""
    connection = DatabaseWrapper(settings, alias=alias)

    def atomic(work):
        connection.set_autocommit(False, force_begin_transaction_with_broken_autocommit=True)
        try:
            result = work()
        except BaseException:
            connection.rollback()
            raise
        connection.commit()
        return result
    return connection, atomic


def read_then_write_race(options):
    """两个连接连同一个临时库，用应用的连接选项。A 先读后写；B 在 A 读完时写一行并提交。
    返回 (A 的结果, B 的结果, 库里的行)。"""
    outcome, rows = {}, []
    read_done, b_done = threading.Event(), threading.Event()

    def run(alias, work, settings):
        connection, atomic = session(settings, alias)
        try:
            work(connection, atomic)
            outcome[alias] = 'ok'
        except OperationalError as error:
            outcome[alias] = str(error)
        finally:
            connection.close()

    def a(connection, atomic):
        with connection.cursor() as cursor:
            cursor.execute('CREATE TABLE probe (name TEXT)')

        def body():
            with connection.cursor() as cursor:
                cursor.execute('SELECT count(*) FROM probe')
            read_done.set()
            # 默认的 DEFERRED 下 B 立刻写得完；IMMEDIATE 下 B 被挡到 A 提交，这里等不到，超时后接着写。
            b_done.wait(0.5)
            with connection.cursor() as cursor:
                cursor.execute("INSERT INTO probe (name) VALUES ('a')")
        atomic(body)

    def b(connection, atomic):
        read_done.wait(5)
        atomic(lambda: connection.cursor().execute("INSERT INTO probe (name) VALUES ('b')"))
        b_done.set()

    with tempfile.TemporaryDirectory() as folder:
        settings = dict(connections.settings['default'], NAME=str(Path(folder) / 'race.sqlite3'),
                        OPTIONS=dict(options))
        threads = [threading.Thread(target=run, args=('first', a, settings)),
                   threading.Thread(target=run, args=('second', b, settings))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        check = DatabaseWrapper(settings, alias='check')
        try:
            with check.cursor() as cursor:
                rows.extend(name for (name,) in cursor.execute('SELECT name FROM probe ORDER BY rowid'))
        finally:
            check.close()
    return outcome.get('first', 'no result'), outcome.get('second', 'no result'), rows


class DatabaseTransactionModeTests(SimpleTestCase):
    def test_read_then_write_waits_for_the_other_writer(self):
        first, second, rows = read_then_write_race(connections.settings['default']['OPTIONS'])
        self.assertEqual((first, second), ('ok', 'ok'))
        self.assertEqual(rows, ['a', 'b'])

    def test_without_transaction_mode_the_same_interleaving_fails_at_once(self):
        # 对照：去掉 transaction_mode 就是修复前的配置，确认上面的场景确实撞得出 database is locked。
        options = {key: value for key, value in connections.settings['default']['OPTIONS'].items()
                   if key != 'transaction_mode'}
        first, second, rows = read_then_write_race(options)
        self.assertEqual(second, 'ok')
        self.assertIn('database is locked', first)
        self.assertEqual(rows, ['b'])
