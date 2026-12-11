import re

from .cadence import natural, schedule


SLIP_ID = re.compile(r"DL-[0-9]{3,10}")
APPLICATION_SLIP_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}$")

SEND_COMMANDS = {"send_policy_copy", "file_supplement_application", "file_renewal_supplement"}


def resolve(records, key, kind):
    found = next((row for row in records if row["id"] == key and row.get("kind") == kind), None)
    if found is None:
        raise ValueError(f"unknown {kind}")
    return found


def apply(command, payload, records, policy, context):
    if command not in {"log_delivery_outcome", *SEND_COMMANDS} or context["role"] != "publisher":
        raise ValueError("notice office publisher required")
    notice = resolve(records, payload.get("notice"), "notice")
    member = resolve(records, payload.get("member"), "member")
    revision = natural(payload.get("notice_revision"), "notice revision", 1)
    if notice["state"] != "published" or member["state"] != "active" or member["building"] != notice["building"] or revision != notice["revision"]:
        raise ValueError("recipient is unavailable for the current notice revision")
    day = natural(payload.get("day"), "attempt day", notice["published"])
    key = payload.get("delivery")
    id_pattern = SLIP_ID if command == "send_policy_copy" else APPLICATION_SLIP_ID
    if not isinstance(key, str) or not id_pattern.fullmatch(key):
        raise ValueError("invalid delivery ID")
    if command in SEND_COMMANDS:
        if any(row["id"] == key for row in records):
            raise ValueError("new delivery ID required")
        planned = schedule(notice, member, records, day, policy)
        if planned is None or planned.day > day or planned.channel != payload.get("channel"):
            raise ValueError("current delivery cadence does not allow this attempt")
        change = {"id": key, "kind": "delivery", "notice": notice["id"], "notice_revision": revision, "member": member["id"],
                  "channel": planned.channel, "event_day": day, "state_generation": context["generation"] + 1,
                  "status": "sent", "revision": 1, "previous_delivery": planned.prior}
        application_id = payload.get("application_id")
        if application_id is not None:
            if not isinstance(application_id, str) or not APPLICATION_SLIP_ID.fullmatch(application_id):
                raise ValueError("invalid application id")
            change["application_id"] = application_id
        if command != "send_policy_copy":
            change["slip_kind"] = "supplement_delivery_slip"
            change["label"] = "补投联（补投申请）"
        return {"changes": [change], "response": {"delivery": key, "status": change["status"], "revision": change["revision"],
                                                  "voucher": key, "next_day": planned.day}}
    else:
        existing = resolve(records, key, "delivery")
        if (existing["member"] != member["id"] or existing["notice"] != notice["id"] or existing["notice_revision"] != revision
                or existing["status"] != "sent" or natural(payload.get("delivery_revision"), "delivery revision", 1) != existing["revision"]):
            raise ValueError("delivery is no longer waiting for this receipt")
        outcome = payload.get("outcome")
        if outcome not in ("bounce", "acknowledged") or day < existing["event_day"]:
            raise ValueError("invalid delivery outcome or event time")
        change = {**existing, "status": outcome, "sent_day": existing["event_day"], "event_day": day,
                  "revision": existing["revision"] + 1, "state_generation": context["generation"] + 1}
        return {"changes": [change], "response": {"delivery": key, "status": change["status"], "revision": change["revision"]}}
