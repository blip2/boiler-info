import base64
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import time
from datetime import UTC, datetime, timedelta
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application
from PIL import Image

from plant.models import OperatingDay, Reading, Scan, Series, Sheet

CONTENTS = {
    "date": "2026-10-24", "day_number": 131, "event_type": "Steam up",
    "readings": {"gas": {"start": 303286.8, "stop": 303812.8}},
    "engine_runs": [{"engine": "Triple", "start": "13:00", "end": "16:00"}],
    "log": [{"time": "0950", "text": "Crown opened", "line_psi": 38}],
}
FORM = {
    "date": "2026-10-24", "day_number": "131", "event_type": "Steam up",
    "reading-gas-start": "303286.8", "reading-gas-stop": "303812.8",
    "run-engine": ["Triple", ""], "run-start": ["13:00", ""], "run-end": ["16:00", ""],
    "run-kind": ["run", "run"], "run-date": ["", ""],
    "log-time": ["0950"], "log-text": ["Crown opened"], "log-boiler_psi": [""], "log-line_psi": ["38"], "log-date": [""],
}


def pdf(pages=2):
    out = io.BytesIO()
    images = [Image.new("RGB", (400, 560), (200, 40 * i, 90)) for i in range(pages)]
    images[0].save(out, "PDF", save_all=True, append_images=images[1:])
    return out.getvalue()


class Base:
    def setUp(self):
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media)
        settings = override_settings(MEDIA_ROOT=media)
        settings.enable()
        self.addCleanup(settings.disable)
        self.user = User.objects.create_user("operator", password="x")
        self.user.user_permissions.set(Permission.objects.filter(codename__in=["add_sheet", "change_sheet"]))

    def upload(self, name="October.pdf", data=None):
        file = SimpleUploadedFile(name, pdf() if data is None else data)
        return self.client.post("/ops/scans/upload/", {"files": [file]}, follow=True)


class PageTests(Base, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_everything_needs_permission(self):
        self.upload()
        sheet = Sheet.objects.create(date="2026-10-24", contents=CONTENTS)
        scan = Scan.objects.get()
        paths = [
            "/ops/", f"/ops/scans/{scan.pk}/", f"/ops/scans/{scan.pk}/1.jpg", "/ops/sheets/new/",
            f"/ops/sheets/{sheet.pk}/",
        ]
        for path in paths:
            self.assertEqual(self.client.get(path).status_code, 200, path)
        self.client.logout()
        for path in paths:
            self.assertRedirects(self.client.get(path), f"/ops/login/?next={path}")
        self.client.force_login(User.objects.create_user("visitor"))
        for path in paths:
            self.assertEqual(self.client.get(path).status_code, 403, path)
        self.assertEqual(self.client.post(f"/ops/sheets/{sheet.pk}/", FORM | {"do": "approve"}).status_code, 403)

    def test_scan_pages(self):
        self.assertContains(self.upload(), "2 pages")
        scan = Scan.objects.get()
        self.assertNotIn("October", scan.file.name)
        for _ in range(2):  # drawn, then from the kept copy
            image = Image.open(io.BytesIO(self.client.get(f"/ops/scans/{scan.pk}/2.jpg").content))
            self.assertEqual(max(image.size), 2400)
        self.assertEqual(self.client.get(f"/ops/scans/{scan.pk}/3.jpg").status_code, 404)
        self.client.post(f"/ops/scans/{scan.pk}/delete/")
        self.assertFalse(Scan.objects.exists())

    def test_every_unread_scan_is_listed(self):
        Scan.objects.bulk_create(
            Scan(name=f"Scan {i}", file="x.pdf", page_count=1, uploaded_by=self.user) for i in range(60)
        )
        self.assertEqual(len(self.client.get("/ops/").context["scans"]), 60)

    def test_scans_leave_the_list_once_every_page_is_read(self):
        scan = Scan.objects.create(name="October", file="x.pdf", page_count=2, uploaded_by=self.user)
        Sheet.objects.create(date="2026-10-24", contents=CONTENTS, scan=scan, pages=[1])
        self.assertEqual(self.client.get("/ops/").context["scans"], [scan])
        Sheet.objects.create(date="2026-10-23", contents=CONTENTS, scan=scan, pages=[2])
        self.assertContains(self.client.get("/ops/"), "Every page of every scan has been read.")

    def test_days_without_a_sheet(self):
        def missing():
            return [(str(d["date"]), round(d["burner"], 2)) for d in self.client.get("/ops/").context["missing"]]

        def burn(ts):
            burner = Series.objects.get(asset__name="Beel boiler", key="burner")
            for seconds, value in ((0, 1), (36, 0)):
                Reading.objects.create(series=burner, ts=ts + timedelta(seconds=seconds), value=value)

        self.assertContains(self.client.get("/ops/"), "Every operating day has a sheet.")
        OperatingDay.objects.create(date="2022-06-18")  # an older boiler, which never had sheets
        OperatingDay.objects.create(date="2026-10-24", number=131)
        OperatingDay.objects.create(date="2026-10-10", end_date="2026-10-11")
        burn(datetime(2026, 10, 11, 12, tzinfo=UTC))  # the second date of two
        burn(datetime(2026, 10, 18, 1, tzinfo=UTC))  # 02:00, so still the 17th
        burn(timezone.now() - timedelta(minutes=1))  # today has no sheet yet
        self.assertEqual(missing(), [("2026-10-24", 0), ("2026-10-17", 0.01), ("2026-10-10", 0.01)])
        page = self.client.get("/ops/")
        self.assertContains(page, "Not in the records", count=1)
        self.assertContains(page, "Sat 10 Oct 2026 to Sun 11 Oct 2026")

        Sheet.objects.create(date="2026-10-24", contents=CONTENTS)  # a draft is enough
        Sheet.objects.create(date="2026-10-16", contents={"date": "2026-10-16", "end_date": "2026-10-17"})
        Sheet.objects.create(date="2026-10-10", contents={"date": "2026-10-10"}, status="approved")
        self.assertEqual(missing(), [])

    def test_bad_uploads(self):
        for name, data in [("a.pdf", b"%PDF-1.4 broken"), ("a.jpg", b"<script>"), ("a.svg", b"<svg/>")]:
            self.assertContains(self.upload(name, data), "class=\"message error\"")
        self.assertFalse(Scan.objects.exists())

    def test_enter_by_hand_then_approve(self):
        self.upload()
        scan = Scan.objects.get()
        page = self.client.get(f"/ops/sheets/new/?scan={scan.pk}&page=1&page=2&page=9")
        self.assertContains(page, f"/ops/scans/{scan.pk}/2.jpg")
        self.assertNotContains(page, "/9.jpg")
        self.client.post("/ops/sheets/new/", FORM | {"scan": scan.pk, "page": ["1", "2"], "do": "save"})
        sheet = Sheet.objects.get()
        self.assertEqual((sheet.contents, sheet.pages, sheet.scan), (
            CONTENTS | {"engine_runs": [CONTENTS["engine_runs"][0] | {"kind": "run"}]}, [1, 2], scan,
        ))
        self.assertFalse(OperatingDay.objects.exists())
        self.assertEqual(scan.unread_pages(), [])

        seen = self.client.get(f"/ops/sheets/{sheet.pk}/").context["seen"]
        response = self.client.post(f"/ops/sheets/{sheet.pk}/", FORM | {"do": "approve", "seen": seen}, follow=True)
        self.assertContains(response, "approved and in the records")
        sheet.refresh_from_db()
        self.assertEqual((sheet.status, sheet.approved_by), ("approved", self.user))
        self.assertEqual(Reading.objects.filter(value=303812.8).count(), 1)

        # Approved sheets are fixed. A correction starts a new draft.
        self.client.post(f"/ops/sheets/{sheet.pk}/", FORM | {"date": "2026-10-23"})
        self.client.post(f"/ops/sheets/{sheet.pk}/discard/")
        sheet.refresh_from_db()
        self.assertEqual(str(sheet.date), "2026-10-24")
        for _ in range(2):
            self.client.post(f"/ops/sheets/{sheet.pk}/correct/")
        self.assertEqual(Sheet.objects.filter(status="draft").count(), 1)

    def test_new_warnings_must_be_seen_before_approval(self):
        sheet = Sheet.objects.create(date="2026-10-24", contents=CONTENTS)
        url = f"/ops/sheets/{sheet.pk}/"
        post = FORM | {"do": "approve", "seen": self.client.get(url).context["seen"], "reading-gas-stop": ""}
        page = self.client.post(url, post, follow=True)
        self.assertContains(page, "not approved yet")
        self.assertContains(page, "gas has no final reading")
        self.client.post(url, post | {"seen": page.context["seen"]})
        sheet.refresh_from_db()
        self.assertEqual(sheet.status, "approved")

    def test_mistakes_are_kept_on_the_form(self):
        page = self.client.post("/ops/sheets/new/", FORM | {"reading-gas-start": "30x", "log-text": ["<b>hi"]})
        self.assertContains(page, 'value="30x"', status_code=400)
        self.assertContains(page, "not a valid number", status_code=400)
        self.assertContains(page, "&lt;b&gt;hi", status_code=400)
        self.assertFalse(Sheet.objects.exists())

    def test_odd_contents_can_be_opened(self):
        for contents in ({"date": "x"}, {"readings": [], "log": "x", "engine_runs": [1], "unclear": 5}, {"readings": {"gas": 4}}):
            sheet = Sheet.objects.create(date="2026-10-24", contents=contents)
            self.assertEqual(self.client.get(f"/ops/sheets/{sheet.pk}/").status_code, 200, contents)


class MCPTests(Base, TransactionTestCase):
    """Uses real transactions, because query_data has its own database connection."""

    serialized_rollback = True

    def setUp(self):
        super().setUp()
        app = Application.objects.create(
            name="Claude", client_type="public", authorization_grant_type="authorization-code",
            redirect_uris="https://claude.ai/api/mcp/auth_callback",
        )
        AccessToken.objects.create(
            user=self.user, application=app, token="good", scope="sheets",
            expires=timezone.now() + timedelta(hours=1),
        )

    def post(self, body, token="good", **headers):
        return self.client.post(
            "/ops/mcp", json.dumps(body), content_type="application/json",
            headers={"Authorization": f"Bearer {token}", **headers},
        )

    def rpc(self, method, params=None):
        return self.post({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}).json()

    def call(self, name, **arguments):
        result = self.rpc("tools/call", {"name": name, "arguments": arguments})["result"]
        content = result["content"][0]
        return result["isError"], content.get("text", content)

    def test_needs_a_token_and_permission(self):
        response = self.post({}, token="bad")
        self.assertEqual(response.status_code, 401)
        self.assertIn("/.well-known/oauth-protected-resource/ops/mcp", response["WWW-Authenticate"])
        self.user.user_permissions.clear()
        self.assertEqual(self.post({}).status_code, 403)
        self.user.is_active = False
        self.user.save()
        self.assertIn(self.post({}).status_code, (401, 403))

    def test_old_and_new_protocols(self):
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "2025-06-18"})["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code, 202)
        meta = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}
        body = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": meta}
        self.assertEqual(self.post(body).json()["error"]["code"], -32020)
        good = {"Mcp-Protocol-Version": "2026-07-28", "Mcp-Method": "server/discover"}
        self.assertEqual(self.post(body, **good).json()["result"]["resultType"], "complete")
        self.assertEqual(self.rpc("nonsense")["error"]["code"], -32601)
        self.assertEqual(self.client.get("/ops/mcp", headers={"Authorization": "Bearer good"}).status_code, 405)

    def test_no_tool_can_approve(self):
        names = {t["name"] for t in self.rpc("tools/list")["result"]["tools"]}
        self.assertEqual(names, {
            "get_form", "list_scans", "get_scan_page", "get_previous_readings", "list_drafts", "submit_draft", "query_data",
            "upload_scan",
        })

    def test_uploading_a_scan(self):
        def send(*files, url=None):
            return self.client.post(url or path, {"files": [SimpleUploadedFile(n, d) for n, d in files]})

        photo = io.BytesIO()
        Image.new("RGB", (400, 560)).save(photo, "JPEG")
        command = json.loads(self.call("upload_scan")[1])["command"]
        path = re.search(r"http://testserver(/ops/mcp/upload/[^']+)", command)[1]
        reply = send(("Day 131.jpg", photo.getvalue()), ("October.pdf", pdf()), ("notes.txt", b"hello")).json()
        self.assertEqual([(s["name"], s["pages"]) for s in reply["added"]], [("Day 131", 1), ("October", 2)])
        self.assertIn("notes.txt", reply["errors"][0])
        self.assertEqual(set(Scan.objects.values_list("uploaded_by", flat=True)), {self.user.pk})
        self.assertFalse(self.call("get_scan_page", scan_id=reply["added"][0]["scan_id"], page=1)[0])

        self.assertEqual(send().status_code, 400)
        self.assertEqual(self.client.get(path).status_code, 405)
        self.assertEqual(send(("a.pdf", pdf()), url=path[:-2] + "/").status_code, 403)
        with mock.patch("django.core.signing.time.time", return_value=time.time() + 16 * 60):
            self.assertEqual(send(("a.pdf", pdf())).status_code, 403)
        self.user.user_permissions.clear()
        self.assertEqual(send(("a.pdf", pdf())).status_code, 403)
        self.assertEqual(Scan.objects.count(), 2)

    def test_reading_a_scan_into_a_draft(self):
        self.client.force_login(self.user)
        self.upload()
        scan = Scan.objects.get()
        self.assertEqual(json.loads(self.call("list_scans")[1])[0]["unread_pages"], [1, 2])
        self.assertIn("Triple", self.call("get_form")[1])
        for part in ("whole", "bottom"):
            error, image = self.call("get_scan_page", scan_id=scan.pk, page=1, part=part)
            self.assertFalse(error)
            self.assertEqual(max(Image.open(io.BytesIO(base64.b64decode(image["data"]))).size), 1568)
        for bad in ({"page": 3}, {"page": 0}, {"page": 1, "part": "../x"}, {"page": "1"}, {}):
            self.assertTrue(self.call("get_scan_page", scan_id=scan.pk, **bad)[0], bad)

        error, reply = self.call("submit_draft", contents=CONTENTS, scan_id=scan.pk, pages=[1])
        self.assertFalse(error, reply)
        first = json.loads(reply)["sheet_id"]
        self.assertFalse(OperatingDay.objects.exists())
        self.assertIn("already a draft", self.call("submit_draft", contents=CONTENTS)[1])
        self.assertFalse(self.call("submit_draft", contents=CONTENTS | {"day_number": 130}, replaces=first)[0])
        sheet = Sheet.objects.get()
        self.assertEqual((sheet.contents["day_number"], sheet.pages), (130, [1]))
        self.assertTrue(self.call("submit_draft", contents=CONTENTS | {"date": "2026-10-25"}, scan_id=scan.pk, pages=[7])[0])
        # Once a person has changed it, Claude can't.
        Sheet.objects.update(edited_at=timezone.now())
        self.assertIn("changed by a person", self.call("submit_draft", contents=CONTENTS, replaces=first)[1])

    def test_long_lists_are_complete(self):
        Scan.objects.bulk_create(
            Scan(name=f"Scan {i}", file="x.pdf", page_count=1, uploaded_by=self.user) for i in range(60)
        )
        Sheet.objects.bulk_create(Sheet(date="2026-10-24", contents=CONTENTS) for _ in range(60))
        for name in ("list_scans", "list_drafts"):
            self.assertEqual(len(json.loads(self.call(name)[1])), 60)

    def test_queries_see_only_public_data(self):
        with mock.patch.dict(os.environ, GRAFANA_DB_PASSWORD="test"):
            call_command("setup_grafana_role")
            self.assertIn('"rows": [{"n": 0}]', self.call("query_data", sql="SELECT count(*) AS n FROM public_data.daily_use")[1])
            for sql in (
                "SELECT * FROM plant_sheet", "SELECT set_config('role', 'postgres', false); SELECT * FROM plant_logentry",
                "SELECT query_to_xml('SELECT * FROM plant_scan', true, true, '')", "CREATE TABLE x (a int)", "nonsense",
            ):
                self.assertTrue(self.call("query_data", sql=sql)[0], sql)


class SignInTests(Base, TestCase):
    """Claude's sign-in, with its identity document supplied here instead of fetched from claude.ai."""

    client_id = "https://claude.ai/oauth/mcp-oauth-client-metadata"
    back = "https://claude.ai/api/mcp/auth_callback"

    def ask(self, client_id):
        self.verifier = "v" * 50
        challenge = base64.urlsafe_b64encode(hashlib.sha256(self.verifier.encode()).digest()).decode().rstrip("=")
        return {
            "client_id": client_id, "redirect_uri": self.back, "response_type": "code", "scope": "sheets",
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "s",
            "resource": "http://testserver/ops/mcp",
        }

    def test_claude_can_sign_in_and_others_cannot(self):
        resource = self.client.get("/.well-known/oauth-protected-resource/ops/mcp").json()
        self.assertEqual(resource["resource"], "http://testserver/ops/mcp")
        self.assertEqual(resource["authorization_servers"], ["http://testserver"])
        server = self.client.get("/.well-known/oauth-authorization-server").json()
        self.assertEqual(server["issuer"], "http://testserver")
        self.assertTrue(server["client_id_metadata_document_supported"])
        self.assertIn("none", server["token_endpoint_auth_methods_supported"])
        self.assertNotIn("registration_endpoint", server)

        # As published on 1 January 2027.
        document = {
            "client_id": self.client_id, "client_name": "Claude", "client_uri": "https://claude.ai",
            "redirect_uris": [self.back], "response_types": ["code"], "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token", "urn:ietf:params:oauth:grant-type:jwt-bearer"],
        }
        self.client.force_login(self.user)
        with mock.patch("oauth2_provider.cimd.SafeMetadataFetcher.fetch", return_value=(document, 3600)) as fetch:
            other = self.client.get("/ops/oauth/authorize/", self.ask("https://evil.example/client"))
            self.assertEqual(other.status_code, 400)
            fetch.assert_not_called()
            page = self.client.get("/ops/oauth/authorize/", self.ask(self.client_id))
            self.assertContains(page, "Connect Claude?")
            agreed = self.client.post("/ops/oauth/authorize/", self.ask(self.client_id) | {"allow": "Authorize"})
            self.assertTrue(agreed["Location"].startswith(self.back + "?"), agreed["Location"])
            code = agreed["Location"].split("code=")[1].split("&")[0]
            token = self.client.post("/ops/oauth/token/", {
                "grant_type": "authorization_code", "code": code, "redirect_uri": self.back,
                "client_id": self.client_id, "code_verifier": self.verifier,
            }).json()
            again = self.client.post("/ops/oauth/token/", {
                "grant_type": "refresh_token", "refresh_token": token["refresh_token"], "client_id": self.client_id,
            }).json()
        reply = self.client.post(
            "/ops/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}), content_type="application/json",
            headers={"Authorization": f"Bearer {again['access_token']}"},
        )
        self.assertEqual(reply.status_code, 200)
