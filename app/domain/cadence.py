from dataclasses import dataclass
import re
from unicodedata import normalize


CHANNELS = {"online", "mail", "desk"}
STATUS = {"sent", "acknowledged", "bounce"}

# A later supplementary slip names the earlier slip it replaces through one of
# these fields.  The business number printed on the slip (原退件号) is identity
# only: it must never order the timeline.
LINK_FIELDS = (
    "previous_delivery",
    "return_ref",
    "original_return",
    "original_return_id",
    "original_return_number",
    "source_delivery",
    "source_id",
    "source",
    "replaces",
    "based_on",
    "linked_to",
)
NUMBER_FIELDS = ("return_number", "slip_number", "postal_number", "item_number", "number")


def natural(value, field, lower=0, upper=100000):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"invalid {field}")
    return value


def keywords(value):
    if not isinstance(value, str) or len(value) > 150:
        raise ValueError("short notice search required")
    return set(re.findall(r"[^\W_]+", normalize("NFKC", value).casefold()))


def choices(value):
    if not isinstance(value, list) or not value or len(value) > len(CHANNELS) or any(type(item) is not str or item not in CHANNELS for item in value):
        raise ValueError("invalid notice channels")
    return tuple(dict.fromkeys(value))


@dataclass(frozen=True)
class Cadence:
    channel: str
    day: int
    reason: str
    prior: str | None


def link_reference(row):
    """Return the explicit reference to the prior slip carried by this record."""
    for field in LINK_FIELDS:
        value = row.get(field)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def record_aliases(row):
    """All identifiers by which a slip may be recognised (id and printed numbers)."""
    aliases = {row.get("id")}
    for field in NUMBER_FIELDS:
        value = row.get(field)
        if isinstance(value, (str, int)) and value is not None:
            aliases.add(str(value))
    return {str(value) for value in aliases if value is not None and str(value)}


def resolve_reference(reference, rows):
    for row in rows:
        if reference in record_aliases(row):
            return row
    return None


def order_attempts(rows):
    """Order delivery attempts by event day and explicit causal links.

    Sorting ties by the printed/id number would let a renumbered supplementary
    slip appear before the original return it answers (e.g. ``DL-1001`` <
    ``DL-90001`` lexicographically even though it was issued the same day,
    afterwards).  Numbers only identify slips, so same-day ordering follows the
    supplement's reference to its original return; an unlinked group keeps a
    deterministic stable order.
    """
    base = sorted(rows, key=lambda row: (row["event_day"], str(row["id"])))
    ordered = []
    for day in sorted({row["event_day"] for row in base}):
        group = [row for row in base if row["event_day"] == day]
        if len(group) == 1 or not any(link_reference(row) for row in group):
            ordered.extend(group)
            continue
        by_id = {row["id"]: row for row in group}
        predecessor = {}
        for row in group:
            reference = link_reference(row)
            if not reference:
                continue
            target = resolve_reference(reference, group)
            if target is not None and target["id"] != row["id"]:
                predecessor[row["id"]] = target["id"]
        pending = list(group)
        while pending:
            pick = None
            for row in pending:  # stable base order breaks every remaining tie
                pred = predecessor.get(row["id"])
                if pred is None or pred in {item["id"] for item in ordered} or pred not in by_id:
                    pick = row
                    break
            if pick is None:  # defensive cycle guard: never spin on bad links
                pick = pending[0]
            ordered.append(pick)
            pending.remove(pick)
    return ordered


def sequence(notice, member, records):
    matching = []
    for row in records:
        if row.get("kind") != "delivery" or row.get("member") != member["id"] or row.get("notice") != notice["id"]:
            continue
        if row.get("notice_revision") != notice["revision"]:
            continue
        if row.get("channel") not in CHANNELS or row.get("status") not in STATUS:
            raise ValueError("invalid active delivery record")
        natural(row.get("event_day"), "attempt day", notice["published"])
        matching.append(row)
    return order_attempts(matching)


def duty_decision(notice, member, records, day, latest_attempt_day=None):
    """The duty room may explicitly set how long an ambiguous chain must wait.

    A ``duty_decision`` record for the same household/notice is authoritative
    over the generic backoff.  It is data (so the decision and its authority
    stay on the roster) rather than a hard-coded date.  The decision governs
    the *next* release only: once a new slip has been issued on/after its
    release day, the decision is consumed and the ordinary two-day window for
    the new slip takes over.
    """
    for row in records:
        if row.get("kind") != "duty_decision" or row.get("state", "active") != "active":
            continue
        if row.get("notice") != notice["id"] or row.get("member") != member["id"]:
            continue
        decided = natural(row.get("decided_day", row.get("event_day", day)), "decision day",
                          notice["published"])
        if decided > day:
            continue
        release = row.get("release_day", row.get("next_day"))
        if release is None:
            wait = row.get("wait_days", row.get("hold_days"))
            if wait is None:
                continue
            release = decided + natural(wait, "duty wait days", 0, 365)
        release = natural(release, "duty release day", notice["published"])
        if latest_attempt_day is not None and release <= latest_attempt_day:
            continue
        return release, row
    return None, None


def schedule(notice, member, records, day, policy):
    available = choices(notice.get("channels"))
    preferred = choices(member.get("preferred"))
    allowed = (*[channel for channel in preferred if channel in available],
               *[channel for channel in available if channel not in preferred])
    history = [row for row in sequence(notice, member, records) if row["event_day"] <= day]
    if any(row["status"] == "acknowledged" for row in history):
        return None
    if not history:
        cadence = Cadence(allowed[0], day, "first_delivery", None)
        latest_day = None
    else:
        tail = history[-1]
        latest_day = tail["event_day"]
        bounces = sum(row["status"] == "bounce" for row in history)
        if tail["status"] == "bounce":
            retry = policy["retry_days"][min(bounces - 1, len(policy["retry_days"]) - 1)]
            channel = next((value for value in allowed if value != tail["channel"]), allowed[0])
            cadence = Cadence(channel, tail["event_day"] + retry, "alternate_after_failure", tail["id"])
        else:
            wait = policy.get("online_reply_days", policy["unseen_days"]) \
                if tail["channel"] == "online" else policy["unseen_days"]
            cadence = Cadence(tail["channel"], tail["event_day"] + wait,
                              "awaiting_confirmation", tail["id"])
    release, decision = duty_decision(notice, member, records, day, latest_day)
    if release is not None:
        channel = decision.get("channel")
        if channel not in CHANNELS:
            channel = cadence.channel
        return Cadence(channel, release, "duty_room_decision", cadence.prior)
    return cadence


def roster(records, member=None, day=22, policy=None, **kwargs):
    """Household delivery roster; see :mod:`app.domain.renewal` for the full list."""
    from .renewal import build_roster

    return build_roster(records, member=member, day=day, policy=policy, **kwargs)
