"""A stand-in for the AIX `teams` command line, for the tests of the owner channel. No network, standard library only.

Reached through TEAMS_CLI as a .py file. The session lives in $HOME/.aix/fake-session.json, as the real one lives under
HOME/.aix. A control folder ($FAKE_TEAMS_DIR) steers it:
  approve      `auth login` waits for it: its text is the account that signs in ("deny" fails the sign-in)
  refuse       `auth login` prints a code and then fails with Conditional Access (AADSTS53003)
  messages     `message list` answers this JSON file's rows for the chat
  rate-limit   a number: that many sends answer RATE_LIMITED first
Every call lands in calls.jsonl and every sent message in sent.jsonl.
"""
import contextlib
import json
import os
import sys
import tempfile
import time
from uuid import NAMESPACE_OID, uuid5

LOGIN_TEXT = "!  Enter this code when prompted: F5BCA5AB9\n  (manual URL: https://login.microsoft.com/device )\n"


def control(name):
    return os.path.join(os.environ.get("FAKE_TEAMS_DIR") or tempfile.gettempdir(), name)


def append(name, value):
    with open(control(name), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(value) + "\n")


def session_path():
    return os.path.join(os.environ["HOME"], ".aix", "fake-session.json")


def session():
    try:
        with open(session_path(), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def out(text, code=0):
    sys.stdout.write(text)
    sys.stdout.flush()
    return code


def ok(data):
    return out(json.dumps({"status": "success", "data": data}) + "\n")


def error(code, message, exit_code, retryable=False):
    return out(json.dumps({"status": "error", "error_code": code, "error_message": message,
                           "retryable": retryable, "suggestions": []}) + "\n", exit_code)


def login():
    sys.stdout.write(LOGIN_TEXT)
    sys.stdout.flush()
    if os.path.exists(control("refuse")):
        time.sleep(0.2)
        return out("AADSTS53003: Access has been blocked by Conditional Access policies.\n", 1)
    deadline = time.time() + float(os.environ.get("FAKE_TEAMS_LOGIN_WAIT", "20"))
    while time.time() < deadline:
        if os.path.exists(control("approve")):
            with open(control("approve"), encoding="utf-8") as fh:
                who = fh.read().strip()
            os.unlink(control("approve"))
            if who == "deny":
                return out("Sign-in was declined.\n", 1)
            os.makedirs(os.path.dirname(session_path()), mode=0o700, exist_ok=True)
            with open(session_path(), "w", encoding="utf-8") as fh:
                json.dump({"account": who, "id": str(uuid5(NAMESPACE_OID, who))}, fh)
            return out("Signed in.\n")
        time.sleep(0.05)
    return out("Timed out waiting for Microsoft sign-in (5 minutes).\n", 1)


def main(argv):
    append("calls.jsonl", {"argv": argv, "home": os.environ["HOME"], "token": os.environ.get("TEAMS_TOKEN")})
    if argv == ["--version"]:
        return out("teams 0.53.0\n")
    if argv == ["auth", "login"]:
        return login()
    if argv[:1] != ["--agent"]:
        return error("USAGE_ERROR", "error: --agent is required", 2)
    words = argv[1:]
    if words[:1] == ["auth"]:
        if words[1:2] == ["status"]:
            if session():
                return ok({"authenticated": True, "refreshable": True, "rt_dead": False, "usable": True})
            return ok({"authenticated": False, "refreshable": False, "rt_dead": False, "usable": False})
        if words[1:2] == ["logout"]:
            with contextlib.suppress(OSError):
                os.unlink(session_path())
            return ok({"message": "Logged out successfully"})
        return error("USAGE_ERROR", "unrecognized subcommand", 2)
    me = session()
    if not me:
        return error("REAUTH_REQUIRED", "No Teams message auth found", 3)
    if words[:2] == ["user", "me"]:
        return ok({"displayName": "Signed In Person", "mail": me["account"], "id": me["id"]})
    if words[:2] == ["chat", "list"]:
        return ok([{"id": "19:ops-alerts@thread.v2", "topic": "Ops alerts", "chatType": "group"},
                   {"chatId": "19:a_b@unq.gbl.spaces"}])
    if words[:2] == ["message", "list"]:
        try:
            with open(control("messages.json"), encoding="utf-8") as fh:
                rows = json.load(fh)
        except (OSError, ValueError):
            rows = {}
        chat = next((word.split("=", 1)[1] for word in words if word.startswith("--chat-id=")), "")
        return ok(rows.get(chat, []))
    if words[:2] == ["message", "send"]:
        try:
            with open(control("rate-limit"), encoding="utf-8") as fh:
                left = int(fh.read() or 0)
        except (OSError, ValueError):
            left = 0
        if left > 0:
            with open(control("rate-limit"), "w", encoding="utf-8") as fh:
                fh.write(str(left - 1))
            return error("RATE_LIMITED", "Too many requests (429)", 1, retryable=True)
    if words[:2] in (["message", "send"], ["message", "edit"], ["message", "react"]):
        append("sent.jsonl", {"path": list(words[:2]),
                              "flags": dict(word.split("=", 1) for word in words[2:] if "=" in word)})
        return ok({"OriginalArrivalTime": 1762160000000})
    return error("NOT_FOUND", "the fake has no answer for " + " ".join(words[:2]), 1)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
