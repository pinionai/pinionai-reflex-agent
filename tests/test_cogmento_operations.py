"""Companies and document uploads in the CogMento tool server, against an in-memory CRM (httpx.MockTransport).

Run from the repository root with a Python that has httpx and fastmcp (the Studio image does):

    docker run --rm -v "$PWD":/src:ro -w /src pinionai-studio:<tag> python -m unittest tests.test_cogmento_operations
"""
import asyncio
import inspect
import json
import os
import re
import unittest
import uuid
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import httpx

from mcp_server.cogmento import operations as ops
from mcp_server.cogmento.client import COLLECTIONS, UPLOAD_TIMEOUT, CogmentoClient, CrmError

TYPES = {v: k for k, v in COLLECTIONS.items()}
FILE_HOST = "127.0.0.1:4210"
FILE_URL = f"http://{FILE_HOST}/api/internal/files/att_1?t=token"
PDF = b"%PDF-1.7\r\n--not a boundary\r\nACORD 125"


class FakeCrm:
    """An in-memory CogMento: enough of /api/1 for companies, the records linked to them, notes and documents.

    Kept to what the CRM's source does: a list is searched with the query builder's filter on one field with `eq`; a
    record is created with POST on its collection and updated with POST on its id; a contact's `company` (an
    {"id": ...} object or the bare id) replaces the contact's company, and is left alone when it is not sent; a deal's
    `company` is looked up by id; `documents/` takes a multipart form whose contact, deal, case, task and company
    fields are the ids of the records the document is filed under; tags are answered as {"id", "name"} objects.
    Nothing here keeps a key (aux_id) unique, as nothing in the CRM does."""

    def __init__(self):
        self.records = {t: {} for t in COLLECTIONS}
        self.notes = {}
        self.seen = []          # (method, path) of every request, answered or not
        self.sent = []          # (path, body) of every JSON write
        self.uploads = []       # every POST documents/ that arrived: {"fields", "filename", "content_type", "content", "timeout"}
        self.upload_faults = []  # what the next uploads meet: "refused" (500, nothing kept), "kept" (kept, then 500), "slow" (kept, no
        #                          answer in time), "unreachable" (no connection made: nothing arrives)
        self.fail_next = 0      # answer 503 to this many requests
        self.delete_faults = 0  # answer 500 to this many deletions, deleting nothing
        self.timeouts = set()   # the read timeout of every request that was not an upload

    @property
    def writes(self):
        return [(method, path) for method, path in self.seen if method != "GET"]

    def keyed(self, record_type, key):
        return [r for r in self.records[record_type].values() if r.get("aux_id") == key]

    @staticmethod
    def ok(status=200, **body):
        return httpx.Response(status, json={"response": {"success": True, **body}})

    def _company(self, value):
        """A company reference as the CRM reads one: the bare id or {"id": ...}; None when no company has that id."""
        cid = value.get("id") if isinstance(value, dict) else value
        return {"id": cid, "name": self.records["company"][cid]["name"]} if cid in self.records["company"] else None

    def _write(self, record_type, rec, body):
        body = dict(body)
        if "tags" in body:
            body["tags"] = [{"id": f"tag-{name}", "name": name} for name in body["tags"] or []]
        if "company" in body and record_type == "contact":
            company = self._company(body.pop("company"))
            if company:
                rec["company"] = company  # replaces the one it had: a contact has one company
        elif "company" in body and record_type == "deal":
            body["company"] = self._company(body["company"])
        rec.update(body)
        return rec

    @staticmethod
    def _form(request):
        """The parts of a multipart form: its fields, and its file as (filename, content type, bytes)."""
        boundary = request.headers["content-type"].split("boundary=")[1].encode()
        fields, file = {}, None
        for part in (b"\r\n" + request.content).split(b"\r\n--" + boundary)[1:-1]:  # the last piece is the closing "--"
            head, _, body = part.partition(b"\r\n\r\n")
            name = re.search(rb'name="([^"]+)"', head).group(1).decode()
            filename = re.search(rb'filename="([^"]*)"', head)
            if filename:
                file = (filename.group(1).decode(), re.search(rb"Content-Type: ([^\r]+)", head).group(1).decode(), body)
            else:
                fields[name] = body.decode()
        return fields, file

    def _upload(self, request):
        fault = self.upload_faults.pop(0) if self.upload_faults else None
        if fault == "unreachable":
            raise httpx.ConnectError("connection refused", request=request)
        fields, (filename, content_type, content) = self._form(request)
        self.uploads.append({"fields": fields, "filename": filename, "content_type": content_type, "content": content,
                             "timeout": request.extensions["timeout"]})
        if fault == "refused":
            return httpx.Response(500, text="Server Error (500)")
        rec = {"id": str(uuid.uuid4()), **fields, "original_filename": filename, "type": content_type, "size": len(content)}
        self.records["document"][rec["id"]] = rec
        if fault == "kept":
            return httpx.Response(502, text="Bad Gateway")
        if fault == "slow":
            raise httpx.ReadTimeout("the CRM did not answer in time", request=request)
        return self.ok(201, result=rec, report={"assigned_to_model": []})

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = urlsplit(str(request.url))
        path = url.path.split("/api/1/", 1)[1].strip("/")
        parts = path.split("/")
        self.seen.append((request.method, path))
        if (request.method, path) == ("POST", "documents"):
            return self._upload(request)
        self.timeouts.add(request.extensions["timeout"]["read"])
        if self.fail_next:
            self.fail_next -= 1
            return httpx.Response(503, text="busy")
        record_type = TYPES[parts[0]]
        table = self.records[record_type]
        if len(parts) == 1 and request.method == "GET":
            query = parse_qs(url.query)
            (group,) = json.loads(query["filter"][0])
            (rule,) = group["and"]
            assert rule["operator"] == "eq", rule
            hits = [r for r in table.values() if r.get(rule["name"]) == rule["value"]]
            return self.ok(results=hits[:int(query["limit"][0])], total=len(hits))
        if request.method == "POST" and len(parts) <= 2:
            body = json.loads(request.content)
            self.sent.append((path, body))
            if len(parts) == 1:
                rec = self._write(record_type, {"id": str(uuid.uuid4())}, body)
                table[rec["id"]] = rec
            else:
                rec = self._write(record_type, table[parts[1]], body)
            return self.ok(201, result=rec, report={"valid": list(body)})
        rid = parts[1]
        if len(parts) == 2 and request.method == "DELETE":
            if self.delete_faults:
                self.delete_faults -= 1
                return httpx.Response(500, text="Server Error (500)")
            del table[rid]
            return self.ok()
        if len(parts) == 2 and request.method == "GET":
            return self.ok(results=table[rid])
        if len(parts) == 3 and parts[2] == "notes":
            notes = self.notes.setdefault(rid, [])
            if request.method == "POST":
                body = json.loads(request.content)
                if body.get("note_id"):
                    note = next(n for n in notes if n["id"] == body["note_id"])
                    note["note"] = body["content"]
                else:
                    note = {"id": str(uuid.uuid4()), "note": body["content"]}
                    notes.append(note)
                return self.ok(201, results=note)
            return self.ok(results=notes)
        raise AssertionError(f"unhandled {request.method} {path}")


class FileHost:
    """The host a document's file is fetched from (the Core's internal files route)."""

    def __init__(self):
        self.requests = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(str(request.url))
        return httpx.Response(200, content=PDF, headers={"content-type": "application/pdf"})


def run(coro):
    return asyncio.run(coro)


class Case(unittest.TestCase):
    def setUp(self):
        self.crm = FakeCrm()
        self.client = CogmentoClient("http://crm.test", "secret", transport=httpx.MockTransport(self.crm.handler))
        self.addCleanup(lambda: run(self.client.close()))
        self.sleep = mock.AsyncMock()
        self.files = FileHost()
        real = httpx.AsyncClient
        for patch in (mock.patch("mcp_server.cogmento.client.asyncio.sleep", self.sleep),
                      # the download's own client, pointed at the fake file host
                      mock.patch.object(ops.httpx, "AsyncClient", lambda **kw: real(**{"transport": httpx.MockTransport(self.files.handler), **kw})),
                      mock.patch.dict(os.environ, {"COGMENTO_FILE_HOSTS": FILE_HOST})):
            patch.start()
            self.addCleanup(patch.stop)

    def company(self, key="bv:org:org_1", name="Harbor Point Insurance Agency", **kw):
        return run(ops.upsert_company(self.client, key, name, **kw))

    def only(self, record_type):
        (record,) = self.crm.records[record_type].values()
        return record


class Companies(Case):
    def test_the_operations_under_test_are_this_repositorys(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.assertEqual(os.path.abspath(ops.__file__), os.path.join(root, "mcp_server", "cogmento", "operations.py"))

    def test_a_company_is_created_and_a_second_call_updates_the_same_one(self):
        first = self.company(url="https://harborpoint.example", email="info@harborpoint.example", phone="+15035550100",
                             description="Retail agency", tags=["agency"], fields={"bv_kind": "Agency"})
        self.assertEqual(first, {"id": first["id"], "created": True, "adopted": False})
        self.assertEqual(self.crm.sent, [("companies", {
            "name": "Harbor Point Insurance Agency", "url": "https://harborpoint.example", "email": "info@harborpoint.example",
            "phone": "+15035550100", "description": "Retail agency", "tags": ["agency"], "bv_kind": "Agency", "aux_id": "bv:org:org_1"})])
        again = self.company(name="Harbor Point Insurance", phone="+15035550199")
        self.assertEqual(again, {"id": first["id"], "created": False, "adopted": False})
        company = self.only("company")  # one company, not two
        self.assertEqual((company["name"], company["phone"], company["url"], company["aux_id"]),
                         ("Harbor Point Insurance", "+15035550199", "https://harborpoint.example", "bv:org:org_1"))
        # what the second call did not name is not sent, so it stays as it was
        self.assertEqual(self.crm.sent[-1], (f"companies/{first['id']}", {"name": "Harbor Point Insurance", "phone": "+15035550199", "aux_id": "bv:org:org_1"}))

    def test_a_new_company_needs_a_name_and_an_empty_one_leaves_a_name_alone(self):
        for nameless in ("", None):
            with self.assertRaisesRegex(CrmError, "a new company needs a name"):
                self.company(name=nameless)
        self.assertEqual(self.crm.writes, [])
        self.company()
        self.company(name="", url="https://harborpoint.example")
        self.assertEqual((self.only("company")["name"], self.only("company")["url"]), ("Harbor Point Insurance Agency", "https://harborpoint.example"))

    def test_tags_replace_the_companys_unless_they_are_merged(self):
        self.company(tags=["agency"])
        company = self.only("company")
        company["tags"].append({"id": "tag-vip", "name": "vip"})  # added by staff in the CRM
        self.company(tags=["agency", "oregon"], merge_tags=True)
        self.assertEqual([t["name"] for t in company["tags"]], ["agency", "vip", "oregon"])
        self.company(merge_tags=True)  # no tags named: none sent
        self.assertEqual([t["name"] for t in company["tags"]], ["agency", "vip", "oregon"])
        self.company(tags=["agency"])
        self.assertEqual([t["name"] for t in company["tags"]], ["agency"])

    def test_a_company_keyed_by_its_domain_is_taken_over_and_rekeyed(self):
        lead = self.company("bv:domain:acme.com", "acme.com", tags=["lead"])
        taken = self.company("bv:org:org_9", "Acme Insurance Services", url="https://acme.com", adopt_keys=["bv:domain:acme.com"])
        self.assertEqual(taken, {"id": lead["id"], "created": False, "adopted": True})
        company = self.only("company")
        self.assertEqual((company["aux_id"], company["name"], company["url"]), ("bv:org:org_9", "Acme Insurance Services", "https://acme.com"))
        self.assertEqual(self.crm.keyed("company", "bv:domain:acme.com"), [])
        # a later call with the new key finds it: nothing is left to adopt, nothing new is made
        later = self.company("bv:org:org_9", "Acme Insurance Services", adopt_keys=["bv:domain:acme.com"])
        self.assertEqual(later, {"id": lead["id"], "created": False, "adopted": False})
        self.assertEqual(run(ops.record_id(self.client, "company", "bv:org:org_9")), lead["id"])
        self.assertEqual(len(self.crm.records["company"]), 1)

    def test_with_nothing_to_adopt_a_company_is_created(self):
        out = self.company("bv:org:org_9", "Acme Insurance Services", adopt_keys=["bv:domain:acme.com", None, "", "bv:org:org_9"])
        self.assertEqual((out["created"], out["adopted"]), (True, False))
        self.assertEqual(self.only("company")["aux_id"], "bv:org:org_9")
        # the keys are looked for, never written: the one search beyond the company's own key is for the one real key to adopt
        self.assertEqual(self.crm.seen, [("GET", "companies"), ("GET", "companies"), ("POST", "companies")])

    def test_keys_to_adopt_are_tried_in_order_and_one_key_may_be_given_bare(self):
        self.company("bv:domain:acme.com", "acme.com")
        second = self.company("bv:domain:acme.co.uk", "acme.co.uk")
        out = self.company("bv:org:org_9", "Acme", adopt_keys=["bv:domain:acme.net", "bv:domain:acme.co.uk", "bv:domain:acme.com"])
        self.assertEqual((out["id"], out["adopted"]), (second["id"], True))
        self.assertEqual(sorted(c["aux_id"] for c in self.crm.records["company"].values()), ["bv:domain:acme.com", "bv:org:org_9"])
        bare = self.company("bv:org:org_7", "Acme (other)", adopt_keys="bv:domain:acme.com")
        self.assertTrue(bare["adopted"])
        self.assertEqual(sorted(c["aux_id"] for c in self.crm.records["company"].values()), ["bv:org:org_7", "bv:org:org_9"])

    def test_a_company_that_has_the_key_is_not_passed_over_for_one_to_adopt(self):
        own = self.company("bv:org:org_9", "Acme Insurance Services")
        lead = self.company("bv:domain:acme.com", "acme.com")
        out = self.company("bv:org:org_9", "Acme Insurance Services Inc", adopt_keys=["bv:domain:acme.com"])
        self.assertEqual(out, {"id": own["id"], "created": False, "adopted": False})
        self.assertEqual(self.crm.records["company"][lead["id"]], {"id": lead["id"], "name": "acme.com", "aux_id": "bv:domain:acme.com"})

    def test_a_companys_fields_and_notes_are_written_like_any_records(self):
        cid = self.company()["id"]
        self.assertEqual(run(ops.update_record(self.client, "company", "bv:org:org_1", {"bv_status": "Appointed", "bv_note": None})),
                         {"id": cid, "updated": True})
        self.assertEqual(self.crm.sent[-1], (f"companies/{cid}", {"bv_status": "Appointed"}))
        first = run(ops.add_note(self.client, "company", "bv:org:org_1", "Appointed with Atlas", ref="org:appointed"))
        again = run(ops.add_note(self.client, "company", "bv:org:org_1", "Appointed with Atlas Specialty", ref="org:appointed"))
        self.assertEqual((first["created"], again["created"], again["id"]), (True, False, first["id"]))
        self.assertEqual(run(ops.sync_notes(self.client, "company", "bv:org:org_1", [{"ref": "org:appointed", "text": "Appointed with Atlas Specialty"},
                                                                                     {"ref": "org:joined", "text": "Joined"}])), {"added": 1, "updated": 0})
        self.assertEqual([n["note"] for n in self.crm.notes[cid]], ["Appointed with Atlas Specialty\n[ref:org:appointed]", "Joined\n[ref:org:joined]"])
        with self.assertRaisesRegex(CrmError, "no company with key 'bv:org:none'"):
            run(ops.add_note(self.client, "company", "bv:org:none", "x"))
        self.assertTrue(run(ops.update_record(self.client, "company", "bv:org:none", {"bv_status": "x"}, soft=True))["skipped"])


class CompanyLinks(Case):
    def test_a_contact_is_given_its_company_by_key(self):
        agency = self.company()
        sam = run(ops.upsert_contact(self.client, "bv:person:sam@harborpoint.example", "Sam", "Whitfield", email="sam@harborpoint.example",
                                     company_key="bv:org:org_1"))
        self.assertEqual(self.crm.sent[-1][1]["company"], {"id": agency["id"]})
        self.assertEqual(self.only("contact")["company"]["id"], agency["id"])
        # without the key nothing about the company is sent, so the CRM leaves the contact's company as it is
        run(ops.upsert_contact(self.client, "bv:person:sam@harborpoint.example", "Sam", "Whitfield", phone="+15035550101"))
        self.assertNotIn("company", self.crm.sent[-1][1])
        self.assertEqual(self.only("contact")["company"]["id"], agency["id"])
        # another company replaces it: a contact has one
        other = self.company("bv:org:org_2", "Northlight Brokers")
        moved = run(ops.upsert_contact(self.client, "bv:person:sam@harborpoint.example", "Sam", "Whitfield", company_key="bv:org:org_2"))
        self.assertEqual((moved["id"], moved["created"]), (sam["id"], False))
        self.assertEqual(self.only("contact")["company"], {"id": other["id"], "name": "Northlight Brokers"})

    def test_a_contact_whose_company_is_missing_raises_and_writes_nothing(self):
        with self.assertRaisesRegex(CrmError, "no company with key 'bv:org:org_1' in the CRM yet"):
            run(ops.upsert_contact(self.client, "bv:person:sam@harborpoint.example", "Sam", email="sam@harborpoint.example", company_key="bv:org:org_1"))
        self.assertEqual(self.crm.writes, [])
        self.assertEqual(self.crm.records["contact"], {})

    def test_a_deal_is_given_its_company_by_key(self):
        agency = self.company()
        run(ops.upsert_contact(self.client, "bv:person:sam@harborpoint.example", "Sam", email="sam@harborpoint.example"))
        made = run(ops.upsert_deal(self.client, "bv:submission:sub_1", "Cascade Millworks LLC", contact_key="bv:person:sam@harborpoint.example",
                                   company_key="bv:org:org_1", stage="Draft"))
        self.assertTrue(made["created"])
        self.assertEqual(self.crm.sent[-1][1]["company"], agency["id"])  # a deal's company is looked up by id
        deal = self.only("deal")
        self.assertEqual((deal["company"]["id"], deal["contacts"]), (agency["id"], [{"id": self.only("contact")["id"]}]))
        # a later write that does not name the company leaves it
        run(ops.upsert_deal(self.client, "bv:submission:sub_1", "Cascade Millworks LLC", stage="In market"))
        self.assertNotIn("company", self.crm.sent[-1][1])
        self.assertEqual((deal["stage"], deal["company"]["id"]), ("In market", agency["id"]))

    def test_a_deal_whose_company_is_missing_raises_and_writes_nothing(self):
        with self.assertRaisesRegex(CrmError, "no company with key 'bv:org:org_1' in the CRM yet"):
            run(ops.upsert_deal(self.client, "bv:submission:sub_1", "Cascade Millworks LLC", company_key="bv:org:org_1"))
        self.assertEqual(self.crm.writes, [])
        # an update-only write of a deal that is not there is still skipped, whatever it links
        self.assertTrue(run(ops.upsert_deal(self.client, "bv:submission:sub_1", stage="Won", create=False, company_key="bv:org:org_1"))["skipped"])


class Documents(Case):
    KEYS = {"contact_key": "bv:person:sam@harborpoint.example", "deal_key": "bv:submission:sub_1", "company_key": "bv:org:org_1"}

    def records(self, deal=True):
        ids = {"company": self.company()["id"],
               "contact": run(ops.upsert_contact(self.client, "bv:person:sam@harborpoint.example", "Sam", email="sam@harborpoint.example"))["id"]}
        if deal:
            ids["deal"] = run(ops.upsert_deal(self.client, "bv:submission:sub_1", "Cascade Millworks LLC"))["id"]
        self.crm.seen.clear()
        return ids

    def attach(self, key="bv:file:att_1", url=FILE_URL, **kw):
        return run(ops.attach_document(self.client, key, url, "ACORD 125", **{"filename": "acord-125.pdf", **self.KEYS, **kw}))

    def test_a_document_whose_deal_is_missing_raises_without_fetching_the_file(self):
        self.records(deal=False)
        with self.assertRaisesRegex(CrmError, "no deal with key 'bv:submission:sub_1' in the CRM yet"):
            self.attach()
        self.assertEqual(self.files.requests, [])  # the file host was never called
        self.assertEqual((self.crm.uploads, self.crm.writes), ([], []))

    def test_every_link_is_looked_for_before_the_file_is_fetched(self):
        self.records()
        for link in ("contact", "deal", "case", "task", "company"):
            with self.assertRaisesRegex(CrmError, f"no {link} with key 'bv:missing' in the CRM yet"):
                self.attach(**{f"{link}_key": "bv:missing"})
        self.assertEqual((self.files.requests, self.crm.uploads, self.crm.writes), ([], [], []))

    def test_a_document_is_fetched_once_uploaded_once_and_filed_under_its_deal_contact_and_company(self):
        ids = self.records()
        first = self.attach()
        self.assertTrue(first["created"])
        self.assertEqual(self.files.requests, [FILE_URL])
        (upload,) = self.crm.uploads
        self.assertEqual(upload["fields"], {"title": "ACORD 125", "aux_id": "bv:file:att_1", **ids})
        self.assertEqual((upload["filename"], upload["content_type"], upload["content"]), ("acord-125.pdf", "application/pdf", PDF))
        self.assertEqual(self.only("document")["id"], first["id"])
        # the same event again: found by its key, nothing fetched, nothing uploaded
        again = self.attach()
        self.assertEqual(again, {"id": first["id"], "created": False, "updated": False})
        self.assertEqual((len(self.files.requests), len(self.crm.uploads), len(self.crm.records["document"])), (1, 1, 1))

    def test_a_file_on_another_host_is_refused(self):
        self.records()
        for url in ("https://evil.example/acord-125.pdf", "http://127.0.0.1:4000/api/internal/files/att_1", f"http://{FILE_HOST}@evil.example/x"):
            with self.assertRaisesRegex(CrmError, "COGMENTO_FILE_HOSTS"):
                self.attach(url=url)
        self.assertEqual((self.files.requests, self.crm.uploads), ([], []))

    def test_a_failed_upload_is_not_posted_again(self):
        self.records()
        self.crm.upload_faults = ["refused"]  # the CRM answers 500 once
        with self.assertNoLogs("mcp_server.cogmento.client", "WARNING"), self.assertRaises(CrmError) as ctx:
            self.attach()
        self.assertEqual(ctx.exception.status, 500)
        self.assertEqual(self.crm.seen.count(("POST", "documents")), 1)  # exactly one upload request
        self.assertEqual((len(self.crm.uploads), self.crm.records["document"]), (1, {}))
        self.sleep.assert_not_awaited()  # no backoff either: the failure is the caller's at once
        # the caller runs the whole operation again: no document has the key, so this time it is stored, once
        self.assertTrue(self.attach()["created"])
        self.assertEqual((len(self.crm.uploads), len(self.crm.keyed("document", "bv:file:att_1"))), (2, 1))

    def test_an_upload_the_crm_kept_without_answering_is_found_by_its_key_not_stored_twice(self):
        self.records()
        for fault in ("slow", "kept"):  # no answer within the timeout; a 5xx from in front of the CRM after it stored the file
            with self.subTest(fault):
                key = f"bv:file:{fault}"
                self.crm.upload_faults = [fault]
                before = (len(self.crm.uploads), len(self.files.requests))
                with self.assertRaises(CrmError):
                    self.attach(key)
                self.assertEqual(len(self.crm.uploads), before[0] + 1)
                again = self.attach(key)
                self.assertEqual((again["created"], again["id"]), (False, self.crm.keyed("document", key)[0]["id"]))
                self.assertEqual((len(self.crm.uploads), len(self.files.requests)), (before[0] + 1, before[1] + 1))
                self.assertEqual(len(self.crm.keyed("document", key)), 1)

    def test_an_upload_that_never_left_is_tried_again(self):
        self.records()
        self.crm.upload_faults = ["unreachable"]  # no connection made: the CRM has nothing of the first post
        with self.assertLogs("mcp_server.cogmento.client", "WARNING"):
            self.assertTrue(self.attach()["created"])
        self.assertEqual((self.crm.seen.count(("POST", "documents")), len(self.crm.uploads)), (2, 1))
        self.assertEqual(len(self.crm.keyed("document", "bv:file:att_1")), 1)
        self.sleep.assert_awaited_once()

    def test_a_replaced_document_stays_until_its_new_file_is_stored(self):
        self.records()
        old = self.attach()["id"]
        self.crm.upload_faults = ["refused"]
        with self.assertRaises(CrmError):
            self.attach(replace=True)
        self.assertEqual([d["id"] for d in self.crm.keyed("document", "bv:file:att_1")], [old])  # the old one is still there
        self.crm.seen.clear()
        new = self.attach(replace=True)
        self.assertTrue(new["created"])
        self.assertEqual([d["id"] for d in self.crm.keyed("document", "bv:file:att_1")], [new["id"]])
        self.assertEqual([w for w in self.crm.writes], [("POST", "documents"), ("DELETE", f"documents/{old}")])  # stored, then deleted

    def test_a_replace_whose_deletion_failed_is_finished_when_run_again(self):
        self.records()
        old = self.attach()["id"]
        self.crm.delete_faults = 4  # every try of the deletion
        with self.assertRaises(CrmError):
            self.attach(replace=True)
        self.assertEqual(len(self.crm.keyed("document", "bv:file:att_1")), 2)
        new = self.attach(replace=True)
        self.assertEqual([d["id"] for d in self.crm.keyed("document", "bv:file:att_1")], [new["id"]])
        self.assertNotIn(old, self.crm.records["document"])

    def test_an_upload_gets_two_minutes_and_every_other_call_the_usual_thirty_seconds(self):
        self.records()
        self.attach()
        self.assertEqual(UPLOAD_TIMEOUT, 120)
        self.assertEqual({self.crm.uploads[0]["timeout"][phase] for phase in ("connect", "read", "write", "pool")}, {120.0})
        self.assertEqual(self.crm.timeouts, {30.0})

    def test_every_other_call_is_still_retried(self):
        with self.assertLogs("mcp_server.cogmento.client", "WARNING") as logged:
            self.crm.fail_next = 3
            self.assertTrue(self.company()["created"])
            self.assertEqual(self.crm.seen, [("GET", "companies")] * 4 + [("POST", "companies")])
            self.crm.seen.clear()
            self.crm.fail_next = 2
            run(self.client.update("company", self.only("company")["id"], {"url": "https://harborpoint.example"}))  # a POST that is not an upload
            self.assertEqual(len(self.crm.seen), 3)
            self.assertEqual(self.sleep.await_count, 5)
            self.crm.fail_next = 4  # as many failures as there are tries
            with self.assertRaises(CrmError) as ctx:
                self.company()
            self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(len(logged.output), 3 + 2 + 3)


class Batches(Case):
    BATCH = [
        {"op": "upsert_company", "key": "bv:org:org_1", "name": "Harbor Point Insurance Agency", "url": "https://harborpoint.example",
         "adopt_keys": ["bv:domain:harborpoint.example"]},
        {"op": "upsert_contact", "key": "bv:person:sam@harborpoint.example", "first_name": "Sam", "last_name": "Whitfield",
         "email": "sam@harborpoint.example", "company_key": "bv:org:org_1"},
        {"op": "upsert_deal", "key": "bv:submission:sub_1", "title": "Cascade Millworks LLC", "stage": "Draft",
         "contact_key": "bv:person:sam@harborpoint.example", "company_key": "bv:org:org_1"},
        {"op": "add_note", "record_type": "deal", "key": "bv:submission:sub_1", "text": "E-mail received: GL and property", "ref": "email:eml_1"},
    ]

    def test_a_batch_writes_a_company_its_contact_their_deal_and_a_note_in_order(self):
        out = run(ops.apply_operations(self.client, self.BATCH))
        self.assertEqual(out["applied"], 4)
        self.assertEqual([r["op"] for r in out["results"]], ["upsert_company", "upsert_contact", "upsert_deal", "add_note"])
        company, contact, deal = self.only("company"), self.only("contact"), self.only("deal")
        self.assertEqual(out["results"][0], {"op": "upsert_company", "id": company["id"], "created": True, "adopted": False})
        self.assertEqual(contact["company"]["id"], company["id"])
        self.assertEqual((deal["company"]["id"], deal["contacts"]), (company["id"], [{"id": contact["id"]}]))
        self.assertEqual([n["note"] for n in self.crm.notes[deal["id"]]], ["E-mail received: GL and property\n[ref:email:eml_1]"])
        # the event again: the same four records, nothing new
        again = run(ops.apply_operations(self.client, self.BATCH))
        self.assertEqual([r["created"] for r in again["results"]], [False, False, False, False])
        self.assertEqual([len(self.crm.records[t]) for t in ("company", "contact", "deal")] + [len(self.crm.notes[deal["id"]])], [1, 1, 1, 1])

    def test_a_batch_takes_over_the_leads_company_for_the_agency(self):
        lead = self.company("bv:domain:harborpoint.example", "harborpoint.example")
        out = run(ops.apply_operations(self.client, self.BATCH))
        self.assertEqual(out["results"][0], {"op": "upsert_company", "id": lead["id"], "created": False, "adopted": True})
        self.assertEqual((self.only("company")["aux_id"], self.only("contact")["company"]["id"]), ("bv:org:org_1", lead["id"]))

    def test_a_batch_stops_at_a_link_to_a_company_the_crm_does_not_have(self):
        with self.assertRaisesRegex(CrmError, r"operation 0 \(upsert_contact\): no company with key 'bv:org:org_1'"):
            run(ops.apply_operations(self.client, self.BATCH[1:]))
        self.assertEqual(self.crm.writes, [])


class Server(unittest.TestCase):
    def test_the_company_tool_and_the_company_links_are_exposed(self):
        from fastmcp import Client

        from mcp_server.cogmento import server

        async def tools():
            async with Client(server.mcp) as client:
                return {t.name: t for t in await client.list_tools()}

        listed = run(tools())
        schema = {name: getattr(tool, "input_schema", None) or tool.inputSchema for name, tool in listed.items()}  # the name fastmcp 4 gives it, else the older
        self.assertEqual(set(schema["upsert_company"]["properties"]), set(inspect.signature(ops.upsert_company).parameters) - {"client"})
        self.assertEqual(schema["upsert_company"]["required"], ["key", "name"])
        for name in ("upsert_contact", "upsert_deal", "attach_document"):
            self.assertIn("company_key", schema[name]["properties"], name)
            self.assertIn("company_key", inspect.signature(ops.OPERATIONS[name]).parameters, name)
        self.assertIs(ops.OPERATIONS["upsert_company"], ops.upsert_company)
        self.assertIn('"upsert_company"', listed["apply_operations"].description)


if __name__ == "__main__":
    unittest.main()
