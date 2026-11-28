"""MyID 单点登录（accounts/myid.py）：门口认出的人直接登录，不再有第二个登录页。"""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from kb.models import KnowledgeBase

from .models import DEPARTMENT_GENERAL, UserProfile, assign_departments, profile_roles
from .myid import clean_name, split_emails

EMAIL = "HTTP_X_AIGAME_USER_EMAIL"
NAME = "HTTP_X_AIGAME_USER_NAME"


@override_settings(MYID_DOOR=True)
class MyIDDoorTests(TestCase):
    def _get(self, path="/accounts/profile/", email="chen.zhou@disney.com", name="Chen Zhou", **kw):
        headers = {EMAIL: email, NAME: name} if email else {}
        return self.client.get(path, **headers, **kw)

    def test_new_person_gets_general_account_without_password(self):
        r = self._get(email="new.person@disney.com", name="New%20X%20Person")
        self.assertEqual(r.status_code, 200)
        user = get_user_model().objects.get(email="new.person@disney.com")
        self.assertEqual(user.username, "new.person@disney.com")
        self.assertFalse(user.has_usable_password())
        self.assertEqual((user.first_name, user.last_name), ("New", "Person"))
        self.assertEqual(profile_roles(user), {DEPARTMENT_GENERAL: "user"})

    def test_existing_account_matched_by_email_keeps_departments(self):
        old = get_user_model().objects.create_user("CZHOU7", email="Chen.Zhou@disney.com", password="x")
        UserProfile.objects.create(user=old, department=DEPARTMENT_GENERAL)
        assign_departments(old, ["FOS"], primary="FOS", roles={"FOS": "dept_admin"})
        r = self._get()
        self.assertEqual(r.status_code, 200)
        self.assertEqual(get_user_model().objects.count(), 1)
        self.assertEqual(int(self.client.session["_auth_user_id"]), old.pk)
        self.assertEqual(profile_roles(old)["FOS"], "dept_admin")

    def test_username_that_is_the_email_or_its_local_part(self):
        a = get_user_model().objects.create_user("tao.li@disney.com", password="x")
        self._get(email="tao.li@disney.com")
        self.assertEqual(int(self.client.session["_auth_user_id"]), a.pk)
        a.refresh_from_db()
        self.assertEqual(a.email, "tao.li@disney.com")
        b = get_user_model().objects.create_user("chen.zhou", password="x")
        self._get(email="chen.zhou@disney.com")
        self.assertEqual(int(self.client.session["_auth_user_id"]), b.pk)

    def test_local_part_never_takes_an_account_linked_to_someone_else(self):
        get_user_model().objects.create_user("chen.zhou", email="other@disney.com", password="x")
        self._get(email="chen.zhou@disney.com")
        self.assertEqual(get_user_model().objects.filter(email="chen.zhou@disney.com").count(), 1)

    def test_switches_person_when_door_identity_changes(self):
        self._get(email="a.one@disney.com")
        first = self.client.session["_auth_user_id"]
        self._get(email="b.two@disney.com")
        self.assertNotEqual(self.client.session["_auth_user_id"], first)

    def test_no_identity_ends_session_and_goes_to_door(self):
        self._get()
        r = self.client.get("/accounts/profile/")
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertEqual(r.status_code, 302)
        r = self.client.get(r["Location"])
        self.assertEqual(r.status_code, 302)
        self.assertIn("/_auth/myid?next=", r["Location"])

    def test_login_page_has_no_password_form(self):
        r = self.client.get("/accounts/login/?myid=1")
        self.assertEqual(r.status_code, 401)
        self.assertNotContains(r, 'type="password"', status_code=401)
        r = self._get("/accounts/login/?next=/kb/")
        self.assertRedirects(r, "/kb/", fetch_redirect_response=False)

    def test_register_and_password_change_are_gone(self):
        self.assertRedirects(self.client.get("/accounts/register/"), "/accounts/login/",
                             fetch_redirect_response=False)
        self._get()
        r = self.client.post("/accounts/password/change/", {"old_password": "x"}, **{EMAIL: "chen.zhou@disney.com"})
        self.assertFalse(r.json()["ok"])

    def test_logout_goes_through_the_door(self):
        self._get()
        r = self.client.post("/accounts/logout/", **{EMAIL: "chen.zhou@disney.com"})
        self.assertEqual(r["Location"], "/_auth/logout")

    def test_disabled_account_is_refused(self):
        get_user_model().objects.create_user("gone", email="gone@disney.com", password="x", is_active=False)
        r = self._get(email="gone@disney.com")
        self.assertEqual(r.status_code, 403)
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_profile_email_cannot_be_changed(self):
        self._get()
        self.client.post("/accounts/profile/", {"first_name": "C", "last_name": "Z", "email": "evil@disney.com"},
                         **{EMAIL: "chen.zhou@disney.com"})
        self.assertTrue(get_user_model().objects.filter(email="chen.zhou@disney.com").exists())
        self.assertFalse(get_user_model().objects.filter(email="evil@disney.com").exists())

    def test_admin_site_has_no_second_login(self):
        r = self.client.get("/admin/login/?next=/admin/")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/accounts/login/", r["Location"])
        self._get(email="plain@disney.com")
        r = self.client.get("/admin/login/?next=/admin/", **{EMAIL: "plain@disney.com"})
        self.assertEqual(r.status_code, 403)


@override_settings(MYID_DOOR=True, FORCE_SCRIPT_NAME="/uc12")
class MyIDMountedTests(TestCase):
    """工作站上挂在 /uc12 下；应用里的 next 常不带前缀（next=/kb/ask/?embed=1）。"""

    def test_door_round_trip_keeps_mount_point(self):
        from urllib.parse import parse_qs, unquote, urlsplit

        r = self.client.get("/accounts/login/?next=/kb/ask/%3Fembed%3D1")
        loc = urlsplit(r["Location"])
        self.assertEqual(loc.path, "/uc12/_auth/myid")
        back = unquote(parse_qs(loc.query)["next"][0])
        self.assertTrue(back.startswith("/uc12/accounts/login/?"), back)
        self.assertEqual(parse_qs(urlsplit(back).query)["next"], ["/uc12/kb/ask/?embed=1"])
        r = self.client.get("/accounts/login/?myid=1&next=%2Fuc12%2Fkb%2Fask%2F%3Fembed%3D1",
                            **{EMAIL: "chen.zhou@disney.com"})
        self.assertEqual(r["Location"], "/uc12/kb/ask/?embed=1")

    def test_logout_goes_to_the_door_under_the_mount_point(self):
        self.client.get("/accounts/profile/", **{EMAIL: "chen.zhou@disney.com"})
        r = self.client.post("/accounts/logout/", **{EMAIL: "chen.zhou@disney.com"})
        self.assertEqual(r["Location"], "/uc12/_auth/logout")


@override_settings(MYID_DOOR=True)
class MyIDUserManagementTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.boss = User.objects.create_user("boss", email="boss@disney.com", password="x", is_staff=True)
        UserProfile.objects.create(user=self.boss, department=DEPARTMENT_GENERAL)
        self.h = {EMAIL: "boss@disney.com"}

    def _post(self, data):
        return self.client.post(reverse("accounts:user_list"), data, HTTP_X_REQUESTED_WITH="XMLHttpRequest", **self.h)

    def test_add_people_by_pasted_emails(self):
        r = self._post({"action": "user_add", "emails": "Tao Li <tao.li@disney.com>; mina.ho@disney.com, boss@disney.com",
                        "department": DEPARTMENT_GENERAL})
        data = r.json()
        self.assertTrue(data["ok"], data)
        User = get_user_model()
        for email in ("tao.li@disney.com", "mina.ho@disney.com"):
            u = User.objects.get(username=email)
            self.assertFalse(u.has_usable_password())
        self.assertEqual(User.objects.filter(email="boss@disney.com").count(), 1)

    def test_link_old_account_to_email(self):
        User = get_user_model()
        old = User.objects.create_user("Kingkong123", password="x")
        UserProfile.objects.create(user=old, department=DEPARTMENT_GENERAL)
        self.client.post(reverse("accounts:user_list"), {"action": "save", "user_id": old.pk,
                                                         "myid_email": "king.kong@disney.com",
                                                         "department": DEPARTMENT_GENERAL}, **self.h)
        old.refresh_from_db()
        self.assertEqual(old.email, "king.kong@disney.com")
        self.client.get("/accounts/profile/", **{EMAIL: "king.kong@disney.com"})
        self.assertEqual(int(self.client.session["_auth_user_id"]), old.pk)

    def test_link_replaces_empty_auto_account_but_not_one_with_records(self):
        User = get_user_model()
        old = User.objects.create_user("bobcheng", password="x")
        UserProfile.objects.create(user=old, department=DEPARTMENT_GENERAL)
        self.client.get("/accounts/profile/", **{EMAIL: "bob.cheng@disney.com"})  # 关联前先进来过
        self.client.get("/accounts/profile/", **self.h)
        self.client.post(reverse("accounts:user_list"), {"action": "save", "user_id": old.pk,
                                                         "myid_email": "bob.cheng@disney.com"}, **self.h)
        old.refresh_from_db()
        self.assertEqual(old.email, "bob.cheng@disney.com")
        self.assertFalse(User.objects.filter(username="bob.cheng@disney.com").exists())

        other = User.objects.create_user("fredwang", password="x")
        busy = User(username="fred.wang@disney.com", email="fred.wang@disney.com")
        busy.set_unusable_password()
        busy.save()
        KnowledgeBase.objects.create(name="Fred", slug="fred-kb", created_by=busy)
        self.client.post(reverse("accounts:user_list"), {"action": "save", "user_id": other.pk,
                                                         "myid_email": "fred.wang@disney.com"}, **self.h)
        other.refresh_from_db()
        self.assertEqual(other.email, "")
        self.assertTrue(User.objects.filter(pk=busy.pk).exists())


class MyIDOffLocallyTests(TestCase):
    """本地开发（MYID_DOOR 关）：门口请求头不起作用，照旧是账号密码登录页。"""

    def test_header_ignored_and_password_page_kept(self):
        r = self.client.get("/accounts/profile/", **{EMAIL: "x.y@disney.com"})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(get_user_model().objects.exists())
        self.assertContains(self.client.get("/accounts/login/"), 'type="password"')


class HelperTests(TestCase):
    def test_split_and_names(self):
        self.assertEqual(split_emails("A <A.B@disney.com>; c.d@disney.com，A.b@disney.com"),
                         ["a.b@disney.com", "c.d@disney.com"])
        self.assertEqual(clean_name("Zhou%20Chen", "chen.zhou@disney.com"), ("Zhou", "Chen"))
        self.assertEqual(clean_name("", "first.x.last@disney.com"), ("first", "last"))
