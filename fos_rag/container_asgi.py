"""Container entry point. The front proxy strips the optional application prefix."""
from django.conf import settings
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from .asgi import application as django_application
from .asgi_threads import allow_parallel_sync_views
from . import service_history

# Daphne + asgiref 把所有同步视图排在一根写死的线程上（single_thread_executor，
# max_workers=1），整站一次只服务一个请求；runserver 时代每请求一根线程。
# 必须在 daphne 开始收请求之前（即模块导入时）换掉那个执行器。
allow_parallel_sync_views()

application = Starlette(routes=[
    Mount("/static", app=StaticFiles(directory=settings.STATIC_ROOT)),
    Mount("/", app=django_application),
])
service_history.watch()
