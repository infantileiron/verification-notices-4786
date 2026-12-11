from unittest import TestCase

from app.domain.contracts import DEMOS, MAIN, POLICY, RECORDS
from app.domain.engine import evaluate
from app.domain.workflow import apply


VIEWER = {"actor": "demo-viewer", "role": "viewer", "generation": 1}
PUBLISHER = {"actor": "housing-clerk", "role": "publisher", "generation": 1}
BOUNCE = {"delivery": "DL-400", "notice": "HN-41", "member": "HM-101", "notice_revision": 1, "delivery_revision": 1,
          "day": 22, "outcome": "bounce"}


def merged(*changes):
    rows = {row["id"]: row for row in RECORDS}
    rows.update({row["id"]: row for row in changes})
    return list(rows.values())


class NoticeCadenceTests(TestCase):
    def test_seed(self):
        for query, expected in DEMOS:
            self.assertEqual(next((row["id"] for row in evaluate(query, RECORDS, POLICY, VIEWER)["items"]), None), expected)

    def test_retained_attempt_keeps_policy_due_priority(self):
        outcome = evaluate(MAIN, RECORDS, POLICY, VIEWER)["items"][0]
        self.assertEqual(outcome["urgency"], "deadline_near")
        self.assertEqual(outcome["cadence_reason"], "awaiting_confirmation")

    def test_bounce_delays_and_switches_channel(self):
        event = apply("log_delivery_outcome", BOUNCE, RECORDS, POLICY, PUBLISHER)["changes"][0]
        rows = evaluate(MAIN, merged(event), POLICY, VIEWER)["items"]
        self.assertEqual(rows[0]["id"], "HN-52")
        self.assertEqual((rows[1]["next_day"], rows[1]["channel"], rows[1]["ready"]), (24, "mail", False))

    def test_member_acl_is_actor_based_and_no_query_override(self):
        outcome = evaluate({**MAIN, "member": "HM-101"}, RECORDS, POLICY, {**VIEWER, "actor": "north-resident"})
        self.assertEqual([row["id"] for row in outcome["items"]], ["HN-64"])
        self.assertEqual(outcome["items"][0]["channel"], "mail")

    def test_ack_suppresses_current_notice_only(self):
        event = apply("log_delivery_outcome", {**BOUNCE, "outcome": "acknowledged"}, RECORDS, POLICY, PUBLISHER)["changes"][0]
        current = merged(event)
        self.assertEqual([row["id"] for row in evaluate(MAIN, current, POLICY, VIEWER)["items"]], ["HN-52"])
        self.assertEqual(evaluate(MAIN, merged(event, {**RECORDS[0], "revision": 2}), POLICY, VIEWER)["items"][0]["id"], "HN-41")

    def test_receipt_not_moved_across_recipients(self):
        with self.assertRaisesRegex(ValueError, "recipient"):
            apply("log_delivery_outcome", {**BOUNCE, "member": "HM-110"}, RECORDS, POLICY, PUBLISHER)

    def test_send_requires_backoff_window_and_recomputed_channel(self):
        event = apply("log_delivery_outcome", BOUNCE, RECORDS, POLICY, PUBLISHER)["changes"][0]
        payload = {**BOUNCE, "delivery": "DL-402", "channel": "mail"}
        with self.assertRaisesRegex(ValueError, "cadence"):
            apply("send_policy_copy", payload, merged(event), POLICY, PUBLISHER)
        ready = apply("send_policy_copy", {**payload, "day": 24}, merged(event), POLICY, PUBLISHER)
        self.assertEqual(ready["changes"][0]["previous_delivery"], "DL-400")

    def test_corrupt_active_attempt_is_quarantined(self):
        records = merged({**RECORDS[-1], "channel": "fax"})
        outcome = evaluate(MAIN, records, POLICY, VIEWER)
        self.assertEqual(outcome["quarantined"], 1)
        self.assertEqual(outcome["items"][0]["id"], "HN-52")

    def test_revision_race_prevents_outcome_replay(self):
        closed = apply("log_delivery_outcome", BOUNCE, RECORDS, POLICY, PUBLISHER)["changes"][0]
        with self.assertRaisesRegex(ValueError, "no longer waiting"):
            apply("log_delivery_outcome", BOUNCE, merged(closed), POLICY, PUBLISHER)
