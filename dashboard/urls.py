"""Account permissions are checked again on direct requests."""
from django.contrib.auth.decorators import login_required
from django.shortcuts import render
from django.urls import path

from . import views

app_name = "dashboard"


@login_required
def overview(request):
    if not request.user.is_staff:
        return render(request, "dashboard/forbidden.html", status=403)
    return views.index(request)


urlpatterns = [path("", overview, name="index")]
