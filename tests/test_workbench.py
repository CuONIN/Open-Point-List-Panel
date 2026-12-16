"""验证问题库、导入、筛选、现场流转与备份的端到端行为。 / Exercise import, querying, workflow and backup end to end."""

# Flask test_client 在临时数据库中执行真实请求；unittest 检查结果。 / Flask's test client runs real requests against a temporary database; unittest checks results.
from contextlib import closing
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from openpyxl import Workbook
from werkzeug.datastructures import MultiDict

from opl import importer, maintenance, workflow
from opl.exports import print_data
from opl.store import connect, decode, dump, writing
from opl.web import create_app


HEADERS = ("No.", "Date:", "Station", "Author", "Department", "Category", "Prio",
           "Problem", "Action", "Responsible", "Due date", "Status")


def customer_rows():
    return [
        [1405,"2025-01-01","Greasing Station","JF","Electrical","PLC","High+",
         "Verify T1 signal\n核对 T1 信号","02.01.2025 JF: Reset T1.\n02.01.2025 JF: Recheck.","HAOSEN","2025-01-31","offen"],
        [1405,"2025-01-01","Oil Filling 2","AL","Mechanical","Pump","Medium",
         "Verify T2 valve\n核对 T2 阀","02.01.2025 AL: Order T2.","HAOSEN / ZF","","in Arbeit"],
        [16,"2025-01-01","AGV","TB","Logistics","","","AGV marker\nAGV 标记","","ZF","","offen"],
        [18,"2025-01-01","General","JF","Mechanical","","","Drawings\n图纸","","HAOSEN","","erledigt"],
    ]


def workbook(path, rows, title="List of defects", headers=HEADERS):
    wb = Workbook()
    sheet = wb.active
    sheet.title = title
    sheet.append(headers)
    for row in rows:
        sheet.append(row)
    wb.save(path)
    wb.close()


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.client = create_app(self.root).test_client()
        self.conn = connect(self.root)
        self.addCleanup(self.conn.close)
        self.rows = customer_rows()
        self.import_version("2025-01-02", self.rows)
        self.a, self.b = [r[0] for r in self.conn.execute("SELECT id FROM issues WHERE base='1405' ORDER BY id")]

    def import_version(self, day, rows):
        p = self.root / f"ZF-{day}.xlsx"
        workbook(p, rows)
        return importer.import_book(self.conn, self.root, p)

    def get(self, url):
        response = self.client.get("/api/" + url)
        self.assertEqual(response.status_code, 200, response.data)
        return response.json

    def change(self, uid, action, day="2025-01-06", status=200, **values):
        rev = self.get(f"issues/{uid}")["revision"]
        data = {"actor":"现场甲", "day":day, "revision":rev, **values}
        response = self.client.post(f"/api/issues/{uid}/{action}", json=data)
        self.assertEqual(response.status_code, status, response.data)
        return response.json

    def move(self, to, day="2025-01-06", **fields):
        self.change(self.a, "transition", day, to=to, owner="李工", **fields)

    def test_overview_latest_state_after_customer_archive_import(self):
        """概览按截止日归类，保留此前流转。 / Classify by latest state while preserving prior transitions."""
        self.move("working", executor="电工", note="开工")
        self.change(self.b, "transition", to="ready", owner="李工", note="完成待报")
        self.rows[0][-1] = "erledigt"
        self.rows[1][9] = "ZF"
        for row in self.rows[:2]:
            row[8] += "\n07.01.2025: Check the updated setup."
        self.import_version("2025-01-08", self.rows)
        summary = self.get("overview?week=2025-W02")
        for state, ids in (("working", []), ("ready", []), ("closed", [self.a]), ("zf_only", [self.b])):
            with self.subTest(state=state):
                query = {"week":"2025-W02", "mode":"latest", "scope":"all", "state":state}
                rows = self.client.get("/api/issues", query_string=query).json["items"]
                self.assertEqual([r["id"] for r in rows], ids)
                self.assertTrue(all(r["state"] == state for r in rows))
                self.assertEqual(summary["counts"][state], len(ids))
                self.assertEqual([r["id"] for r in print_data(self.conn, query)[1]], ids)
        before = self.get("overview?week=2025-W02&as_of=2025-01-07")["counts"]
        self.assertEqual((before["working"], before["ready"], before["closed"], before["zf_only"]), (1,1,0,0))
        self.assertEqual({e["to_state"] for e in summary["events"]}, {"working","ready","closed","zf_only"})

    def test_weekly_balance_links_compare_endpoints(self):
        """覆盖同周移交后关闭、纯 ZF 关闭、重开与新增即关闭。 / Reconcile weekly flows including same-week churn."""
        self.assertIsNone(self.get("overview?week=2025-W01")["balance"])
        self.rows[0][9] = self.rows[1][9] = "ZF"
        self.rows[2][-1] = "erledigt"
        self.rows[3][-1] = "offen"
        self.rows.extend([
            [90,"2025-01-06","A","JF","","","","New open","","HAOSEN","","offen"],
            [91,"2025-01-06","B","JF","","","","New closed","","HAOSEN","","offen"],
        ])
        self.import_version("2025-01-06", self.rows)
        self.rows[0][-1] = self.rows[5][-1] = "erledigt"
        self.import_version("2025-01-08", self.rows)
        # 下周转回不能改变历史对账。 / A later return must not rewrite this week.
        self.rows[1][9] = "HAOSEN"
        self.import_version("2025-01-13", self.rows)
        o = self.get("overview?week=2025-W02")
        b = o["balance"]
        self.assertEqual((b["opening"],o["totals"]["ours"],o["totals"]["delta"]),(2,2,0))
        self.assertEqual((o["counts"]["closed"],o["totals"]["new"]),(3,2))
        expected = {"balance_new":{"90"}, "balance_return":{"18"}, "balance_out":{"1405a","1405b"},
                    "balance_closed":{"1405a"}, "balance_zf":{"1405b"}, "balance_zf_closed":{"16"},
                    "balance_other_closed":{"91"}, "balance_changed":{"1405a","1405b","90","18"}}
        self.assertEqual(set(expected),set(self.get("config")["balance_modes"]))
        for mode, numbers in expected.items():
            with self.subTest(mode=mode):
                result = self.get("issues?week=2025-W02&mode="+mode)
                self.assertEqual(b[mode],len(numbers))
                self.assertEqual({i["number"] for i in result["items"]},numbers)
                caption,rows = print_data(self.conn,dict(week="2025-W02",mode=mode))
                self.assertEqual({r["number"] for r in rows},numbers)
                self.assertNotIn("balance_",caption)
        self.assertEqual(self.get("issues?week=2025-W02&mode=balance_out&state=closed")["total"],1)
        self.assertEqual(self.get("issues?week=2025-W02&mode=balance_out&as_of=2025-01-07&state=closed")["total"],0)
        self.assertEqual(self.get("overview?week=2025-W03")["balance"]["balance_return"],1)
        self.assertEqual(self.get("issues?week=2025-W01&mode=balance_new")["total"],0)

    def test_append_customer_description_retains_identity(self):
        """保留原行动及完整段落才接受大幅追加。 / A long appendix needs the original paragraph and action."""
        row = [92,"2025-01-06","Conveyor B","TB","","","","","","HAOSEN","","offen"]
        self.rows.append(row)
        row[7],row[8],row[9] = "Original station fault on the conveyor.", "Check the conveyor timer.", "HAOSEN"
        self.import_version("2025-01-06",self.rows)
        uid = self.conn.execute("SELECT id FROM issues WHERE base='92'").fetchone()[0]
        row[7] += "\nAdditional software update problem during the verification of a new release on site."
        row[8] = "07.01.2025: Update completed.\n"+row[8]
        row[-1] = "erledigt"
        self.import_version("2025-01-08", self.rows)
        self.assertEqual(self.get(f"issues/{uid}")["state"],"closed")
        self.assertEqual(self.get(f"issues/{uid}")["events"][0]["kind"],"customer_closed")

    def test_append_customer_description_needs_evidence(self):
        source = dict(no="1405",date="2025-01-01",station="Greasing Station",author="JF",
                      problem="Verify T1 signal\nA different issue that needs to be checked independently.",
                      action="Unrelated new work")
        # 同号及短文本留待核对。 / Ambiguous numbers and short matches must still go to review.
        index = importer.MatchIndex(self.conn,"zf",[source])
        self.assertIsNone(index.match(source)[0])

    def test_import_removes_carried_items_and_keeps_week_end_history(self):
        """导入后重算往期存量，历史周继续显示最新去向。 / Reconcile carryovers and later progress after a customer import."""
        self.move("working",day="2025-01-03",note="开工")
        self.change(self.b,"transition",day="2025-01-03",to="ready",note="完成待报")
        week = "2025-W02"
        initial = self.get("overview?week="+week)
        self.assertEqual(initial["carried"],{"working":1,"ready":1})
        self.move("reported",day="2025-01-06",note="周一上报")
        self.move("rework",day="2025-01-07",note="客户要求复测")
        self.move("working",day="2025-01-07",note="重新开工")
        active = self.get("overview?week="+week)
        self.assertEqual(active["backlog"],{"working":1,"ready":1})
        self.assertEqual(active["carried"],{"ready":1})
        self.assertNotEqual(initial["revision"],active["revision"])
        self.rows[0][-1] = "erledigt"
        self.rows[1][9] = "ZF"
        self.import_version("2025-01-08",self.rows)
        archived = self.get("overview?week="+week)
        self.assertNotEqual(archived["revision"],active["revision"])
        self.assertEqual(self.get("overview/revision")["revision"],archived["revision"])
        for mode, key in (("asof","backlog"),("carried","carried")):
            self.assertEqual(archived[key],{})
            self.assertEqual(self.get(f"issues?week={week}&mode={mode}&scope=ours")["total"],0)
        self.assertEqual((archived["counts"]["closed"],archived["counts"]["zf_only"]),(1,1))
        old = self.get("overview?week=2025-W01")
        self.assertEqual(old["backlog"],initial["backlog"])
        self.assertEqual({row["issue_id"]:row["to_state"] for row in old["subsequent"]},
                         {self.a:"closed",self.b:"zf_only"})

    def test_weekly_clarification_union_uses_only_the_latest_state(self):
        """三类待确认按问题去重，并与下钻清单一致。 / Count the latest clarification states once per issue."""
        for uid, state in ((self.a,"clarify_zf"),(self.b,"confirm_internal")):
            self.change(uid,"transition",to=state,owner="甲",contact="项目组",note="确认接口")
        self.move("approve_zf",day="2025-01-07",contact="客户",outcome="接口已澄清",note="确认方案")
        query = "week=2025-W02&as_of=2025-01-07"
        counts = self.get("overview?"+query)["counts"]
        self.assertEqual([counts[s] for s in ("clarify_zf","approve_zf","confirm_internal")],[0,1,1])
        filters = "&mode=latest&scope=all&state=clarify_zf&state=approve_zf&state=confirm_internal"
        self.assertEqual(self.get("issues?"+query+filters)["total"],2)
        self.rows[0][-1] = "erledigt"
        self.import_version("2025-01-08",self.rows)
        self.assertEqual([r["id"] for r in self.get("issues?week=2025-W02"+filters)["items"]],[self.b])

    def test_customer_action_rework_preview_history_and_reimport(self):
        """比较该问题的行动日，确认预览、保存和周报一致。 / Preview, apply and report from one customer-action rule."""
        self.move("working",executor="甲",note="现场调整")
        self.change(self.b,"transition",to="ready",owner="乙",note="等待上报")
        self.rows[2][8] = "Customer status unchanged"
        self.rows[0][0] = 1350
        self.import_version("2025-01-08",self.rows)
        for row in self.rows[:2]:
            row[8] = "07.01.2025: Repeat the alignment check.\n"+row[8]
        path = self.root/"ZF-2025-01-10.xlsx"
        workbook(path,self.rows)
        with path.open("rb") as stream:
            preview = self.client.post("/api/imports/preview",data={"files":(stream,path.name)}).json["items"][0]
        self.assertEqual(preview["summary"]["rework"],2)
        self.assertEqual(self.get(f"issues/{self.a}")["state"],"working")
        result = self.client.post("/api/imports/commit",json={"token":preview["token"]})
        self.assertEqual(result.json["summary"],preview["summary"])
        for uid in (self.a,self.b):
            event = self.get(f"issues/{uid}")["events"][0]
            self.assertEqual((event["kind"],event["to_state"],event["day"]),("customer_rework","rework","2025-01-10"))
            evidence = event["payload"]
            self.assertEqual((evidence["comparison_date"],evidence["action_date"]),("2025-01-02","2025-01-07"))
            self.assertEqual(evidence["action_text"],"Repeat the alignment check.")
        self.assertEqual(self.get("overview?week=2025-W02")["counts"]["rework"],2)
        self.assertIn("需返工",self.get("report?week=2025-W02")["text"])
        self.assertTrue(importer.import_book(self.conn,self.root,path)["duplicate"])
        self.move("working",day="2025-01-11",executor="甲",note="继续整改")
        self.rows[0][8]="08.01.2025: Repeat the alignment check.\n"+self.rows[0][8]
        self.assertEqual(self.import_version("2025-01-12",self.rows)["summary"]["rework"],0)
        self.assertEqual(self.get(f"issues/{self.a}")["state"],"working")

    def test_rework_fallback_uses_previous_effective_customer_version(self):
        """旧表无日期时，使用上一份生效客户表的日期。 / Fall back to the previous release, including unchanged rows."""
        self.rows[0][8]="Undated initial note"
        self.import_version("2025-01-03",self.rows)
        self.move("ready",note="完成")
        self.move("reported",day="2025-01-07",contact="已提交")
        self.rows[1][8]="Another issue was updated"
        self.import_version("2025-01-09",self.rows)
        self.rows[0][8]="09.01.2025: Same-day note\n08.01.2025: Older note"
        self.assertEqual(self.import_version("2025-01-10",self.rows)["summary"]["rework"],0)
        self.rows[0][8]="Undated again"
        self.import_version("2025-01-11",self.rows)
        self.rows[0][8]="08.01.2025: Archived finding"
        self.assertTrue(self.import_version("2025-01-08",self.rows)["historical"])
        self.assertEqual(self.get(f"issues/{self.a}")["state"],"reported")
        self.rows[0][8]="12.01.2025: Checked NOK. Please replace the terminal."
        self.assertEqual(self.import_version("2025-01-13",self.rows)["summary"]["rework"],1)
        event=self.get(f"issues/{self.a}")["events"][0]
        self.assertEqual(event["from_state"],"reported")
        self.assertEqual(event["payload"]["comparison_date"],"2025-01-11")

    def test_reported_waits_for_actual_rejection(self):
        """无新增、上报回执、待检查、补照片均保持原上报日期。 / Keep the report date while the customer checks."""
        self.move("reported", day="2025-01-06", note="已交付")
        before = self.get(f"issues/{self.a}")["events"]
        row = self.rows[0]
        row[-1] = "in Arbeit"
        for day, text in enumerate((
            "", "05.01.2025: Checked NOK.",
            "08.01.2025: Haosen prepare list, will send email to ZF with link",
            "09.01.2025: Haosen reported done, need to check by ZF",
            "10.01.2025: Haosen reported done, Fan will send a mail with pictures",
            "11.01.2025: Check not done yet. No rework required.",
            "12.01.2025: ZF will check next week.",
        ), 7):
            if text:
                row[8] = text + "\n" + row[8]
            summary = self.import_version(f"2025-01-{day:02}", self.rows)["summary"]
            self.assertEqual(summary["rework"], 0, text)
            self.assertEqual(self.get(f"issues/{self.a}")["events"], before)
        row[8] = ("14.01.2025: Haosen reported done, need to check by ZF\n"
                  "14.01.2025: Checked NOK. Still missing in drawings.\n" + row[8])
        self.assertEqual(self.import_version("2025-01-15",self.rows)["summary"]["rework"],1)
        event = self.get(f"issues/{self.a}")["events"][0]
        self.assertEqual((event["kind"],event["to_state"]),("customer_rework","rework"))
        self.assertIn("Checked NOK",event["payload"]["action_text"])

    def test_reported_ignores_carried_text_and_newer_acknowledgement(self):
        def compare(before, after):
            return importer.new_customer_action({"action":after},{"action":before},"2025-01-03",None,
                                                reported_on="2025-01-05")
        self.assertIsNone(compare("Checked NOK", "06.01.2025: ZF will check.\nChecked NOK"))
        self.assertIsNone(compare("01.01.2025: Checked NOK", "06.01.2025: Checked NOK."))
        self.assertIsNone(compare("", "06.01.2025: Checked NOK\n07.01.2025: Waiting for ZF"))
        self.assertIsNone(compare("", "06.01.2025: 检查尚未完成"))
        self.assertIsNotNone(compare("", "06.01.2025: 核查未通过，需要整改"))

    def test_reopened_customer_issue_counts_as_rework_even_without_action(self):
        """重开和返工是同一事件的两个维度。 / Reopening and rework describe one transition."""
        row = self.rows[3]
        row[-1] = "offen"
        path = self.root / "ZF-2025-01-06.xlsx"
        workbook(path, self.rows)
        with path.open("rb") as stream:
            preview = self.client.post("/api/imports/preview", data={"files":(stream,path.name)}).json["items"][0]
        self.assertEqual((preview["summary"]["reopened"],preview["summary"]["rework"]),(1,1))
        commit = self.client.post("/api/imports/commit", json={"token":preview["token"]}).json
        self.assertEqual(commit["summary"],preview["summary"])
        ev = self.get("overview?week=2025-W02")
        self.assertEqual((ev["counts"]["rework"],ev["totals"]["reopened"],ev["totals"]["returned"]),(1,1,0))
        self.assertEqual(ev["events"][0]["kind"],"reopened")
        self.assertEqual(ev["balance"]["balance_return"],1)
        row[6] = "High"
        self.assertEqual(self.import_version("2025-01-07",self.rows)["summary"]["rework"],0)

    def test_reported_return_without_new_action_and_unreported_first_assignment(self):
        """转回看本轮上报，首次接手不误判。 / Distinguish a returned report from first assignment."""
        self.move("ready", note="完成")
        self.move("reported", day="2025-01-07", contact="已提交")
        self.rows[0][9] = "ZF"
        self.import_version("2025-01-08", self.rows)
        self.rows[0][9] = self.rows[2][9] = "HAOSEN"
        summary = self.import_version("2025-01-09", self.rows)["summary"]
        self.assertEqual((summary["reopened"], summary["rework"]), (2, 1))
        event = self.get(f"issues/{self.a}")["events"][0]
        self.assertEqual((event["kind"], event["to_state"]), ("returned", "rework"))
        self.assertIn("handoff_event", event["payload"])
        self.assertEqual(self.conn.execute("SELECT state FROM issues WHERE base='16'").fetchone()[0], "triage")
        self.rows[0][9] = "ZF"
        self.rows[0][6] = "Medium"  # Use a distinct release digest. / 确保第二轮清单不会被识别为重复文件。
        self.import_version("2025-01-10", self.rows)
        self.rows[0][9] = "HAOSEN"
        self.assertEqual(self.import_version("2025-01-11", self.rows)["summary"]["rework"], 1)

    def test_customer_report_belongs_to_this_handoff_only(self):
        """现场尚未点上报时，识别客户本轮的明确记录。 / Match an explicit customer report only in its own cycle."""
        self.rows[0][9] = "ZF"
        self.rows[0][8] = "07.01.2025 Haosen report done, ready to test"
        self.import_version("2025-01-08", self.rows)
        self.rows[0][9] = "HAOSEN"
        self.import_version("2025-01-09", self.rows)
        event = self.get(f"issues/{self.a}")["events"][0]
        self.assertEqual((event["to_state"], event["payload"]["report_date"]), ("rework", "2025-01-07"))
        self.rows[0][9] = "ZF"
        self.rows[0][6] = "Medium"
        self.import_version("2025-01-10", self.rows)
        self.rows[0][9] = "HAOSEN"
        self.assertEqual(self.import_version("2025-01-11", self.rows)["summary"]["rework"], 1)
        self.assertNotIn("report_date", self.get(f"issues/{self.a}")["events"][0]["payload"])

    def test_return_feedback_uses_release_dates_and_respects_closure(self):
        """复现十二月转责及混合年份。 / Exercise December handbacks and mixed year formats."""
        self.rows[0][8] = "11/27/2025: Reported.\n20/01/25: Older."
        self.rows[0][9] = self.rows[1][9] = "ZF"
        self.rows[2][8] = "12/2/2025: Reported."
        self.import_version("2025-12-09", self.rows)
        for row in self.rows[:3]:
            row[9] = "HAOSEN / ZF"
            row[8] = "12/10/2025: Checked NOK.\n" + row[8]
        self.rows[1][-1] = "erledigt"
        path = self.root / "ZF-2025-12-11.xlsx"
        workbook(path, self.rows)
        with path.open("rb") as stream:
            preview = self.client.post("/api/imports/preview", data={"files":(stream,path.name)}).json["items"][0]
        summary = preview["summary"]
        self.assertEqual((summary["reopened"], summary["rework"], summary["closed"]), (2, 2, 1))
        self.assertEqual(self.get(f"issues/{self.a}")["state"], "zf_only")
        self.assertEqual(self.client.post("/api/imports/commit", json={"token":preview["token"]}).json["summary"], summary)
        self.assertEqual(self.get(f"issues/{self.b}")["state"], "closed")
        uid = self.conn.execute("SELECT id FROM issues WHERE base='16'").fetchone()[0]
        for item, cutoff in ((self.a, "2025-11-27"), (uid, "2025-12-02")):
            event = self.get(f"issues/{item}")["events"][0]
            self.assertEqual((event["kind"], event["to_state"]), ("returned", "rework"))
            self.assertEqual((event["payload"]["action_date"], event["payload"]["comparison_date"]),
                             ("2025-12-10", cutoff))

    def test_edited_or_ambiguous_action_does_not_trigger_rework(self):
        self.move("working",executor="甲",note="现场复核")
        self.rows[0][8]="02.01.2025 JF: Recheck.\n02.01.2025 JF: Corrected spelling.\n03/04/2025: Ambiguous date."
        self.assertEqual(self.import_version("2025-01-09",self.rows)["summary"]["rework"],0)
        self.rows[0][8]="Check by 10.01.2025"
        self.rows[1][8]="10.01.2025: New note for issue in triage"
        self.assertEqual(self.import_version("2025-01-10",self.rows)["summary"]["rework"],0)
        self.assertEqual(self.get(f"issues/{self.a}")["state"],"working")

    def test_scopes_multiple_tags_and_whole_filtered_export(self):
        self.assertEqual(self.get("issues")["total"], 2)
        self.assertEqual(self.get("issues?scope=customer")["total"], 3)
        self.assertEqual(self.get("issues?scope=all")["total"], 4)
        self.assertEqual(self.get("issues?zf=joint&zf=pure&scope=all")["total"], 2)
        self.assertEqual(self.get("issues?area=S1&area=S2&priority=Medium")["items"][0]["id"], self.b)
        query = MultiDict([("q","1405"),("area","S1"),("area","S2"),("priority","High"),("priority","Medium"),
                           ("limit","1"),("page","2")])
        result = self.client.get("/api/issues", query_string=query).json
        self.assertEqual((len(result["items"]),result["total"],result["page"]), (1,2,2))
        self.assertEqual(sum(r["total"] for r in result["stations"]), 2)
        caption, rows = print_data(self.conn,query)
        self.assertEqual({r["number"] for r in rows},{"1405a","1405b"})
        self.assertIn("S1 或 S2", caption)
        empty = self.get("issues?priority=High&area=AGV")
        self.assertEqual((empty["total"],empty["pages"]), (0,1))

    def test_meeting_cycle_week_filters_and_optimistic_writes(self):
        self.rows[0][0] = 1350
        self.import_version("2025-01-03",self.rows)
        initial = self.get(f"issues/{self.a}")
        fields = self.get(f"issues/{self.a}/transition?to=planned")["fields"]
        self.assertEqual([(f["key"], f["required"]) for f in fields], [("note",True),("plan",False)])
        self.move("planned", day="2025-01-03", plan="2025-W02", note="校准", status=200)
        for link in ("transition","plan","profile"):
            self.change(self.a,link,status=409,revision=initial["revision"])
        self.change(self.a,"transition",to="reported",owner="李工",status=400)
        self.move("working",executor="电气组",note="开工")
        self.move("ready",day="2025-01-07",note="实测完成，波形附后")
        self.move("reported",day="2025-01-08",contact="会议纪要 A-3")
        self.move("rework",day="2025-01-09",outcome="需再测",note="复测")
        self.assertEqual(self.get("issues?mode=occurred&week=2025-W02&state=reported&state=rework")["total"],1)
        self.assertEqual(self.get("issues?mode=asof&as_of=2025-01-08&state=reported")["total"],1)
        self.assertEqual(self.get("issues?mode=latest&week=2025-W02&state=rework")["total"],1)
        self.assertEqual(self.get("issues?mode=unreported&week=2025-W02")["total"],1)
        self.move("working",day="2025-01-10",executor="电气组",note="重测")
        self.move("ready",day="2025-01-10",note="更新报告")
        self.move("reported",day="2025-01-10",contact="客户会议")
        self.assertEqual(self.get("issues?mode=unreported&week=2025-W02")["total"],0)
        self.assertEqual(self.get(f"issues/{self.a}")["owner"],"李工")
        self.assertEqual(self.get("issues?owner=其他同事&owner=李工")["total"],1)
        self.assertNotIn("tracker",self.get("config")["filters"])
        self.assertIn("实测完成",self.get("report?week=2025-W02")["text"])

    def test_reschedule_and_shortcuts_keep_comment_and_original_state_day(self):
        """改期不重复流转；计划、执行可直接上报。 / Reschedule in place and report directly from planning or work."""
        uid = self.a
        self.change(uid,"transition",to="planned",note="排期未定")
        initial = self.get(f"issues/{uid}")
        self.assertFalse(initial["plan"])
        self.change(uid,"transition",to="planned",day="2025-01-07",plan="2025-W03",note="周会定期")
        self.change(uid,"transition",to="planned",day="2025-01-08",plan="2025-01-17",note="周五实施")
        self.change(uid,"transition",to="planned",day="2025-01-09",note="备件已就位，沿用原排期")
        after = self.get(f"issues/{uid}")
        self.assertEqual((after["state"],after["state_day"],len(after["events"])),
                         ("planned",initial["state_day"],len(initial["events"])))
        self.assertEqual(after["plan"],"2025-01-17")
        self.assertEqual({p["plan"] for p in after["plan_history"]},{"2025-W03","2025-01-17"})
        self.assertEqual(self.get("issues?mode=asof&as_of=2025-01-07")["items"][-1]["plan"],"2025-W03")
        self.change(uid,"transition",to="reported",day="2025-01-09",note="客户已收到")
        self.change(self.b,"transition",to="working",note="开工")
        self.change(self.b,"transition",to="reported",note="已在现场上报")
        for issue in (uid,self.b):
            self.assertEqual(self.get(f"issues/{issue}")["state"],"reported")

    def test_wait_for_material_add_order_across_weeks_then_start(self):
        """验证单号、跟进和开工三种记账口径。 / Separate order registration, follow-up and actual work start."""
        self.change(self.a,"profile",order_no="待投产")
        for bad in ({}, {"resource":"未知值"}, {"resource":"物料","expected":"2025-02-31"}):
            self.move("waiting",day="2025-01-03",note="缺少支架",status=400,**bad)
        self.move("waiting",day="2025-01-03",resource="物料",note="缺少支架")
        initial = self.get(f"issues/{self.a}")
        self.move("waiting",order="WO-15,WO-16",expected="2025-01-08")
        self.assertIn("新增投产单号　WO-15、WO-16",self.get(f"issues/{self.a}")["progress"]["note"])
        self.move("waiting",order="WO-16",status=400)
        self.move("waiting",order="WO-16",followup="2025-01-09",note="今天已催货")
        item = self.get(f"issues/{self.a}")
        self.assertEqual((item["state_day"],item["events"]),("2025-01-03",initial["events"]))
        self.assertEqual((item["order_no"],item["latest"]),("WO-15\nWO-16","今天已催货"))
        self.assertEqual(item["progress"]["fields"]["expected"],"2025-01-08")
        self.assertEqual(self.get("overview?week=2025-W02")["carried"].get("waiting"),1)
        self.assertEqual(self.get("issues?mode=latest&week=2025-W02&state=waiting")["total"],0)
        printable = print_data(self.conn,{"q":"1405a"})[1][0]["print_fields"]
        self.assertIn("WO-15\nWO-16",printable[-1])
        self.assertIn("今天已催货",printable[-2])
        self.move("waiting",status=409,revision=initial["revision"],order="WO-stale",note="过时页面")
        self.move("working",day="2025-01-05",note="日期早于催货",status=400)
        self.move("waiting",order="；",note="无有效单号",status=400)
        self.move("working",day="2025-01-08",available_day="2025-01-10",order="WO-invalid",note="未到货",status=400)
        self.change(self.a,f"events/{initial['events'][0]['id']}",day="2025-01-07",note="跨越跟进",status=400)
        self.move("working",day="2025-01-08",available_day="2025-01-08",order="WO-17",note="到货后安装")
        item = self.get(f"issues/{self.a}")
        self.assertEqual(item["order_no"],"WO-15\nWO-16\nWO-17")
        self.change(self.a,f"events/{item['events'][0]['id']}",day="2025-01-07",note="早于实际到货",status=400)
        self.assertEqual(item["progress"]["note"],"到货后安装")
        self.assertNotIn("expected",item["progress"]["fields"])
        self.assertEqual(self.get("overview?week=2025-W02")["counts"]["working"],1)
        self.move("waiting",day="2025-01-08",resource="停线／停电窗口",note="等待试车时间")
        next_round = self.get(f"issues/{self.a}")["progress"]
        self.assertNotEqual(next_round["event"], initial["progress"]["event"])
        self.assertNotIn("expected",next_round["fields"])
        self.move("waiting",day="2025-01-08",resource="供应商",note="换为等服务人员")
        self.assertNotIn("expected",self.get(f"issues/{self.a}")["progress"]["fields"])

    def test_review_withdrawal_followup_and_legacy_waiting(self):
        """验证核查分流和旧等待记录补全。 / Distinguish report withdrawal from rework and enrich a legacy wait."""
        self.move("reported",contact="会议纪要A")
        self.move("reported",contact="会议纪要A",status=400)
        self.move("reported",reference="邮件 48",followup="2025-01-10",note="客户已收到")
        data = self.get(f"issues/{self.a}")
        self.assertEqual(data["progress"]["fields"]["contact"],"会议纪要A")
        self.assertEqual(data["progress"]["fields"]["reference"],"邮件 48")
        self.move("ready",note="撤回，补充照片再上报",reference="TEST-38")
        self.move("rework",note="复查发现仍需调整",next_step="用量具再次验收")
        events = self.get(f"issues/{self.a}")["events"]
        self.assertEqual(events[0]["payload"]["next_step"],"用量具再次验收")
        self.assertEqual(events[1]["payload"]["reference"],"TEST-38")
        self.move("reported",note="调整后现场演示并直接上报")
        self.move("clarify_zf",note="客户要求核实测点")
        self.move("negotiate",note="现有图纸无法实施")
        self.move("waiting",resource="物料",note="等连接器")
        # 模拟旧版仅存批注的已有效等待。 / Simulate an existing note-only waiting entry.
        with writing(self.conn):
            self.conn.execute("UPDATE events SET payload='{}' WHERE id=(SELECT MAX(id) FROM events WHERE issue_id=?)",(self.a,))
        self.move("waiting",resource="物料",expected="2025-01-12",order="AL-1",note="已收到供应商回单")
        self.move("waiting",resource="停线／停电窗口",note="物料已齐，窗口待定")
        data = self.get(f"issues/{self.a}")
        self.assertNotIn("expected",data["progress"]["fields"])
        self.assertEqual(data["order_no"],"AL-1")
        self.move("reported",note="窗口内已验证并当面上报")
        self.move("closed",evidence="客户邮件已验收")
        self.assertEqual(self.get(f"issues/{self.a}/transition")["allowed"],[])

    def test_number_lists_blank_choices_and_export_match_the_grid(self):
        """核查同号后缀、空选、空值与导出。 / Exercise exact lists, blank selections and printed results."""
        def numbers(params):
            return [r["number"] for r in self.client.get("/api/issues", query_string=params).json["items"]]
        query = {"scope":"all", "q":"#1405， 16,1405A,16,", "sort":"number_asc"}
        self.assertEqual(numbers(query), ["16","1405a","1405b"])
        self.assertEqual([r["number"] for r in print_data(self.conn,query)[1]], numbers(query))
        self.assertEqual(numbers({"scope":"all","q":"1405B, 18"}), ["1405b","18"])
        self.assertEqual(numbers({"scope":"all","q":"140, 8"}), [])
        self.assertEqual(numbers({"area":"S2","q":"1405,18"}), ["1405b"])
        self.assertEqual(numbers({"scope":"all","category":"__blank__"}), ["18","16"])
        self.assertEqual(len(numbers({"owner":"__blank__"})), 2)
        for key in ("state","priority","owner","zf"):
            self.assertEqual(numbers({key:"__none__"}), [])
        config = self.get("config")
        self.assertEqual(config["pure_responsibles"], ["ZF"])
        self.assertIn("__blank__", config["filters"]["owner"])
        self.assertIn("closed", config["states"])

    def test_weekly_plan_union_uses_latest_state_at_the_week_cutoff(self):
        """计划与当周进入整改取并集，检查跨周和同日多次流转。 / Combine plans with the latest working state at each cutoff."""
        self.rows[1][0] = 1350
        self.import_version("2025-01-03",self.rows)
        self.move("planned", day="2025-01-03", plan="2025-W02", note="本周排期")
        self.move("working", day="2025-01-06", executor="现场", note="按计划开工")
        self.change(self.b,"plan",day="2025-01-06",plan="2025-W04",owner="甲",note="原排期")
        self.change(self.b,"transition",day="2025-01-07",to="working",owner="乙",executor="现场",note="提前开工")
        weekly = "week=2025-W02"
        plan = self.get("overview?"+weekly)["plans"]
        self.assertEqual({r["id"]:(r["is_week_plan"],r["working_since"]) for r in plan},
                         {self.a:(True,"2025-01-06"),self.b:(False,"2025-01-07")})
        self.assertEqual(len(plan),2)
        self.assertEqual(self.get("issues?mode=planned&scope=all&"+weekly)["total"],2)
        report = self.get("report?"+weekly)["text"]
        self.assertIn("本周计划关闭　0 条",report)
        self.assertNotIn("进入整改 2025-01-07",report)
        self.assertNotIn("2025-W04",report)
        carried = self.get("overview?week=2025-W03")["plans"]
        self.assertEqual({row["id"] for row in carried if row["carried_work"]}, {self.a, self.b})
        self.change(self.b,"transition",day="2025-01-07",to="ready",owner="乙",note="当天已完成")
        self.assertEqual([r["id"] for r in self.get("overview?"+weekly)["plans"]],[self.a])
        self.assertEqual(self.get("issues?mode=unreported&"+weekly)["total"],1)
        self.move("ready", day="2025-01-13",note="下周完成")
        self.assertEqual(self.get("overview?"+weekly)["plans"][0]["working_since"],"2025-01-06")

    def test_close_with_customer_evidence_then_import_lagging_and_reopening_versions(self):
        """现场凭据、关闭日和重开的客户依据均保留。 / Preserve field evidence until the customer explicitly reopens."""
        fields = self.get(f"issues/{self.a}/transition?to=closed")["fields"]
        self.assertEqual([field["key"] for field in fields], ["evidence"])
        self.change(self.a,"transition",to="closed",status=400)
        self.change(self.a,"transition",to="closed",day="2025-01-01",evidence="会议纪要",status=400)
        self.change(self.a,"transition",to="closed",day="2025-01-08",evidence="ZF 验收纪要 §3")
        detail = self.get(f"issues/{self.a}")
        first = detail["events"][0]
        self.assertEqual((detail["state"],detail["status"],first["day"],first["actor"],first["kind"]),
                         ("closed","offen","2025-01-08","现场甲","manual_closed"))
        self.assertEqual(first["payload"]["evidence"],"ZF 验收纪要 §3")
        self.assertEqual(self.get("issues?state=closed&q=1405")["total"],1)
        self.assertEqual(self.get("issues?q=1405")["total"],1)
        self.rows[0][8] = "Updated general note"
        for day in ("2025-01-07","2025-01-09"):
            self.rows[0][8] += " +"
            imported = self.import_version(day,self.rows)
            self.assertEqual(imported["summary"]["reopened"],0)
        self.rows[0][-1] = "erledigt"
        self.assertEqual(self.import_version("2025-01-10",self.rows)["summary"]["closed"],0)
        self.assertEqual(len(self.get(f"issues/{self.a}")["events"]),2)
        self.rows[0][-1] = "offen"
        self.rows[0][8] = "Customer reopened: please repeat the test."
        self.assertEqual(self.import_version("2025-01-11",self.rows)["summary"]["reopened"],1)
        self.assertEqual(self.get(f"issues/{self.a}")["state"],"rework")
        self.assertEqual(self.get("overview?week=2025-W02")["totals"]["closed"],1)
        pure = self.get("issues?state=zf_only")["items"][0]
        self.assertEqual(self.get(f"issues/{pure['id']}/transition")["allowed"],["closed"])

    def test_customer_versions_links_keep_ids_and_independent_closures(self):
        self.change(self.a,"relations",kind="detail",other=self.b,note="独立验证")
        self.change(self.b,"relations",kind="detail",other=self.a,status=400)
        self.rows[0][-1] = "erledigt"
        updated = self.import_version("2025-01-12", list(reversed(self.rows)))
        self.assertEqual(updated["summary"]["closed"],1)
        self.assertEqual(self.get(f"issues/{self.a}")["number"],"1405a")
        self.assertEqual(self.get(f"issues/{self.b}")["state"],"triage")
        self.assertEqual(self.get(f"issues/{self.b}")["relations"][0]["issue_id"],self.a)
        self.assertTrue(importer.import_book(self.conn,self.root,self.root/"ZF-2025-01-12.xlsx")["duplicate"])
        self.rows[0][-1] = "in Arbeit"
        self.rows[0][9] = "ZF"
        self.import_version("2025-01-15",self.rows)
        self.assertEqual(self.get(f"issues/{self.a}")["state"],"zf_only")
        self.rows[0][9] = "HAOSEN / ZF"
        self.rows[0][8] += "\n16.01.2025 JF: Verify coupling END-T3."
        self.import_version("2025-01-16",self.rows)
        older = self.import_version("2025-01-07",self.rows[:1])
        self.assertTrue(older["historical"])
        detail = self.get(f"issues/{self.a}")
        self.assertEqual(detail["state"],"rework")
        self.assertEqual(detail["events"][0]["payload"]["action_date"],"2025-01-16")
        self.assertEqual(len(detail["actions"]),3)
        self.assertEqual(self.get("issues?mode=asof&as_of=2025-01-14&state=closed&scope=all")["total"],2)
        _,old = print_data(self.conn,{"mode":"asof","as_of":"2025-01-08","q":"1405a"})
        self.assertNotIn("END-T3",str(old[0]["print_fields"]))
        _,new = print_data(self.conn,{"q":"1405a"})
        self.assertIn("END-T3",str(new[0]["print_fields"]))

    def test_plan_adjustments_legacy_owner_feedback_tasks_and_backup(self):
        raw = decode(self.conn.execute("SELECT local FROM issues WHERE id=?",(self.a,)).fetchone()[0])
        raw.update(owner="原表负责人", tracker="现场负责人")
        self.conn.execute("UPDATE issues SET local=? WHERE id=?",(dump(raw),self.a))
        self.assertEqual(self.get(f"issues/{self.a}")["owner"],"现场负责人")
        self.change(self.a,"plan",tracker="新负责人",plan="2025-W03",note="下一周停线")
        self.change(self.a,"profile",owner="甲/乙",people="2 PLC",work_time="5 h",order_no="PO-123")
        self.assertEqual(self.get(f"issues/{self.a}")["plan_history"][0]["owner"],"新负责人")
        self.assertEqual(self.get("issues?owner=乙")["total"],1)
        rev = self.get(f"issues/{self.a}")["revision"]
        reply = self.client.post(f"/api/issues/{self.a}/feedback", data={
            "actor":"质检", "revision":str(rev), "day":"2025-01-10", "note":"验收记录 END-42",
            "files":(BytesIO(b"evidence complete"),"Report.txt")})
        self.assertEqual(reply.status_code,200,reply.data)
        self.assertEqual(self.get(f"issues/{self.a}")["state_day"],"2025-01-02")
        res = self.client.post("/api/tasks",json={"kind":"cycle","title":"节拍复测","week":"2025-W02",
              "owner":"质检","issue_ids":[self.a],"details":{"target":28,"after":27.5,"conditions":"暖机"}})
        self.assertEqual(res.status_code,200,res.data)
        _,rows = print_data(self.conn,{"q":"1405a"})
        for value in ("甲/乙","验收记录 END-42","2025-W03"):
            self.assertIn(value,str(rows[0]["print_fields"]))
        archive = maintenance.backup(self.conn,self.root)
        copy = maintenance.restore(archive,self.root/"restored")
        with closing(connect(copy)) as restored:
            path = restored.execute("SELECT path FROM files LIMIT 1").fetchone()[0]
            self.assertEqual((copy/path).read_bytes(),b"evidence complete")
            self.assertEqual(restored.execute("PRAGMA integrity_check").fetchone()[0],"ok")

    def test_phase_report_cutoff_number_suffixes_and_overlapping_activity(self):
        """按历史截点计算周活动并集，保留 1350 的不同后缀。 / Count each eligible issue once at the requested snapshot."""
        self.rows[0][0] = self.rows[1][0] = 1350
        extra = [1351,"2025-01-03","Oil Filling 2","ZZ","Spare","","","Extra fixture","","HAOSEN","","offen"]
        self.import_version("2025-01-03", [*self.rows, extra])
        self.change(self.b,"transition",day="2025-01-05",to="working",owner="乙",executor="乙",note="上周开工")
        self.move("planned",plan="2025-W02",note="排进本周")
        self.move("ready",day="2025-01-07",note="整改完成")
        self.move("reported",day="2025-01-08",contact="客户会议")
        self.rows[0][-1] = "erledigt"
        self.import_version("2025-01-09", [*self.rows, extra])
        path = "report?week=2025-W02&as_of="
        def section(day):
            text = self.get(path + day)["text"]
            return text.split("分期统计（客户编号 ≤ 1350，含同号后缀）")[1].split("本周状态更新")[0]
        wed = section("2025-01-08")
        thu = section("2025-01-09")
        self.assertIn("一期（S1 + General）\n  问题清单总数 / 当前我方未关闭总数　3 / 1", wed)
        self.assertIn("二期（S2）\n  问题清单总数 / 当前我方未关闭总数　1 / 1", wed)
        self.assertEqual(wed.count("本周计划关闭　0 条"),2)  # 已上报、无排期的整改均排除。 / Reported and unscheduled work are excluded.
        self.assertEqual(wed.count("待客户确认关闭（累计完成待上报）　0 条"),2)
        self.assertIn("一期（S1 + General）\n  问题清单总数 / 当前我方未关闭总数　3 / 0", thu)
        self.assertEqual(thu.count("本周已关闭　1 条"),1)
        self.assertEqual(thu.count("本周计划关闭　1 条"),1)
        self.assertEqual(self.client.get("/api/"+path+"2025-01-13").status_code,400)

    def test_report_uses_each_dates_number_and_keeps_carryovers(self):
        """历史周末与本周分别按编号计数；事件、链接和存量共用范围。 / Scope each balance by its dated number."""
        self.rows[0][0] = 1350
        self.import_version("2025-01-03",self.rows)
        self.move("working",day="2025-01-03",note="跨周整改")
        # 第二项本周才进入 1350 范围；另加 1351 用于验证排除。 / Renumber into scope this week and add an out-of-scope item.
        self.rows[1][0] = 1350
        extra = [1351,"2025-01-06","General","JF","QA","","Low","Outside cutoff","","HAOSEN","","offen"]
        self.import_version("2025-01-06",[*self.rows,extra])
        high_id = self.get("issues?q=1351")["items"][0]["id"]
        self.change(high_id,"transition",to="working",note="超出编号范围")
        self.change(self.b,"transition",to="ready",note="等待上报")
        report = self.get("report?week=2025-W02&as_of=2025-01-06")
        text = report["text"]
        self.assertIn("我方未结 2 条，其中周前已在当前状态 1 条",text)
        self.assertIn("较上周末净增加 1 条",text)
        self.assertNotIn("本周新增问题梳理",text)
        self.assertIn("整改中 1 条，其中周前已在该状态 1 条",text)
        self.assertIn("完成待上报 1 条，其中周前已在该状态 0 条",text)
        self.assertNotIn("跨周整改，开工于 2025-01-03",text)
        self.assertNotIn("Outside cutoff",text)
        self.assertNotIn("#1351",text)
        self.assertEqual(report["issue_refs"],{"1350b":self.b})
        self.assertEqual(self.get("overview?week=2025-W02")["totals"]["ours"],3)

    def phase_numbers(self, week, day, phase):
        groups = self.get(f"report?week={week}&as_of={day}")["phases"]
        return {m["label"]:[r["number"] for r in m["issues"]] for m in groups[phase]["metrics"]}

    def test_working_forecast_can_move_across_iso_year_or_be_withdrawn_in_place(self):
        """跨年改期和撤销可按旧截止日回看。 / Move a forecast across ISO years and replay earlier cutoffs."""
        self.rows[0][0] = self.rows[1][0] = 1350
        self.import_version("2025-01-03",self.rows)
        self.move("working",day="2025-12-19",plan="2025-12-23",note="开工")
        self.change(self.b,"transition",day="2025-12-19",to="ready",note="上周完成")
        self.change(self.b,"transition",day="2025-12-22",to="ready",reference="复测报告")
        week = "2025-W52"
        ready = "待客户确认关闭（累计完成待上报）"
        def numbers(day, phase=0):
            return self.phase_numbers(week,day,phase)
        self.assertEqual(numbers("2025-12-22")["本周计划关闭"],["1350a"])
        self.assertEqual(numbers("2025-12-22",1)[ready],["1350b"])
        self.assertEqual(numbers("2025-12-22",1)["本周计划关闭"],[])
        initial = self.get(f"issues/{self.a}")
        self.move("working",day="2025-12-23",plan="2026-W01")
        self.assertEqual(self.get(f"issues/{self.a}/transition")["plan"],"2026-W01")
        self.move("working",day="2025-12-23",note="工装就绪")
        self.move("working",day="2025-12-23",plan="2026-W01",status=400)
        self.move("working",day="2025-12-23",plan="2026-W02",revision=initial["revision"],status=409)
        self.move("working",day="2025-12-24",plan="")
        after = self.get(f"issues/{self.a}")
        self.assertEqual(after["state_day"],"2025-12-19")
        self.assertEqual(after["events"],initial["events"])
        self.assertEqual([p["plan"] for p in after["plan_history"]],["","2026-W01","2025-12-23"])
        self.assertEqual(numbers("2025-12-23")["下周计划解决"],["1350a"])
        self.assertEqual(numbers("2025-12-23")["本周计划关闭"],[])
        self.assertEqual(numbers("2025-12-24")["下周计划解决"],[])
        self.move("ready",day="2025-12-24",note="现场完成")
        self.assertEqual(numbers("2025-12-24")["本周计划关闭"],["1350a"])
        self.move("reported",day="2025-12-25",note="已上报")
        self.assertEqual(numbers("2025-12-25")["本周计划关闭"],[])
        self.assertEqual(numbers("2025-12-25")[ready],[])

    def test_phase_closure_reopening_and_genuine_new_customer_ids(self):
        """逐条核验转责、重开、改号与新增。 / Audit transfers, reopenings, renumbering and genuine additions."""
        self.rows[0][0] = 1350
        self.import_version("2025-01-03",self.rows)
        self.move("planned",day="2025-01-03",plan="2025-W02",note="本周解决")
        self.rows[0][9] = "ZF"
        self.rows[1][0] = 1350
        extra = [1349,"2025-01-06","General","JF","QA","","Low","Additional item","","HAOSEN","","offen"]
        above = [1351,"2025-01-06","General","AL","QA","","Low","Outside","","HAOSEN","","offen"]
        rows = [*self.rows,extra,above]
        self.import_version("2025-01-06",rows)
        def numbers(day, phase=0):
            return self.phase_numbers("2025-W02",day,phase)
        self.assertEqual(numbers("2025-01-06")["本周新增问题梳理"],["1349"])
        self.assertNotIn("本周新增问题梳理",numbers("2025-01-06",1))
        self.assertEqual(numbers("2025-01-06")["本周已关闭"],["1350a"])
        self.rows[0][-1] = "erledigt"
        self.import_version("2025-01-07",rows)
        self.assertEqual(numbers("2025-01-07")["本周计划关闭"],["1350a"])
        self.assertEqual(numbers("2025-01-07")["本周已关闭"],["1350a"])
        self.rows[0][9], self.rows[0][-1] = "HAOSEN","offen"
        self.import_version("2025-01-08",rows)
        self.move("working",day="2025-01-08",note="重开后尚未排期")
        self.assertEqual(numbers("2025-01-08")["本周已关闭"],[])
        self.assertEqual(numbers("2025-01-08")["本周计划关闭"],[])
        self.assertEqual(numbers("2025-01-07")["本周已关闭"],["1350a"])
        self.move("working",day="2025-01-08",plan="2025-W02")
        self.assertEqual(numbers("2025-01-08")["本周计划关闭"],["1350a"])

    def test_edit_can_commit_during_excel_parse(self):
        """第二个连接在读取 Excel 时保存，导入匹配须看到其新状态。 / Match against a concurrent edit made during workbook parsing."""
        original_read = importer.read_book
        def edit_then_read(path,line):
            with closing(connect(self.root)) as other:
                other.execute("PRAGMA busy_timeout=0")
                with writing(other):
                    revision=other.execute("SELECT revision FROM issues WHERE id=?",(self.a,)).fetchone()[0]
                    workflow.transition(other,self.a,dict(to="ready",day="2025-01-06",note="现场完成",revision=revision))
            return original_read(path,line)
        self.rows[0][8] += "\n07.01.2025: Additional adjustment."
        with patch.object(importer,"read_book",side_effect=edit_then_read):
            result = self.import_version("2025-01-08",self.rows)
        self.assertEqual(result["summary"]["rework"],1)
        self.assertEqual(self.get(f"issues/{self.a}")["state"],"rework")

    def test_customer_author_sort_order_and_unified_agv(self):
        """AGV 汇总同名工位，保留两个机器号。 / Group AGV by station while preserving both equipment IDs."""
        self.rows[0][2:4] = ["24821220","Gleser, Tobias (ZF SBR)"]
        self.rows[1][2:4] = ["24821221","Feber, Andreas (ZF SBR)"]
        self.rows[0][0], self.rows[1][0] = 9, 100
        self.rows[0][7], self.rows[1][7] = "AGV first phase scanner", "AGV second phase relay"
        self.import_version("2025-01-03", self.rows)
        base = "issues?author=Tobias+Gleser&author=Andreas+Feber&area=AGV"
        def numbers(query):
            return [r["number"] for r in self.get(query)["items"]]
        self.assertEqual(numbers(base+"&sort=number_asc"), ["9","100"])
        self.assertEqual(numbers(base+"&sort=number_desc"), ["100","9"])
        self.assertEqual(numbers(base+"&phase=S2&sort=number_asc"), ["9","100"])
        self.assertEqual(numbers(base+"&station=AGV+二期&sort=number_asc"), ["9","100"])
        self.assertEqual(numbers(base+"&machine=24821221"), ["100"])
        result = self.get(base)
        self.assertEqual([(r["station"], r["total"]) for r in result["stations"]], [("AGV",2)])
        self.assertTrue(all(r["station"] == "AGV" and "phase" not in r for r in result["items"]))
        self.assertEqual(numbers(base.replace("area=AGV","area=S1")), ["9"])
        self.assertEqual(numbers(base.replace("area=AGV","area=S2")), ["100"])
        self.assertNotIn("AGV", self.get("config")["filters"]["area"])
        self.assertNotIn("phases", self.get("overview"))
        self.assertNotIn("phase", self.get("config")["filters"])
        self.assertEqual(self.get("issues?author=Gleser%2C+Tobias+%28ZF+SBR%29")["total"], 1)
        self.assertEqual(self.get("issues?sort=number_desc&q=1405")["items"][0]["number"], "1405b")
        self.assertEqual(self.get("issues?sort=number_asc&q=1405")["items"][0]["number"], "1405a")
        self.assertEqual(self.client.get("/api/issues/export.xlsx?orientation=invalid").status_code,400)
        self.assertEqual(self.client.get("/api/issues/export.pdf?layout=invalid").status_code,400)

    def test_upgrade_preserves_evidence_and_excludes_customer_from_internal_assignments(self):
        """升级可以重复执行，工位快照与现场时间线不变。 / Repeated upgrades preserve source evidence and the timeline."""
        from opl.store import initialize
        from opl.people import internal_owner
        raw = decode(self.conn.execute("SELECT customer FROM issues WHERE id=?",(self.a,)).fetchone()[0])
        raw.update(machine="24821221",station="24821221",area="S1")
        self.conn.execute("UPDATE issues SET customer=?,local=? WHERE id=?",
                          (dump(raw),dump({"owner":"Tobias/张兆敏"}),self.a))
        self.conn.execute("PRAGMA user_version=1")
        evidence = self.conn.execute("SELECT fields FROM source_rows WHERE issue_id=?",(self.a,)).fetchone()[0]
        events = self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        initialize(self.conn)
        once = self.get(f"issues/{self.a}")
        initialize(self.conn)
        twice = self.get(f"issues/{self.a}")
        self.assertEqual((twice["owner"],twice["station"],twice["machine"],twice["revision"]),
                         ("张兆敏","AGV","24821221",once["revision"]))
        self.assertEqual(internal_owner("Tobias Gleser (ZF SBR) / 甲"),"甲")
        self.assertEqual(self.conn.execute("SELECT fields FROM source_rows WHERE issue_id=?",(self.a,)).fetchone()[0],evidence)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0],events)
        self.change(self.a,"transition",to="ready",owner="Tobias",note="现场",status=400)
        self.assertNotIn("Tobias",self.get("config")["filters"]["owner"])

    def test_separate_print_cells_and_linked_orders(self):
        """纸面、清单均使用可追溯的关联编号。 / Check printed cells and grid links, including filtered-out targets."""
        closed = self.conn.execute("SELECT id FROM issues WHERE base='18'").fetchone()[0]
        self.change(self.a,"relations",kind="detail",other=self.b,note="明细")
        self.change(self.b,"relations",kind="detail",other=closed,note="下级")
        self.change(self.a,"relations",kind="duplicate",other=closed,note="同一现象")
        self.change(self.a,"profile",owner="测试组",order_no="YT-001\nYT-002")
        self.move("planned",plan="2025-W02",note="现场校准")

        item = self.get("issues?q=1405a")["items"][0]
        self.assertEqual({(r["number"],r["kind"],r["direction"]) for r in item["related"]},
                         {("1405b","detail","out"),("18","duplicate","out"),("18","detail","descendant")})
        self.assertEqual(next(r for r in item["related"] if r["number"]=="1405b")["id"],self.b)
        _, rows = print_data(self.conn,{"q":"1405a"})
        for key in ("field_print","print_fields"):
            cells=rows[0][key]
            self.assertIn("核对 T1 信号",cells[2] if key=="field_print" else cells[3])
            self.assertNotIn("现场校准",cells[2] if key=="field_print" else cells[3])
            self.assertIn("现场校准",cells[-2])
            for value in ("已列入计划","李工","2025-W02","YT-001\nYT-002","#1405b","#18"):
                self.assertIn(value,cells[-1])
        old = self.get("issues?mode=asof&as_of=2025-01-03&q=1405a")["items"][0]
        self.assertEqual(old["related"],[])
        _, before = print_data(self.conn,{"mode":"asof","as_of":"2025-01-03","q":"1405a"})
        self.assertNotIn("投产单",before[0]["field_print"][-1])
        self.assertNotIn("#1405b",before[0]["field_print"][-1])

    def test_preview_commit_haosen_and_invalid_files(self):
        path = self.root / "内部补充.xlsx"
        supplement = self.rows[0].copy()
        supplement[0] = 900
        workbook(path, [supplement + ["甲/乙","电气 2 人","现场见图"]], "End of Line ", HEADERS+("负责人","整改人数","备注"))
        with path.open("rb") as f:
            res = self.client.post("/api/imports/preview",data={"files":(f,path.name)})
        self.assertEqual(res.status_code,200,res.data)
        preview = res.json["items"][0]
        self.assertEqual((preview["kind"],preview["summary"]["matched"]),("haosen",1))
        res = self.client.post("/api/imports/commit", json={"token":preview["token"]})
        self.assertEqual(res.status_code,200,res.data)
        self.assertEqual(self.get(f"issues/{self.a}")["people"],"电气 2 人")
        response = self.client.post("/api/imports/preview", data={"files":(BytesIO(b"invalid"),"bad.xlsx")})
        self.assertEqual(response.status_code,400,response.data)
        self.assertEqual(self.get("issues")["total"],2)


if __name__ == "__main__":
    unittest.main()
