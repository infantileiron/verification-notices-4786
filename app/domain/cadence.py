from dataclasses import dataclass
import re
from unicodedata import normalize


CHANNELS = {"online", "mail", "desk"}
STATUS = {"sent", "acknowledged", "bounce"}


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
    return sorted(matching, key=lambda row: (row["event_day"], row["id"]))


def schedule(notice, member, records, day, policy):
    available = choices(notice.get("channels"))
    preferred = choices(member.get("preferred"))
    allowed = (*[channel for channel in preferred if channel in available],
               *[channel for channel in available if channel not in preferred])
    history = [row for row in sequence(notice, member, records) if row["event_day"] <= day]
    if any(row["status"] == "acknowledged" for row in history):
        return None
    if not history:
        return Cadence(allowed[0], day, "first_delivery", None)
    tail = history[-1]
    bounces = sum(row["status"] == "bounce" for row in history)
    if tail["status"] == "bounce":
        retry = policy["retry_days"][min(bounces - 1, len(policy["retry_days"]) - 1)]
        channel = next((value for value in allowed if value != tail["channel"]), allowed[0])
        return Cadence(channel, tail["event_day"] + retry, "alternate_after_failure", tail["id"])
    return Cadence(tail["channel"], tail["event_day"] + policy["unseen_days"], "awaiting_confirmation", tail["id"])
