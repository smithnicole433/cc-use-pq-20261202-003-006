"""有证据的值勤、连续休息与下一派遣资格。

乘务人员只能用本人设备确认值勤；休息起止与可用时点由本机构调度核定。
所有事实只追加、不改写，补录不能覆盖已经形成的值勤和照护事实。
机构规则按生效时点选择，只约束生效之后作出的新签认。
"""

from ..contract import clash, deny, identifier, integer, obj, text
from ..credentials import registry
from ..evidence import ledger
from . import orders

MIN_PLANNED_REST = 60
MAX_RULE_SECONDS = 24 * 3600
SNAPSHOT_LIMIT = 80


def rule_at(cx, carrier, at):
    """返回 at 时点对新签认生效的机构规则；规则只按生效时点约束。"""
    return cx.execute(
        """SELECT * FROM duty_rules WHERE carrier=? AND effective_from<=?
           ORDER BY version DESC LIMIT 1""",
        (carrier, at),
    ).fetchone()


def active_duty(cx, worker, at):
    return cx.execute(
        """SELECT * FROM duty_periods WHERE worker=? AND started_at<=?
           AND (ended_at IS NULL OR ended_at>?) ORDER BY started_at DESC LIMIT 1""",
        (worker, at, at),
    ).fetchone()


def care_intervals(cx, worker, at):
    """照护责任区间：起运回执到到达回执（或仍在照护）。"""
    rows = cx.execute(
        """SELECT r.trip,r.transferred_at AS start_at,
                  (SELECT MIN(x.transferred_at) FROM custody_receipts x
                   WHERE x.trip=r.trip AND x.stage='arrival') AS finish_at
           FROM custody_receipts r
           JOIN plans p ON p.code=r.plan
           WHERE r.stage='pickup' AND (p.driver=? OR p.escort=?) AND r.transferred_at<=?""",
        (worker, worker, at),
    ).fetchall()
    return [(row["start_at"], row["finish_at"] or at + 1) for row in rows]


def open_care(cx, worker, at):
    for start, finish in care_intervals(cx, worker, at):
        if start <= at < finish:
            return True
    return False


def plan_intervals(cx, worker, at):
    """尚未交付的现场乘务职责（派遣至窗口结束，在途的仍持续）。"""
    rows = cx.execute(
        """SELECT p.issued_at AS start_at,t.window_end AS finish_at,t.stage
           FROM plans p JOIN trips t ON t.code=p.trip
           WHERE p.closed_at IS NULL AND (p.driver=? OR p.escort=?) AND p.issued_at<=?""",
        (worker, worker, at),
    ).fetchall()
    return [(row["start_at"], max(row["finish_at"], row["start_at"] + 1)) for row in rows]


def merge(segments):
    ordered = sorted(segments)
    merged = []
    for start, finish in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], finish))
        else:
            merged.append((start, finish))
    return merged


def work_segments(cx, worker, at):
    duty = cx.execute(
        "SELECT started_at,ended_at FROM duty_periods WHERE worker=? AND started_at<=?",
        (worker, at),
    ).fetchall()
    segments = [(row["started_at"], (row["ended_at"] or at + 1)) for row in duty]
    segments.extend(care_intervals(cx, worker, at))
    segments.extend(plan_intervals(cx, worker, at))
    return [(start, min(finish, at + 1)) for start, finish in merge(segments) if start <= at]


def qualifying_rests(cx, worker, rule, at):
    if rule is None:
        return []
    return cx.execute(
        """SELECT * FROM rest_periods WHERE worker=? AND finish<=?
           AND next_available_at IS NOT NULL AND next_available_at<=?
           ORDER BY start DESC""",
        (worker, at, at),
    ).fetchall()


def continuous_work(cx, worker, rule, at):
    """从最近一次合格连续休息之后累计的连续工作秒数。"""
    segments = work_segments(cx, worker, at)
    if not segments:
        return 0
    anchor = 0
    if rule is not None:
        rests = qualifying_rests(cx, worker, rule, at)
        if rests:
            anchor = rests[0]["next_available_at"]
    clipped = [(max(start, anchor), finish) for start, finish in segments if finish > anchor]
    return sum(finish - start for start, finish in merge(clipped))


def gate(cx, worker, at, *, carrier=None, exempt_trip=None, allow_own_care=None):
    """在 at 时点核实某人能否承担新的乘务派遣。

    exempt_trip 表示该转运已由调度机构复核留因，连续工时项不再阻断其后续交付，
    但在岗、照护占用与休息事实仍然必须成立。
    allow_own_care 允许在途重新确认时保留本单自身的照护责任。
    """
    person = registry.worker_at(cx, worker, at)
    if not registry.active_worker(person) or person["role"] not in {"driver", "escort"}:
        deny("指定人员岗位或登记状态无法承担乘务职责")
    if carrier is None:
        carrier = person["employer"]
    if person["employer"] != carrier:
        deny("两名派遣人员须是本机构的不同岗位成员")
    if active_duty(cx, worker, at) is None:
        clash("duty_not_confirmed", "该乘务人员尚未用本人设备确认在岗")
    if open_care(cx, worker, at):
        own = cx.execute(
            """SELECT 1 FROM custody_receipts r JOIN plans p ON p.code=r.plan
               WHERE r.stage='pickup' AND r.trip=? AND (p.driver=? OR p.escort=?) LIMIT 1""",
            (allow_own_care, worker, worker),
        ).fetchone() if allow_own_care else None
        if not own:
            clash("care_already_assumed", "该乘务人员仍在承担上一单照护责任")
    rule = rule_at(cx, carrier, at)
    if rule is None:
        return None
    if not qualifying_rests(cx, worker, rule, at):
        clash("rest_requirement_unmet", "没有经调度核定且覆盖连续休息要求的休息记录")
    if exempt_trip is not None and cx.execute(
        "SELECT 1 FROM duty_reviews WHERE trip=? LIMIT 1", (exempt_trip,),
    ).fetchone():
        return rule
    work = continuous_work(cx, worker, rule, at)
    if work > rule["max_work_seconds"]:
        clash("continuous_work_exceeded", "连续值勤时间已超过机构约定，需换人或先完成连续休息")
    return rule


def snapshot(cx, now, worker):
    person = registry.worker_at(cx, worker, now)
    if not person or person["role"] not in {"driver", "escort"}:
        deny("只能查阅司机或随车照护员的值勤状态")
    rule = rule_at(cx, person["employer"], now)
    duty = active_duty(cx, worker, now)
    rests = cx.execute(
        "SELECT * FROM rest_periods WHERE worker=? ORDER BY start DESC LIMIT 3", (worker,),
    ).fetchall()
    return {
        "worker": worker, "carrier": person["employer"], "on_duty": duty is not None,
        "duty_started_at": duty["started_at"] if duty else None,
        "in_care": open_care(cx, worker, now),
        "rule": None if rule is None else {
            "version": rule["version"], "max_work_seconds": rule["max_work_seconds"],
            "min_rest_seconds": rule["min_rest_seconds"], "effective_from": rule["effective_from"],
        },
        "continuous_work_seconds": continuous_work(cx, worker, rule, now),
        "has_qualifying_rest": bool(qualifying_rests(cx, worker, rule, now)) if rule else False,
        "recent_rests": [
            {"code": row["code"], "start": row["start"], "finish": row["finish"],
             "next_available_at": row["next_available_at"]}
            for row in rests
        ],
    }


def configure_rule(cx, now, identity, data):
    obj(data, required=("max_work_seconds", "min_rest_seconds", "effective_from"))
    if identity.role != "dispatcher":
        deny()
    carrier = registry.employer(cx, identity.employer, kinds={"carrier"})
    max_work = integer(data["max_work_seconds"], "最长连续工作秒数", low=1, high=MAX_RULE_SECONDS)
    min_rest = integer(data["min_rest_seconds"], "最短连续休息秒数", low=1, high=MAX_RULE_SECONDS)
    effective_from = integer(data["effective_from"], "规则生效时间")
    if effective_from < now:
        clash("rule_effective_in_past", "规则只能从当前或未来时点起约束新的签认")
    previous = cx.execute(
        "SELECT MAX(version) AS version FROM duty_rules WHERE carrier=?", (carrier["code"],),
    ).fetchone()
    version = (previous["version"] or 0) + 1
    cx.execute(
        """INSERT INTO duty_rules(carrier,version,max_work_seconds,min_rest_seconds,effective_from,
                          dispatcher,badge,recorded_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (carrier["code"], version, max_work, min_rest, effective_from,
         identity.worker, identity.badge, now),
    )
    ledger.append(cx, now, "duty_rule_configured", identity.worker, f"{carrier['code']}#v{version}",
                  audience=(carrier["code"],),
                  facts={"version": version, "max_work_seconds": max_work,
                         "min_rest_seconds": min_rest, "effective_from": effective_from})
    return {"carrier": carrier["code"], "version": version, "max_work_seconds": max_work,
            "min_rest_seconds": min_rest, "effective_from": effective_from}


def sign_on(cx, now, identity, data):
    obj(data, required=("duty",))
    if identity.role not in {"driver", "escort"}:
        deny()
    code = identifier(data["duty"], "值勤编号")
    if cx.execute("SELECT 1 FROM duty_periods WHERE code=?", (code,)).fetchone():
        clash("duty_exists", "值勤编号已使用")
    if active_duty(cx, identity.worker, now) is not None:
        clash("duty_open", "当前仍有未结束的值勤")
    if open_care(cx, identity.worker, now):
        clash("care_already_assumed", "仍在照护期间不能新开值勤")
    registry.held_certificate(cx, "worker", identity.certificate, identity.worker, now)
    cx.execute(
        """INSERT INTO duty_periods(code,worker,carrier,badge,certificate,started_at,recorded_at)
           VALUES(?,?,?,?,?,?,?)""",
        (code, identity.worker, identity.employer, identity.badge, identity.certificate, now, now),
    )
    ledger.append(cx, now, "duty_sign_on", identity.worker, code, audience=(identity.employer,),
                  facts={"worker": identity.worker, "started_at": now})
    return {"duty": code, "worker": identity.worker, "started_at": now, "ended_at": None}


def sign_off(cx, now, identity, data):
    obj(data, required=("duty",))
    code = identifier(data["duty"], "值勤编号")
    row = cx.execute("SELECT * FROM duty_periods WHERE code=?", (code,)).fetchone()
    if row is None:
        clash("duty_unknown", "未找到该值勤记录")
    if row["worker"] != identity.worker:
        deny()
    if row["ended_at"] is not None:
        clash("duty_closed", "该值勤已经结束")
    if open_care(cx, identity.worker, now):
        clash("care_already_assumed", "照护责任未结束，不能结束值勤")
    cx.execute("UPDATE duty_periods SET ended_at=? WHERE code=? AND ended_at IS NULL", (now, code))
    ledger.append(cx, now, "duty_sign_off", identity.worker, code, audience=(identity.employer,),
                  facts={"worker": identity.worker, "ended_at": now})
    return {"duty": code, "worker": identity.worker, "started_at": row["started_at"], "ended_at": now}


def overlaps_rest(cx, worker, start, finish):
    return cx.execute(
        "SELECT 1 FROM rest_periods WHERE worker=? AND start<? AND finish>? LIMIT 1",
        (worker, start, finish),
    ).fetchone() is not None


def overlaps_commitment(cx, worker, start, finish):
    for lower, upper in (*care_intervals(cx, worker, finish), *plan_intervals(cx, worker, finish)):
        if lower < finish and upper > start:
            return True
    duty = cx.execute(
        "SELECT started_at,ended_at FROM duty_periods WHERE worker=? AND started_at<?",
        (worker, finish),
    ).fetchall()
    for row in duty:
        upper = row["ended_at"] or finish
        if row["started_at"] < finish and upper > start:
            return True
    return False


def record_rest(cx, now, identity, data):
    obj(data, required=("rest", "worker", "start", "finish"))
    if identity.role != "dispatcher":
        deny()
    carrier = registry.employer(cx, identity.employer, kinds={"carrier"})
    code = identifier(data["rest"], "休息编号")
    worker = registry.worker_at(cx, identifier(data["worker"], "乘务人员"), now)
    if not registry.active_worker(worker) or worker["employer"] != carrier["code"] \
            or worker["role"] not in {"driver", "escort"}:
        deny("休息只能核定给本机构在岗司机或随车照护员")
    start = integer(data["start"], "休息开始时间")
    finish = integer(data["finish"], "休息结束时间")
    if not start < finish or finish > now or finish - start < MIN_PLANNED_REST:
        clash("invalid_rest_period", "休息须为已结束、至少 60 秒的半开区间")
    if cx.execute("SELECT 1 FROM rest_periods WHERE code=?", (code,)).fetchone():
        clash("rest_exists", "休息编号已使用")
    if overlaps_rest(cx, worker["code"], start, finish):
        clash("rest_overlap", "该时段已有核定休息，不能重复登记")
    # 休息不计入仍承担照护或现场乘务职责的时段；补录也不能覆盖既成事实。
    if overlaps_commitment(cx, worker["code"], start, finish):
        clash("rest_overlaps_duty", "休息时段与值勤、派遣或照护责任冲突，不能核定")
    # 休息是否满足最短连续休息，按核定（登记）时点已生效的规则判断；
    # 之后生效的新规则不追溯改写既有休息证据。
    rule = rule_at(cx, carrier["code"], now)
    next_available = None
    if rule is not None and finish - start >= rule["min_rest_seconds"]:
        next_available = finish
    cx.execute(
        """INSERT INTO rest_periods(code,worker,carrier,start,finish,dispatcher,badge,
                          next_available_at,recorded_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (code, worker["code"], carrier["code"], start, finish, identity.worker,
         identity.badge, next_available, now),
    )
    ledger.append(cx, now, "rest_recorded", identity.worker, code, audience=(carrier["code"],),
                  facts={"worker": worker["code"], "start": start, "finish": finish,
                         "next_available_at": next_available,
                         "rule_version": rule["version"] if rule else None})
    return {"rest": code, "worker": worker["code"], "start": start, "finish": finish,
            "next_available_at": next_available}


def view_duty(cx, now, identity, data):
    obj(data, optional=("worker", "after", "limit"))
    limit = integer(data.get("limit", 30), "页长", low=1, high=SNAPSHOT_LIMIT)
    if identity.role in {"driver", "escort"}:
        target = data.get("worker", identity.worker)
        if target != identity.worker:
            deny()
        return {"items": [snapshot(cx, now, identity.worker)], "next_after": None}
    if identity.role != "dispatcher":
        deny()
    after = identifier(data["after"], "游标") if "after" in data else ""
    if "worker" in data:
        wanted = identifier(data["worker"], "乘务人员")
        person = registry.worker_at(cx, wanted, now)
        if not person or person["employer"] != identity.employer:
            deny()
        return {"items": [snapshot(cx, now, wanted)], "next_after": None}
    rows = cx.execute(
        """SELECT code FROM workers WHERE employer=? AND role IN ('driver','escort')
           AND code>? ORDER BY code LIMIT ?""",
        (identity.employer, after, limit + 1),
    ).fetchall()
    items = [snapshot(cx, now, row["code"]) for row in rows[:limit]]
    return {"items": items, "next_after": rows[limit - 1]["code"] if len(rows) > limit else None}


def authorize_delivery(cx, now, identity, data):
    """在途连续工时进入机构复核：留因授权，原照护责任继续有效。"""
    obj(data, required=("trip", "version", "review", "reason"))
    from . import dispatch, orders as order_module
    trip = order_module.fetch(cx, data["trip"])
    dispatch.assigned_dispatcher(identity, trip)
    order_module.has_version(trip, data["version"])
    if trip["stage"] != "in_care":
        clash("no_custody", "只有已经起运、承运方仍在照护的转运可以进入复核授权")
    reason = text(data["reason"], "复核处理原因", 200)
    code = identifier(data["review"], "复核编号")
    if cx.execute("SELECT 1 FROM duty_reviews WHERE code=?", (code,)).fetchone():
        clash("review_exists", "复核编号已使用")
    if cx.execute("SELECT 1 FROM duty_reviews WHERE trip=?", (trip["code"],)).fetchone():
        clash("review_exists", "该转运已有机构复核留因")
    current = dispatch.current_plan(cx, trip)
    cx.execute(
        """INSERT INTO duty_reviews(code,trip,plan,carrier,dispatcher,badge,reason,recorded_at)
           VALUES(?,?,?,?,?,?,?,?)""",
        (code, trip["code"], current["code"], trip["carrier"], identity.worker,
         identity.badge, reason, now),
    )
    # 等待原班组用新派遣代次重新确认；照护责任与资源预留不变。
    cx.execute(
        """UPDATE trips SET suspended=1,suspend_reason='awaiting_crew',version=version+1,changed_at=?
           WHERE code=?""",
        (now, trip["code"]),
    )
    ledger.append(cx, now, "delivery_review_authorized", identity.worker, code, trip=trip["code"],
                  audience=orders.participant_orgs(trip),
                  facts={"reason": reason, "plan": current["code"], "version": trip["version"] + 1})
    row = orders.fetch(cx, trip["code"])
    return orders.summary(row) | {"review": code, "reason": reason}
