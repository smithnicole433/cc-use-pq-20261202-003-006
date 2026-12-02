"""由合成名册提供可控时间和实际设备证明。"""

from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest

from transferdesk.client import SignedRequest
from transferdesk.contract import Fault
from transferdesk.credentials.files import decode_badge
from transferdesk.database import Database
from transferdesk.demonstration import roster
from transferdesk.service import Gateway

EPOCH = 1_800_000_000
PATIENT = "samplea097"
OTHER = "sampleb178"
TRIP = "test-transfer"
PLAN = "plan-primary"


class Clock:
    def __init__(self):
        self.stamp = EPOCH

    def __call__(self):
        return self.stamp

    def advance(self, delta):
        self.stamp += delta


class Scenario(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = Database(self.root / "tests.sqlite3")
        self.database.initialize()
        self.clock = Clock()
        self.master = secrets.token_bytes(32)
        self.gateway = Gateway(self.database, self.master, self.clock)
        manifest = roster(self.clock())
        manifest["employers"].extend([
            {"code": "other-carrier", "label": "另一转运机构", "kind": "carrier", "region": "demo-region"},
            {"code": "other-facility", "label": "另一医院", "kind": "facility", "region": "demo-region"},
        ])
        additions = [
            ("other-dispatcher", "other-carrier", "dispatcher"),
            ("backup-ward", "demo-facility", "ward"),
            ("backup-receiver", "demo-home", "receiver"),
            ("carrier-auditor", "demo-carrier", "auditor"),
            ("other-auditor", "other-facility", "auditor"),
        ]
        for code, holder, role in additions:
            manifest["workers"].append({"code": code, "employer": holder, "role": role, "display": "测试身份"})
            manifest["worker_certificates"].append(
                {"code": "cert-" + code, "worker": code, "start": EPOCH - 3600, "finish": EPOCH + 60_000},
            )
        manifest["vehicles"].extend([
            {"code": "small-van", "carrier": "demo-carrier", "label": "小型照护车",
             "capabilities": ["wheelchair"]},
        ])
        for code in ("small-van",):
            manifest["vehicle_certificates"].append(
                {"code": "cert-" + code, "vehicle": code, "start": EPOCH - 3600, "finish": EPOCH + 60_000},
            )
        self.gateway.import_roster(manifest)
        self.badges = {row["code"]: self.badge(row["code"]) for row in manifest["workers"]}
        self.configure_duty_rules()
        for worker in ("carrier-driver", "carrier-escort"):
            self.record_rest(worker, f"rest-{worker}", self.clock() - 3700, self.clock() - 100)
            self.sign_on(worker, f"duty-{worker}")

    def configure_duty_rules(self, max_work=4 * 3600, min_rest=1800, effective_from=None):
        return self.act("carrier-desk", "configure-duty-rule", {
            "max_work_seconds": max_work, "min_rest_seconds": min_rest,
            "effective_from": effective_from or self.clock(),
        })

    def record_rest(self, worker, code, start, finish):
        return self.act("carrier-desk", "record-rest", {
            "rest": code, "worker": worker, "start": start, "finish": finish,
        })

    def sign_on(self, worker, code):
        return self.act(worker, "sign-on", {"duty": code})

    def sign_off(self, worker, code):
        return self.act(worker, "sign-off", {"duty": code})

    def make_worker_ready(self, driver, escort, prefix):
        """让替班班组分别证明岗位（证书）、本人在岗与核定休息。"""
        for worker in (driver, escort):
            self.record_rest(worker, f"rest-{prefix}-{worker}", self.clock() - 3700, self.clock() - 100)
            self.sign_on(worker, f"duty-{prefix}-{worker}")

    def duty_view(self, who, **body):
        return self.act(who, "view-duty", body)

    def badge(self, who, code=None, lifetime=36_000):
        result = self.gateway.issue_badge({
            "code": code or "badge-" + who, "worker": who, "valid_until": self.clock() + lifetime,
        })
        return decode_badge(result)

    def envelope(self, who, action, data, request_id=None):
        badge = self.badges[who] if isinstance(who, str) else who
        return SignedRequest(action, request_id or "act-" + secrets.token_hex(12), data, badge)

    def signed(self, who, action, data, request_id=None):
        request = self.envelope(who, action, data, request_id)
        return request.complete(self.gateway.request_challenge(request.preflight()))

    def act(self, who, action, data, request_id=None):
        return self.gateway.command(self.signed(who, action, data, request_id))

    def fault(self, code, action, *args, **kwargs):
        with self.assertRaises(Fault) as raised:
            action(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    def trip_document(self, code=TRIP, **options):
        return {
            "code": code, "destination": "demo-home", "receiver": "home-receiver",
            "patient_alias": PATIENT, "carrier": "demo-carrier", "window_start": self.clock(),
            "window_end": self.clock() + 1200, "equipment": ["stretcher"], **options,
        }

    def new_trip(self, code=TRIP, **options):
        return self.act("ward-planner", "request-trip", self.trip_document(code, **options))

    def assign(self, trip=TRIP, plan=PLAN, version=1, **names):
        return self.act("carrier-desk", "assign-crew", {
            "trip": trip, "plan": plan, "version": version,
            "driver": "carrier-driver", "escort": "carrier-escort", "vehicle": "demo-van", **names,
        })

    def affirm(self, who, trip=TRIP, plan=PLAN):
        return self.act(who, "acknowledge", {"trip": trip, "plan": plan})

    def ready(self, trip=TRIP, plan=PLAN):
        created = self.new_trip(trip)
        self.assign(trip, plan, created["version"])
        self.affirm("carrier-driver", trip, plan)
        return self.affirm("carrier-escort", trip, plan)

    def inspect_trip(self, who="ward-planner", trip=TRIP):
        return self.act(who, "view-trip", {"trip": trip})

    def open(self, who, version, kind, name, trip=TRIP, alias=PATIENT):
        return self.act(who, "open-custody", {
            "trip": trip, "version": version, "ceremony": name, "kind": kind, "patient_alias": alias,
        })

    def confirm(self, who, name, request=None, alias=PATIENT):
        return self.act(who, "confirm-custody", {"ceremony": name, "patient_alias": alias}, request)

    def pickup(self):
        ready = self.ready()
        self.open("ward-assister", ready["version"], "pickup", "pickup-test")
        return self.confirm("carrier-escort", "pickup-test")

    def finder(self, who, trip=TRIP):
        return self.act(who, "list-receipts", {"trip": trip})["items"]
