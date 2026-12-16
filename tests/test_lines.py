"""验证线体隔离、定子表映射与幂等同步。 / Verify isolated workspaces, PAL mappings and repeatable imports."""

from contextlib import closing
from pathlib import Path
from unittest.mock import patch
from tempfile import TemporaryDirectory
import unittest

from openpyxl import Workbook

from opl import importer, maintenance
from opl.lines import STATOR
from opl.store import connect
from opl.web import create_app
from test_workbench import workbook, customer_rows


def stator_book(path, rows, local=False):
    book = Workbook()
    sheet = book.active
    sheet.title = "Stator housing" if local else "Open points list"
    sheet["I3"] = "PA stator housing"
    headers = ["No.:","Date:","Author:","Station number","Variant","Priority","Problem:","Action:",
               "Responsible:","Date","Status:","Status changed by:","Date:"]
    if local:
        headers += ["整改人数","负责人","整改时间","投产单号"]
    for column, header in enumerate(headers,2):
        sheet.cell(10,column,header)
    for row in rows:
        sheet.append([None,*row])
    book.save(path)
    book.close()


class MultiLineTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.client = create_app(self.root).test_client()
        self.db = connect(self.root,STATOR)
        self.addCleanup(self.db.close)
        self.base = "/lines/pal_stator/api/"
        self.rows = [[367,"2025-01-02","Iseni","","201-050/051","High","First fixture","Customer request",
                      "Haosen","2025-01-25","offen","Iseni","2025-01-02"],
                     [367,"2025-01-02","Klein","Elevator","BMW","Low","Lift door","","ZF/Haosen","","in Arbeit","",""]]
        self.customer = self.root/"PAL-22-09-2025.xlsx"
        stator_book(self.customer,self.rows)
        importer.import_book(self.db,self.root,self.customer,line=STATOR)
        self.local = self.root/"local.xlsx"

    def get(self, endpoint):
        result = self.client.get(self.base+endpoint)
        self.assertEqual(result.status_code,200,result.data)
        return result.json

    def test_isolation_and_report(self):
        eol = self.root/"EOL-2025-01-02.xlsx"
        data = customer_rows()
        data[0][0] = 367
        workbook(eol,data)
        with closing(connect(self.root)) as other:
            importer.import_book(other,self.root,eol)
        self.assertEqual(self.get("issues/1")["problem"],"First fixture")
        self.assertNotEqual(self.client.get("/api/issues/1").json["problem"],"First fixture")
        for station in ["201-050","201-051","Elevator"]:
            self.assertEqual(self.get("issues?scope=all&station="+station)["total"],1)
        self.assertEqual(self.get("issues?station=201-050&station=201-051")["total"],1)
        self.assertNotIn("area",self.get("config")["filters"])
        self.assertEqual(self.get("issues?author=Arta+Iseni")["total"],1)
        self.assertEqual(self.get("overview")["totals"]["ours"],2)
        report = self.get("report")["text"]
        self.assertIn("工位汇总",report)
        self.assertNotIn("分期统计",report)
        res=self.client.post(self.base+"tasks",json=dict(title="定子任务",kind="cycle",week="2025-W40",
                             owner="甲",issue_ids=[1],details={"target":12}))
        self.assertEqual(res.status_code,200,res.data)
        self.assertEqual(self.client.get("/api/tasks").json["items"],[])
        self.assertEqual(len(self.get("tasks")["items"]),1)
        with eol.open("rb") as f:
            res=self.client.post(self.base+"imports/preview",data={"files":(f,eol.name)})
        self.assertEqual(res.status_code,400)
        with self.customer.open("rb") as f:
            res=self.client.post("/api/imports/preview",data={"files":(f,self.customer.name)})
        self.assertEqual(res.status_code,400)
        self.assertIn("pal_stator",self.get("issues/1")["snapshots"][0]["url"])

    def test_stator_report_keeps_numbers_above_eol_limit(self):
        """定子线使用自己的编号范围。 / PAL reports retain their independent issue numbering."""
        self.rows[0][0] = 1351
        file = self.root/"PAL-23-09-2025.xlsx"
        stator_book(file,self.rows)
        importer.import_book(self.db,self.root,file,line=STATOR)
        issue = self.get("issues?q=1351")["items"][0]
        reply = self.client.post(self.base+f"issues/{issue['id']}/transition",json={
            "to":"working","day":"2025-09-23","note":"开始执行","revision":issue["revision"]})
        self.assertEqual(reply.status_code,200)
        report = self.get("report?week=2025-W40")
        self.assertIn("#1351",report["text"])
        self.assertIn("跨周整改",report["text"])
        self.assertEqual(report["issue_refs"]["1351"],issue["id"])

    def test_monday_backlog_drilldown_and_later_progress_on_both_lines(self):
        """从 CW48 跨到 CW49，两个线体核对相同的交接口径。 / Verify Monday balances and subsequent history on both lines."""
        ids = list(range(101,107))
        states = ("clarify_zf","approve_zf","confirm_internal","working","ready","rework")
        with TemporaryDirectory() as directory, patch("opl.queries.today",return_value="2026-11-30"), \
                patch("opl.web.today",return_value="2026-11-30"), patch("opl.workflow.today",return_value="2026-11-30"):
            root = Path(directory)
            client = create_app(root).test_client()
            from opl.lines import EOL
            for line in (EOL,STATOR):
                file = root / f"{line.key}-2026-11-23.xlsx"
                if line == EOL:
                    workbook(file,[[n,"2026-11-23","General","JF","PLC","","High",f"Fixture {n}","","Haosen","","offen"] for n in ids])
                else:
                    stator_book(file,[[n,"2026-11-23","Iseni","201-050","BMW","High",f"Fixture {n}","","Haosen","","offen","",""] for n in ids])
                prefix = line.prefix+"/api/"
                def get(url):
                    res = client.get(prefix+url)
                    self.assertEqual(res.status_code,200,res.data)
                    return res.json
                def move(uid,to,**data):
                    res = client.post(prefix+f"issues/{uid}/transition", json={
                        "revision": get(f"issues/{uid}")["revision"], "to":to, "note":"交接批注", **data})
                    self.assertEqual(res.status_code,200,res.data)
                with closing(connect(root,line)) as db:
                    importer.import_book(db,root,file,line=line)
                rows = sorted(get("issues")["items"],key=lambda r:int(r["number"]))
                for row,state in zip(rows,states,strict=True):
                    if state=="rework":
                        move(row["id"],"ready",day="2026-11-27")
                    move(row["id"],state,day="2026-11-27")
                monday = get("overview")
                self.assertEqual(monday["week"],"2026-W49")
                self.assertEqual(monday["backlog"],dict.fromkeys(states,1))
                self.assertEqual(monday["carried"],monday["backlog"])
                self.assertEqual(sum(monday["counts"].values()),0)
                self.assertEqual([item["number"] for item in monday["plans"]],["104"])
                for state in states:
                    url = "issues?scope=ours&mode=asof&week=2026-W49&as_of=2026-11-30&state="+state
                    self.assertEqual(get(url)["total"],monday["backlog"][state])
                    self.assertEqual(get(url.replace("mode=asof","mode=carried"))["total"],monday["carried"][state])
                move(rows[4]["id"],"reported")    # 未填日期和姓名。 / Use the default date and unsigned author.
                move(rows[5]["id"],"closed",evidence="周一验收通过")
                monday = get("overview")
                self.assertEqual((monday["counts"]["reported"],monday["counts"]["closed"],monday["totals"]["ours"]),(1,1,5))
                self.assertNotIn("ready",monday["backlog"])
                self.assertNotIn("rework",monday["carried"])
                self.assertEqual(get("issues?mode=carried&week=2026-W49")["total"],4)
                self.assertEqual(get("issues?mode=carried&week=2026-W49&state=reported")["total"],0)
                old = get("overview?week=2026-W48")
                self.assertEqual(old["backlog"],dict.fromkeys(states,1))
                self.assertEqual([(r["number"],r["then_state"],r["to_state"],r["day"]) for r in old["subsequent"]],
                                 [("106","rework","closed","2026-11-30"),("105","ready","reported","2026-11-30")])
                latest = get("issues?mode=asof&week=2026-W48&state=ready")["items"][0]
                self.assertEqual((latest["state"],latest["subsequent"]["to_state"]),("ready","reported"))
                self.assertNotIn("周一验收通过",get("report?week=2026-W48")["text"])
                self.assertIn("整改中 1 条，其中周前已在该状态 1 条",get("report?week=2026-W49")["text"])

    def test_shifted_description_only_imports_anchored_action(self):
        rows=[r.copy() for r in self.rows]
        rows[0][6]="Lift door"
        rows[0][7]="05.11.2025 ：待确认\nCustomer request"
        rows[0]+=[2,"甲","2 h","PO-4"]
        stator_book(self.local,rows,True)
        importer.import_book(self.db,self.root,self.local,line=STATOR)
        first=self.get("issues/1")
        self.assertEqual((first["owner"],first["problem"]),("","First fixture"))
        self.assertEqual([f["note"] for f in first["feedback"]],["待确认"])
        self.assertEqual(self.get("issues/2")["feedback"],[])
        self.assertTrue(any(r["data"].get("action_issue")==1 for r in self.get("imports")["reviews"]))

    def test_stator_report_waits_until_rejection_or_reopening(self):
        """定子线同样按客户核查结果分流。 / Stator uses the same acknowledgement and reopen rules."""
        issue = self.get("issues/1")
        res = self.client.post(self.base+"issues/1/transition",json={
            "to":"reported","day":"2025-11-04","note":"已上报","revision":issue["revision"]})
        self.assertEqual(res.status_code,200)
        for day, status, action, state in (
                (5, "in Arbeit", "05.11.2025: ZF will check next week.", "reported"),
                (6, "in Arbeit", "06.11.2025: Nicht in Ordnung. Bitte nachbessern.", "rework"),
                (7, "erledigt", "06.11.2025: Nicht in Ordnung. Bitte nachbessern.", "closed"),
                (8, "offen", "06.11.2025: Nicht in Ordnung. Bitte nachbessern.", "rework")):
            self.rows[0][7],self.rows[0][10] = action,status
            stator_book(self.customer,self.rows)
            importer.import_book(self.db,self.root,self.customer,version=f"2025-11-{day:02}",line=STATOR)
            self.assertEqual(self.get("issues/1")["state"],state)
        self.assertEqual(self.get("issues/1")["events"][0]["kind"],"reopened")

    def test_only_stator_customer_action_can_trigger_rework(self):
        """豪森反馈留在现场时间线，客户行动才触发返工。 / Only the customer release can trigger rework."""
        issue = self.get("issues/1")
        res = self.client.post(self.base+"issues/1/transition",json={
            "to":"ready","day":"2025-11-04","owner":"甲","note":"等待上报","actor":"乙","revision":issue["revision"]})
        self.assertEqual(res.status_code,200,res.data)
        local = [r.copy() for r in self.rows]
        local[0][7] = "05.11.2025 ：现场检查\nCustomer request"
        stator_book(self.local,local,True)
        importer.import_book(self.db,self.root,self.local,line=STATOR)
        self.assertEqual(self.get("issues/1")["state"],"ready")
        self.rows[0][7] += "\n06.11.2025: Adjust the fixture"
        stator_book(self.customer,self.rows)
        info = importer.import_book(self.db,self.root,self.customer,version="2025-11-07",line=STATOR)
        self.assertEqual(info["summary"]["rework"],1)
        self.assertEqual(self.get("issues/1")["events"][0]["kind"],"customer_rework")
        self.assertEqual(self.get("issues/2")["state"],"triage")
        self.assertEqual(self.get("overview?week=2025-W45")["counts"]["rework"],1)

    def test_unnumbered_customer_binding_survives_next_version(self):
        blank=[*self.rows[0]]
        blank[0],blank[6]="","Unnumbered complaint"
        stator_book(self.customer,[*self.rows,blank])
        importer.import_book(self.db,self.root,self.customer,version="2025-11-10",line=STATOR)
        review=next(r for r in self.get("imports")["reviews"] if r["problem"]=="Unnumbered complaint")
        response=self.client.post(self.base+"reviews/"+str(review["id"]),
                                  json={"actor":"甲","decision":"new","number":"400"})
        self.assertEqual(response.status_code,200,response.data)
        blank[8]="ZF"
        stator_book(self.customer,[blank,*self.rows])
        importer.import_book(self.db,self.root,self.customer,version="2025-11-12",line=STATOR)
        found=self.get("issues?q=400&scope=all")["items"]
        self.assertEqual(len(found),1)
        self.assertEqual(found[0]["state"],"zf_only")

    def test_repeat_and_reorder(self):
        rows=[r.copy() for r in self.rows]
        rows[0][7]="05.11.2025 ：已完成，待确认\nCustomer request"
        rows[0][9:11]=["2025-12-01","in Arbeit"]
        rows[0] += [2,"Iseni","2 h","PO-4"]
        stator_book(self.local,rows,True)
        importer.import_book(self.db,self.root,self.local,line=STATOR)
        rows[1] += [1,"乙","",""]
        stator_book(self.local,rows[::-1],True)
        importer.import_book(self.db,self.root,self.local,line=STATOR)
        stator_book(self.customer,self.rows[::-1])
        importer.import_book(self.db,self.root,self.customer,version="2025-11-10",line=STATOR)
        issue = self.get("issues/1")
        self.assertEqual((issue["number"],issue["status"],issue["state"]),("367a","offen","triage"))
        self.assertEqual((issue["owner"],issue["due"],issue["plan_candidate"]),("","2025-01-25","2025-12-01"))
        self.assertEqual([(n["day"],n["note"]) for n in issue["feedback"]],[("2025-11-05","已完成，待确认")])
        self.assertEqual([a["original"] for a in issue["actions"]],["Customer request"])
        self.assertEqual(self.get("issues/2")["number"],"367b")
        archive = maintenance.backup(self.db,self.root,line=STATOR)
        restored = maintenance.restore(archive,self.root/"restored")
        with closing(connect(restored,STATOR)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM feedback").fetchone()[0],1)
        self.assertFalse((restored/"data/opl.sqlite3").exists())
