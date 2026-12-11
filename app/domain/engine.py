from .cadence import keywords, natural, schedule


def evaluate(query, records, policy, context):
    day = natural(query.get("day", policy["day"]), "delivery day")
    terms = keywords(query.get("text", ""))
    topic = query.get("topic")
    if topic is not None and topic not in policy["topics"]:
        raise ValueError("invalid notice topic")
    if not terms and topic is None:
        return {"items": [], "status": "need_notice_subject"}
    members = [row for row in records if row.get("kind") == "member" and row.get("actor") == context["actor"]
               and row.get("state") == "active"]
    if len(members) != 1:
        return {"items": [], "status": "no_unique_member_record"}
    member = members[0]
    results, quarantine = [], 0
    for row in records:
        if row.get("kind") != "notice" or row.get("state") != "published" or row.get("building") != member["building"]:
            continue
        if topic is not None and row.get("topic") != topic:
            continue
        try:
            publication = natural(row.get("published"), "publication date")
            due = natural(row.get("due"), "notice deadline", publication)
            if day < publication or terms - (keywords(row["title"]) | keywords(row["topic"])):
                continue
            deliver = schedule(row, member, records, day, policy)
            if deliver is None:
                continue
            urgency = "late" if due < day else "deadline_near" if due - day <= policy["pressure_days"] else "routine"
            proof = {"id": row["id"], "title": row["title"], "revision": row["revision"], "due": due, "urgency": urgency,
                     "channel": deliver.channel, "next_day": deliver.day, "cadence_reason": deliver.reason,
                     "ready": deliver.day <= day, "previous_delivery": deliver.prior}
            score = (not proof["ready"], due, deliver.day, row["id"])
            results.append((score, proof))
        except (ValueError, KeyError):
            quarantine += 1
    return {"items": [row[-1] for row in sorted(results)[:policy["maximum"]]], "quarantined": quarantine,
            "status": "available" if results else "no_current_delivery"}
