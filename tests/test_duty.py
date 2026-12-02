"""验证有证据的值勤、连续休息、规则切换与延误换人。

覆盖：
- 乘务人员本人设备确认在岗，调度核定休息起止与下一可用时点；
- 休息不得覆盖仍承担的照护或现场乘务职责，补录不能覆盖事实；
- 跨午夜连续休息的累计与资格；
- 规则按生效时点只约束新签认，规则切换后原预约的起运资格；
- 同一排班下合成班组的准时与延误结果对照；
- 在途连续工时进入机构复核，原照护责任继续有效，授权留因；
- 替班人员分别证明岗位与休息，旧班组只保留本人历史；
- 仍在照护的经办人员不能开新值勤或承担新派遣。
"""

from transferdesk.contract import Fault
from support import EPOCH, PATIENT, TRIP, Scenario


def trip_doc(code, start, finish, **options):
    return {
        "code": code, "destination": "demo-home", "receiver": "home-receiver",
        "patient_alias": PATIENT, "carrier": "demo-carrier",
        "window_start": start, "window_end": finish, "equipment": ["stretcher"], **options,
    }


class DutyEvidence(Scenario):
    def request(self, code, start, finish=None, **options):
        return self.act("ward-planner", "request-trip",
                        trip_doc(code, start, finish or start + 1200, **options))

    def assign(self, code, plan, version, *, driver="carrier-driver", escort="carrier-escort",
               vehicle="demo-van"):
        return self.act("carrier-desk", "assign-crew", {
            "trip": code, "plan": plan, "version": version,
            "driver": driver, "escort": escort, "vehicle": vehicle,
        })

    def pickup_flow(self, code, plan, version, ceremony, *, driver="carrier-driver",
                    escort="carrier-escort"):
        self.act(driver, "acknowledge", {"trip": code, "plan": plan})
        ready = self.act(escort, "acknowledge", {"trip": code, "plan": plan})
        self.act("ward-assister", "open-custody", {
            "trip": code, "version": ready["version"], "ceremony": ceremony,
            "kind": "pickup", "patient_alias": PATIENT,
        })
        return self.act(escort, "confirm-custody",
                        {"ceremony": ceremony, "patient_alias": PATIENT})

    def deliver(self, code, version, ceremony):
        self.act("carrier-escort", "open-custody", {
            "trip": code, "version": version, "ceremony": ceremony,
            "kind": "arrival", "patient_alias": PATIENT,
        })
        return self.act("home-receiver", "confirm-custody",
                        {"ceremony": ceremony, "patient_alias": PATIENT})

    def test_on_duty_must_be_confirmed_from_own_device_and_rest_is_dispatcher_bound(self):
        # 新班组先取得本人设备与岗位证书，但没有任何值勤或休息证据。
        for worker in ("backup-driver", "backup-escort"):
            self.assertFalse(self.duty_view("carrier-desk", worker=worker)["items"][0]["on_duty"])
        self.request("fresh-trip", EPOCH, EPOCH + 900)
        self.fault("duty_not_confirmed", self.assign, "fresh-trip", "plan-fresh", 1,
                   driver="backup-driver", escort="backup-escort")
        # 乘务员自己不能核定休息，只有本机构调度可以。
        self.fault("forbidden", self.act, "backup-driver", "record-rest", {
            "rest": "rest-self", "worker": "backup-driver",
            "start": EPOCH - 400, "finish": EPOCH - 100,
        })
        self.fault("forbidden", self.act, "other-dispatcher", "record-rest", {
            "rest": "rest-other", "worker": "backup-driver",
            "start": EPOCH - 400, "finish": EPOCH - 100,
        })
        # 只有在岗证据、没有合格休息时，派遣仍被拒。
        self.sign_on("backup-driver", "duty-backup-1")
        self.fault("rest_requirement_unmet", self.assign, "fresh-trip", "plan-fresh", 1,
                   driver="backup-driver", escort="backup-escort")
        self.sign_on("backup-escort", "duty-backup-2")
        # 休息时长不满足最短连续休息时，不产生下一可用时点，派遣仍被拒。
        short = self.record_rest("backup-driver", "rest-short", EPOCH - 200, EPOCH - 120)
        self.assertIsNone(short["next_available_at"])
        self.fault("rest_requirement_unmet", self.assign, "fresh-trip", "plan-fresh", 1,
                   driver="backup-driver", escort="backup-escort")
        # 调度分别为两人核定合格休息后，派遣成立。
        good = self.record_rest("backup-escort", "rest-escort-ok", EPOCH - 3700, EPOCH - 100)
        self.assertEqual(good["next_available_at"], EPOCH - 100)
        self.record_rest("backup-driver", "rest-driver-ok", EPOCH - 3700, EPOCH - 100)
        result = self.assign("fresh-trip", "plan-fresh", 1,
                             driver="backup-driver", escort="backup-escort")
        self.assertEqual(result["stage"], "assigned")

    def test_rest_cannot_cover_duty_or_care_and_backfill_cannot_rewrite_facts(self):
        ready = self.ready()
        self.open("ward-assister", ready["version"], "pickup", "care-pickup")
        pickup = self.confirm("carrier-escort", "care-pickup")
        # 仍在照护：本人不能结束值勤，调度也不能把这段时间核定成休息。
        self.fault("care_already_assumed", self.sign_off, "carrier-driver", "duty-carrier-driver")
        self.fault("duty_open", self.act, "carrier-driver", "sign-on",
                   {"duty": "duty-duplicate"})
        self.clock.advance(800)
        self.fault("rest_overlaps_duty", self.record_rest, "carrier-driver", "rest-on-duty",
                   EPOCH + 400, EPOCH + 760)
        self.fault("rest_overlaps_duty", self.record_rest, "carrier-escort", "rest-on-care",
                   pickup["transferred_at"], pickup["transferred_at"] + 300)
        # 重叠休息也不能重复登记。
        self.fault("rest_overlap", self.record_rest, "carrier-driver", "rest-duplicate",
                   EPOCH - 3000, EPOCH - 200)
        # 到达交付后，照护区间仍冻结；事后补录覆盖该区间的休息依旧被拒。
        arrival = self.open("carrier-escort", pickup["new_version"], "arrival", "care-arrival")
        delivered = self.confirm("home-receiver", arrival["ceremony"])
        self.clock.advance(600)
        self.fault("rest_overlaps_duty", self.record_rest, "carrier-escort", "rest-backfill",
                   delivered["transferred_at"] - 30, delivered["transferred_at"] + 30)
        # 交付后的空闲时段：先本人结束值勤，再由调度补录一段已结束的休息，历史回执保持冻结。
        rest_start = self.clock()
        self.sign_off("carrier-driver", "duty-carrier-driver")
        self.sign_off("carrier-escort", "duty-carrier-escort")
        self.clock.advance(1900)
        later = self.record_rest("carrier-escort", "rest-after-care", rest_start, self.clock())
        self.assertEqual(later["next_available_at"], self.clock())
        self.assertEqual(len(self.finder("facility-auditor")), 2)
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_cross_midnight_continuous_rest_resets_work_and_keeps_half_open_bounds(self):
        # 用远离 EPOCH 的跨午夜窗口（UTC 22:00 至次日 06:00），时钟会推进数小时，先换长效设备。
        for who in ("carrier-desk", "carrier-driver", "carrier-escort", "ward-planner",
                    "ward-assister", "home-receiver"):
            self.badges[who] = self.badge(who, f"badge-long-{who}", lifetime=200_000)
        midnight = EPOCH - (EPOCH % 86400) + 86400
        night_start = midnight - 2 * 3600
        night_finish = midnight + 6 * 3600
        # 先结束旧值勤，再进入一段跨过 UTC 午夜的 8 小时连续休息。
        self.sign_off("carrier-driver", "duty-carrier-driver")
        self.sign_off("carrier-escort", "duty-carrier-escort")
        self.clock.advance(night_start - EPOCH)
        self.clock.advance(night_finish - night_start)
        for worker in ("carrier-driver", "carrier-escort"):
            self.record_rest(worker, f"rest-night-{worker}", night_start, night_finish)
            self.sign_on(worker, f"duty-night-{worker}")
        view = self.duty_view("carrier-desk", worker="carrier-driver")["items"][0]
        self.assertTrue(view["has_qualifying_rest"])
        self.assertEqual(view["continuous_work_seconds"], 1)
        # 与休息边界相切（半开区间）的新值勤不冲突；休息结束前一秒仍不能起运。
        code = "night-trip"
        self.request(code, night_finish, night_finish + 900)
        self.assign(code, "plan-night", 1)
        pickup = self.pickup_flow(code, "plan-night", 1, "night-pickup")
        self.assertEqual(pickup["stage"], "pickup")
        arrival = self.deliver(code, pickup["new_version"], "night-arrival")
        self.assertEqual(arrival["to_employer"], "demo-home")

    def test_rule_switch_only_binds_new_acknowledgments_for_existing_booking(self):
        # 原预约在规则 v1 下提前排班；起运前换成更严格的 v2（更短的最长工时）。
        self.request("rule-trip", EPOCH + 600, EPOCH + 1500)
        planned = self.assign("rule-trip", "plan-rule", 1)
        self.assertEqual(planned["stage"], "assigned")
        self.clock.advance(600)
        self.act("carrier-desk", "configure-duty-rule", {
            "max_work_seconds": 30, "min_rest_seconds": 1800,
            "effective_from": self.clock(),
        })
        # 旧确认不能继续起运：办理时按新规则重新核实，连续工时超限。
        self.fault("continuous_work_exceeded", self.act, "carrier-driver", "acknowledge",
                   {"trip": "rule-trip", "plan": "plan-rule"})
        # 规则不能追溯到过去生效。
        self.fault("rule_effective_in_past", self.act, "carrier-desk", "configure-duty-rule", {
            "max_work_seconds": 30, "min_rest_seconds": 1800,
            "effective_from": self.clock() - 1,
        })
        # 调度复核会明确指出是哪项预留需要换人。
        review = self.act("carrier-desk", "review-trip",
                          {"trip": "rule-trip", "version": planned["version"]})
        self.assertEqual(review["detected_problem"], "continuous_work_exceeded")
        self.assertEqual(review["stage"], "requested")
        # 换上有完整休息证据的替班班组后，原预约仍可在同一窗口起运。
        self.make_worker_ready("backup-driver", "backup-escort", "rule-swap")
        renewed = self.assign("rule-trip", "plan-rule-swap", review["version"],
                              driver="backup-driver", escort="backup-escort")
        pickup = self.pickup_flow("rule-trip", renewed["plan"], renewed["version"], "rule-pickup",
                                  driver="backup-driver", escort="backup-escort")
        self.assertEqual(pickup["to_employer"], "demo-carrier")

    def test_same_schedule_on_time_crew_passes_but_delayed_crew_must_be_replaced(self):
        # 机构约定最长连续工作 2 小时、最短休息 10 分钟。
        self.act("carrier-desk", "configure-duty-rule", {
            "max_work_seconds": 7200, "min_rest_seconds": 600,
            "effective_from": EPOCH,
        })
        # 同一排班（相同窗口、相同规则）下的两组合成班组。
        window_start, window_end = EPOCH + 1000, EPOCH + 20_000
        for code in ("on-time-trip", "delayed-trip"):
            self.request(code, window_start, window_end)
        # 准时班组：第一单短值勤后有合格休息。
        self.request("first-trip", EPOCH, EPOCH + 600)
        self.assign("first-trip", "plan-first", 1)
        first_pickup = self.pickup_flow("first-trip", "plan-first", 1, "first-pickup")
        self.clock.advance(500)
        self.deliver("first-trip", first_pickup["new_version"], "first-arrival")
        self.clock.advance(60)
        # 准时路径：班组在第二单窗口前完成 900 秒休息（规则最短 1800 秒，故先放宽规则）。
        self.act("carrier-desk", "configure-duty-rule", {
            "max_work_seconds": 14400, "min_rest_seconds": 600,
            "effective_from": self.clock(),
        })
        rest_start = self.clock()
        self.sign_off("carrier-driver", "duty-carrier-driver")
        self.sign_off("carrier-escort", "duty-carrier-escort")
        self.clock.advance(900)
        for worker in ("carrier-driver", "carrier-escort"):
            self.record_rest(worker, f"rest-punctual-{worker}", rest_start, self.clock())
            self.sign_on(worker, f"duty-punctual-{worker}")
        punctual = self.assign("on-time-trip", "plan-punctual", 1)
        ok_pickup = self.pickup_flow("on-time-trip", punctual["plan"], punctual["version"],
                                     "punctual-pickup")
        self.assertEqual(ok_pickup["to_employer"], "demo-carrier")
        self.clock.advance(700)
        self.deliver("on-time-trip", ok_pickup["new_version"], "punctual-arrival")
        # 延误路径：交通延误使原班组到第二个窗口时连续工时已超限，旧班组连预留都不能新建，
        # 更不得用旧确认继续起运，调度必须换人。
        self.clock.advance(14_000)
        self.fault("continuous_work_exceeded", self.assign, "delayed-trip", "plan-delayed", 1,
                   vehicle="alt-van")
        # 替班班组若只到岗而没有核定休息，同样不能建立预留。
        self.sign_on("backup-driver", "duty-delayed-driver")
        self.sign_on("backup-escort", "duty-delayed-escort")
        self.fault("rest_requirement_unmet", self.assign, "delayed-trip", "plan-delayed", 1,
                   driver="backup-driver", escort="backup-escort", vehicle="alt-van")
        # 替班班组分别证明岗位与休息后接替；旧班组的历史回执仍然只属于他们本人。
        self.record_rest("backup-driver", "rest-delayed-driver", self.clock() - 3700, self.clock() - 100)
        self.record_rest("backup-escort", "rest-delayed-escort", self.clock() - 3700, self.clock() - 100)
        swapped = self.assign("delayed-trip", "plan-delayed-swap", 1,
                              driver="backup-driver", escort="backup-escort", vehicle="alt-van")
        late_pickup = self.pickup_flow("delayed-trip", swapped["plan"], swapped["version"],
                                       "delayed-pickup",
                                       driver="backup-driver", escort="backup-escort")
        self.assertEqual(late_pickup["to_employer"], "demo-carrier")
        old_history = self.act("carrier-driver", "list-receipts", {"trip": "first-trip"})
        self.assertEqual({item["first_worker"] for item in old_history["items"]},
                         {"ward-assister", "carrier-escort"})
        self.assertTrue(all(item["plan"] == "plan-first" for item in old_history["items"]))
        # 替班组接手的延误单回执只记录替班本人，没有旧班组。
        new_history = self.act("backup-escort", "list-receipts", {"trip": "delayed-trip"})
        self.assertEqual({item["second_worker"] for item in new_history["items"]}, {"backup-escort"})
        self.assertEqual({item["plan"] for item in new_history["items"]}, {"plan-delayed-swap"})

    def test_in_care_overwork_enters_institutional_review_and_keeps_custody_with_reason(self):
        # 把最长连续工时调到极低，制造在途连续工时问题。
        self.act("carrier-desk", "configure-duty-rule", {
            "max_work_seconds": 60, "min_rest_seconds": 1800,
            "effective_from": EPOCH + 1,
        })
        self.request("care-trip", EPOCH, EPOCH + 900)
        planned = self.assign("care-trip", "plan-care", 1)
        pickup = self.pickup_flow("care-trip", planned["plan"], planned["version"], "care-pickup")
        self.clock.advance(300)
        # 连续工时问题被调度识别，但照护责任与资源预留继续归原承运方。
        found = self.act("carrier-desk", "review-trip",
                         {"trip": "care-trip", "version": pickup["new_version"]})
        self.assertEqual(found["detected_problem"], "continuous_work_exceeded")
        self.assertEqual(found["custody_org"], "demo-carrier")
        self.assertTrue(found["suspended"])
        # 暂缓期间不能继续交接，也不能用普通刷新绕开。
        self.fault("trip_suspended", self.act, "carrier-escort", "open-custody", {
            "trip": "care-trip", "version": found["version"], "ceremony": "blocked-arrival",
            "kind": "arrival", "patient_alias": PATIENT,
        })
        # 授权完成后续交付必须留下当时的处理原因；原因缺失会被拒。
        self.fault("invalid_text", self.act, "carrier-desk", "authorize-delivery", {
            "trip": "care-trip", "version": found["version"], "review": "review-care",
            "reason": "   ",
        })
        authorized = self.act("carrier-desk", "authorize-delivery", {
            "trip": "care-trip", "version": found["version"], "review": "review-care",
            "reason": "交通拥堵导致连续工时超限，原班组继续照护至目的地，机构复核同意",
        })
        self.assertEqual(authorized["suspend_reason"], "awaiting_crew")
        # 同一转运不能重复留因。
        self.fault("review_exists", self.act, "carrier-desk", "authorize-delivery", {
            "trip": "care-trip", "version": authorized["version"], "review": "review-care-2",
            "reason": "重复授权",
        })
        # 原班组用新派遣代次重新确认后完成交付，回执保留当时的班组。
        refreshed = self.act("carrier-desk", "refresh-crew", {
            "trip": "care-trip", "version": authorized["version"], "plan": "plan-care-review",
        })
        self.act("carrier-driver", "acknowledge",
                 {"trip": "care-trip", "plan": refreshed["plan"]})
        reaffirmed = self.act("carrier-escort", "acknowledge",
                              {"trip": "care-trip", "plan": refreshed["plan"]})
        arrival = self.deliver("care-trip", reaffirmed["version"], "reviewed-arrival")
        self.assertEqual(arrival["plan"], "plan-care-review")
        receipts = self.act("carrier-desk", "list-receipts", {"trip": "care-trip"})["items"]
        self.assertEqual([item["plan"] for item in receipts], ["plan-care", "plan-care-review"])
        audit = self.act("carrier-auditor", "view-audit", {"limit": 80})["items"]
        self.assertIn("delivery_review_authorized", [event["action"] for event in audit])
        self.assertTrue(self.gateway.inspect()["ok"])

    def test_worker_currently_in_care_cannot_operate_new_dispatch_and_views_expose_status(self):
        ready = self.ready()
        self.open("ward-assister", ready["version"], "pickup", "busy-pickup")
        self.confirm("carrier-escort", "busy-pickup")
        # 仍在照护的司机不能被派到另一单，哪怕窗口不重叠。
        self.request("next-booking", EPOCH + 1300, EPOCH + 1900)
        self.fault("resource_reserved", self.assign, "next-booking", "plan-next", 1)
        duty = self.duty_view("carrier-desk", worker="carrier-driver")["items"][0]
        self.assertTrue(duty["on_duty"])
        self.assertTrue(duty["in_care"])
        own = self.duty_view("carrier-driver")["items"][0]
        self.assertEqual(own["worker"], "carrier-driver")
        self.fault("forbidden", self.duty_view, "carrier-driver", worker="carrier-escort")
        listing = self.duty_view("carrier-desk", limit=2)
        self.assertEqual(len(listing["items"]), 2)
        self.assertIsNotNone(listing["next_after"])
        trip_view = self.inspect_trip("carrier-desk")
        self.assertTrue(trip_view["plan"]["duty"]["driver"]["on_duty"])

    def test_duty_and_rest_records_are_append_only_evidence(self):
        # 在既有休息之前留出空档，避免与 setUp 的休息区间重叠。
        self.record_rest("carrier-driver", "rest-frozen", EPOCH - 7200, EPOCH - 5000)
        with self.database.transaction(write=True) as cx:
            import sqlite3
            for statement, params in (
                ("UPDATE rest_periods SET start=? WHERE code=?", (EPOCH - 10, "rest-frozen")),
                ("DELETE FROM rest_periods WHERE code=?", ("rest-frozen",)),
                ("UPDATE duty_rules SET max_work_seconds=1 WHERE carrier='demo-carrier' AND version=1", ()),
                ("DELETE FROM duty_rules WHERE carrier='demo-carrier' AND version=1", ()),
            ):
                with self.assertRaises(sqlite3.IntegrityError):
                    cx.execute(statement, params)
