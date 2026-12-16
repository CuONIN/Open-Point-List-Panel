"""以柏林业务日还原问题状态，提供筛选、统计、详情和周报。 / Rebuild dated issue views for filters, statistics, details and weekly reports."""

# datetime 计算 ISO 周；collections 聚合工位优先级，SQLite 提供事件时间线。 / datetime computes ISO weeks; collections groups priority counts over SQLite events.
from collections import Counter, defaultdict
from datetime import date, timedelta
from difflib import SequenceMatcher
import re

from .excel import classify_responsible, split_actions
from .lines import EOL
from .people import CUSTOMER_NAMES, customer_author, internal_owner
from .stations import short_agv_machine, station_label
from .store import decode, iso_day, need_issue, number_map, today, week_bounds, week_of
from .workflow import (ARCHIVE, FOLLOWABLE, SCHEDULABLE, STATES, allowed, current_context,
                       effective_plans, issue_owner, state_label)


EOL_REPORT_MAX_NUMBER = 1350

# 对账清单与导出共用名称。 / The dashboard, worklist and print captions use the same groups.
BALANCE_MODES = {
    "balance_new": "本周新增且我方未结", "balance_return": "重开或转回后仍未结",
    "balance_out": "我方实际消减", "balance_closed": "上周我方未结转客户关闭",
    "balance_zf": "上周我方未结转纯 ZF", "balance_zf_closed": "上周纯 ZF 转客户关闭",
    "balance_other_closed": "其他客户关闭", "balance_changed": "我方未结增减明细",
}


def owner_names(value):
    return [s.strip() for s in re.split(r"[/、,，;；\n]+",value or "") if s.strip()]


def event_view(row):
    e=dict(row)
    e["payload"]=decode(e["payload"],{})
    return e


def latest_feedback(conn, cutoff, only=None):
    """统一读取现场反馈和原状态跟进，供清单和打印使用。 / Share the latest dated field note between the grid and printouts."""
    predicate = " AND issue_id=?" if only else ""
    params = (cutoff, only) if only else (cutoff,)
    notes = ("SELECT issue_id,day,note,source,recorded,id FROM feedback WHERE note<>'' AND day<=?" + predicate +
             " UNION ALL SELECT issue_id,day,json_extract(payload,'$.note'),'state_progress',recorded,id FROM audit "
             "WHERE kind='state_progress' AND day<=?" + predicate)
    sql = f"""SELECT * FROM (SELECT *,ROW_NUMBER() OVER
              (PARTITION BY issue_id ORDER BY day DESC,recorded DESC,id DESC,source) AS pos FROM ({notes})) WHERE pos=1"""
    return {r["issue_id"]:r for r in conn.execute(sql, params + params)}


def rows_at(conn, cutoff=None, only=None, *, source=False, activity=True):
    """按业务日还原事件、计划和客户字段。汇总可跳过清单的行动摘要。
    Rebuild the dated issue snapshot. Aggregates can omit the worklist's latest feedback and action.
    """
    cutoff=cutoff or today()
    historical=cutoff < today()
    numbers=number_map(conn, only)
    predicate=" AND issue_id=?" if only else ""
    params=(cutoff,only) if only else (cutoff,)
    events={r["issue_id"]:r for r in conn.execute(
        "SELECT * FROM events WHERE id IN (SELECT MAX(id) FROM events WHERE day<=?"+
        predicate+" GROUP BY issue_id)",params)}
    plans=effective_plans(conn, cutoff, only)
    responses=latest_feedback(conn, cutoff, only) if activity else {}
    undo=defaultdict(list)
    if historical:
        for r in conn.execute("SELECT * FROM audit WHERE day>?"+predicate+" ORDER BY day DESC,id DESC",params):
            if r["kind"] in ("customer_diff","profile","supplement","owner_change","order_change","outdated_translation","translation"):
                undo[r["issue_id"]].append((r["kind"],decode(r["payload"])))
    action_heads={}
    if activity and not historical:
        for a in conn.execute("""SELECT issue_id,zh,original,day,date_raw FROM (
                  SELECT issue_id,zh,original,day,date_raw,ROW_NUMBER() OVER
                  (PARTITION BY issue_id ORDER BY day DESC,position,id) AS rank
                  FROM actions WHERE active=1 AND day<=?""" + predicate + ") WHERE rank=1", params):
            action_heads[a["issue_id"]]=a
    rows=[]
    for i in conn.execute("SELECT * FROM issues"+(" WHERE id=?" if only else ""),(only,) if only else ()):
        uid=i["id"]
        e=events.get(uid)
        if not e:
            continue
        customer,local=decode(i["customer"]),decode(i["local"])
        for kind,payload in undo[uid]:
            if kind=="customer_diff":
                for k,change in payload["changes"].items():
                    customer[k]=change["old"]
            elif kind=="profile":
                local=payload["old"]
            elif kind=="order_change":
                local["order_no"]=payload["old"]
            elif kind=="supplement":
                for k in payload["added"]:
                    local.pop(k,None)
            elif kind=="outdated_translation":
                local.update(zh=payload.get("zh",""),en=payload.get("en",""))
            elif kind=="translation" and payload.get("kind")=="problem":
                local.pop("zh",None)
                local.pop("en",None)
            elif kind=="owner_change":
                for k in ("owner","tracker","manual_fields"):
                    local.pop(k,None)
                local.update(payload["old"])
        plan,fb=plans.get(uid),responses.get(uid)
        latest_action=action_heads.get(uid)
        if activity and historical:
            # 历史周报只纳入截止日以前的行动。 / A later action must not appear in a historical weekly report.
            parts=split_actions(customer.get("action",""))
            head=max((x for x in parts if x["date"]<=cutoff),key=lambda x:x["date"],default=None)
            latest_action=dict(head,day=head["date"]) if head else None
        summary=fb["note"] if fb else ""
        summary_day=fb["day"] if fb else ""
        if latest_action and (not summary or latest_action["day"] and latest_action["day"]>summary_day):
            summary=latest_action["zh"] or latest_action["original"]
            summary_day=latest_action["day"] or latest_action["date_raw"]
        base=customer["no"]
        row={k:customer.get(k,"") for k in (
            "station","machine","avo","area","priority","priority_raw","department","category","responsible",
            "resp_class","problem","due","author","date","station_review","station_raw","status","changed_on")}
        row.update({k:local.get(k,"") for k in ("people","work_time","order_no","hint","note","en","plan_candidate")})
        row["author_raw"] = row["author"]
        row["author"] = customer_author(row["author"])
        row["machine"] = short_agv_machine(row["station_raw"]) or row["machine"]
        row["station"] = station_label(row["station"], row["machine"])
        # 旧库保留原始 AGV 区域；查询时按设备分期，同样适用于历史周报。
        # Classify legacy AGV snapshots at read time, including historical reports.
        if row["station"] == "AGV" or row["area"] == "AGV" or row["machine"] in ("1220", "1221"):
            row["station"] = "AGV"
            row["area"] = "S2" if str(row["machine"]).endswith("1221") else "S1"
        row["station_names"] = customer.get("station_names") or [row["station"]]
        row["variant"] = customer.get("variant","")
        row["station_cell"] = customer.get("station_cell",row["station_raw"])
        row["owner"] = issue_owner(local)
        if historical and "owner" not in local.get("manual_fields", ()):
            legacy_tracker = decode(e["payload"],{}).get("tracker")
            if legacy_tracker:
                row["owner"] = internal_owner(legacy_tracker)
        if source:
            row["source_action"] = customer.get("action", "")
            row["changed_by"] = customer.get("changed_by", "")
        row.update(id=uid,number=numbers.get((uid,base),base),base=base,
                   state=e["to_state"],state_label=state_label(e["to_state"],e["kind"]),state_day=e["day"],
                   state_kind=e["kind"],zh=local.get("zh") or customer.get("embedded_zh",""),
                   plan=plan["plan"] if plan else "",plan_note=plan["note"] if plan else "",
                   plan_owner=internal_owner(plan["tracker"]) if plan else "",latest=summary,latest_day=summary_day,
                   revision=i["revision"],created_day=i["created_day"], aliases=[])
        rows.append(row)
    by_id={r["id"]:r for r in rows}
    for (uid,base),display in numbers.items():
        if uid in by_id:
            by_id[uid]["aliases"].extend((base,display))
    return rows


def group_by(rows,key):
    groups=defaultdict(Counter)
    fixed = {"area":("S1","S2","General")}
    for name in fixed.get(key, ()):
        groups[name]
    for row in rows:
        names = row["station_names"] if key == "station" else [row.get(key)]
        for name in names:
            counts=groups[name or "待核"]
            counts["total"]+=1
            counts[row["priority"]]+=1
    result=[{key:k,**{p:c[p] for p in ("total","High","Medium","Low","待核")}} for k,c in groups.items()]
    if key not in fixed:
        result.sort(key=lambda r:(-r["total"],r[key]))
    return result


def week_context(params):
    week=params.get("week") or week_of(today())
    start,end=week_bounds(week)
    cutoff=min(end,today())
    if params.get("as_of"):
        cutoff=min(iso_day(params["as_of"]),today())
    return week,start,end,cutoff


def latest_changes(rows, start, end):
    """按统计截止日的最后一次状态变更归类。 / Use the effective latest transition, not every event in the week."""
    return [row for row in rows if row["state_kind"] != "baseline" and start <= row["state_day"] <= end]


def our_open(row):
    """统一我方待办、清单及周报的责任范围。 / Use one ownership rule for open balances, filters and reports."""
    return row["state"] not in ARCHIVE and row["resp_class"] != "zf"


def weekly_balance(previous, rows, start, cutoff):
    """按稳定问题 ID 比较两期未结集合，同周多次移交只影响一次余额。
    Compare endpoint membership by stable ID, regardless of transfers or renumbering within the week.
    """
    before = {r["id"] for r in previous if our_open(r)}
    after = {r["id"] for r in rows if our_open(r)}
    known = {r["id"] for r in previous}
    prior_zf = {r["id"] for r in previous if r["state"] != "closed" and not our_open(r)}
    added, removed = after - before, before - after
    # 关闭分解与上方可点击的「客户已关闭」共用期末状态。 / Reconcile the latest-closure tile, not raw event counts.
    closed = {r["id"] for r in latest_changes(rows, start, cutoff) if r["state"] == "closed"}
    return {
        "balance_new": added - known, "balance_return": added & known,
        "balance_out": removed, "balance_closed": closed & before,
        "balance_zf": removed - closed, "balance_zf_closed": closed & prior_zf,
        "balance_other_closed": closed - before - prior_zf, "balance_changed": added | removed,
    }


def opening_day(conn, start):
    """无上周快照时不把建账存量算作新增。 / A baseline is not an influx of new issues."""
    prior = (date.fromisoformat(start) - timedelta(days=1)).isoformat()
    first = conn.execute("SELECT MIN(version) FROM batches WHERE applied=1 AND kind='zf'").fetchone()[0]
    return first, prior if first and first <= prior and start <= today() else None


def carried_issues(rows, start, cutoff):
    """找出上周末已在当前状态的未结项。 / Select open issues continuously in their current state since before Monday."""
    return [row for row in rows if row["state_day"] < start <= cutoff and our_open(row)]


def scheduled(row,week):
    plan=row["plan"]
    return bool(plan) and (plan==week if "-W" in plan else week_of(plan)==week)


def weekly_work(rows, week, start, end):
    """本周排期与仍在整改的项按问题取并集。 / Union scheduled issues with all ongoing work at the cutoff."""
    result = []
    for row in rows:
        scheduled_here = scheduled(row, week)
        working = row["state"] == "working" and start <= end
        if scheduled_here or working:
            result.append({**row, "is_week_plan": scheduled_here,
                           "working_since": row["state_day"] if working else "",
                           "carried_work": working and row["state_day"] < start})
    return result


def unreported(conn,cutoff):
    sent,cycle={},{}
    for r in conn.execute("""SELECT issue_id,to_state,id FROM events WHERE day<=?
                          AND to_state IN ('planned','rework','reported','triage') ORDER BY id""",(cutoff,)):
        (sent if r["to_state"]=="reported" else cycle)[r["issue_id"]]=r["id"]
    return {uid for uid,seq in sent.items() if seq>cycle.get(uid,0)}


MULTI_FIELDS = ("station", "machine", "avo", "area", "author", "department", "category", "priority",
               "responsible", "owner", "zf", "state")
BLANK = "__blank__"
NO_SELECTION = "__none__"
ZF_GROUPS = {"pure": {"zf"}, "joint": {"joint"}, "any": {"zf", "joint"}, "none": {"haosen"}, BLANK: {"unknown", ""}}


def selected(params, key):
    if hasattr(params, "getlist"):
        values = params.getlist(key)
    else:
        values = params.get(key, [])
        if not isinstance(values, (list, tuple, set)):
            values = [values]
    return tuple(dict.fromkeys(str(v).strip() for v in values if v is not None and str(v).strip()))


def scope_for(params):
    """显式范围优先，旧书签按所选归档条件展开。 / Respect an explicit scope and expand legacy archive bookmarks."""
    if params.get("scope"):
        return params["scope"]
    archives = (set(selected(params, "state")).intersection(ARCHIVE)
                or set(selected(params, "zf")).intersection({"pure", "any"})
                or any(classify_responsible(v) == "zf" for v in selected(params, "responsible")))
    return "all" if archives or params.get("mode") == "occurred" or params.get("mode") in BALANCE_MODES else "ours"


def add_related_numbers(conn, rows, numbers, cutoff):
    """附上同一统计日的关联编号，包括筛选范围外的问题。 / Include dated links even when their targets are filtered out."""
    if not rows:
        return
    edges = set(map(tuple, conn.execute("SELECT a,b,kind FROM relations")))
    if cutoff < today():
        # 倒放后续变更。每次变更会在两端各记一笔，只需读取一端。 / Undo each later link change once.
        for log in conn.execute("SELECT issue_id,payload FROM audit WHERE kind='relation' AND day>? ORDER BY day DESC,id DESC", (cutoff,)):
            change = decode(log["payload"])
            record = change.get("removed", change)
            if log["issue_id"] != record["a"]:
                continue
            edge = (record["a"], record["b"], record["kind"])
            if "removed" in change:
                edges.add(edge)
            else:
                edges.discard(edge)
    neighbors, children = defaultdict(list), defaultdict(list)
    for a,b,kind in sorted(edges):
        if a not in numbers or b not in numbers:
            continue
        neighbors[a].append(dict(id=b, number=numbers[b], kind=kind, direction="out"))
        neighbors[b].append(dict(id=a, number=numbers[a], kind=kind, direction="in"))
        if kind == "detail":
            children[a].append(b)
    for row in rows:
        uid = row["id"]
        refs = list(neighbors[uid])
        pending = list(children[uid])
        seen = {uid, *pending}
        while pending:
            for other in children[pending.pop()]:
                if other not in seen:
                    seen.add(other)
                    pending.append(other)
                    refs.append(dict(id=other, number=numbers[other], kind="detail", direction="descendant"))
        row["related"] = refs


def number_key(row):
    """按主编号和后缀槽排序。 / Sort by customer number and assigned suffix slot."""
    suffix = row["number"][len(row["base"]):]
    return (int(row["base"]) if row["base"].isdigit() else -1, len(suffix), suffix, row["id"])


def filtered_issues(conn, params, *, source=False):
    """同维度取并集，维度间取交集，最后统一排序。 / Union values within each dimension, intersect dimensions, then sort."""
    week, start, end, week_end = week_context(params)
    mode = params.get("mode") or "current"
    cutoff = week_end if mode != "current" or params.get("as_of") else today()
    if mode in BALANCE_MODES:
        cutoff = min(end, cutoff)
    rows = rows_at(conn, cutoff, source=source)
    numbers = {row["id"]: row["number"] for row in rows}
    if mode in BALANCE_MODES:
        # 先比较完整快照，再筛工位、负责人等。 / Apply user filters only after comparing both full snapshots.
        _, prior = opening_day(conn, start)
        if not prior or cutoff < start:
            return [], cutoff
        group = weekly_balance(rows_at(conn, prior, activity=False), rows, start, cutoff)[mode]
        rows = [r for r in rows if r["id"] in group]
    states = selected(params, "state")
    scope = scope_for(params)
    if scope == "ours":
        rows = [r for r in rows if our_open(r)]
    elif scope == "customer":
        rows = [r for r in rows if r["state"] != "closed"]
    if mode == "occurred":
        sql = "SELECT DISTINCT issue_id FROM events WHERE kind<>'baseline' AND day BETWEEN ? AND ?"
        values = [start, min(end, cutoff)]
        if states:
            sql += " AND to_state IN (" + ",".join("?" for _ in states) + ")"
            values.extend(states)
        if params.get("event_kind"):
            sql += " AND kind=?"
            values.append(params["event_kind"])
        occurred = {r[0] for r in conn.execute(sql, values)}
        rows = [r for r in rows if r["id"] in occurred]
    elif states:
        rows = [r for r in rows if r["state"] in states]
    if mode == "latest":
        rows = latest_changes(rows, start, min(end, cutoff))
    if mode == "carried":
        rows = carried_issues(rows, start, cutoff)
    if mode in ("planned", "unreported"):
        rows = weekly_work(rows, week, start, min(end, cutoff))
        if mode == "unreported":
            sent = unreported(conn, cutoff)
            rows = [r for r in rows if r["id"] not in sent and r["state"] not in ARCHIVE]
    for key in MULTI_FIELDS:
        if key == "state":
            continue
        choices = selected(params, key)
        if key == "owner":
            choices += selected(params, "tracker")  # Bookmarks saved by the first release.
        if not choices:
            continue
        if choices == (NO_SELECTION,):
            rows = []
            break
        values = {v.casefold() for v in choices}
        if key == "station":
            values = {station_label(v).casefold() for v in values}
        if key == "author":
            values = {customer_author(v).casefold() for v in values}
        if key != "zf" and BLANK in values:
            values.add("")
        if key == "owner":
            rows = [r for r in rows if any(v.casefold() in values for v in [r["owner"], *owner_names(r["owner"])])]
        elif key == "station":
            rows = [r for r in rows if any(v.casefold() in values for v in r["station_names"])]
        elif key == "author":
            rows = [r for r in rows if any(v.casefold() in values for v in author_choices(r["author"]))]
        elif key == "area" and "agv" in values:
            # 旧书签兼容原 AGV 设备集合。 / Preserve pre-split area bookmarks.
            rows = [r for r in rows if r["station"] == "AGV" or r["area"].casefold() in values]
        elif key == "zf":
            accepted = set().union(*(ZF_GROUPS.get(v, set()) for v in values))
            rows = [r for r in rows if r["resp_class"] in accepted]
        else:
            rows = [r for r in rows if str(r.get(key) or "").casefold() in values]
    q = (params.get("q") or "").strip().casefold()
    if q:
        # 多号搜索取精确别名的并集，保留单个机器号及普通文本搜索。 / Union exact issue aliases; retain single machine and text searches.
        tokens = [s.strip().removeprefix("#") for s in re.split("[,，]", q) if s.strip()]
        is_number_list = tokens and all(re.fullmatch(r"[0-9]+[a-z]*", token) for token in tokens)
        if is_number_list and (len(tokens) > 1 or not tokens[0].startswith("2482") or q.startswith("#")):
            wanted = set(tokens)
            rows = [r for r in rows if not wanted.isdisjoint(r["aliases"])]
        else:
            keys = ("number", "station", "station_raw", "machine", "avo", "zh", "en", "problem",
                    "latest", "note", "owner", "author", "author_raw", "order_no")
            rows = [r for r in rows if q in " ".join(str(r[k] or "") for k in keys).casefold()]
    # 按数字及后缀分配顺序排序（z 后为 aa）。 / Sort by numeric ID and its stable suffix slot.
    order = params.get("sort") or "number_desc"
    if order not in ("number_asc","number_desc"):
        raise ValueError("编号排序须选择升序或降序。")
    rows.sort(key=number_key, reverse=order == "number_desc")
    add_related_numbers(conn, rows, numbers, cutoff)
    return rows, cutoff


def subsequent_progress(conn, rows, cutoff):
    """按问题关联截至日以后的最新状态，保留历史快照。 / Attach the latest later event to each matching historical issue."""
    if cutoff >= today() or not rows:
        return []
    by_id = {r["id"]: r for r in rows}
    events = conn.execute("""SELECT issue_id, to_state, day, note FROM events WHERE id IN
                          (SELECT MAX(id) FROM events WHERE day>? AND day<=? GROUP BY issue_id)
                          ORDER BY day DESC,id DESC""", (cutoff, today()))
    changes = []
    for event in events:
        row = by_id.get(event["issue_id"])
        if row:
            latest = dict(event)
            row["subsequent"] = latest
            changes.append({**latest, "number": row["number"], "then_state": row["state"]})
    return changes


def issue_list(conn, params, line=EOL):
    rows, cutoff = filtered_issues(conn, params)
    limit=min(max(int(params.get("limit") or 40),1),300)
    total=len(rows)
    pages=max(1,(total+limit-1)//limit)
    page=min(max(int(params.get("page") or 1),1),pages)
    items = rows[(page-1)*limit:page*limit]
    subsequent_progress(conn, items, cutoff)
    return dict(items=items,total=total,page=page,pages=pages,
                stations=group_by(rows,"station"),areas=group_by(rows,"area") if line.phased else [],as_of=cutoff)


def author_choices(value):
    """部门组合保留原名，也可以按其中的客户姓名筛选。 / Preserve compound teams and expose known customer members."""
    return [value, *(part for part in value.split("/") if part != value and part in CUSTOMER_NAMES.values())]


def options(conn, line=EOL):
    """按实际字段值建筛选菜单，区分空值、全选与没有勾选。 / Preserve blank values as selectable options."""
    keys = ("station","machine","avo","area","author","department","category","responsible","owner","priority")
    if not line.phased:
        keys = [k for k in keys if k not in ("area", "machine", "avo", "department", "category")]
    choices = {key: set() for key in keys}
    zf_choices = {"none", "pure", "joint"}
    for row in rows_at(conn, activity=False):
        for key in keys:
            values = owner_names(row[key]) if key == "owner" else [row[key]]
            if key == "station":
                values = row["station_names"]
            elif key == "author":
                values = author_choices(row["author"])
            choices[key].update(value or BLANK for value in (values or [BLANK]))
        if row["resp_class"] not in ("zf", "haosen", "joint"):
            zf_choices.add(BLANK)
    choices["zf"] = zf_choices
    return {key: sorted(values) for key, values in choices.items()}


def weekly_data(conn, params, line, *, for_report=False, show_subsequent=False):
    """汇总与明细取自同一快照；两周的余额各按当时编号判断范围。
    Build totals and detail links from one snapshot. Apply the number limit at each balance's own cutoff.
    """
    def snapshot(day):
        rows = rows_at(conn, day, activity=not for_report)
        if for_report and line == EOL:
            return [r for r in rows if r["base"].isdigit() and int(r["base"]) <= EOL_REPORT_MAX_NUMBER]
        return rows

    week,start,end,cutoff=week_context(params)
    rows=snapshot(cutoff)
    items={r["id"]:r for r in rows}
    active=[r for r in rows if our_open(r)]
    first, prior = opening_day(conn, start)
    prior_total = balance = None
    if prior and start <= cutoff:
        previous = snapshot(prior) if for_report else rows_at(conn, prior, activity=False)
        prior_total = sum(our_open(r) for r in previous)
        if not for_report:
            groups = weekly_balance(previous, rows, start, cutoff)
            balance = dict(prior=prior, opening=prior_total, **{k:len(v) for k,v in groups.items()})
    current_events=[]
    per_state=defaultdict(set)
    per_reason=defaultdict(set)
    for e in conn.execute("""SELECT * FROM events WHERE kind<>'baseline' AND day BETWEEN ? AND ?
                          ORDER BY day DESC,id DESC""",(start,min(end,cutoff))):
        item=items.get(e["issue_id"])
        if not item:
            continue
        current_events.append({**event_view(e),"number":item["number"],"station":item["station"],"owner":item["owner"]})
        per_state[e["to_state"]].add(e["issue_id"])
        per_reason[e["kind"]].add(e["issue_id"])
    latest_counts = Counter(row["state"] for row in latest_changes(rows, start, min(end, cutoff)))
    plans = weekly_work(rows, week, start, min(end, cutoff))
    plans.sort(key=lambda r: (r["plan"] if r["is_week_plan"] else r["working_since"], r["number"]))
    # 从同一截止日快照统计，与可点击的清单共用口径。 / Use the same cutoff and scope as the linked issue list.
    backlog = Counter(r["state"] for r in active)
    carried = Counter(r["state"] for r in carried_issues(active, start, cutoff))
    subsequent = subsequent_progress(conn, rows, cutoff) if show_subsequent else []
    return dict(week=week,start=start,end=end,as_of=cutoff,backlog=backlog,carried=carried,subsequent=subsequent,balance=balance,
                totals=dict(ours=len(active),customer=sum(r["state"]!="closed" for r in rows),
                            delta=None if prior_total is None else len(active)-prior_total,new=len(per_reason["new"]),
                            reopened=len(per_reason["reopened"]|per_reason["returned"]),
                            returned=len(per_reason["returned"]),closed=len(per_state["closed"]),transferred=len(per_state["zf_only"])),
                areas=group_by(active,"area") if line.phased else [],stations=group_by(active,"station"),
                counts={s:latest_counts[s] for s in STATES},stocks=dict(Counter(r["state"] for r in rows)),
                events=current_events,plans=plans,baseline=first), items


def overview(conn,params,line=EOL, *, show_subsequent=False):
    """概览覆盖整条线，周报的编号上限仅在生成报告时生效。 / Show the entire line on the dashboard."""
    summary, _ = weekly_data(conn, params, line, show_subsequent=show_subsequent)
    return summary


def links_for(conn, uid, numbers):
    result=[]
    rows=conn.execute("""WITH RECURSIVE children(other) AS (
         SELECT b FROM relations WHERE a=? AND kind='detail'
         UNION SELECT r.b FROM relations r JOIN children c ON r.a=c.other WHERE r.kind='detail')
       SELECT r.id,r.kind,r.note,r.actor,r.a,r.b,i.id AS other,i.base,i.customer,i.state,i.reason
       FROM relations r JOIN issues i ON i.id=CASE WHEN r.a=? THEN r.b ELSE r.a END WHERE r.a=? OR r.b=?
       UNION ALL SELECT NULL,'detail','','',?,c.other,i.id,i.base,i.customer,i.state,i.reason
       FROM children c JOIN issues i ON i.id=c.other WHERE NOT EXISTS(
       SELECT 1 FROM relations d WHERE d.a=? AND d.b=c.other AND d.kind='detail')""",(uid,uid,uid,uid,uid,uid))
    for r in rows:
        result.append(dict(id=r["id"],kind=r["kind"],note=r["note"],actor=r["actor"],issue_id=r["other"],
                           number=numbers.get((r["other"],r["base"]),r["base"]),station=station_label(decode(r["customer"])["station"]),
                           state_label=state_label(r["state"],r["reason"]),
                           direction="descendant" if r["id"] is None else ("out" if r["a"]==uid else "in")))
    return result


def file_view(r, prefix=""):
    return {"id":r["id"],"name":r["name"],"mime":r["mime"],"url":f"{prefix}/api/files/{r['id']}"}


def detail(conn,uid,line=EOL):
    issue=need_issue(conn,uid)
    rows=rows_at(conn,only=uid)
    if not rows:
        raise LookupError("问题尚未在当前日期生效。")
    item=rows[0]
    item["allowed"]=allowed(issue["state"])
    if issue["state"] in FOLLOWABLE:
        item["progress"] = current_context(conn, uid)
    item["events"]=[event_view(r) for r in conn.execute("SELECT * FROM events WHERE issue_id=? ORDER BY day DESC,id DESC",(uid,))]
    item["actions"]=[dict(r) for r in conn.execute("""SELECT id,original,zh,en,day AS date,date_raw,author,manual
                    FROM actions WHERE active=1 AND issue_id=? ORDER BY position,id""",(uid,))]
    files_by_fb=defaultdict(list)
    attachments={}
    for f in conn.execute("SELECT f.*,l.feedback_id FROM file_links l JOIN files f ON f.id=l.file_id WHERE issue_id=?",(uid,)):
        v=file_view(f,line.prefix)
        attachments[f["id"]]=v
        files_by_fb[f["feedback_id"]].append(v)
    item["attachments"]=list(attachments.values())
    item["feedback"]=[{**dict(f),"files":files_by_fb[f["id"]]} for f in conn.execute(
        "SELECT * FROM feedback WHERE issue_id=? ORDER BY day DESC,id DESC",(uid,))]
    item["relations"]=links_for(conn,uid,number_map(conn))
    item["snapshots"]=[]
    for s in conn.execute("""SELECT b.id,b.file,b.sheet,b.kind,b.version,b.revision_no,b.applied,s.row_no,s.fields
               FROM source_rows s JOIN batches b ON b.id=s.batch_id WHERE s.issue_id=?
               ORDER BY b.version DESC,b.revision_no DESC,b.id DESC""",(uid,)):
        raw=decode(s["fields"])
        item["snapshots"].append({"id":s["id"],"file":s["file"],"sheet":s["sheet"],"row":s["row_no"],
                                  "version":s["version"],"kind":s["kind"],"applied":bool(s["applied"]),
                                  "revision_no":s["revision_no"],"raw":raw,"url":f"{line.prefix}/api/imports/{s['id']}/source"})
    item["plan_history"]=[dict(r) for r in conn.execute(
        "SELECT id,day,plan,tracker AS owner,note,actor,recorded FROM plans WHERE issue_id=? ORDER BY day DESC,id DESC",(uid,))]
    item["audit"]=[{**dict(r),"payload":decode(r["payload"])} for r in conn.execute(
        "SELECT * FROM audit WHERE issue_id=? ORDER BY id DESC",(uid,))]
    return item


def candidates(conn,uid):
    issue=need_issue(conn,uid)
    current=decode(issue["customer"])
    rows=rows_at(conn)
    words=lambda value:set(re.findall(r"[\w-]{3,}",value.casefold()))
    terms=words(current["problem"])
    linked={r["issue_id"] for r in links_for(conn,uid,number_map(conn))}
    scores=[]
    for r in rows:
        if r["id"]==uid or r["id"] in linked:
            continue
        other=words(r["problem"])
        score=len(terms&other)/max(1,len(terms|other))
        if r["base"]==issue["base"]:
            score+=0.5
        if score>=0.18:
            scores.append((score,r))
    return [r for score,r in sorted(scores,key=lambda p:-p[0])[:16]]


def review_list(conn, page=1, limit=100, status="open"):
    page=max(1,int(page)); limit=max(1,min(250,int(limit)))
    total=conn.execute("SELECT COUNT(*) FROM reviews WHERE status=?",(status,)).fetchone()[0]
    sql="""SELECT r.*,s.row_no,s.fields,b.file,b.version FROM reviews r
          LEFT JOIN source_rows s ON r.source_id=s.id LEFT JOIN batches b ON b.id=r.batch_id WHERE r.status=?
          ORDER BY CASE r.kind WHEN 'match' THEN 0 WHEN 'file' THEN 1 ELSE 2 END,r.id LIMIT ? OFFSET ?"""
    numbers=number_map(conn)
    people={}
    def candidate(uid):
        if uid not in people:
            i=need_issue(conn,uid)
            c=decode(i["customer"])
            people[uid]={"id":uid,"number":numbers.get((uid,i["base"]),i["base"]),
                         "station":station_label(c["station"],c.get("machine","")),"problem":c["problem"],"date":c["date"],"author":c["author"]}
        return people[uid]
    reviews=[]
    for r in conn.execute(sql,(status,limit,(page-1)*limit)):
        src=decode(r["fields"],{})
        data=decode(r["data"],{})
        matches=[candidate(i) for i in decode(r["candidates"],[])]
        reviews.append(dict(id=r["id"],kind=r["kind"],reason=r["reason"],source_no=src.get("no",data.get("no","")),
                            station=src.get("station",""),problem=src.get("problem",data.get("file","")),source_action=src.get("action",""),
                            candidates=matches,data=data,file=r["file"] or data.get("file",""),row=r["row_no"],
                            version=r["version"],date=src.get("date",""),author=src.get("author",""),
                            source_kind=(conn.execute("SELECT kind FROM batches WHERE id=?",(r["batch_id"],)).fetchone()[0] if r["batch_id"] else "")))
    return reviews,total


PHASE_METRICS = {
    "target": "本周计划关闭", "closed": "本周已关闭", "pending": "待客户确认关闭（累计完成待上报）",
    "next": "下周计划解决", "new": "本周新增问题梳理",
}


def phase_summary(rows, summary):
    """每条问题在每个指标内只出现一次，数量和可核对的编号共用同一清单。
    Build each metric from distinct cutoff rows, sharing its membership with the drill-down.
    """
    new = {e["issue_id"] for e in summary["events"] if e["kind"] == "new"}
    changed = {r["id"] for r in latest_changes(rows, summary["start"], summary["as_of"])}
    next_week = week_of((date.fromisoformat(summary["end"]) + timedelta(days=1)).isoformat())
    groups = {name:dict(total=0, open=0, **{k:[] for k in PHASE_METRICS})
              for name in ("一期（S1 + General）", "二期（S2）")}
    for row in sorted(rows, key=number_key):
        group = groups["二期（S2）" if row["area"] == "S2" else "一期（S1 + General）"]
        open_issue = our_open(row)
        this_week = row["id"] in changed
        closed = this_week and row["state"] in ARCHIVE
        pending = open_issue and row["state"] == "ready"
        scheduled_work = open_issue and row["state"] in SCHEDULABLE
        group["total"] += 1
        group["open"] += open_issue
        membership = {
            "target": closed or (pending and this_week) or (scheduled_work and scheduled(row, summary["week"])),
            "closed": closed, "pending": pending, "next": scheduled_work and scheduled(row, next_week),
            "new": row["id"] in new,
        }
        for key, included in membership.items():
            if included:
                group[key].append({"id":row["id"], "number":row["number"]})
    return groups


def report(conn,params,line=EOL):
    """以同一组问题生成可复制的周报、分期数字及详情链接。 / Render the report and its links from the same eligible issues."""
    from .records import tasks
    o,indexed = weekly_data(conn, params, line, for_report=True)
    t=o["totals"]
    delta=t["delta"]
    net="缺上周基线" if delta is None else ("与上周末持平" if delta == 0 else
        f"较上周末{'净增加' if delta>0 else '净减少'} {abs(delta)} 条")
    lines=[f"ZF Saarbrücken · {line.name}周报  {o['week'].replace('-W','-CW')}",
           f"{o['start']} 至 {o['end']}，统计截至 {o['as_of']}"]
    if line == EOL:
        lines.append(f"问题统计范围：客户主编号 ≤ {EOL_REPORT_MAX_NUMBER}，含同号后缀。")
        lines.append("本周计划关闭合并本周有效排期、本周新增且仍待上报、本周最终关闭，逐条去重。已关闭含客户关闭和转纯 ZF。")
    lines.extend(["", f"我方未结 {t['ours']} 条，其中周前已在当前状态 {sum(o['carried'].values())} 条，{net}。客户未结 {t['customer']} 条。"])
    phases = {}
    if line.phased:
        phases = phase_summary(indexed.values(), o)
        lines.extend(["", f"分期统计（客户编号 ≤ {EOL_REPORT_MAX_NUMBER}，含同号后缀）"])
        for phase, counts in phases.items():
            lines.extend([phase, f"  问题清单总数 / 当前我方未关闭总数　{counts['total']} / {counts['open']}"])
            for key, label in PHASE_METRICS.items():
                entries = counts[key]
                if key == "new" and not entries:
                    continue
                numbers = "　" + "、".join("#" + r["number"] for r in entries) if key == "new" else ""
                lines.append(f"  {label}　{len(entries)} 条{numbers}")
    else:
        lines.append(f"本周新增 {t['new']} 条，重开或责任转回 {t['reopened']} 条，客户关闭 {t['closed']} 条，转纯 ZF {t['transferred']} 条。")
    lines.extend(["", ("区域汇总" if line.phased else "工位汇总（多工位问题在各工位各计一次）")+"   未结 / High / Medium / Low"])
    group = "area" if line.phased else "station"
    for a in o[group+"s"]:
        lines.append(f"{a[group]}   {a['total']} / {a['High']} / {a['Medium']} / {a['Low']}")
    lines.extend(["","截至日待跟进（含往周未结）"])
    for state, label in STATES.items():
        if state not in ARCHIVE and o["backlog"][state]:
            lines.append(f"{label} {o['backlog'][state]} 条，其中周前已在该状态 {o['carried'][state]} 条")
    if not t["ours"]:
        lines.append("截至日我方未结 0 条。")
    lines.extend(["","本周状态更新"])
    for e in o["events"]:
        r=indexed[e["issue_id"]]
        lines.extend([f"{e['day']}  #{e['number']}  {e['station']}  {STATES.get(e['from_state'],'新增')} → {STATES[e['to_state']]}",
                      r["zh"] or "中文待译",r["problem"],f"{e['actor']} · {e['note']}"])
    if not o["events"]: lines.append("本周尚无状态变更。")
    plans = o["plans"]
    if line.phased:
        plans = [r for r in plans if r["is_week_plan"] and r["state"] in SCHEDULABLE and our_open(r)]
    lines.extend(["","本周有效排期" if line.phased else "本周计划"])
    for r in plans:
        timing = []
        if r["is_week_plan"]:
            timing.append("计划 " + r["plan"])
        if r["working_since"]:
            timing.append(("跨周整改，开工于 " if r["carried_work"] else "进入整改 ") + r["working_since"])
        owner = r["plan_owner"] if r["is_week_plan"] else r["owner"]
        note = r["plan_note"] if r["is_week_plan"] else ""
        lines.extend([f"#{r['number']}  {r['station']}  {' / '.join(timing)}  {owner}  {note}  · {r['state_label']}",
                      r["zh"] or "中文待译",r["problem"]])
    if not plans: lines.append("本周尚无已登记计划。")
    lines.extend(["","专项任务"])
    items=tasks(conn,o["week"])
    for task in items:
        lines.append(f"{task['title']}  {task['owner']}  {task['due']}  {task['status']}")
    if not items: lines.append("本周尚无专项任务。")
    refs = {p["number"]:p["id"] for p in plans}
    refs.update({e["number"]:e["issue_id"] for e in o["events"]})
    breakdown = [{"phase":phase, "metrics":[{"label":label, "issues":counts[key]} for key,label in PHASE_METRICS.items()
                                           if key != "new" or counts[key]]} for phase,counts in phases.items()]
    return dict(text="\n".join(lines),issue_refs=refs,phases=breakdown,start=o["start"],end=o["end"],as_of=o["as_of"])
