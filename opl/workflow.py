"""校验现场流转条件并保存有生效日的状态和实施计划。 / Validate meeting-driven transitions and store dated states and work plans."""

# store 将状态、事件和修订号放在同一 SQLite 事务中。 / The store layer keeps state, events and revisions in one SQLite transaction.
import re

from .people import internal_owner
from .store import (audit, decode, dump, edited_issue, iso_day, now, required, today,
                    week_bounds, week_of)

STATES = {
    "triage": "待梳理", "clarify_zf": "待 ZF 澄清问题", "approve_zf": "待 ZF 确认方案",
    "confirm_internal": "待内部确认", "waiting": "等待实施条件", "planned": "已列入计划",
    "working": "整改中", "ready": "完成待上报", "reported": "已上报待核查",
    "rework": "需返工", "negotiate": "无法整改需谈判", "closed": "客户已关闭", "zf_only": "转纯 ZF",
}
CLARIFY = ("clarify_zf", "approve_zf", "confirm_internal")
ARCHIVE = ("closed", "zf_only")
EXECUTION = ("planned", "working", "ready", "reported")
# 我方跟踪中的每种状态均可原地更新。 / Add progress without re-entering any active state.
FOLLOWABLE = tuple(state for state in STATES if state not in ARCHIVE)
CONTACT_STATES = (*CLARIFY, "waiting", "reported", "negotiate")
SCHEDULABLE = ("planned", "working")
RESOURCES = ("待投产", "物料", "停线／停电窗口", "供应商", "人力", "其他条件")
ROUTES = {
    "triage": (*EXECUTION, *CLARIFY, "waiting"),
    "planned": ("working", "ready", "reported", *CLARIFY, "waiting"),
    "working": ("ready", "reported", "planned", "rework", *CLARIFY, "waiting"),
    "ready": ("reported", "rework", "working", *CLARIFY, "waiting"),
    "reported": ("rework", "ready", *CLARIFY, "waiting"),
    "rework": (*EXECUTION, *CLARIFY, "waiting"),
    "waiting": (*EXECUTION, *CLARIFY),
    "negotiate": ("triage", *EXECUTION, *CLARIFY, "waiting", "rework"),
    "closed": (), "zf_only": (),
}
for group in CLARIFY:
    ROUTES[group] = tuple(s for s in ("triage", *EXECUTION, *CLARIFY, "waiting") if s != group)


def allowed(state):
    choices = list(ROUTES[state])
    if state in FOLLOWABLE:
        choices.insert(0, state)
    if state not in (*ARCHIVE, "negotiate"):
        choices.append("negotiate")
    if state != "closed":
        choices.append("closed")
    return choices


def state_label(state, reason):
    if state == "triage":
        return {"baseline": "存量待梳理", "new": "新问题点"}.get(reason, STATES[state])
    return STATES[state]


def field(key, label, typ="text", required=True, options=None):
    item = dict(key=key, label=label, type=typ, required=required)
    if options:
        item["options"] = options
    return item


def issue_owner(local):
    if "owner" in local.get("manual_fields", ()):
        return internal_owner(local.get("owner", ""))
    return internal_owner(local.get("tracker") or local.get("owner", ""))


def assign_owner(local, value):
    local["owner"] = internal_owner(value)
    local.pop("tracker", None)
    manual = set(local.get("manual_fields", []))
    local["manual_fields"] = sorted((manual - {"tracker"}) | {"owner"})


def record_owner(conn, issue_id, local, value, day, actor):
    if issue_owner(local) == value and "tracker" not in local:
        return
    old = {key: local[key] for key in ("owner", "tracker", "manual_fields") if key in local}
    assign_owner(local, value)
    conn.execute("UPDATE issues SET local=? WHERE id=?", (dump(local), issue_id))
    audit(conn, issue_id, day, actor, "owner_change", {"old": old, "owner": value})


NOTE_LABELS = {
    "triage": "重新梳理的原因或下一步", "clarify_zf": "需客户澄清的问题",
    "approve_zf": "提请客户确认的方案", "confirm_internal": "需内部确认的事项",
    "waiting": "等待什么，影响哪项工作", "planned": "计划行动或改期原因",
    "working": "本次开工或恢复的工作", "ready": "整改结果或待上报内容",
    "reported": "已向客户上报的内容", "rework": "需返工的原因或验收差距",
    "negotiate": "无法实施的原因及拟谈事项",
}


def form_fields(current, target):
    """界面与写入共用同一字段规则。 / Share destination-specific fields between rendering and validation."""
    if target not in allowed(current):
        raise ValueError("该问题当前不能切换到所选状态。")
    if target == "closed":
        return [field("evidence", "关闭批注（请注明客户确认凭据）", "textarea")]
    following = current == target and target in FOLLOWABLE
    fields = [field("note", "本次跟进进展" if following else NOTE_LABELS[target], "textarea", required=not following)]
    if following:
        fields[0]["help"] = "可以只写进展。仅补单号、约期或对接信息时，系统会自动记录改动。"
    if current == "reported" and target == "ready":
        fields[0]["label"] = "撤回上报的原因及待补材料"
    if target == "waiting":
        fields.insert(0, field("resource", "等待事项", "select", options=RESOURCES))
        fields.extend([field("order", "本次新增投产单号（已知时填写）", required=False),
                       field("expected", "预计到货、到场或可用窗口日期", "date", False)])
    if target in CONTACT_STATES:
        fields.extend([field("contact", "对接人、部门或收件人", required=False),
                       field("followup", "下次跟进日期", "date", False)])
    if current == "waiting" and target != "waiting":
        fields.extend([field("order", "本次新增投产单号", required=False),
                       field("available_day", "条件实际落实日期", "date", False)])
    if target == "working":
        fields.append(field("executor", "现场执行人或班组", required=False))
    if target == "reported":
        fields.append(field("reference", "上报凭据（邮件主题或纪要编号）", required=False))
    if target == "ready":
        fields.append(field("reference", "实测记录或报告编号", required=False))
    if target == "rework":
        fields.append(field("next_step", "补做措施或复验要求", required=False))
    if target in SCHEDULABLE:
        plan = field("plan", "预计解决日期或周", "plan", required=False)
        plan["help"] = "可以改期，也可以清空已有排期。" if following else "时间未定可留空，已有有效排期会沿用。"
        fields.append(plan)
    return fields


def valid_plan(value):
    value = value.strip().upper().replace("CW", "W")
    if "-W" in value:
        start, _ = week_bounds(value)
        return week_of(start)
    return iso_day(value, "计划日期")


def business_day(data):
    day = iso_day(required(data, "day", "实际发生日期"))
    if day > today():
        raise ValueError("实际发生日期不能晚于柏林今天。")
    return day


def append_event(conn, issue_id, before, target, day, actor, note, kind, payload, batch=None):
    conn.execute("""INSERT INTO events(issue_id,from_state,to_state,day,actor,note,kind,payload,batch_id,recorded)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",
                 (issue_id,before,target,day,actor,note,kind,dump(payload),batch,now()))
    conn.execute("UPDATE issues SET state=?,state_day=?,reason=?,revision=revision+1 WHERE id=?",
                 (target,day,kind,issue_id))


def add_plan(conn, issue_id, day, plan, owner, note, actor):
    conn.execute("INSERT INTO plans(issue_id,day,plan,tracker,note,actor,recorded) VALUES(?,?,?,?,?,?,?)",
                 (issue_id,day,plan,owner,note,actor,now()))


def effective_plans(conn, cutoff, issue_id=None):
    """按业务日取排期；已归档问题重开后须重新排期。
    Select the dated schedule without carrying a retired commitment into a reopened case.
    """
    scope = " AND p.issue_id=?" if issue_id is not None else ""
    params = (cutoff, issue_id, cutoff) if issue_id is not None else (cutoff, cutoff)
    sql = f"""WITH ranked AS (
                SELECT p.*, ROW_NUMBER() OVER (PARTITION BY p.issue_id ORDER BY p.day DESC,p.id DESC) AS pos
                FROM plans p WHERE p.day<=?{scope})
              SELECT p.* FROM ranked p WHERE p.pos=1 AND NOT EXISTS (
                SELECT 1 FROM events e WHERE e.issue_id=p.issue_id AND e.day BETWEEN p.day AND ?
                AND (e.day>p.day OR e.recorded>p.recorded)
                AND e.from_state IN ('closed','zf_only') AND e.to_state NOT IN ('closed','zf_only'))"""
    return {r["issue_id"]:r for r in conn.execute(sql, params)}


def effective_plan(conn, issue_id, day):
    plan = effective_plans(conn, day, issue_id).get(issue_id)
    return plan["plan"] if plan else ""


def meeting_stamp(data):
    """默认柏林业务日，未署名时明确记录。 / Default to the Berlin business date and mark unsigned entries."""
    day = business_day({**data, "day": data.get("day") or today()})
    return day, str(data.get("actor") or "").strip() or "未署名"


def supplied_owner(data):
    value = data.get("owner") or data.get("tracker")
    if not str(value or "").strip():
        return None
    return required({"owner": internal_owner(value)}, "owner", "我方负责人")


def episode_progress(conn, issue_id, event_id, earliest=False):
    """按进入状态的事件号隔离多轮跟进。 / Bind updates to one entry event, even across same-day re-entry."""
    order = "ASC" if earliest else "DESC"
    return conn.execute(f"""SELECT day,payload FROM audit WHERE issue_id=? AND kind='state_progress'
                      AND json_extract(payload,'$.event')=? ORDER BY day {order},id {order} LIMIT 1""",
                        (issue_id, event_id)).fetchone()


def current_context(conn, issue_id):
    """读取本轮表单及最后一次跟进。 / Load the current episode's details, including legacy entry fields."""
    event = conn.execute("SELECT id,day,note,payload FROM events WHERE issue_id=? ORDER BY id DESC LIMIT 1",
                         (issue_id,)).fetchone()
    progress = episode_progress(conn, issue_id, event["id"])
    if progress:
        payload = decode(progress["payload"])
        return dict(event=event["id"], day=progress["day"], note=payload["note"], fields=payload["fields"])
    return dict(event=event["id"], day=event["day"], note=event["note"], fields=decode(event["payload"]))


def record_order(conn, issue_id, local, value, actor):
    """追加现场单号供清单和派工单共用。 / Append distinct work orders to the shared issue and print profile."""
    old = local.get("order_no", "")
    def numbers(text):
        return [s.strip() for s in re.split(r"[,，;；、\n]+", text) if s.strip()]
    old_numbers, added = numbers(old), numbers(value)
    if not added:
        raise ValueError("请输入投产单号，多个单号可用逗号分隔。")
    values = list(dict.fromkeys(old_numbers + added))
    if len(values) > 1 and "待投产" in values:
        values.remove("待投产")
    if values == old_numbers:
        return ""
    local["order_no"] = "\n".join(values)
    local["manual_fields"] = sorted(set(local.get("manual_fields", ())) | {"order_no"})
    conn.execute("UPDATE issues SET local=? WHERE id=?", (dump(local), issue_id))
    # 准备资料按录入日留痕，事件另存实际业务日。 / Profile edits are dated on entry; events retain their business date.
    audit(conn, issue_id, today(), actor, "order_change", {"old": old, "order_no": local["order_no"]})
    return "、".join(v for v in values if v not in old_numbers)


def progress_note(fields, previous, payload, added_order):
    """单号或约期本身即可说明进展。 / Turn structured edits into a readable note when no comment was entered."""
    if payload.get("note"):
        return payload["note"]
    changes = ["新增投产单号　" + added_order] if added_order else []
    for spec in fields:
        key = spec["key"]
        if key in ("note", "order"):
            continue
        value = payload.get(key, "")
        if value != (previous.get(key) or ""):
            changes.append(f"{spec['label']}　{value or '已清除'}")
    if not changes:
        raise ValueError("请填写本次进展，或更新至少一项跟进信息。")
    return "\n".join(changes)


def transition_values(fields, data, day):
    """统一清洗、校验目标字段，兼容旧表单的额外信息。 / Validate the schema and preserve older clients' metadata."""
    legacy = ("executor", "contact", "outcome", "expected", "followup", "resource", "order", "available_day", "obstacle")
    values = {k: str(data[k]).strip() for k in legacy if data.get(k)}
    for spec in fields:
        key, label = spec["key"], spec["label"]
        value = required(data, key, label) if spec["required"] else str(data.get(key) or "").strip()
        if value and spec["type"] == "date":
            value = iso_day(value, label)
        if value and spec["type"] == "plan":
            value = valid_plan(value)
        if spec.get("options") and value not in spec["options"]:
            raise ValueError(f"请选择有效的{label}。")
        if value:
            values[key] = value
    if values.get("available_day", "") > day:
        raise ValueError("条件实际落实日期不能晚于本次记录的实际发生日期。")
    return values


def transition(conn, issue_id, data):
    """分开记录流转、改期与同状态跟进。 / Keep transitions, rescheduling and follow-ups distinct."""
    issue = edited_issue(conn, issue_id, data)
    current, target = issue["state"], data.get("to", "")
    fields = form_fields(current, target)
    day, actor = meeting_stamp(data)
    if day < issue["state_day"]:
        raise ValueError("状态日期早于上次状态事件。可补录为历史反馈，或先更正相应事件日期。")
    context = current_context(conn, issue_id) if current in FOLLOWABLE else None
    if context and day < context["day"]:
        raise ValueError("实际发生日期早于本轮最近的跟进。可将更早的信息补录为历史反馈。")
    if target == "closed":
        evidence = required({"evidence": data.get("evidence") or data.get("note")}, "evidence", "客户确认凭据")
        append_event(conn, issue_id, current, target, day, actor, "现场确认关闭：" + evidence,
                     "manual_closed", {"evidence": evidence})
        return

    # 旧客户端的上报表单可用接收凭据作为批注，附加字段仍存档。 / Keep evidence and optional details from older clients.
    note = data.get("note") or (data.get("contact") if target == "reported" and current != target else "")
    following = current == target
    submitted = {**data, "note": note}
    if following:
        # 省略沿用，显式留空可清除旧约期；新增单号只处理本次输入。 / Missing fields carry forward; blanks clear old estimates.
        previous = dict(context["fields"])
        if target in SCHEDULABLE:
            previous["plan"] = effective_plan(conn, issue_id, day)
        defaults = {f["key"]: previous.get(f["key"], "") for f in fields if f["key"] not in ("note", "order")}
        if target == "waiting" and data.get("resource", defaults.get("resource")) != defaults.get("resource"):
            for key in ("expected", "followup", "contact"):
                defaults.pop(key, None)
        submitted = {**defaults, **submitted}
    payload = transition_values(fields, submitted, day)
    local = decode(issue["local"])
    owner = supplied_owner(data)
    if owner:
        record_owner(conn, issue_id, local, owner, day, actor)
        payload["owner"] = owner
    added_order = ""
    if payload.get("order") and "waiting" in (current, target):
        added_order = record_order(conn, issue_id, local, payload["order"], actor)
    if following:
        note = progress_note(fields, previous, payload, added_order)
        if target in SCHEDULABLE and payload.get("plan", "") != previous["plan"]:
            add_plan(conn, issue_id, day, payload.get("plan", ""), owner or issue_owner(local), note, actor)
        details = {k:v for k,v in payload.items() if k != "note"}
        audit(conn, issue_id, day, actor, "state_progress",
              dict(event=context["event"], state=target, fields=details, note=note))
        conn.execute("UPDATE issues SET revision=revision+1 WHERE id=?", (issue_id,))
        return
    note = payload["note"]
    if target in SCHEDULABLE and payload.get("plan"):
        add_plan(conn, issue_id, day, payload["plan"], owner or issue_owner(local), note, actor)
    append_event(conn, issue_id, current, target, day, actor, note, "meeting", payload)


def reschedule(conn, issue_id, data):
    """按业务日留存改期，补录旧计划时保留后来的指派。 / Record schedule changes without replacing a later assignment."""
    issue = edited_issue(conn,issue_id,data)
    if issue["state"] in ARCHIVE:
        raise ValueError("已归档的问题须恢复跟踪后才能调整计划。")
    day, actor = meeting_stamp(data)
    if day < issue["created_day"]:
        raise ValueError("计划记录不能早于建账日期。")
    local = decode(issue["local"])
    assigned = supplied_owner(data)
    owner = assigned or issue_owner(local)
    note = required(data,"note","计划调整批注")
    plan = valid_plan(required(data,"plan","计划日期或周"))
    add_plan(conn,issue_id,day,plan,owner,note,actor)
    later_owner = conn.execute("""SELECT 1 FROM audit WHERE issue_id=? AND day>? AND kind IN ('profile','owner_change')
                                  UNION ALL SELECT 1 FROM plans WHERE issue_id=? AND day>? LIMIT 1""",
                               (issue_id,day,issue_id,day)).fetchone()
    if assigned and not later_owner and day >= issue["state_day"]:
        record_owner(conn,issue_id,local,owner,day,actor)
    conn.execute("UPDATE issues SET revision=revision+1 WHERE id=?", (issue_id,))
    audit(conn,issue_id,day,actor,"plan",{"plan":plan,"owner":owner,"note":note})


def correct_event(conn, issue_id, event_id, data):
    """日期更正须保持相邻事件顺序，并同步关联计划。 / Keep adjacent events ordered and update their linked plans."""
    edited_issue(conn,issue_id,data)
    actor, reason = required(data,"actor","记录人"),required(data,"note","更正原因")
    day = business_day(data)
    rows = conn.execute("SELECT * FROM events WHERE issue_id=? ORDER BY id",(issue_id,)).fetchall()
    for pos,row in enumerate(rows):
        if row["id"] != event_id:
            continue
        if row["kind"] not in ("meeting", "manual_closed"):
            raise ValueError("客户版本日期请通过版本记录核对。")
        if (pos and rows[pos-1]["day"] > day) or (pos+1 < len(rows) and rows[pos+1]["day"] < day):
            raise ValueError("更正后日期与前后状态顺序冲突。")
        first = episode_progress(conn, issue_id, event_id, earliest=True)
        previous = episode_progress(conn, issue_id, rows[pos-1]["id"]) if pos else None
        if (first and day > first["day"]) or (previous and day < previous["day"]):
            raise ValueError("更正后的日期与已登记的状态跟进顺序冲突。")
        payload = decode(row["payload"])
        if payload.get("available_day", "") > day:
            raise ValueError("更正后的日期早于已记录的条件实际落实日期。")
        conn.execute("UPDATE events SET day=? WHERE id=?",(day,event_id))
        if row["to_state"] in SCHEDULABLE and payload.get("plan"):
            planrow = conn.execute("""SELECT id FROM plans WHERE issue_id=? AND day=? AND plan=?
                                   AND actor=? AND note=? ORDER BY ABS(julianday(recorded)-julianday(?)) LIMIT 1""",
                                   (issue_id,row["day"],payload["plan"],row["actor"],payload["note"],row["recorded"])).fetchone()
            if planrow:
                conn.execute("UPDATE plans SET day=? WHERE id=?",(day,planrow["id"]))
        audit(conn,issue_id,today(),actor,"event_date",dict(event=event_id,old=row["day"],new=day,note=reason))
        conn.execute("UPDATE issues SET revision=revision+1,state_day=(SELECT day FROM events WHERE issue_id=? ORDER BY id DESC LIMIT 1) WHERE id=?",(issue_id,issue_id))
        return
    raise LookupError("找不到要更正的状态事件。")
