"""The owner channel's loop with a stand-in for the teams CLI and a stubbed model. No tenant, no network."""
import json
import shutil
import tempfile
import time
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command, CommandError
from django.test import TransactionTestCase, override_settings

from accounts.models import TeamsChatLink
from accounts.teams_link import INVALID, OWNER_CHANNEL, _generate, linked_user, owner_scope
from kb import teams_chat, teams_owner, teams_signin

OWNER, SENDER, NEWCOMER = (str(uuid4()) for _ in range(3))
GROUP = "19:example@thread.v2"
DIRECT = f"19:{OWNER}_{SENDER}@unq.gbl.spaces"
IDENTITY = {"account": "site-owner@example.com", "name": "Site Owner", "object_id": OWNER}
SIGN = "EnGenie："
HINT = "本人账号通道：把命令写成「Hi EnGenie link 绑定码」，在与这个账号的私聊里发送。"


class FakeTeams(teams_owner.Teams):
    """Records every call; hands back whatever the test queued for a chat. Message ids double as the clock: the
    channel reads the time only to place a new chat's read position, which then always sits on the newest message."""

    def __init__(self):
        super().__init__()
        self.calls, self.inbox, self.now = [], {}, 1_700_000_000_000

    def next_id(self):
        self.now += 1
        return str(self.now)

    def messages_since(self, chat, since):
        rows, self.inbox[chat] = self.inbox.get(chat, []), []
        return rows

    def send(self, chat, text):
        mid = self.next_id()
        self.calls.append(("send", chat, text, mid))
        return mid

    def say(self, chat, text, sender=SENDER, mine=False):
        mid = self.next_id()
        self.inbox.setdefault(chat, []).append(
            {"id": mid, "content": text, "sender": "Asker", "senderId": "8:orgid:" + sender, "fromMe": mine})
        return mid

    def sent(self):
        return [call[2] for call in self.calls if call[0] == "send"]


@override_settings(TEAMS_OWNER_NAME="EnGenie", TEAMS_OWNER_POLL=0, TEAMS_OWNER_CHATS="", TEAMS_GROUP_KBS=())
class OwnerChannelTests(TransactionTestCase):
    """Committed, not rolled back: the permission checks and the model call run on asgiref's worker thread."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="teams-owner-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.state = self.root / "state"
        self.teams = FakeTeams()
        clock = patch.object(teams_owner, "time", SimpleNamespace(time=lambda: self.teams.now / 1000,
                                                                  monotonic=time.monotonic, sleep=time.sleep))
        clock.start()
        self.addCleanup(clock.stop)
        self.user = get_user_model().objects.create_user("asker")
        TeamsChatLink.objects.create(tenant_id=OWNER_CHANNEL, app_id=OWNER, object_id=SENDER, user=self.user,
                                     linked_at=datetime.now(timezone.utc))
        for name in ("identity", "identity_file"):
            patched = patch("kb.teams_signin." + name, return_value=dict(IDENTITY))
            patched.start()
            self.addCleanup(patched.stop)
        answer = patch("kb.teams_chat._answer", new_callable=AsyncMock)
        self.reply = answer.start()
        self.addCleanup(answer.stop)
        self.reply.return_value = "答复", []
        self.channel = self.make()

    def make(self):
        channel = teams_owner.Channel(teams=self.teams, state_dir=self.state)
        self.addCleanup(channel.loop.close)
        return channel

    def watch(self, *chats):
        teams_owner.save_chats("\n".join(chats), self.state)

    def test_history_and_chatter_are_never_answered(self):
        self.watch(GROUP)
        self.teams.say(GROUP, "Hi EnGenie a question from before the channel started")
        self.assertEqual(self.channel.poll_once(), 0)
        self.teams.say(GROUP, "lunch anyone?")
        self.teams.say(GROUP, "EnGenie：an answer of mine", sender=OWNER, mine=True)
        self.assertEqual(self.channel.poll_once(), 0)
        self.assertEqual(self.teams.calls, [])
        self.reply.assert_not_awaited()

    def test_a_question_is_answered_for_its_asker_as_one_plain_signed_message(self):
        self.watch(GROUP)
        self.channel.poll_once()
        self.teams.say(GROUP, "Hi EnGenie, 订单状态")
        self.assertEqual(self.channel.poll_once(), 1)
        # No icon, no reaction, no "working on it" line: one message, signed in words.
        self.assertEqual(len(self.teams.calls), 1)
        self.assertEqual(self.teams.calls[0][:3], ("send", GROUP, "EnGenie：答复"))
        cfg = self.reply.call_args.args[1]
        self.assertEqual((cfg["question"], cfg["user_id"]), ("订单状态", self.user.pk))
        self.assertEqual((cfg["allowed_kb_slugs"], cfg["department"]), ([], ["通用"]))
        self.assertTrue(self.reply.call_args.args[0].startswith("teams-"))

    def test_whoever_asks_is_answered_as_themselves_in_a_group_as_well_as_one_to_one(self):
        host = get_user_model().objects.create_user("site-owner")
        TeamsChatLink.objects.create(tenant_id=OWNER_CHANNEL, app_id=OWNER, object_id=OWNER, user=host,
                                     linked_at=datetime.now(timezone.utc))
        readable = {host.username: ["dept-manual", "disney-standard"], self.user.username: ["mine"]}
        with patch.object(teams_chat.access, "accessible_doc_slugs", side_effect=lambda user: readable[user.username]), \
                patch.object(teams_chat.access, "user_departments", return_value=["RSE", "通用"]):
            self.watch(GROUP, DIRECT)
            self.channel.poll_once()
            self.teams.say(GROUP, "Hi EnGenie 群里的问题")                               # the colleague
            self.teams.say(DIRECT, "Hi EnGenie 私聊里的问题")                            # the colleague
            self.teams.say(GROUP, "Hi EnGenie 我自己的问题", sender=OWNER, mine=True)   # the account itself
            self.assertEqual(self.channel.poll_once(), 3)
        group, own, private = (call.args[1] for call in self.reply.call_args_list)   # chat by chat, as polled
        self.assertEqual((group["user_id"], group["allowed_kb_slugs"]), (self.user.pk, ["mine"]))
        self.assertEqual((private["user_id"], private["allowed_kb_slugs"]), (self.user.pk, ["mine"]))
        self.assertEqual((own["user_id"], own["allowed_kb_slugs"]), (host.pk, ["dept-manual", "disney-standard"]))

    def test_group_and_private_chats_both_answer_as_the_asker_and_an_outsider_as_a_group(self):
        self.watch(GROUP, DIRECT)
        self.channel.poll_once()
        with patch("kb.teams_chat._scope", wraps=teams_chat._scope) as scope:
            self.teams.say(GROUP, "Hi EnGenie 群里的问题")
            self.teams.say(DIRECT, "Hi EnGenie 私聊里的问题")
            self.assertEqual(self.channel.poll_once(), 2)
        self.assertEqual({(call.args[0].group, call.args[0].text) for call in scope.call_args_list},
                         {(True, "群里的问题"), (False, "私聊里的问题")})
        self.assertEqual(self.reply.await_count, 2)
        group, private = (call.args[1] for call in self.reply.call_args_list)
        for cfg in (group, private):                    # the same person, answered from their own memory either way
            self.assertEqual((cfg["user_id"], cfg["use_personal_memory"], cfg.get("memory_external")),
                             (self.user.pk, True, True))
        self.assertEqual((group["llm"]["teams_memory"], private["llm"]["teams_memory"]), ("asker", ""))
        # Someone who is not the person in that one-to-one chat is answered as if in a group.
        self.teams.say(DIRECT, "Hi EnGenie 冒充别人", sender=NEWCOMER)
        with patch("kb.teams_chat._scope", wraps=teams_chat._scope) as scope:
            self.assertEqual(self.channel.poll_once(), 1)
        self.assertTrue(scope.call_args.args[0].group)

    def test_memory_follows_whoever_asks_in_every_kind_of_chat(self):
        host = get_user_model().objects.create_user("site-owner")
        TeamsChatLink.objects.create(tenant_id=OWNER_CHANNEL, app_id=OWNER, object_id=OWNER, user=host,
                                     linked_at=datetime.now(timezone.utc))
        self.watch(GROUP, DIRECT)
        self.channel.poll_once()
        self.teams.say(GROUP, "Hi EnGenie 记住：交接在青栎厅")                            # the colleague, in a group
        self.teams.say(DIRECT, "Hi EnGenie 私聊里的问题")                                  # the colleague, one-to-one
        self.teams.say(GROUP, "Hi EnGenie 记住：夜班十点交接", sender=OWNER, mine=True)   # the account itself, in a group
        self.assertEqual(self.channel.poll_once(), 3)
        group, own, private = (call.args[1] for call in self.reply.call_args_list)   # chat by chat, as polled
        self.assertEqual((private["user_id"], private["use_personal_memory"], private.get("memory_external"),
                          private["memory_input"], private["llm"]["teams_memory"]),
                         (self.user.pk, True, True, "私聊里的问题", ""))
        # In a chat with other people each of them is still answered from, and may teach, their own memory.
        for cfg, who, words in ((group, self.user, "记住：交接在青栎厅"), (own, host, "记住：夜班十点交接")):
            self.assertEqual((cfg["user_id"], cfg["use_personal_memory"], cfg.get("memory_external"),
                              cfg["memory_input"], cfg["llm"]["teams_memory"]),
                             (who.pk, True, True, words, "asker"))

    def test_it_never_answers_its_own_posts_and_the_owner_may_ask(self):
        person = get_user_model().objects.create_user("owner")
        TeamsChatLink.objects.create(tenant_id=OWNER_CHANNEL, app_id=OWNER, object_id=OWNER, user=person,
                                     linked_at=datetime.now(timezone.utc))
        self.watch(GROUP)
        self.channel.poll_once()
        self.teams.say(GROUP, "EnGenie：答复", sender=OWNER, mine=True)
        self.teams.say(GROUP, "Hi EnGenie 我自己的问题", sender=OWNER, mine=True)
        self.assertEqual(self.channel.poll_once(), 1)
        self.assertEqual(self.reply.call_args.args[1]["user_id"], person.pk)
        self.assertEqual(self.teams.sent(), ["EnGenie：答复"])

    def test_an_unbound_sender_only_gets_the_pairing_hint(self):
        self.watch(GROUP)
        self.channel.poll_once()
        self.teams.say(GROUP, "Hi EnGenie 订单状态", sender=NEWCOMER)
        self.assertEqual(self.channel.poll_once(), 1)
        self.reply.assert_not_awaited()
        self.assertEqual(self.teams.sent(), ["EnGenie：" + teams_chat.LINK + "\n\n" + HINT])

    def test_pairing_needs_a_private_chat_with_the_account(self):
        person = get_user_model().objects.create_user("second")
        code = _generate(person, owner_scope())
        own = f"19:{OWNER}_{NEWCOMER}@unq.gbl.spaces"
        self.watch(GROUP, DIRECT, own)
        self.channel.poll_once()
        for chat in (GROUP, DIRECT):
            self.teams.say(chat, "Hi EnGenie link " + code.lower(), sender=NEWCOMER)
        self.assertEqual(self.channel.poll_once(), 2)
        refused = "EnGenie：请勿在群里发送绑定码。请重新生成绑定码后私聊我完成绑定。"
        self.assertEqual(self.teams.sent(), [refused, refused])
        self.teams.say(own, "Hi EnGenie link " + code.lower(), sender=NEWCOMER)
        self.assertEqual(self.channel.poll_once(), 1)
        self.assertEqual(self.teams.sent()[-1], "EnGenie：已绑定 EnGenie。现在可以直接提问了。")
        self.teams.say(own, "Hi EnGenie link " + code, sender=NEWCOMER)
        self.assertEqual(self.channel.poll_once(), 1)   # used once: only the refusal, and no model call
        self.assertEqual(self.teams.sent()[-1], "EnGenie：" + INVALID)
        self.assertEqual(linked_user(str(OWNER_CHANNEL), OWNER, NEWCOMER), person)
        self.assertIsNone(linked_user(str(OWNER_CHANNEL), OWNER, SENDER + "0"))
        self.reply.assert_not_awaited()

    def test_quick_commands_are_answered_like_every_other_reply(self):
        self.watch(GROUP)
        self.channel.poll_once()
        self.teams.say(GROUP, "Hi EnGenie /new")
        self.teams.say(GROUP, "Hi EnGenie /help")
        self.teams.say(GROUP, "Hi EnGenie")
        self.assertEqual(self.channel.poll_once(), 3)
        help_text = "EnGenie：" + teams_chat.HELP + "\n" + teams_chat.LINK + "\n\n" + HINT
        self.assertEqual(self.teams.sent(), ["EnGenie：已清空你在本次聊天中的 EnGenie 上下文。", help_text, help_text])
        self.reply.assert_not_awaited()

    def test_the_trigger_needs_the_name_even_in_a_private_chat(self):
        self.watch(DIRECT)
        self.channel.poll_once()
        for text in ("hi engine 订单", "EnGenieX 订单", "请 EnGenie 帮忙", "在吗？", "/link abc"):
            self.teams.say(DIRECT, text)
        self.assertEqual(self.channel.poll_once(), 0)
        self.assertEqual(self.teams.calls, [])
        for text, question in (("hi engenie订单状态", "订单状态"), ("Hey, EnGenIE: 第二问", "第二问")):
            self.teams.say(DIRECT, text)
            self.assertEqual(self.channel.poll_once(), 1)
            self.assertEqual(self.reply.call_args.args[1]["question"], question)

    def test_the_read_position_survives_a_restart(self):
        self.watch(GROUP)
        self.channel.poll_once()
        self.teams.say(GROUP, "Hi EnGenie 第一问")
        self.assertEqual(self.channel.poll_once(), 1)
        again = self.make()
        self.assertEqual(again.poll_once(), 0)
        self.teams.say(GROUP, "Hi EnGenie 第二问")
        self.assertEqual(again.poll_once(), 1)
        self.assertEqual(self.channel.poll_once(), 0)
        self.assertEqual(self.reply.await_count, 2)
        self.assertEqual(again.poll_once(), 0)

    def test_what_to_watch_comes_from_the_page_or_the_environment(self):
        listed = "19:a@thread.v2, 19:b@thread.v2\nnot-a-chat"
        self.assertEqual(teams_owner.clean_chats(listed, strict=False), ["19:a@thread.v2", "19:b@thread.v2"])
        with self.assertRaisesRegex(ValueError, "无法识别的聊天 ID：not-a-chat"):
            teams_owner.clean_chats(listed)
        with override_settings(TEAMS_OWNER_CHATS=listed):
            self.assertEqual(self.channel.chats(), ["19:a@thread.v2", "19:b@thread.v2"])
        teams_owner.save_chats("19:c@thread.v2\n19:c@thread.v2\n\n19:d@thread.v2", self.state)
        with override_settings(TEAMS_OWNER_CHATS="19:a@thread.v2"):
            self.assertEqual(self.channel.chats(), ["19:c@thread.v2", "19:d@thread.v2"])
            with self.assertRaises(ValueError):
                teams_owner.save_chats("hello", self.state)
            with self.assertRaisesRegex(ValueError, "最多监听 50 个"):
                teams_owner.save_chats("\n".join(f"19:chat{i}@thread.v2" for i in range(51)), self.state)
        self.assertEqual(json.loads((self.state / "chats.json").read_text(encoding="utf-8")),
                         ["19:c@thread.v2", "19:d@thread.v2"])

    def test_the_check_names_what_cannot_be_read(self):
        with patch.object(teams_owner, "Teams") as cli:
            cli.return_value.run.side_effect = lambda *args, **kwargs: [] if "bad" in args[2] else [{"id": "1"}]
            self.assertEqual(teams_owner.check_chats(["19:good@thread.v2", "19:bad@thread.v2"]), ["19:bad@thread.v2"])
        self.assertEqual([call.args for call in cli.return_value.run.call_args_list],
                         [("message", "list", "--chat-id=19:good@thread.v2", "--limit=1"),
                          ("message", "list", "--chat-id=19:bad@thread.v2", "--limit=1")])
        self.assertEqual([call.kwargs for call in cli.return_value.run.call_args_list], [{"timeout": 20}] * 2)

    def test_nothing_is_read_until_the_owner_is_signed_in(self):
        self.watch(GROUP)
        self.teams.say(GROUP, "Hi EnGenie 订单状态")
        with patch("kb.teams_signin.identity", side_effect=teams_signin.NotSignedIn("waiting")):
            with self.assertRaises(teams_signin.NotSignedIn):
                self.channel.poll_once()
        self.assertEqual(self.teams.calls, [])
        self.assertFalse((self.state / "state.json").exists())
        self.assertEqual(self.channel.poll_once(), 0)   # the first look starts from now: the old message stays unread
        self.teams.say(GROUP, "Hi EnGenie 第二问")
        self.assertEqual(self.channel.poll_once(), 1)
        self.assertEqual(self.reply.call_args.args[1]["question"], "第二问")

    def test_the_loop_survives_a_failed_round_and_names_no_message(self):
        steps = [teams_signin.NotSignedIn("waiting"), teams_signin.NotSignedIn("waiting"),
                 RuntimeError("SECRET question text"), KeyboardInterrupt]
        with patch.object(teams_owner.time, "sleep", lambda seconds: None), \
                patch.object(self.channel, "poll_once", side_effect=steps) as poll, \
                self.assertLogs("kb.teams_owner", "INFO") as log:
            with self.assertRaises(KeyboardInterrupt):
                self.channel.run_forever()
        self.assertEqual(poll.call_count, 4)
        self.assertEqual(len(log.output), 3, log.output)
        self.assertIn("Teams 本人账号通道：监听 0 个聊天，触发词「Hi EnGenie」。", log.output[0])
        self.assertEqual(sum("等待在" in line for line in log.output), 1)
        self.assertNotIn("SECRET", str(log.output))

    def test_check_config_names_what_is_missing_and_posts_nothing(self):
        with patch("kb.teams_signin.owner", return_value=""):
            with self.assertRaisesRegex(CommandError, "FOS_TEAMS_OWNER_EMAIL"):
                call_command("run_teams_owner")
        with patch("kb.teams_signin.owner", return_value=IDENTITY["account"]), \
                patch("kb.teams_signin.installed", return_value=False):
            with self.assertRaisesRegex(CommandError, "未安装"):
                call_command("run_teams_owner")
            with patch("kb.teams_signin.installed", return_value=True), \
                    patch("kb.teams_signin.version", return_value="teams 0.53.0"), \
                    override_settings(TEAMS_OWNER_STATE=self.state):
                out = StringIO()
                with self.assertRaisesRegex(CommandError, "还没有就绪"):
                    call_command("run_teams_owner", "--check-config", stdout=out)
                rows = out.getvalue().splitlines()
                self.assertEqual(rows[-1], "ok     进度目录可写：" + str(self.state))
                self.assertEqual([line for line in rows if line.startswith("FAIL")], ["FAIL   监听清单：0 个聊天"])
                self.watch(GROUP)
                out = StringIO()
                with patch.object(teams_owner.Teams, "run", return_value=[{"id": "1"}]) as run:
                    call_command("run_teams_owner", "--check-config", stdout=out)
        self.assertNotIn("FAIL", out.getvalue())
        self.assertIn("ok     已登录为 " + IDENTITY["account"], out.getvalue())
        self.assertIn("ok     能读取 " + GROUP, out.getvalue())
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self.teams.calls, [])

    def test_the_cli_answer_is_read_losely_and_sorted_and_an_error_leaves_no_trace(self):
        teams = teams_owner.Teams()
        rows = [{"id": 1762160000002, "content": "later"}, {"id": "1762160000001", "content": "earlier"},
                {"id": "not-a-number"}, "junk", {"content": "no id"}]
        with patch.object(teams_signin, "run", return_value=rows) as run:
            read = teams.messages_since(GROUP, datetime(2026, 12, 12, tzinfo=timezone.utc))
        self.assertEqual(run.call_args.args, ("message", "list", "--chat-id=" + GROUP,
                                              "--since=2026-12-12T00:00:00Z", "--limit=30"))
        self.assertEqual(run.call_args.kwargs, {"timeout": 45})
        self.assertEqual([row["content"] for row in read], ["earlier", "later"])
        with patch.object(teams_signin, "run", return_value={"id": "m1"}) as run:
            self.assertEqual(teams.send(GROUP, "hello"), "m1")
        self.assertEqual(run.call_args.args, ("message", "send", "--chat-id=" + GROUP, "--content=hello",
                                             "--content-type=markdown"))
        with patch.object(teams_signin, "run", side_effect=teams_signin.CliError("RATE_LIMITED", "secret text 429")) as run, \
                self.assertLogs("kb.teams_owner", "WARNING") as log:
            self.assertEqual(teams.send(GROUP, "hello"), "")
            self.assertEqual(teams.messages_since(GROUP, datetime.now(timezone.utc)), [])
        self.assertEqual(run.call_count, 2)   # not retried here: the next pass of the loop asks again
        self.assertEqual(log.output, ["WARNING:kb.teams_owner:teams message send 没有成功（CliError）",
                                      "WARNING:kb.teams_owner:teams message list 没有成功（CliError）"])

    def test_a_chat_id_tells_a_private_chat_from_a_group(self):
        for chat in (DIRECT, DIRECT.upper()):
            self.assertEqual([part.lower() for part in teams_owner.DIRECT.fullmatch(chat).groups()], [OWNER, SENDER])
        for chat in (GROUP, f"19:{OWNER}@unq.gbl.spaces", f"19:{OWNER}_{SENDER}@thread.v2"):
            self.assertIsNone(teams_owner.DIRECT.fullmatch(chat))
        self.assertEqual(teams_chat._uuid(OWNER), OWNER)
        self.assertEqual(teams_chat._uuid("8:orgid:" + OWNER), "")

    def test_the_owner_is_answered_privately_only_in_a_chat_with_itself(self):
        me = get_user_model().objects.create_user("site-owner")
        TeamsChatLink.objects.create(tenant_id=OWNER_CHANNEL, app_id=OWNER, object_id=OWNER, user=me,
                                     linked_at=datetime.now(timezone.utc))
        own, with_other = f"19:{OWNER}_{OWNER}@unq.gbl.spaces", f"19:{OWNER}_{NEWCOMER}@unq.gbl.spaces"
        self.watch(GROUP, DIRECT, own, with_other)
        self.channel.poll_once()
        with patch("kb.teams_chat._scope", wraps=teams_chat._scope) as scope:
            for chat, sender in ((GROUP, OWNER), (with_other, OWNER), (own, OWNER), (DIRECT, SENDER)):
                self.teams.say(chat, "Hi EnGenie 问题", sender=sender, mine=sender == OWNER)
            self.assertEqual(self.channel.poll_once(), 4)
        self.assertEqual({(call.args[0].group, call.args[0].conversation) for call in scope.call_args_list},
                         {(True, GROUP), (True, with_other), (False, own), (False, DIRECT)})
        self.assertEqual(sorted(call.args[1]["user_id"] for call in self.reply.call_args_list),
                         sorted([me.pk] * 3 + [self.user.pk]))

    def test_an_unlinked_account_is_told_where_it_links_itself_and_pairs_only_with_itself(self):
        own = f"19:{OWNER}_{OWNER}@unq.gbl.spaces"
        self.watch(GROUP, DIRECT, own)
        self.channel.poll_once()
        self.teams.say(GROUP, "Hi EnGenie 订单状态", sender=OWNER, mine=True)
        self.assertEqual(self.channel.poll_once(), 1)
        self.reply.assert_not_awaited()
        self.assertEqual(self.teams.sent()[-1], "EnGenie：" + teams_chat.LINK + "\n\n" + teams_owner.SELF_HINT)
        person = get_user_model().objects.create_user("me")
        code = _generate(person, owner_scope())
        self.teams.say(GROUP, "Hi EnGenie link " + code, sender=OWNER, mine=True)
        self.teams.say(DIRECT, "Hi EnGenie link " + code, sender=OWNER, mine=True)
        self.assertEqual(self.channel.poll_once(), 2)
        self.assertTrue(all("请勿在群里" in text for text in self.teams.sent()[-2:]))
        self.assertIsNone(linked_user(str(OWNER_CHANNEL), OWNER, OWNER))
        self.teams.say(own, "Hi EnGenie link " + code, sender=OWNER, mine=True)
        self.assertEqual(self.channel.poll_once(), 1)
        self.assertIn("已绑定", self.teams.sent()[-1])
        self.assertEqual(linked_user(str(OWNER_CHANNEL), OWNER, OWNER), person)
