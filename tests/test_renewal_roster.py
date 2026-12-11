"""Acceptance tests for the 续租缴费单投递排班清单 scenario.

Covers the day-22 six-chain renumbering trap (2/4/6 inverted slip numbers),
the seventh unlinked same-day dual slip with the duty-room decision, the
two-window concurrent roster fetches with the 40 ms bound, and the day-24
concurrent identical supplement application with idempotent voucher replay
and the resulting day-26 wait.
"""

import http.client
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import TestCase

from app.domain.cadence import order_attempts, sequence
from app.domain.renewal import (
    HOUSEHOLD_ID,
    RENEWAL_POLICY,
    RosterBoard,
    RosterConflict,
    RosterRejected,
    build_roster,
    scenario_records,
)
from app.domain.workflow import apply
from tests.support import PUBLISHER, CatalogCase

PUBLISHER_ACTOR = {"actor": "housing-clerk", "role": "publisher", "generation": 1}
DAY_LIMIT_MS = 40.0


def six_items(roster):
    return roster["items"][:6]


def boot_renewal(catalog):
    """Seed the base catalog, then ingest+publish the seven-item scenario."""
    catalog.seed()
    records = scenario_records(small_count=6)
    events = [{"id": row["id"], "sequence": 1, "record": row} for row in records]
    catalog.edit(PUBLISHER, "ingest", {"events": events}, "renewal-ingest")
    staged = catalog.edit(PUBLISHER, "stage", {"policy": RENEWAL_POLICY}, "renewal-policy")
    return catalog.edit(
        PUBLISHER, "publish", {"revision": staged["revision"], "expected_generation": 1},
        "renewal-publish")["generation"]


class RenewalRosterDomainTests(TestCase):
    """Pure domain checks; no database needed."""

    def test_seven_pieces_roster_shape(self):
        roster = build_roster(scenario_records(small_count=6), member=HOUSEHOLD_ID, day=22)
        self.assertEqual(roster["count"], 7)
        self.assertEqual([item["notice_id"] for item in roster["items"]],
                         [f"RN-{i:02d}" for i in range(1, 8)])
        self.assertEqual(roster["ready_count"], 0)

    def test_renumbering_2_4_6_never_changes_due_day_or_proof(self):
        for small_count in (0, 2, 4, 6):
            with self.subTest(small_count=small_count):
                records = scenario_records(small_count=small_count)
                roster = build_roster(records, member=HOUSEHOLD_ID, day=22)
                six = six_items(roster)
                self.assertEqual([item["next_day"] for item in six], [24] * 6)
                self.assertTrue(all(not item["ready"] for item in six))
                self.assertEqual(roster["blocked_count"], 7)  # six at 24 + RN-07 duty day 23
                for index, item in enumerate(six, start=1):
                    inverted = index <= small_count
                    supplement_number = 1000 + index if inverted else 95000 + index
                    supplement_id = f"DL-{supplement_number}"
                    self.assertEqual(item["previous_delivery"], supplement_id)
                    self.assertEqual(item["last_proof"], supplement_id)
                    self.assertEqual(item["voucher"], supplement_id)
                    self.assertEqual(item["cadence_reason"], "awaiting_confirmation")
                    self.assertEqual(item["channel"], "online")
                    # The ordered chain's tail is the own supplement even though
                    # its number is smaller than the original return number.
                    chain = item["chain"]
                    self.assertEqual(chain[-1]["id"], supplement_id)
                    self.assertEqual(chain[0]["id"], f"DL-{90000 + index}")

    def test_ordering_is_link_based_not_number_based(self):
        records = scenario_records(small_count=6)
        notice = next(row for row in records if row["id"] == "RN-01")
        member = next(row for row in records if row["id"] == HOUSEHOLD_ID)
        ordered = sequence(notice, member, records)
        self.assertEqual([row["id"] for row in ordered], ["DL-90001", "DL-1001"])
        # Direct helper sanity: without links the stable id order still applies.
        pair = [{"id": "DL-2", "event_day": 22}, {"id": "DL-1", "event_day": 22}]
        self.assertEqual([row["id"] for row in order_attempts(pair)], ["DL-1", "DL-2"])

    def test_counter_rejects_each_of_the_six_on_day_22(self):
        board = RosterBoard(scenario_records(small_count=6))
        for index in range(1, 7):
            notice_id = f"RN-{index:02d}"
            with self.assertRaises(RosterRejected) as caught:
                board.file_application(
                    f"BA-D22-{notice_id}",
                    {"notice": notice_id, "member": HOUSEHOLD_ID, "day": 22,
                     "channel": "online", "delivery": f"DL-REJ-{index}"}, day=22)
            self.assertEqual(caught.exception.details["next_day"], 24)
            # A rejection creates no slip and no application ledger entry.
            self.assertEqual(board.delivery_count(notice_id), 2)
        self.assertEqual(board.application_count(), 0)

    def test_workflow_apply_enforces_day22_backoff_and_allows_day24(self):
        records = scenario_records(small_count=6)
        payload = {"notice": "RN-01", "member": HOUSEHOLD_ID, "notice_revision": 1,
                   "day": 22, "delivery": "DL-2299", "channel": "online",
                   "application_id": "BA-D22-RN01"}
        with self.assertRaisesRegex(ValueError, "cadence"):
            apply("file_supplement_application", payload, records, RENEWAL_POLICY, PUBLISHER_ACTOR)
        ready = apply("file_supplement_application", {**payload, "day": 24, "delivery": "DL-2401"},
                       records, RENEWAL_POLICY, PUBLISHER_ACTOR)
        change = ready["changes"][0]
        self.assertEqual(change["previous_delivery"], "DL-1001")
        self.assertEqual(change["event_day"], 24)
        self.assertEqual(ready["response"]["voucher"], "DL-2401")
        # The legacy command keeps its strict DL id pattern and semantics.
        with self.assertRaisesRegex(ValueError, "invalid delivery ID"):
            apply("send_policy_copy", {**payload, "day": 24, "delivery": "BAD-ID"},
                  records, RENEWAL_POLICY, PUBLISHER_ACTOR)

    def test_seventh_ambiguous_pair_waits_for_duty_room_date(self):
        records = scenario_records(small_count=6, duty_release_day=23)
        roster = build_roster(records, member=HOUSEHOLD_ID, day=22)
        seventh = roster["items"][6]
        self.assertEqual(seventh["notice_id"], "RN-07")
        self.assertTrue(seventh["ambiguous"])
        self.assertTrue(seventh["duty_decided"])
        self.assertEqual(seventh["next_day"], 23)
        self.assertEqual(seventh["cadence_reason"], "duty_room_decision")

        board = RosterBoard(records)
        with self.assertRaises(RosterRejected) as caught:
            board.file_application("BA-D22-RN07",
                                   {"notice": "RN-07", "day": 22, "channel": "online",
                                    "delivery": "DL-70100"}, day=22)
        self.assertEqual(caught.exception.details["next_day"], 23)
        accepted = board.file_application("BA-D23-RN07",
                                         {"notice": "RN-07", "day": 23, "channel": "online",
                                          "delivery": "DL-70101"}, day=23)
        self.assertEqual(accepted["voucher"], "DL-70101")
        self.assertEqual(board.item("RN-07", day=23)["next_day"], 25)  # 23 + 2 reply wait

    def test_seventh_without_duty_decision_defaults_to_two_day_window(self):
        records = scenario_records(small_count=6, include_duty_decision=False)
        roster = build_roster(records, member=HOUSEHOLD_ID, day=22)
        seventh = roster["items"][6]
        self.assertEqual(seventh["next_day"], 24)
        self.assertFalse(seventh["duty_decided"])
        # Caller-supplied duty decision (the duty room's authority) is honoured.
        roster23 = build_roster(records, member=HOUSEHOLD_ID, day=22, duty={"release_day": 23})
        self.assertEqual(roster23["items"][6]["next_day"], 23)
        roster_wait1 = build_roster(records, member=HOUSEHOLD_ID, day=22, duty=1)
        self.assertEqual(roster_wait1["items"][6]["next_day"], 23)

    def test_two_windows_fetch_roster_ten_times_each_under_40ms(self):
        board = RosterBoard(scenario_records(small_count=6))
        gate = Barrier(2)
        durations = []
        results = []
        lock = threading.Lock()

        def window(_):
            gate.wait(timeout=5)
            for _ in range(10):
                started = time.perf_counter()
                roster = board.fetch(day=22)
                elapsed_ms = (time.perf_counter() - started) * 1000
                with lock:
                    durations.append(elapsed_ms)
                    results.append(roster)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(window, range(2)))
        self.assertEqual(len(durations), 20)
        self.assertTrue(all(duration <= DAY_LIMIT_MS for duration in durations),
                        f"slow fetches: {sorted(durations, reverse=True)[:5]}")
        fingerprints = {
            json.dumps([(item["notice_id"], item["next_day"], item["previous_delivery"])
                        for item in roster["items"]], sort_keys=True)
            for roster in results}
        self.assertEqual(len(fingerprints), 1)
        self.assertTrue(all(roster["count"] == 7 for roster in results))

    def test_day24_concurrent_same_application_yields_one_voucher_and_day26(self):
        board = RosterBoard(scenario_records(small_count=6))
        payload = {"notice": "RN-01", "member": HOUSEHOLD_ID, "day": 24,
                   "channel": "online", "delivery": "DL-2401"}
        before = board.item("RN-01", day=24)
        self.assertEqual((before["next_day"], before["ready"], before["previous_delivery"]),
                         (24, True, "DL-1001"))

        gate = Barrier(2)
        outcomes = []

        def file_once(_):
            gate.wait(timeout=5)
            outcomes.append(board.file_application("BA-24-RN01", payload, day=24))

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(file_once, range(2)))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(outcomes[0]["voucher"], "DL-2401")
        # A window that never received the reply retries with the original application.
        retry = board.retry_application("BA-24-RN01", payload, day=24)
        self.assertEqual(retry["voucher"], "DL-2401")
        self.assertEqual(board.application_count(), 1)
        self.assertEqual(board.delivery_count("RN-01"), 3)  # return + own supplement + new slip
        after = board.item("RN-01", day=24)
        self.assertEqual(after["next_day"], 26)
        self.assertEqual(after["previous_delivery"], "DL-2401")

    def test_seventh_inflight_online_acknowledgement_blocks_duplicate_payment_notice(self):
        records = scenario_records(small_count=6, duty_release_day=23)
        # The in-flight 网信发出联 DL-70002 arrives and is signed for.
        for row in records:
            if row.get("id") == "DL-70002":
                row["status"] = "acknowledged"
        roster = build_roster(records, member=HOUSEHOLD_ID, day=23)
        seventh = next(item for item in roster["items"] if item["notice_id"] == "RN-07")
        self.assertEqual(seventh["status"], "completed")
        self.assertIsNone(seventh["next_day"])
        board = RosterBoard(records)
        with self.assertRaises(RosterRejected):
            board.file_application("BA-D23-RN07-DUP",
                                   {"notice": "RN-07", "day": 23, "channel": "online",
                                    "delivery": "DL-70102"}, day=23)

    def test_same_application_key_different_content_conflicts(self):
        board = RosterBoard(scenario_records(small_count=6))
        board.file_application("BA-X", {"notice": "RN-01", "day": 24, "channel": "online",
                                        "delivery": "DL-2401"}, day=24)
        with self.assertRaises(RosterConflict):
            board.file_application("BA-X", {"notice": "RN-01", "day": 24, "channel": "mail",
                                            "delivery": "DL-2402"}, day=24)


class RenewalServiceTests(CatalogCase):
    """End-to-end through CatalogService + SQLite WAL and the idempotency layer."""

    def boot_renewal(self):
        return boot_renewal(self.catalog)

    def test_service_roster_matches_domain_expectations(self):
        self.boot_renewal()
        result = self.catalog.roster(PUBLISHER, {"member": HOUSEHOLD_ID, "day": 22})
        self.assertEqual(result["count"], 7)
        six = result["items"][:6]
        self.assertEqual([item["next_day"] for item in six], [24] * 6)
        self.assertEqual([item["previous_delivery"] for item in six],
                         [f"DL-{1000 + i}" for i in range(1, 7)])
        self.assertEqual(result["items"][6]["next_day"], 23)

    def test_service_concurrent_fetches_meet_40ms(self):
        self.boot_renewal()
        gate = Barrier(2)
        durations, ok = [], []
        lock = threading.Lock()

        def window(_):
            gate.wait(timeout=5)
            for _ in range(10):
                started = time.perf_counter()
                result = self.catalog.roster(PUBLISHER, {"member": HOUSEHOLD_ID, "day": 22})
                elapsed = (time.perf_counter() - started) * 1000
                with lock:
                    durations.append(elapsed)
                    ok.append(result["count"] == 7)

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(window, range(2)))
        self.assertEqual(len(durations), 20)
        self.assertTrue(all(ok))
        self.assertTrue(all(d <= DAY_LIMIT_MS for d in durations),
                        f"slow service fetches: {sorted(durations, reverse=True)[:5]}")

    def test_service_concurrent_operate_is_idempotent_and_recomputes_day26(self):
        generation = self.boot_renewal()
        body = {"command": "file_supplement_application",
                "payload": {"notice": "RN-01", "member": HOUSEHOLD_ID, "notice_revision": 1,
                            "day": 24, "channel": "online", "delivery": "DL-2401",
                            "application_id": "BA-24-RN01"},
                "expected_generation": generation}
        gate = Barrier(2)
        responses = []

        def window(_):
            gate.wait(timeout=5)
            responses.append(self.catalog.edit(PUBLISHER, "operate", body, "BA-24-RN01"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(window, range(2)))
        self.assertEqual(responses[0], responses[1])
        self.assertEqual(responses[0]["response"]["voucher"], "DL-2401")
        # Lost-reply retry with the original application key and body.
        retry = self.catalog.edit(PUBLISHER, "operate", body, "BA-24-RN01")
        self.assertEqual(retry, responses[0])
        operate_events = [event for event in self.catalog.events(PUBLISHER, after=0)
                          if event["action"] == "operate"]
        self.assertEqual(len(operate_events), 1)
        roster = self.catalog.roster(PUBLISHER, {"member": HOUSEHOLD_ID, "day": 24})
        rn01 = next(item for item in roster["items"] if item["notice_id"] == "RN-01")
        self.assertEqual((rn01["next_day"], rn01["previous_delivery"]), (26, "DL-2401"))
        # Day-22 re-processing of the same six is still rejected through the API.
        bad_body = {"command": "file_supplement_application",
                    "payload": {"notice": "RN-02", "member": HOUSEHOLD_ID, "notice_revision": 1,
                                "day": 22, "channel": "online", "delivery": "DL-2299"},
                    "expected_generation": responses[0]["generation"]}
        from app.errors import BusinessError
        with self.assertRaises(BusinessError) as caught:
            self.catalog.edit(PUBLISHER, "operate", bad_body, "BA-D22-RN02")
        self.assertIn("cadence", str(caught.exception))


VIEW_TOKEN = "renewal-viewer-token-is-local-only-001"
PUBLISH_TOKEN = "renewal-publisher-token-is-local-only-003"


class RenewalHttpRosterTests(CatalogCase):
    def setUp(self):
        super().setUp()
        from app.access import Actor
        from app.http_api import create_server
        tokens = {VIEW_TOKEN: Actor("renewal-viewer", "viewer"),
                  PUBLISH_TOKEN: Actor("renewal-publisher", "publisher")}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        boot_renewal(self.catalog)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def get_roster(self):
        started = time.perf_counter()
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request("GET", f"/v1/roster?member={HOUSEHOLD_ID}&day=22",
                           headers={"Authorization": f"Bearer {PUBLISH_TOKEN}"})
            response = client.getresponse()
            body = json.loads(response.read())
            status = response.status
        finally:
            client.close()
        return status, body, (time.perf_counter() - started) * 1000

    def test_http_two_windows_fetch_ten_each_under_40ms(self):
        gate = Barrier(2)
        rows = []
        lock = threading.Lock()

        def window(_):
            gate.wait(timeout=5)
            for _ in range(10):
                status, body, elapsed = self.get_roster()
                with lock:
                    rows.append((status, body, elapsed))

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(window, range(2)))
        self.assertEqual(len(rows), 20)
        self.assertTrue(all(status == 200 for status, _, _ in rows))
        self.assertTrue(all(elapsed <= DAY_LIMIT_MS for _, _, elapsed in rows),
                        f"slow HTTP fetches: {sorted((e for _,_,e in rows), reverse=True)[:5]}")
        body = rows[0][1]
        self.assertEqual(body["count"], 7)
        self.assertEqual([item["next_day"] for item in body["items"][:6]], [24] * 6)
        self.assertEqual(body["items"][6]["next_day"], 23)

    def test_roster_requires_authentication(self):
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            client.request("GET", f"/v1/roster?member={HOUSEHOLD_ID}&day=22")
            response = client.getresponse()
            self.assertEqual(response.status, 401)
            response.read()
        finally:
            client.close()

    def test_http_two_windows_file_same_application_get_one_voucher_day26(self):
        generation = self.catalog.status()["generation"]
        body = {"command": "file_supplement_application",
                "payload": {"notice": "RN-01", "member": HOUSEHOLD_ID, "notice_revision": 1,
                            "day": 24, "channel": "online", "delivery": "DL-2401",
                            "application_id": "BA-24-RN01"},
                "expected_generation": generation}
        gate = Barrier(2)
        responses = []
        statuses = []

        def window(_):
            gate.wait(timeout=5)
            client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
            try:
                client.request("POST", "/v1/operate", json.dumps(body),
                                {"Authorization": f"Bearer {PUBLISH_TOKEN}",
                                 "Content-Type": "application/json",
                                 "Idempotency-Key": "BA-24-RN01"})
                response = client.getresponse()
                raw = response.read()
                statuses.append(response.status)
                responses.append(json.loads(raw))
            finally:
                client.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(window, range(2)))
        self.assertEqual(sorted(statuses), [200, 200])
        self.assertEqual(responses[0], responses[1])
        self.assertEqual(responses[0]["response"]["voucher"], "DL-2401")
        # A lost-reply retry over HTTP with the same key replays the voucher.
        client = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            client.request("POST", "/v1/operate", json.dumps(body),
                            {"Authorization": f"Bearer {PUBLISH_TOKEN}",
                             "Content-Type": "application/json",
                             "Idempotency-Key": "BA-24-RN01"})
            response = client.getresponse()
            retry = json.loads(response.read())
            self.assertEqual(response.status, 200)
        finally:
            client.close()
        self.assertEqual(retry, responses[0])
        roster = self.catalog.roster(PUBLISHER, {"member": HOUSEHOLD_ID, "day": 24})
        rn01 = next(item for item in roster["items"] if item["notice_id"] == "RN-01")
        self.assertEqual((rn01["next_day"], rn01["previous_delivery"]), (26, "DL-2401"))
        operate_events = [event for event in self.catalog.events(PUBLISHER, after=0)
                          if event["action"] == "operate"]
        self.assertEqual(len(operate_events), 1)
