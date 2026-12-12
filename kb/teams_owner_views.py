"""The site page for the Teams「本人账号」channel: sign in, and choose which chats to watch. Site admins only."""
from django.conf import settings
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from accounts.teams_link import bind_owner, owner_user
from . import teams_signin
from .teams_owner import check_chats, save_chats, watched_chats
from .views import _is_staff


def _state():
    who = owner_user()
    return {**teams_signin.status(), "last": teams_signin.last_result(), "chats": watched_chats(),
            "bound": who.get_username() if who else ""}


@never_cache
@_is_staff
def page(request):
    return render(request, "kb/teams_owner.html", {"owner": teams_signin.owner(), "name": settings.TEAMS_OWNER_NAME})


@never_cache
@_is_staff
@require_http_methods(["GET", "POST"])
def api(request):
    """GET: the current state. POST: start (a sign-in), signout, bind (the account itself asks as me), list (recent
    chats), chats (what to watch) or check (which watched chats cannot be read)."""
    if request.method == "GET":
        return JsonResponse(_state())
    action = request.POST.get("action")
    try:
        if action == "start":
            return JsonResponse({**_state(), "signin": teams_signin.start()})
        if action == "signout":
            teams_signin.sign_out()
            return JsonResponse(_state())
        if action == "bind":
            if not bind_owner(request.user):
                return JsonResponse({**_state(), "message": "没有绑定。请先登录；同一个 Teams 账号、同一个 EnGenie "
                                                            "账号在这个通道上都只能绑定一次。"}, status=409)
            return JsonResponse(_state())
        if action == "list":
            return JsonResponse({**_state(), "recent": teams_signin.list_chats()})
        if action == "chats":
            return JsonResponse({**_state(), "chats": save_chats(request.POST.get("chats", ""))})
        if action == "check":
            return JsonResponse({**_state(), "unreadable": check_chats(watched_chats())})
    except teams_signin.SignInError as exc:
        return JsonResponse({**_state(), "message": str(exc)}, status=409)
    except ValueError as exc:
        return JsonResponse({"message": str(exc)}, status=400)
    return JsonResponse({"message": "未知操作。"}, status=400)
