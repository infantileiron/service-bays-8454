from .shifts import Request, first_gap, integer, interval, neighbors, shared_block


def evaluate(query, records, policy, context):
    if not {"text", "route", "width_cm", "minutes", "from", "before"} <= query.keys():
        return {"items": [], "status": "need_vehicle_and_shift"}
    request = Request.parse(query, policy)
    bookings = [row for row in records if row.get("kind") == "job" and row.get("state") == "booked"]
    outages = [row for row in records if row.get("kind") == "outage" and row.get("state") == "confirmed"]
    result, quarantine = [], 0
    for bay in records:
        if bay.get("kind") != "bay" or bay.get("state") != "open":
            continue
        try:
            width = integer(bay.get("width_cm"), 100, 450, "bay width")
            opening, until = interval(bay, policy, "opens", "closes")
            skills = bay.get("skills")
            if not isinstance(skills, list) or not isinstance(bay.get("tool"), str):
                raise ValueError("bay service or shared equipment missing")
            if width < request.width or request.skill not in skills:
                continue
            hard = [interval(job, policy) for job in bookings if shared_block(job, bay, request.route)]
            hard.extend(interval(row, policy) for row in outages if row.get("bay") == bay["id"])
            upper = min(request.latest, until)
            start = first_gap(max(request.earliest, opening), upper, request.duration, hard)
            if start is None:
                continue
            end = start + request.duration
            other_bays = [interval(job, policy) for job in bookings if job.get("bay") != bay["id"]]
            spread = neighbors(start, end, other_bays)
            result.append({"id": bay["id"], "tool": bay["tool"], "start": start, "end": end,
                           "route": request.route, "bay_revision": bay["revision"], "distance_to_other_jobs": spread,
                           "bay_width_margin_cm": width - request.width})
        except (ValueError, KeyError):
            quarantine += 1
    result.sort(key=lambda row: (row["start"] // policy["spacing"], -row["distance_to_other_jobs"],
                                 row["start"], row["bay_width_margin_cm"], row["id"]))
    return {"items": result[:policy["max_candidates"]], "status": "available" if result else "no_safe_slot",
            "quarantined": quarantine}
