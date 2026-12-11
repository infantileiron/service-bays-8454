import re

from .engine import evaluate
from .shifts import interval, overlap


def apply(command, payload, records, policy, context):
    key, bay_key = payload.get("id"), payload.get("bay")
    if not isinstance(key, str) or any(row["id"] == key for row in records):
        raise ValueError("new work reference required")
    if command == "book_maintenance":
        if not re.fullmatch(r"JOB-[0-9]{3,10}", key) or not isinstance(payload.get("query"), dict):
            raise ValueError("booking requires job number and maintenance request")
        chosen = next((row for row in evaluate(payload["query"], records, policy, context)["items"] if row["id"] == bay_key), None)
        if chosen is None or any(payload.get(name) != chosen[name] for name in ("start", "end", "bay_revision")):
            raise ValueError("slot changed; retrieve the current shift")
        job = {"id": key, "kind": "job", "bay": bay_key, "state": "booked", "revision": 1,
               "assigned_generation": context["generation"] + 1,
               **{field: chosen[field] for field in ("start", "end", "tool", "route")}}
        return {"changes": [job], "response": {"job": key, "assigned_bay": bay_key, "start": job["start"]}}
    if command != "confirm_outage" or context["role"] != "publisher" or not re.fullmatch(r"OUT-[0-9]{3,10}", key):
        raise ValueError("maintenance publisher and outage reference required")
    bay = next((row for row in records if row["id"] == bay_key and row.get("kind") == "bay"), None)
    reason = payload.get("reason")
    if bay is None or not isinstance(reason, str) or not 8 <= len(reason.strip()) <= 240:
        raise ValueError("bay and inspection report required")
    start, end = interval(payload, policy)
    outage = {"id": key, "kind": "outage", "bay": bay_key, "start": start, "end": end, "state": "confirmed",
              "reason": reason.strip(), "confirmed_generation": context["generation"] + 1}
    moved = []
    for row in records:
        if row.get("kind") != "job" or row.get("state") != "booked" or row.get("bay") != bay_key:
            continue
        if overlap(start, end, *interval(row, policy)):
            moved.append({**row, "state": "reschedule", "outage": key, "revision": row["revision"] + 1})
    return {"changes": [outage, *moved], "response": {"outage": key, "reschedule": sorted(row["id"] for row in moved)}}
