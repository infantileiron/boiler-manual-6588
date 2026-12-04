"""Continuation-token semantics for the manual Q&A thread.

Covers the business rule from the follow-up continuation requirement:

* A thread survives a new edition of any *side* page as long as the cited
  page and the actor's access qualification are unchanged.
* Revising, withdrawing the cited page or revoking access invalidates the
  continuation identifier and the follow-up asks for a fresh question.
* Invalidation is permanent for the old identifier: rollback or restored
  authorization never reconnects it (monotonic version coordinates at the
  domain layer; a persistent burn marker at the service layer).
* Retrying the same saved answer reuses the same identifier and emits no
  duplicate continuation record.
* Version change and follow-up are evaluated against one coherent snapshot.
"""

import http.client
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Thread

from app.domain.contracts import DEMOS, POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply
from app.http_api import create_server
from tests.support import EDITOR, PUBLISHER, VIEWER, CatalogCase

Q_LINT = DEMOS[0][0]

VIEW_TOKEN = "continuation-viewer-token-local-001"
EDIT_TOKEN = "continuation-editor-token-local-002"
PUBLISH_TOKEN = "continuation-publisher-token-local-003"


def remember(ctx=None, turn_ref="turn-1", records=RECORDS, policy=POLICY, query=None):
    payload = {**(query or Q_LINT), "turn_ref": turn_ref}
    return apply("remember_answer", payload, records, policy,
                 ctx if ctx is not None else {"generation": 1, "revision": 1})


def follow(cursor, rows, policy=POLICY, ctx=None, text="该页", branch="滨河", actor=None):
    context = {"generation": 1, "revision": 1} if ctx is None else dict(ctx)
    if actor is not None:
        context["actor"] = actor
    return evaluate({"branch": branch, "text": text, "previous_turn": cursor},
                    rows, policy, context)


def with_record(rows, record_id, **changes):
    return [dict(row, **changes) if row.get("id") == record_id else row for row in rows]


class ContinuationBindingTests(unittest.TestCase):
    def test_side_page_new_edition_keeps_the_thread(self):
        first = remember()
        cursor = first["response"]["turn_id"]
        rows = RECORDS + first["changes"]

        # A different printed page (洗涤剂补领卡) gets a new edition.
        side = with_record(rows, "CL-H-DETERGENT", page=9, edition="2026-12")
        accepted = follow(cursor, side, ctx={"generation": 9, "revision": 1},
                          text="上面的内容呢")
        self.assertIsNone(accepted["abstention"], accepted)
        self.assertEqual(accepted["items"][0]["id"], "CL-H-LINT")

    def test_side_page_change_via_superseding_row_keeps_the_thread(self):
        first = remember()
        cursor = first["response"]["turn_id"]
        # Change rows are appended with upsert/last-write-wins semantics.
        rows = RECORDS + first["changes"] + [dict(RECORDS[1], page=12, edition="2026-12")]
        accepted = follow(cursor, rows, ctx={"generation": 2, "revision": 1})
        self.assertIsNone(accepted["abstention"], accepted)
        self.assertEqual(accepted["items"][0]["id"], "CL-H-LINT")

    def test_referenced_page_revision_asks_to_reask(self):
        first = remember()
        cursor = first["response"]["turn_id"]
        rows = RECORDS + first["changes"]
        revised = with_record(rows, "CL-H-LINT", page=8, edition="2026-12")
        response = follow(cursor, revised, ctx={"generation": 2, "revision": 1})
        self.assertEqual(response["abstention"], "stale_previous_turn")
        self.assertEqual(response["items"], [])

    def test_referenced_page_withdrawal_asks_to_reask(self):
        first = remember()
        cursor = first["response"]["turn_id"]
        rows = RECORDS + first["changes"]

        in_place = with_record(rows, "CL-H-LINT", withdrawn=True)
        self.assertEqual(follow(cursor, in_place)["abstention"], "stale_previous_turn")

        appended = rows + [dict(RECORDS[0], withdrawn=True)]
        self.assertEqual(follow(cursor, appended)["abstention"], "stale_previous_turn")

        withdrawn = apply("withdraw_manual", {"manual": "CL-H-LINT"}, RECORDS, POLICY,
                          {"role": "editor"})
        via_workflow = rows + withdrawn["changes"]
        self.assertTrue(withdrawn["changes"][0]["withdrawn"])
        self.assertEqual(follow(cursor, via_workflow)["abstention"], "stale_previous_turn")

    def test_access_revocation_asks_to_reask(self):
        first = remember()
        cursor = first["response"]["turn_id"]
        rows = RECORDS + first["changes"]

        # Branch-level grant removed while the policy generation marker stays.
        revoked_policy = {**POLICY,
                          "principals": {**POLICY["principals"], "demo-viewer": []}}
        response = follow(cursor, rows, policy=revoked_policy,
                          ctx={"generation": 2, "revision": 1})
        self.assertEqual(response["abstention"], "stale_previous_turn")

        # Page-level operator qualification removed.
        acl_revoked = with_record(rows, "CL-H-LINT", operators=["river-lead"])
        self.assertEqual(follow(cursor, acl_revoked)["abstention"], "stale_previous_turn")

        # Another operator presenting the same token cannot claim the thread.
        denied = follow(cursor, rows, actor="river-lead")
        self.assertEqual(denied["abstention"], "unavailable_previous_turn")

    def test_unknown_cursor_is_unavailable(self):
        rows = RECORDS + remember()["changes"]
        self.assertEqual(follow("CL-turn-missing", rows)["abstention"],
                         "unavailable_previous_turn")

    def test_invalidation_survives_rollback_and_authorization_restore(self):
        first = remember(turn_ref="rollback-case",
                         ctx={"generation": 1, "revision": 1})
        cursor = first["response"]["turn_id"]
        rows = RECORDS + first["changes"]

        # Referenced page is revised under a new policy/snapshot revision.
        revised = with_record(rows, "CL-H-LINT", page=8)
        self.assertEqual(
            follow(cursor, revised, ctx={"generation": 2, "revision": 2})["abstention"],
            "stale_previous_turn")

        # Roll the page text back, but the monotonic revision never goes back.
        rolled_back = with_record(revised, "CL-H-LINT", page=6)
        still_stale = follow(cursor, rolled_back,
                             ctx={"generation": 3, "revision": 3})
        self.assertEqual(still_stale["abstention"], "stale_previous_turn")

        # Recovery is a fresh question with a fresh continuation identifier.
        fresh = remember(turn_ref="rollback-case-new", records=rolled_back,
                         ctx={"generation": 3, "revision": 3})
        self.assertNotEqual(fresh["response"]["turn_id"], cursor)
        continued = follow(fresh["response"]["turn_id"],
                           rolled_back + fresh["changes"],
                           ctx={"generation": 3, "revision": 3})
        self.assertEqual(continued["items"][0]["id"], "CL-H-LINT")

        # Monotonic per-page version coordinate also keeps a content-restored
        # page dead for the old token even when the global revision is unchanged.
        first_b = remember(turn_ref="version-case",
                           ctx={"generation": 1, "revision": 1})
        cursor_b = first_b["response"]["turn_id"]
        rows_b = RECORDS + first_b["changes"]
        edited_b = with_record(rows_b, "CL-H-LINT", page=8, version=2)
        self.assertEqual(follow(cursor_b, edited_b)["abstention"],
                         "stale_previous_turn")
        restored_b = with_record(edited_b, "CL-H-LINT", page=6, version=3)
        self.assertEqual(follow(cursor_b, restored_b)["abstention"],
                         "stale_previous_turn")
        # The serving layer supplies the storage sequence as the coordinate.
        restored_ctx = {"generation": 4, "revision": 1,
                        "page_versions": {"CL-H-LINT": 3}}
        restored_plain = with_record(edited_b, "CL-H-LINT", page=6)
        self.assertEqual(follow(cursor_b, restored_plain, ctx=restored_ctx)["abstention"],
                         "stale_previous_turn")

    def test_generation_noise_alone_does_not_expire_binding(self):
        first = remember(ctx={"generation": 7, "revision": 1})
        cursor = first["response"]["turn_id"]
        rows = RECORDS + first["changes"]
        accepted = follow(cursor, rows, ctx={"generation": 99, "revision": 1})
        self.assertEqual(accepted["items"][0]["id"], "CL-H-LINT")

    def test_retry_save_same_answer_reuses_identifier_without_new_turn(self):
        first = remember(turn_ref="retry-save")
        cursor = first["response"]["turn_id"]
        rows = RECORDS + first["changes"]

        second = remember(turn_ref="retry-save", records=rows)
        self.assertEqual(second["response"]["turn_id"], cursor)
        self.assertEqual(second["response"]["manual"], "CL-H-LINT")
        self.assertNotIn("changes", second)

        third = remember(turn_ref="retry-save", records=rows)
        self.assertEqual(third["response"]["turn_id"], cursor)
        self.assertNotIn("changes", third)

        # The saved turn pins the scoped binding (revision, access digest,
        # page id, monotonic version, page content digest) and the citation.
        turn = first["changes"][0]
        self.assertEqual(turn["kind"], "turn")
        self.assertEqual(turn["actor"], "demo-viewer")
        self.assertEqual(turn["branch"], "滨河")
        self.assertEqual(turn["manual"], "CL-H-LINT")
        self.assertEqual(len(turn["binding"]), 5)
        self.assertEqual(turn["binding"][2], "CL-H-LINT")
        self.assertEqual(turn["citation"]["text"], RECORDS[0]["text"])


class ContinuationServiceTests(CatalogCase):
    def remember_via_service(self, generation, turn_ref, key, actor=VIEWER, query=Q_LINT):
        body = {"command": "remember_answer",
                "payload": {**query, "turn_ref": turn_ref},
                "expected_generation": generation}
        return self.edit("operate", body, key, actor)

    def follow_query(self, cursor, text="该页"):
        return {"branch": "滨河", "text": text, "previous_turn": cursor}

    def test_service_thread_survives_side_release_and_dies_on_reference_change(self):
        generation = self.seed()
        op = self.remember_via_service(generation, "q-0800", "remember-0800")
        cursor = op["response"]["turn_id"]
        generation = op["generation"]

        result = self.catalog.search(VIEWER, self.follow_query(cursor))
        self.assertEqual(result["items"][0]["id"], "CL-H-LINT")

        # Side page re-edition and publication must not break the thread.
        self.edit("ingest", {"events": [{
            "id": RECORDS[1]["id"], "sequence": 2,
            "record": dict(RECORDS[1], page=9, edition="2026-12")}]},
            "side-ingest", EDITOR)
        generation = self.edit("publish", {"revision": 1,
                                           "expected_generation": generation},
                                "side-publish")["generation"]
        result = self.catalog.search(VIEWER, self.follow_query(cursor))
        self.assertIsNone(result["abstention"], result)
        self.assertEqual(result["items"][0]["id"], "CL-H-LINT")

        # Referenced page revision invalidates the token and burns it.
        self.edit("ingest", {"events": [{
            "id": RECORDS[0]["id"], "sequence": 2,
            "record": dict(RECORDS[0], page=8)}]}, "lint-revise", EDITOR)
        generation = self.edit("publish", {"revision": 1,
                                           "expected_generation": generation},
                                "lint-publish")["generation"]
        result = self.catalog.search(VIEWER, self.follow_query(cursor))
        self.assertEqual(result["abstention"], "stale_previous_turn")

        # Restoring the old text under a new monotonic sequence still cannot
        # reconnect the old identifier.
        self.edit("ingest", {"events": [{
            "id": RECORDS[0]["id"], "sequence": 3, "record": dict(RECORDS[0])}]},
            "lint-restore", EDITOR)
        generation = self.edit("publish", {"revision": 1,
                                           "expected_generation": generation},
                                "lint-restore-publish")["generation"]
        result = self.catalog.search(VIEWER, self.follow_query(cursor))
        self.assertEqual(result["abstention"], "stale_previous_turn")

        # A fresh question after recovery starts a working thread.
        fresh = self.remember_via_service(generation, "q-1000", "remember-1000")
        result = self.catalog.search(
            VIEWER, self.follow_query(fresh["response"]["turn_id"], "上面的内容呢"))
        self.assertEqual(result["items"][0]["id"], "CL-H-LINT")

    def test_access_revocation_and_restore_never_reconnect_old_token(self):
        generation = self.seed()
        op = self.remember_via_service(generation, "q-access", "remember-access")
        cursor = op["response"]["turn_id"]
        generation = op["generation"]
        self.assertIsNone(self.catalog.search(VIEWER, self.follow_query(cursor))["abstention"])

        revoked = {**POLICY, "marker": "access-revoked",
                   "principals": {**POLICY["principals"], "demo-viewer": []}}
        revision = self.edit("stage", {"policy": revoked}, "revoke-stage", EDITOR)["revision"]
        generation = self.edit("publish", {"revision": revision,
                                           "expected_generation": generation},
                                "revoke-publish")["generation"]
        result = self.catalog.search(VIEWER, self.follow_query(cursor))
        self.assertEqual(result["abstention"], "stale_previous_turn")

        # Restore the original access policy (identical body deduplicates to
        # revision 1); the burned token must still refuse continuation.
        restored_revision = self.edit("stage", {"policy": POLICY}, "restore-stage",
                                      EDITOR)["revision"]
        self.assertEqual(restored_revision, 1)
        generation = self.edit("publish", {"revision": restored_revision,
                                           "expected_generation": generation},
                                "restore-publish")["generation"]
        result = self.catalog.search(VIEWER, self.follow_query(cursor))
        self.assertEqual(result["abstention"], "stale_previous_turn")

        fresh = self.remember_via_service(generation, "q-access-new", "remember-access-new")
        result = self.catalog.search(VIEWER, self.follow_query(fresh["response"]["turn_id"]))
        self.assertEqual(result["items"][0]["id"], "CL-H-LINT")

    def test_retry_operate_same_answer_reuses_identifier_and_publishes_nothing(self):
        generation = self.seed()
        body = {"command": "remember_answer",
                "payload": {**Q_LINT, "turn_ref": "retry-operate"},
                "expected_generation": generation}
        first = self.edit("operate", body, "operate-retry-key", VIEWER)
        cursor = first["response"]["turn_id"]
        new_generation = first["generation"]

        # Same idempotency key and identical body replays the stored response.
        replay = self.edit("operate", body, "operate-retry-key", VIEWER)
        self.assertEqual(replay, first)

        # A new retry key with the current generation reaches the domain
        # replay path: same identifier, no emitted change, no new release.
        retry = self.edit("operate", {**body, "expected_generation": new_generation},
                          "operate-retry-other-key", VIEWER)
        self.assertEqual(retry["response"]["turn_id"], cursor)
        self.assertEqual(retry["changed"], [])
        self.assertEqual(retry["generation"], new_generation)

        with self.catalog.store.transaction() as db:
            count = db.execute("SELECT COUNT(*) FROM documents WHERE id=?",
                               (cursor,)).fetchone()[0]
        self.assertEqual(count, 1)

    def test_concurrent_followups_and_publish_always_use_one_version(self):
        generation = self.seed()
        op = self.remember_via_service(generation, "q-race", "remember-race")
        cursor = op["response"]["turn_id"]
        generation = op["generation"]
        query = self.follow_query(cursor)
        errors = []
        gate = Barrier(3)

        def reader(_):
            gate.wait(timeout=5)
            try:
                for _ in range(25):
                    result = self.catalog.search(VIEWER, query)
                    self.assertIn("abstention", result)
                    self.assertIn("items", result)
                    if result["abstention"] is None:
                        self.assertEqual(result["items"][0]["id"], "CL-H-LINT")
                    else:
                        self.assertEqual(result["abstention"], "stale_previous_turn")
            except Exception as error:  # pragma: no cover - reported below
                errors.append(error)

        def publisher():
            gate.wait(timeout=5)
            self.edit("ingest", {"events": [{
                "id": RECORDS[1]["id"], "sequence": 2,
                "record": dict(RECORDS[1], page=11)}]}, "race-side-ingest", EDITOR)
            return self.edit("publish", {"revision": 1,
                                         "expected_generation": generation},
                             "race-side-publish", PUBLISHER)

        with ThreadPoolExecutor(max_workers=3) as pool:
            readers = [pool.submit(reader, index) for index in range(2)]
            publish_future = pool.submit(publisher)
            publish_future.result(timeout=10)
            for future in readers:
                future.result(timeout=10)
        self.assertEqual(errors, [])


class HttpContinuationTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {VIEW_TOKEN: VIEWER, EDIT_TOKEN: EDITOR, PUBLISH_TOKEN: PUBLISHER}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.generation = self.seed()

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None, key=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key is not None:
            headers["Idempotency-Key"] = key
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            connection.request(verb, path, json.dumps(body) if body is not None else None,
                                headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_http_remember_then_followup_and_stale_after_revoke(self):
        status, op = self.request("POST", "/v1/operate", VIEW_TOKEN, {
            "command": "remember_answer",
            "payload": {**Q_LINT, "turn_ref": "http-q-1"},
            "expected_generation": self.generation}, "http-remember-1")
        self.assertEqual(status, 200, op)
        cursor = op["response"]["turn_id"]

        status, result = self.request("POST", "/v1/search", VIEW_TOKEN,
                                      {"query": {"branch": "滨河", "text": "该页",
                                                 "previous_turn": cursor}})
        self.assertEqual(status, 200, result)
        self.assertIsNone(result["abstention"])
        self.assertEqual(result["items"][0]["id"], "CL-H-LINT")

        # Revoke the branch grant through the HTTP control plane.
        revoked = {**POLICY, "marker": "http-revoke",
                   "principals": {**POLICY["principals"], "demo-viewer": []}}
        status, staged = self.request("POST", "/v1/stage", EDIT_TOKEN,
                                     {"policy": revoked}, "http-stage")
        self.assertEqual(status, 200, staged)
        status, published = self.request("POST", "/v1/publish", PUBLISH_TOKEN,
                                          {"revision": staged["revision"],
                                           "expected_generation": op["generation"]},
                                          "http-publish")
        self.assertEqual(status, 200, published)

        status, result = self.request("POST", "/v1/search", VIEW_TOKEN,
                                      {"query": {"branch": "滨河", "text": "该页",
                                                 "previous_turn": cursor}})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["abstention"], "stale_previous_turn")


if __name__ == "__main__":
    unittest.main()
