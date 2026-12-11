"""续租缴费单·投递排班清单（第 22 天七件场景）。

业务规则（来自投递规程与本次报修说明）：

* 同一户七张续租缴费单：六件第 22 天被邮局退回（邮寄退件联），住务员当天
  用网信逐封补发，每张补投联都以显式引用（原退件号）指回各自的退件联。
* 网信发出后等两天回音；第 22 天发出的补投联，下次可投日为第 24 天。
* 单号/补投联号码只用于认件，绝不参与排班排序；换号导致补投联号码小于原
  退件号时，排班仍必须把“上次投递凭证”指向该件自己的补投联。
* 第 22 天柜台再办六件中的任何一件，都必须当场退回申请。
* 第七件是同天“邮寄退件联 + 网信发出联”且互无前单引用、交接先后不可考的
  歧义对；等待时长由值班室决定（``duty_decision`` 记录或 ``duty`` 参数），
  柜台只按排班给出的放行日受理。
* 第 24 天仍无回音的一件可再办；同一补投申请在两个窗口并发/重试时只生成
  一张补投联、两处拿到同一凭证；第 24 天新发的网信等两天 → 第 26 天。
"""

from copy import deepcopy
from threading import RLock
import time

from .cadence import (
    LINK_FIELDS,
    keywords,
    natural,
    order_attempts,
    record_aliases,
    schedule,
    sequence,
)

REPLY_WAIT_DAYS = 2
ROSTER_FETCH_LIMIT_MS = 40.0

RENEWAL_POLICY = {
    "day": 22,
    "topics": ["membership", "maintenance", "renewal"],
    "retry_days": [2, 4, 8],
    "pressure_days": 3,
    "unseen_days": REPLY_WAIT_DAYS,
    "online_reply_days": REPLY_WAIT_DAYS,
    "maximum": 50,
}

HOUSEHOLD_ID = "HM-REN22"
HOUSEHOLD_ACTOR = "renewal-clerk"
NOTICE_IDS = [f"RN-{index:02d}" for index in range(1, 8)]


class RosterError(ValueError):
    """Base class for roster/counter failures (mapped to a structured 400)."""


class RosterRejected(RosterError):
    """The counter must return the application on the spot."""

    def __init__(self, message, *, details=None):
        super().__init__(message)
        self.details = details or {}


class RosterConflict(RosterError):
    """Same application identity reused with different content."""


def _day(value, name="day", default=22):
    if value is None:
        return default
    if type(value) is str and value.isascii() and value.isdecimal():
        value = int(value)
    return natural(value, name, 1, 100000)


def resolve_member(records, member=None, actor=None):
    rows = [row for row in records if row.get("kind") == "member" and row.get("state", "active") == "active"]
    if member is not None:
        for row in rows:
            if row.get("id") == member or row.get("member") == member:
                return row
        raise RosterError(f"unknown household/member: {member}")
    if actor is not None:
        matches = [row for row in rows if row.get("actor") == actor]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise RosterError(f"no active member for actor: {actor}")
        raise RosterError("actor maps to multiple households")
    if len(rows) == 1:
        return rows[0]
    raise RosterError("household/member is required when several members exist")


def _notice_matches(notice, member_row, records, notice_ids, topic, text):
    if notice.get("kind") != "notice" or notice.get("state") != "published":
        return False
    if notice.get("building") != member_row.get("building"):
        return False
    if notice_ids is not None and notice["id"] not in set(notice_ids):
        return False
    if topic is not None and notice.get("topic") != topic:
        return False
    if text:
        terms = keywords(text)
        if terms - (keywords(notice.get("title", "")) | keywords(notice.get("topic", ""))):
            return False
    if notice_ids is None and not any(
        row.get("kind") == "delivery" and row.get("member") == member_row["id"]
        and row.get("notice") == notice["id"] for row in records
    ):
        # Without an explicit notice list, only roster the household's own pieces.
        return False
    return True


def chain_view(rows):
    return [
        {"id": row["id"], "channel": row.get("channel"), "event_day": row.get("event_day"),
         "status": row.get("status"), "revision": row.get("revision", 1),
         **{field: row[field] for field in LINK_FIELDS if isinstance(row.get(field), str)}}
        for row in rows
    ]


def _is_ambiguous_pair(history):
    """Same-day mail-return + online-send pair with no resolvable handover link."""
    if len(history) != 2:
        return False
    days = {row["event_day"] for row in history}
    channels = {row.get("channel") for row in history}
    if len(days) != 1 or channels != {"mail", "online"}:
        return False
    ids = {row["id"] for row in history}
    for row in history:
        ref = None
        for field in LINK_FIELDS:
            value = row.get(field)
            if isinstance(value, str) and value.strip():
                ref = value.strip()
                break
        if ref is not None:
            target = next((other for other in history if ref in record_aliases(other)), None)
            if target is not None and target["id"] in ids:
                return False
    return True


def build_roster(records, *, member=None, day=None, policy=None, actor=None,
                 notice_ids=None, topic=None, text=None, duty=None):
    """Build the seven-item delivery roster for one household as of ``day``.

    Returns a plain JSON-serializable dict.  Every item carries the canonical
    scheduling keys used by the rest of the app (``next_day``, ``channel``,
    ``ready``, ``cadence_reason``, ``previous_delivery``) plus Chinese-scenario
    aliases (``next_delivery_day``, ``release_day``, ``last_proof``,
    ``voucher``, ``last_slip``).
    """
    policy = policy or RENEWAL_POLICY
    as_of = _day(day, "roster day", policy.get("day", 22))
    member_row = resolve_member(records, member=member, actor=actor)
    notices = [row for row in records
               if _notice_matches(row, member_row, records, notice_ids, topic, text)]
    notices = sorted(notices, key=lambda row: row["id"])
    items = []
    for notice in notices:
        item_records = records
        if duty is not None:
            # A caller-supplied duty decision targets one notice (or applies to
            # every notice when given as a bare wait-day integer).  The canonical
            # fixture instead carries a duty_decision record targeting RN-07.
            spec = duty if isinstance(duty, dict) else {"wait_days": duty}
            target = spec.get("notice")
            if target is None or target == notice["id"]:
                decision = duty_decision_record(member_row["id"], {**spec, "notice": notice["id"]}, as_of)
                item_records = [*records, decision]
        try:
            cadence = schedule(notice, member_row, item_records, as_of, policy)
        except (ValueError, KeyError) as error:
            raise RosterError(f"invalid delivery chain for {notice['id']}: {error}") from error
        ordered_chain = sequence(notice, member_row, item_records)
        history = [row for row in ordered_chain if row["event_day"] <= as_of]
        tail = history[-1] if history else None
        if cadence is None:
            item = {
                "notice_id": notice["id"], "id": notice["id"],
                "title": notice.get("title", ""), "member": member_row["id"],
                "channel": None, "next_day": None, "next_delivery_day": None,
                "release_day": None, "ready": False, "releasable": False,
                "reason": "acknowledged", "cadence_reason": "acknowledged",
                "previous_delivery": None, "last_proof": None, "proof": None,
                "voucher": None, "last_slip": None, "tail_id": tail["id"] if tail else None,
                "chain": chain_view(history), "ambiguous": False, "duty_decided": False,
                "status": "completed",
            }
        else:
            ready = cadence.day <= as_of
            duty_decided = cadence.reason == "duty_room_decision"
            item = {
                "notice_id": notice["id"], "id": notice["id"],
                "title": notice.get("title", ""), "member": member_row["id"],
                "channel": cadence.channel,
                "next_day": cadence.day,
                "next_delivery_day": cadence.day,
                "release_day": cadence.day,
                "ready": ready,
                "releasable": ready,
                "can_release": ready,
                "reason": cadence.reason,
                "cadence_reason": cadence.reason,
                "previous_delivery": cadence.prior,
                "last_proof": cadence.prior,
                "proof": cadence.prior,
                "voucher": cadence.prior,
                "last_slip": cadence.prior,
                "tail_id": tail["id"] if tail else None,
                "chain": chain_view(history),
                "ambiguous": _is_ambiguous_pair(history),
                "duty_decided": duty_decided,
                "status": "waiting" if not ready else "due",
            }
        items.append(item)
    return {
        "kind": "renewal_delivery_roster",
        "day": as_of,
        "member": member_row["id"],
        "household": member_row["id"],
        "actor": member_row.get("actor"),
        "count": len(items),
        "items": items,
        "ready_count": sum(1 for item in items if item["ready"]),
        "blocked_count": sum(1 for item in items if item["next_day"] is not None and not item["ready"]),
        "policy": policy,
    }


# Backwards/forwards-friendly names for the same roster entry point.
roster_for_household = build_roster
household_roster = build_roster
delivery_roster = build_roster
schedule_roster = build_roster


def duty_decision_record(member_id, duty, day=22):
    """Normalize a duty-room decision (int wait days or a dict) into a record."""
    if isinstance(duty, int):
        release_day = day + duty
        wait_days = duty
        decision_id = f"DUTY-{member_id}-{day}+{duty}"
        channel = None
    elif isinstance(duty, dict):
        release_day = duty.get("release_day", duty.get("next_day", duty.get("until_day")))
        wait_days = duty.get("wait_days", duty.get("hold_days", duty.get("delay_days")))
        decided = _day(duty.get("decided_day", day), "decision day", day)
        if release_day is None:
            wait_days = int(wait_days) if wait_days is not None else REPLY_WAIT_DAYS
            release_day = decided + wait_days
        else:
            release_day = _day(release_day, "release day", day)
            wait_days = duty.get("wait_days", release_day - decided)
        decision_id = duty.get("id", f"DUTY-{member_id}-{decided}-{release_day}")
        channel = duty.get("channel")
    else:
        raise RosterError("duty decision must be wait days or an object")
    record = {
        "id": str(decision_id), "kind": "duty_decision", "member": member_id,
        "notice": duty.get("notice") if isinstance(duty, dict) else None,
        "decided_day": day if isinstance(duty, int) else decided,
        "release_day": release_day, "wait_days": wait_days,
        "authority": "duty_room", "state": "active",
        "reason": (duty.get("reason") if isinstance(duty, dict) else None)
        or "值班室对同天歧义双单的等待时长决定",
    }
    if record["notice"] is None:
        record.pop("notice")
    if channel:
        record["channel"] = channel
    return record


def gate_application(item, day, channel=None):
    """Counter gate: applications before the roster release day are returned."""
    as_of = _day(day, "application day")
    if item.get("next_day") is None:
        raise RosterRejected("该件已签收确认，无需再投递", details={"notice_id": item.get("notice_id")})
    if as_of < item["next_day"]:
        raise RosterRejected(
            f"第{as_of}天未到排班放行日第{item['next_day']}天，补投申请当场退回",
            details={"notice_id": item.get("notice_id"), "day": as_of,
                     "next_day": item["next_day"], "previous_delivery": item.get("previous_delivery")})
    if channel is not None and item.get("channel") and channel != item["channel"]:
        raise RosterRejected(
            f"排班要求渠道为 {item['channel']}，申请渠道 {channel} 不符",
            details={"notice_id": item.get("notice_id"), "channel": channel,
                     "planned_channel": item["channel"]})
    return True


def scenario_member():
    return {"id": HOUSEHOLD_ID, "kind": "member", "actor": HOUSEHOLD_ACTOR,
            "building": "south", "preferred": ["online", "mail"], "state": "active",
            "household": "同一户续租住户"}


def scenario_notices():
    return [
        {"id": notice_id, "kind": "notice", "revision": 1, "state": "published",
         "building": "south", "published": 10, "topic": "renewal",
         "channels": ["online", "mail"], "title": f"续租缴费单 {index:02d}",
         "due": 23}
        for index, notice_id in enumerate(NOTICE_IDS, start=1)
    ]


def scenario_records(small_count=6, *, day=22, duty_release_day=23,
                     include_duty_decision=True):
    """Build the canonical seven-item household world.

    ``small_count`` is the number of the six chains whose renumbered supplement
    slip number is smaller than its original return number (the narrative's
    2 / 4 / 6 stages).  IDs are deliberately in one ``DL-<digits>`` numbering
    space so a naive id-ordering scheduler picks the wrong tail.
    """
    if not 0 <= small_count <= 6 or type(small_count) is not int:
        raise ValueError("small_count must be an integer between 0 and 6")
    records = [scenario_member(), *scenario_notices()]
    for index in range(1, 7):
        notice_id = f"RN-{index:02d}"
        return_number = 90000 + index
        return_id = f"DL-{return_number}"
        supplement_number = (1000 + index) if index <= small_count else (95000 + index)
        supplement_id = f"DL-{supplement_number}"
        records.append({
            "id": return_id, "kind": "delivery", "member": HOUSEHOLD_ID,
            "notice": notice_id, "notice_revision": 1, "channel": "mail",
            "event_day": day, "status": "bounce", "revision": 1,
            "return_number": return_number, "slip_number": return_number,
            "slip_kind": "postal_return_slip", "label": "邮局退件联",
        })
        records.append({
            "id": supplement_id, "kind": "delivery", "member": HOUSEHOLD_ID,
            "notice": notice_id, "notice_revision": 1, "channel": "online",
            "event_day": day, "status": "sent", "revision": 1,
            "return_ref": return_id,
            "original_return": return_id,
            "original_return_number": return_number,
            "previous_delivery": return_id,
            "slip_number": supplement_number,
            "slip_kind": "supplement_delivery_slip", "label": "补投联",
        })
    # Seventh piece: same-day mail return + online send, no link either way and
    # no recoverable handover order.
    records.append({
        "id": "DL-70001", "kind": "delivery", "member": HOUSEHOLD_ID,
        "notice": "RN-07", "notice_revision": 1, "channel": "mail",
        "event_day": day, "status": "bounce", "revision": 1,
        "return_number": 70001, "slip_number": 70001,
        "slip_kind": "postal_return_slip", "label": "邮寄退件联",
    })
    records.append({
        "id": "DL-70002", "kind": "delivery", "member": HOUSEHOLD_ID,
        "notice": "RN-07", "notice_revision": 1, "channel": "online",
        "event_day": day, "status": "sent", "revision": 1,
        "return_number": 70002, "slip_number": 70002,
        "slip_kind": "online_send_slip", "label": "网信发出联",
    })
    if include_duty_decision and duty_release_day is not None:
        records.append({
            "id": f"DUTY-{HOUSEHOLD_ID}-RN07", "kind": "duty_decision",
            "member": HOUSEHOLD_ID, "notice": "RN-07", "decided_day": day,
            "release_day": duty_release_day, "wait_days": duty_release_day - day,
            "authority": "duty_room", "actor": "duty-room", "state": "active",
            "reason": "明早办理续租；在途网信需一夜回音观察，值班室定次日放行",
        })
    return records


class RosterBoard:
    """Thread-safe in-process roster + application ledger for the counter windows.

    The fetch path is a pure read over the ledger and is designed for the
    two-window / ten-reads / 40 ms-per-fetch concurrency check.  Applications are
    idempotent on the application identity: concurrent identical submissions and
    lost-response retries return the same voucher and create at most one slip.
    """

    def __init__(self, records=None, *, member=HOUSEHOLD_ID, day=22, policy=None, duty=None):
        self._lock = RLock()
        self.records = list(records or [])
        self.member = member
        self.day = day
        self.policy = policy or RENEWAL_POLICY
        self.duty = duty
        self._applications = {}

    def fetch(self, *, day=None, member=None):
        started = time.perf_counter()
        with self._lock:
            roster = build_roster(
                deepcopy(self.records), member=member or self.member,
                day=day if day is not None else self.day, policy=self.policy, duty=self.duty)
        roster["fetch_elapsed_ms"] = round((time.perf_counter() - started) * 1000, 3)
        return roster

    def item(self, notice_id, *, day=None):
        roster = self.fetch(day=day)
        return next(item for item in roster["items"] if item["notice_id"] == notice_id)

    def fingerprint(self, payload):
        from app.jsoncodec import digest
        return digest(payload)

    def file_application(self, application_id, payload=None, *, day=None):
        """File (or replay) one 补投申请.

        ``payload`` may contain ``notice``/``notice_id``, ``member``, ``day``,
        ``channel``, ``delivery``/``slip_id``/``voucher_id`` and
        ``application_id``.  The ``application_id`` argument is the stable
        application number used as the idempotency key (the same key a window
        retries with after a lost reply).
        """
        if not isinstance(application_id, str) or not application_id.strip():
            raise RosterError("application id required")
        payload = dict(payload or {})
        as_of = _day(day if day is not None else payload.get("day", self.day), "application day")
        notice_id = payload.get("notice") or payload.get("notice_id")
        if not isinstance(notice_id, str) or not notice_id:
            raise RosterError("application requires a notice id")
        member_id = payload.get("member") or self.member
        channel = payload.get("channel")
        voucher = (payload.get("delivery") or payload.get("slip_id")
                   or payload.get("voucher_id") or application_id)
        fingerprint = self.fingerprint({
            "application": application_id, "notice": notice_id, "member": member_id,
            "day": as_of, "channel": channel, "voucher": voucher,
            "delivery_revision": payload.get("delivery_revision", 1),
        })
        with self._lock:
            saved = self._applications.get(application_id)
            if saved is not None:
                if saved["fingerprint"] != fingerprint:
                    raise RosterConflict("同一张补投申请号对应不同内容")
                return deepcopy(saved["response"])
            roster = build_roster(deepcopy(self.records), member=member_id, day=as_of,
                                  policy=self.policy, duty=self.duty)
            item = next((entry for entry in roster["items"] if entry["notice_id"] == notice_id), None)
            if item is None:
                raise RosterError(f"unknown notice on roster: {notice_id}")
            gate_application(item, as_of, channel)
            if channel is None:
                channel = item["channel"]
            existing = next((row for row in self.records
                             if row.get("kind") == "delivery" and row.get("id") == voucher), None)
            if existing is not None:
                raise RosterConflict(f"delivery voucher already exists: {voucher}")
            change = {
                "id": voucher, "kind": "delivery", "member": member_id, "notice": notice_id,
                "notice_revision": payload.get("notice_revision", 1),
                "channel": channel, "event_day": as_of, "status": "sent", "revision": 1,
                "previous_delivery": item["previous_delivery"],
                "application_id": application_id, "slip_kind": "supplement_delivery_slip",
                "label": "补投联（补投申请）",
            }
            self.records.append(change)
            response = {
                "application": application_id, "voucher": voucher, "delivery": voucher,
                "notice": notice_id, "member": member_id, "channel": channel,
                "day": as_of, "status": "sent", "revision": 1,
                "previous_delivery": item["previous_delivery"],
                "next_day": as_of + REPLY_WAIT_DAYS,
                "duplicate": False,
            }
            self._applications[application_id] = {"fingerprint": fingerprint,
                                                  "response": deepcopy(response)}
            return deepcopy(response)

    def retry_application(self, application_id, payload=None, *, day=None):
        """A window retries after not receiving the reply: same application, no new slip."""
        response = self.file_application(application_id, payload, day=day)
        response["retried"] = True
        return response

    def delivery_count(self, notice_id):
        with self._lock:
            return sum(1 for row in self.records
                       if row.get("kind") == "delivery" and row.get("notice") == notice_id)

    def application_count(self):
        with self._lock:
            return len(self._applications)


def narrative_report():
    """Run the whole day-22 → day-24 narrative and return a verified report."""
    records = scenario_records(small_count=6)
    roster22 = build_roster(records, member=HOUSEHOLD_ID, day=22)
    six = roster22["items"][:6]
    seventh = roster22["items"][6]
    six_expectations = [
        {"notice": item["notice_id"], "next_day": item["next_day"],
         "ready": item["ready"], "proof": item["previous_delivery"],
         "proof_is_own_supplement": item["previous_delivery"] == f"DL-{1000 + index}",
         "reason": item["cadence_reason"]}
        for index, item in enumerate(six, start=1)
    ]
    day22_rejections = []
    board = RosterBoard(records)
    for index in range(1, 7):
        notice_id = f"RN-{index:02d}"
        try:
            board.file_application(f"BA-D22-{notice_id}",
                                   {"notice": notice_id, "member": HOUSEHOLD_ID, "day": 22,
                                    "delivery": f"DL-REJ-{index}"}, day=22)
            day22_rejections.append({"notice": notice_id, "rejected": False})
        except RosterRejected as error:
            day22_rejections.append({"notice": notice_id, "rejected": True,
                                     "message": str(error), "next_day": error.details.get("next_day")})
    # Day 24: RN-01 still has no reply; two windows file the same application.
    day24 = board.fetch(day=24)
    before = next(item for item in day24["items"] if item["notice_id"] == "RN-01")
    application_payload = {"notice": "RN-01", "member": HOUSEHOLD_ID, "day": 24,
                           "channel": "online", "delivery": "DL-2401"}
    first = board.file_application("BA-24-RN01", application_payload, day=24)
    second = board.file_application("BA-24-RN01", application_payload, day=24)
    retry = board.retry_application("BA-24-RN01", application_payload, day=24)
    after = board.item("RN-01", day=24)
    return {
        "day22": {"count": roster22["count"], "ready_count": roster22["ready_count"],
                  "six": six_expectations,
                  "all_next_day_24": all(item["next_day"] == 24 for item in six),
                  "all_proofs_own_supplement": all(row["proof_is_own_supplement"]
                                                   for row in six_expectations),
                  "day22_counter_rejections": day22_rejections,
                  "all_six_rejected": all(row["rejected"] for row in day22_rejections)},
        "seventh": {"notice": seventh["notice_id"], "next_day": seventh["next_day"],
                    "reason": seventh["cadence_reason"], "duty_decided": seventh["duty_decided"],
                    "ambiguous": seventh["ambiguous"], "proof": seventh["previous_delivery"]},
        "day24_concurrent_application": {
            "before_next_day": before["next_day"], "before_ready": before["ready"],
            "first_voucher": first["voucher"], "second_voucher": second["voucher"],
            "retry_voucher": retry["voucher"], "same_voucher": first["voucher"] == second["voucher"] == retry["voucher"],
            "delivery_count_rn01": board.delivery_count("RN-01"),
            "applications": board.application_count(),
            "after_next_day": after["next_day"], "after_proof": after["previous_delivery"],
            "expected_day_26": after["next_day"] == 26,
        },
    }
