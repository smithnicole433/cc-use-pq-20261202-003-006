"""离线核对业务事实与审计链，定位需要复核的转运记录。"""

from . import ledger


def issue(kind, code):
    return {"kind": kind, "trip": code}


def check_plan(cx, trip):
    if trip["current_plan"] is None:
        if trip["stage"] in {"assigned", "ready", "in_care", "delivered"}:
            return issue("missing_plan", trip["code"])
        return None
    row = cx.execute("SELECT * FROM plans WHERE code=?", (trip["current_plan"],)).fetchone()
    if row is None or row["trip"] != trip["code"]:
        return issue("plan_ownership", trip["code"])
    if trip["stage"] in {"assigned", "ready", "in_care"} and row["closed_at"] is not None:
        return issue("premature_plan_release", trip["code"])
    if trip["stage"] in {"delivered", "canceled"} and row["closed_at"] is None:
        return issue("resource_leak", trip["code"])
    if trip["stage"] == "ready" and cx.execute(
        "SELECT count(*) FROM acknowledgments WHERE plan=?", (row["code"],),
    ).fetchone()[0] != 2:
        return issue("ready_without_two_actors", trip["code"])
    return None


def check_stage(cx, trip):
    facts = cx.execute(
        "SELECT * FROM custody_receipts WHERE trip=? ORDER BY seq",
        (trip["code"],),
    ).fetchall()
    count = {"in_care": 1, "delivered": 2}.get(trip["stage"], 0)
    if len(facts) != count:
        return issue("receipt_count", trip["code"])
    expected_org = trip["sender"]
    expected_worker = None
    version = 0
    for fact, expected in zip(facts, ("pickup", "arrival")):
        goal = trip["carrier"] if expected == "pickup" else trip["destination"]
        if (fact["stage"] != expected or fact["from_employer"] != expected_org
                or fact["to_employer"] != goal or fact["old_version"] < version
                or fact["new_version"] != fact["old_version"] + 1):
            return issue("custody_progression", trip["code"])
        if fact["new_version"] > trip["version"]:
            return issue("future_receipt", trip["code"])
        ceremony = cx.execute("SELECT * FROM ceremonies WHERE code=?", (fact["ceremony"],)).fetchone()
        if (not ceremony or ceremony["state"] != "completed" or ceremony["trip"] != trip["code"]
                or ceremony["plan"] != fact["plan"] or ceremony["trip_version"] != fact["old_version"]
                or ceremony["starter"] != fact["first_worker"] or ceremony["counterpart"] != fact["second_worker"]):
            return issue("receipt_stamp", trip["code"])
        expected_org, expected_worker = goal, fact["second_worker"]
        version = fact["new_version"]
    if expected_org != trip["custody_org"] or expected_worker != trip["custody_worker"]:
        return issue("custody_owner", trip["code"])
    return None


def inspect(cx):
    chain = ledger.inspect(cx)
    sqlite_result = cx.execute("PRAGMA integrity_check(1)").fetchone()[0]
    related = cx.execute("PRAGMA foreign_key_check").fetchone()
    counts = {
        table: cx.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("employers", "workers", "trips", "plans", "custody_receipts",
                      "duty_periods", "rest_periods", "duty_rules", "duty_reviews")
    }
    problems = []
    for trip in cx.execute("SELECT * FROM trips ORDER BY code"):
        for check in (check_plan, check_stage, check_receipt_evidence):
            result = check(cx, trip)
            if result is not None:
                problems.append(result)
            if len(problems) >= 40:
                break
        if len(problems) >= 40:
            break
    if len(problems) < 40:
        for result in check_duty_evidence(cx)[: 40 - len(problems)]:
            problems.append(result)
    return {
        "ok": bool(chain["valid"] and sqlite_result == "ok" and related is None and not problems),
        "audit": chain, "sqlite_integrity": sqlite_result == "ok", "foreign_keys_valid": related is None,
        "counts": counts, "problems": problems,
    }


def check_receipt_evidence(cx, trip):
    for fact in cx.execute("SELECT * FROM custody_receipts WHERE trip=? ORDER BY seq", (trip["code"],)):
        plan = cx.execute("SELECT * FROM plans WHERE code=?", (fact["plan"],)).fetchone()
        if not plan or plan["trip"] != trip["code"]:
            return issue("receipt_without_plan", trip["code"])
        if fact["stage"] == "pickup" and fact["second_worker"] != plan["escort"]:
            return issue("pickup_recipient", trip["code"])
        if fact["stage"] == "arrival" and (
            fact["first_worker"] != plan["escort"] or fact["second_worker"] != trip["receiver"]
        ):
            return issue("arrival_principals", trip["code"])
        for side in ("first", "second"):
            person = fact[f"{side}_worker"]
            credential = cx.execute(
                "SELECT worker FROM worker_certificates WHERE code=?", (fact[f"{side}_certificate"],),
            ).fetchone()
            badge = cx.execute("SELECT worker FROM badges WHERE code=?", (fact[f"{side}_badge"],)).fetchone()
            if credential is None or badge is None or credential["worker"] != person or badge["worker"] != person:
                return issue("receipt_identity_mismatch", trip["code"])
        events = cx.execute(
            """SELECT actor,at FROM events WHERE trip=? AND subject=? AND action='custody_transferred'""",
            (trip["code"], fact["ceremony"]),
        ).fetchall()
        if len(events) != 1 or events[0]["actor"] != fact["second_worker"] or events[0]["at"] != fact["transferred_at"]:
            return issue("receipt_without_event", trip["code"])
    return None


def check_duty_evidence(cx):
    """休息不得覆盖任何值勤、派遣或照护事实；补录冲突应当在写入时就被拒绝。"""
    problems = []
    for rest in cx.execute("SELECT * FROM rest_periods ORDER BY code"):
        worker, start, finish = rest["worker"], rest["start"], rest["finish"]
        duplicate = cx.execute(
            "SELECT 1 FROM rest_periods WHERE worker=? AND start<? AND finish>? AND code<>? LIMIT 1",
            (worker, finish, start, rest["code"]),
        ).fetchone()
        if duplicate:
            problems.append({"kind": "rest_overlap", "trip": rest["code"]})
            continue
        duty_hit = cx.execute(
            """SELECT 1 FROM duty_periods WHERE worker=? AND started_at<?
               AND COALESCE(ended_at, ?+1)>? LIMIT 1""",
            (worker, finish, finish, start),
        ).fetchone()
        if duty_hit:
            problems.append({"kind": "rest_overlaps_duty", "trip": rest["code"]})
            continue
        care_hit = cx.execute(
            """SELECT 1 FROM custody_receipts r JOIN plans p ON p.code=r.plan
               WHERE r.stage='pickup' AND (p.driver=? OR p.escort=?) AND r.transferred_at<?
                 AND COALESCE((SELECT MIN(x.transferred_at) FROM custody_receipts x
                               WHERE x.trip=r.trip AND x.stage='arrival'), ?+1)>? LIMIT 1""",
            (worker, worker, finish, finish, start),
        ).fetchone()
        if care_hit:
            problems.append({"kind": "rest_overlaps_care", "trip": rest["code"]})
    return problems
