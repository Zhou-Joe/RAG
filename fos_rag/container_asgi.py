"""Container entry point. The front proxy strips the optional application prefix."""
from django.conf import settings
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

from .asgi import application as django_application

application = Starlette(routes=[
    Mount("/static", app=StaticFiles(directory=settings.STATIC_ROOT)),
    Mount("/", app=django_application),
])
