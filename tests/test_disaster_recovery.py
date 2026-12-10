"""Run separately with DR_TEST_CLUSTER pointing at a disposable loopback PostgreSQL."""
import concurrent.futures
import os
from pathlib import Path
import threading
import time
import unittest
from unittest.mock import patch
import uuid

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from requests import HTTPError, Response

import app
import disaster_recovery as dr
import recovery_worker
import sheets_sync as sheets


def http_failure(code):
    response = Response()
    response.status_code = code
    return HTTPError("Sheets API failed",response=response)


@unittest.skipUnless(os.getenv("DR_TEST_CLUSTER"),"Requires isolated DR_TEST_CLUSTER")
class RecoveryIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        info = conninfo_to_dict(os.environ["DR_TEST_CLUSTER"])
        if info.get("host") != "127.0.0.1" or info.get("dbname") != "postgres":
            raise ValueError("Use a disposable loopback PostgreSQL cluster")
        cls.database = "hospi_dr_test_" + uuid.uuid4().hex
        cls.cluster = make_conninfo(**info)
        with psycopg.connect(cls.cluster,autocommit=True) as conn:
            conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(cls.database)))
        info["dbname"] = cls.database
        cls.url = make_conninfo(**info)
        root = Path(app.__file__).parent
        with psycopg.connect(cls.url) as conn:
            conn.execute((root/"schema_postgres.sql").read_text().split("/* ---------- 2.")[0])
            for migration in ("allotment_history","runtime_tables","outbox_and_sync_state",
                              "phase3_consistency","allocation_transfer","counter_displays",
                              "allocation_emails","allocation_whatsapp","disaster_recovery",
                              "disaster_recovery_completion","backup_recovery","backup_phase2"):
                conn.execute((root/("migrate_"+migration+".sql")).read_text(encoding="utf8"))

    @classmethod
    def tearDownClass(cls):
        if app._db_pool:
            app._db_pool.close()
            app._db_pool = None
        with psycopg.connect(cls.cluster,autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(cls.database)))

    def setUp(self):
        from test_hospitality_suite import FakeSpreadsheet, FakeWorksheet

        class Book(FakeSpreadsheet):
            def batch_update(self, body):
                super().batch_update(body)
                for req in body["requests"]:
                    update = req.get("updateCells")
                    if update:
                        ws = next(w for w in self.worksheets() if w.id == update["range"]["sheetId"])
                        ws.rows = [[next(iter(c["userEnteredValue"].values())) for c in row["values"]]
                                   for row in update["rows"]]

        self.book = Book({t:FakeWorksheet(t,[headers]) for t,headers in (
            ("Rooms",sheets.ROOM_HEADERS),("Allocations",sheets.ALLOC_HEADERS),
            ("Registrations",sheets.REG_HEADERS),("Allotted Rooms",sheets.ALLOTTED_HEADERS))})
        for ws in self.book.worksheets():
            ws.row_count = 1200
        self.book.worksheet("Rooms").rows += [["H",n,"Boys",5,5,True,"p",True] for n in range(1,51)]
        self.start_patch(patch.dict(os.environ,DISASTER_RECOVERY_ENABLED="1",DR_FAILURE_THRESHOLD="2",
                                    DR_RECOVERY_THRESHOLD="2",SHEETS_WEBHOOK_SECRET="test-only"))
        self.start_patch(patch.object(app,"DATABASE_URL",self.url))
        self.start_patch(patch.object(sheets,"_get_spreadsheet",return_value=self.book))
        self.start_patch(patch.object(sheets,"is_configured",return_value=True))
        self.start_patch(patch.object(sheets,"wake_outbox_worker"))
        sheets._last_rooms_pull_ts = 0
        with psycopg.connect(self.url) as conn:
            conn.execute("UPDATE dr_control SET mode='NORMAL',generation=1,failures=0,successes=0,"
                         "valid_until=NULL,blocked=false,checkpoint='idle',next_probe=NULL")
            conn.execute("TRUNCATE dr_history,dr_baseline,dr_conflicts,dr_manual_sessions,dr_requests,"
                         "sheet_sync_outbox,allotment_logs,allotment_history,allocations,rooms,registrations CASCADE")
            conn.execute("""INSERT INTO registrations ("Payment ID","Name","Total Males") SELECT
                         'pay_dr_'||n,'Group '||n,1 FROM generate_series(1,7000) n""")
            conn.execute("INSERT INTO app_settings(key,value) VALUES ('registrations_source','csv') "
                         "ON CONFLICT(key) DO UPDATE SET value='csv'")
            dr.save(conn.cursor(),"allocations",[])
        self.assertTrue(sheets.validate_rooms_from_sheet(app.get_conn,max_age=0)["ok"])
        self.tokens = [app.issue_operator_token("operator",i,"operator"+str(i)) for i in (1,2,3)]
        self.admin = {"Authorization":"Bearer "+app.issue_operator_token()}

    def start_patch(self, p):
        self.addCleanup(p.stop)
        return p.start()

    def allot(self,n,key=None):
        client = app.app.test_client()
        pid = "pay_dr_"+str(n)
        headers = {"Authorization":"Bearer "+self.tokens[n%3],"X-Request-ID":key or str(n)}
        if n%2:
            return client.post("/api/scan",json={"payment_id":pid},headers=headers)
        return client.post("/api/app/allot",json={"leader":{"payment_id":pid}},headers=headers)

    def failover(self, code=429):
        with patch.object(sheets,"_get_spreadsheet",side_effect=http_failure(code)):
            for _ in range(2):
                self.assertFalse(sheets.validate_rooms_from_sheet(app.get_conn,max_age=0)["ok"])
        return dr.status(app.get_conn)

    def tick(self):
        # Advance the persisted cooldown instead of sleeping.
        with psycopg.connect(self.url) as c:
            c.execute("UPDATE dr_control SET next_probe=NULL")
        recovery_worker.tick(app.get_conn)

    def test_200_allocations_three_counters_and_recovery(self):
        self.assertEqual(self.failover()["mode"],"DATABASE_ONLY")
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(self.allot,range(1,201)))
        for result in results:
            self.assertTrue(result.json["ok"],result.json)
        self.assertTrue(self.allot(2).json["committed"])
        with psycopg.connect(self.url) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM dr_requests").fetchone()[0],200)
            self.assertEqual(c.execute("SELECT count(*) FROM allotment_logs").fetchone()[0],200)
            self.assertGreater(c.execute("SELECT count(*) FROM sheet_sync_outbox").fetchone()[0],0)
        for _ in range(5):
            self.tick()
        self.assertEqual(dr.status(app.get_conn)["mode"],"NORMAL")
        roster = sheets._normalized_allocation_map(sheets._rows_to_records(self.book.worksheet("Allocations").rows))
        self.assertEqual(sorted(p for beds in roster.values() for p in beds),sorted("pay_dr_"+str(n) for n in range(1,201)))
        self.assertEqual(len(self.book.worksheet("Allotted Rooms").rows),201)

    def test_conflicting_sheet_edit_preserved(self):
        self.failover(503)
        self.assertTrue(self.allot(1).json["ok"])
        row = ["H",1,"pay_dr_42"]
        self.book.worksheet("Allocations").rows.append(row)
        for _ in range(4):
            self.tick()
        self.assertEqual(dr.status(app.get_conn)["checkpoint"],"conflict")
        self.assertEqual(self.book.worksheet("Allocations").rows[1],row)
        self.assertFalse(self.allot(2).json["ok"])
        with psycopg.connect(self.url) as c:
            base, seen, desired = c.execute("SELECT baseline,observed,desired FROM dr_conflicts").fetchone()
            self.assertEqual((base,seen,desired),([],[row],[["H",1,"pay_dr_1"]]))

    def test_stale_instance_and_expiry_at_commit(self):
        self.failover()
        with psycopg.connect(self.url) as c:
            with self.assertRaises(psycopg.errors.ObjectNotInPrerequisiteState):
                c.execute('DELETE FROM allocations')
            c.rollback()
            cur = c.cursor()
            dr.authorize(cur)
            # Keep the short TTL fresh while the extended window expires.
            cur.execute("UPDATE dr_control SET valid_until=clock_timestamp()+interval '1 minute', "
                        "extended_until=clock_timestamp()+interval '200 milliseconds'")
            cur.execute("""INSERT INTO allocations("Hostel Name","Room Number","Mem 1") VALUES ('H',1,'pay_dr_1')""")
            time.sleep(.25)
            with self.assertRaises(psycopg.errors.ObjectNotInPrerequisiteState):
                c.commit()

    def test_permanent_error_requires_repair(self):
        with patch.object(sheets,"_get_spreadsheet",side_effect=http_failure(401)):
            sheets.validate_rooms_from_sheet(app.get_conn,max_age=0)
        self.assertTrue(dr.status(app.get_conn)["blocked"])
        self.tick()
        self.assertEqual(dr.status(app.get_conn)["mode"],"RECOVERING")

    def test_manual_fence_import_and_duplicate_delivery(self):
        c = app.app.test_client()
        admin = c.post("/api/disaster-recovery",headers=self.admin,json={"action":"manual","generation":1,"confirm":True})
        self.assertEqual(admin.status_code,200,admin.json)
        generation = admin.json["control"]["generation"]
        self.assertFalse(self.allot(2).json["ok"])
        with self.assertRaises(dr.Paused):
            sheets._push_allocations_sync(app.get_conn)
        headers = {"Authorization":"Bearer test-only"}
        monitor = "/api/webhooks/recovery-monitor"
        full = c.post(monitor,json={},headers=headers).json
        self.assertEqual(full["generation"],generation)
        self.assertEqual(len(full["census"]["groups"]),7000)
        known = c.post(monitor,json={"known_generation":generation},headers=headers).json
        self.assertEqual(known,{"ok":True,"mode":"MANUAL_SHEETS","generation":generation})
        body = {"action":"sealed","generation":generation,"rows":[{"Hostel Name":"H","Room Number":1,"Mem 1":"pay_dr_7"}],
                "journal":[["op-1"]]}
        for _ in range(2):
            self.assertTrue(c.post("/api/webhooks/recovery-monitor",json=body,headers=headers).json["ok"])
        for _ in range(5):
            self.tick()
        self.assertEqual(dr.status(app.get_conn)["mode"],"NORMAL")
        with psycopg.connect(self.url) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM dr_manual_sessions").fetchone()[0],1)
            self.assertEqual(conn.execute("SELECT count(*) FROM allocation_email_outbox").fetchone()[0],0)


    def test_phase2_census_schema_and_atomic_merge_import(self):
        with psycopg.connect(self.url) as conn:
            conn.execute('UPDATE registrations SET "Merged Into"=%s WHERE "Payment ID"=%s',('pay_dr_2','pay_dr_3'))
        c=app.app.test_client()
        response=c.post("/api/disaster-recovery",headers=self.admin,json={"action":"manual","generation":1,"confirm":True})
        generation=response.json["control"]["generation"]
        headers={"Authorization":"Bearer test-only"}
        grant=c.post("/api/webhooks/recovery-monitor",headers=headers,json={}).json
        census=grant["census"]
        self.assertEqual(census["schema_version"],2)
        self.assertEqual(census["generation"],generation)
        self.assertIn("fill_order",census)
        self.assertNotIn("Email",census["registrations"][0])
        self.assertEqual(census["room_details"][0]["capacity"],5)
        merge={"operation_id":"merge-1","leader_payment_id":"pay_dr_1","member_payment_ids":["pay_dr_2","pay_dr_3"],"previous_merged_into":{"pay_dr_2":None,"pay_dr_3":"pay_dr_2"}}
        body={"action":"sealed","generation":generation,"rows":[{"Hostel Name":"H","Room Number":1,"Mem 1":"pay_dr_1","Mem 2":"pay_dr_1","Mem 3":"pay_dr_1"}],"journal":[["merge-1"]],"merges":[merge]}
        r=c.post("/api/webhooks/recovery-monitor",headers=headers,json=body)
        self.assertEqual(r.status_code,200,r.json)
        self.assertTrue(c.post("/api/webhooks/recovery-monitor",headers=headers,json=body).json["duplicate"])
        with psycopg.connect(self.url) as conn:
            self.assertEqual(conn.execute('SELECT "Merged Into" FROM registrations WHERE "Payment ID"=%s',('pay_dr_2',)).fetchone()[0],"pay_dr_1")
        body["merges"]=[]
        self.assertEqual(c.post("/api/webhooks/recovery-monitor",headers=headers,json=body).status_code,409)

    def test_phase2_incompatible_rpc_does_not_fence(self):
        with psycopg.connect(self.url) as conn:
            r=conn.execute("SELECT dr_prepare_manual('invalid',99)").fetchone()[0]
            self.assertFalse(r["ok"])
            self.assertEqual(conn.execute("SELECT mode FROM dr_control").fetchone()[0],"NORMAL")

    def test_phase2_invalid_merge_rolls_back_and_fence_stays_closed(self):
        c=app.app.test_client()
        r=c.post("/api/disaster-recovery",headers=self.admin,json={"action":"manual","generation":1,"confirm":True})
        generation=r.json["control"]["generation"]
        merge={"operation_id":"bad-merge","leader_payment_id":"pay_dr_1","member_payment_ids":["pay_dr_2","pay_dr_2"],"previous_merged_into":{"pay_dr_2":None}}
        body={"action":"sealed","generation":generation,"rows":[{"Hostel Name":"H","Room Number":1,"Mem 1":"pay_dr_1"}],"journal":[],"merges":[merge]}
        self.assertEqual(c.post("/api/webhooks/recovery-monitor",headers={"Authorization":"Bearer test-only"},json=body).status_code,409)
        with psycopg.connect(self.url) as conn:
            self.assertFalse(conn.execute('SELECT "Merged Into" FROM registrations WHERE "Payment ID"=%s',('pay_dr_2',)).fetchone()[0])
            self.assertEqual(conn.execute('SELECT mode FROM dr_control').fetchone()[0],"MANUAL_SHEETS")
            with self.assertRaises(psycopg.Error):
                conn.execute("SELECT set_config('hospi.dr_merge_import',%s,true)",(str(generation),))
                conn.execute('UPDATE registrations SET "Name"=%s WHERE "Payment ID"=%s',('invalid','pay_dr_2'))
