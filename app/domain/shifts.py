from dataclasses import dataclass


def integer(value, lower, upper, label):
    if type(value) is not int or not lower <= value <= upper:
        raise ValueError(f"invalid {label}")
    return value


def overlap(start, end, other_start, other_end):
    return start < other_end and other_start < end


@dataclass(frozen=True)
class Request:
    skill: str
    route: str
    width: int
    duration: int
    earliest: int
    latest: int

    @classmethod
    def parse(cls, query, policy):
        skill, route = query.get("text"), query.get("route")
        if skill not in policy["skills"] or route not in policy["routes"]:
            raise ValueError("choose a known road route and maintenance category")
        begin = integer(query.get("from"), 0, policy["max_shift"], "earliest shift time")
        end = integer(query.get("before"), begin + 1, policy["max_shift"], "latest shift time")
        return cls(skill, route, integer(query.get("width_cm"), 100, 450, "equipment width"),
                   integer(query.get("minutes"), 10, 240, "job duration"), begin, end)


def shared_block(job, bay, route):
    return job.get("bay") == bay["id"] or job.get("route") == route or job.get("tool") == bay.get("tool")


def interval(row, policy, start_name="start", end_name="end"):
    start = integer(row.get(start_name), 0, policy["max_shift"], start_name)
    return start, integer(row.get(end_name), start + 1, policy["max_shift"], end_name)


def first_gap(opening, limit, duration, spans):
    start = opening
    for left, right in sorted(spans):
        if right <= start:
            continue
        if start + duration <= left:
            break
        start = right
    return start if start + duration <= limit else None


def neighbors(start, end, jobs):
    # Diversify between adjacent repair windows after enforcing downtime conflicts.
    gap = [min(abs(start - right), abs(end - left)) for left, right in jobs]
    return min(gap, default=120)
