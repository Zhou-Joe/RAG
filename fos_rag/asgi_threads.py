"""ASGI 容器并发修复：给同步视图一个线程池，而不是 asgiref 默认的那一根线程。

Daphne 把请求交给 ASGI ``application`` 后，Django 用
``sync_to_async(thread_sensitive=True)`` 把同步视图扔进
``SyncToAsync.single_thread_executor``——asgiref ≥3.7 把它写死成
``ThreadPoolExecutor(max_workers=1)``，也没有 ASGI_THREADS 环境变量。于是整站
同一瞬间只处理一个请求：一次共享 CPU 重排检索（数十秒）、一条流式回答或一次
现场体检，都会把后面的请求排队排到一两分钟开外。

换 Daphne 之前容器跑的是 ``manage.py runserver``（WSGI 线程模式），每请求一根
线程；数据库是 WAL 的 SQLite（busy timeout 60s、IMMEDIATE 事务），检索缓存和
入库线程本来就按多线程设计（见 kb/retriever.py 的锁注释）。把这一个执行器换成
固定线程池即回到应用一直假设的并发水平。
"""
from concurrent.futures import ThreadPoolExecutor

WORKERS = 16


def allow_parallel_sync_views(workers: int = WORKERS) -> int:
    """替换 asgiref 的线程敏感执行器；返回生效的线程数。"""
    from asgiref.sync import SyncToAsync
    SyncToAsync.single_thread_executor = ThreadPoolExecutor(
        max_workers=workers, thread_name_prefix="asgi-sync")
    return workers
