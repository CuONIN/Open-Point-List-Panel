"""校验现场流转条件并保存有生效日的状态和实施计划。 / Validate meeting-driven transitions and store dated states and work plans."""

# store 将状态、事件和修订号放在同一 SQLite 事务中。 / The store layer keeps state, events and revisions in one SQLite transaction.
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
ROUTES = {
    "triage": ("planned", "working", "ready", *CLARIFY, "waiting"),
    "planned": ("planned", "working", "ready", "reported", *CLARIFY, "waiting"),
    "working": ("ready", "reported", *CLARIFY, "waiting"), "ready": ("reported", "rework", "working"),
    "reported": ("rework",), "rework": ("planned", "working", *CLARIFY, "waiting"),
    "waiting": ("planned", "working", *CLARIFY), "negotiate": ("triage",),
    "closed": (), "zf_only": (),
}
for group in CLARIFY:
    ROUTES[group] = tuple(s for s in ("triage", "planned", "working", "ready", *CLARIFY, "waiting") if s != group)


def allowed(state):
    choices = list(ROUTES[state])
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


def form_fields(current, target):
    """按目标生成统一批注表单。 / Build the shared comment form for a destination state."""
    if target not in allowed(current):
        raise ValueError("该问题当前不能切换到所选状态。")
    if target == "closed":
        return [field("evidence", "关闭批注（请注明客户确认凭据）", "textarea")]
    fields = [field("note", "状态批注", "textarea")]
    if target == "planned":
        rescheduling = current == "planned"
        fields.append(field("plan", "新计划日期或周" if rescheduling else "计划日期或周（可稍后安排）",
                            "plan", required=rescheduling))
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


def meeting_stamp(data):
    """默认柏林业务日，未署名时明确记录。 / Default to the Berlin business date and mark unsigned entries."""
    day = business_day({**data, "day": data.get("day") or today()})
    return day, str(data.get("actor") or "").strip() or "未署名"


def supplied_owner(data):
    value = data.get("owner") or data.get("tracker")
    if not str(value or "").strip():
        return None
    return required({"owner": internal_owner(value)}, "owner", "我方负责人")


def transition(conn, issue_id, data):
    """一次批注对应一次状态事件；同状态改期单列。 / Store one comment per transition and schedule changes separately."""
    issue = edited_issue(conn, issue_id, data)
    current, target = issue["state"], data.get("to", "")
    form_fields(current, target)
    if current == target == "planned":
        return reschedule(conn, issue_id, data)
    day, actor = meeting_stamp(data)
    if day < issue["state_day"]:
        raise ValueError("状态日期早于上次状态事件。可补录为历史反馈，或先更正相应事件日期。")
    if target == "closed":
        evidence = required({"evidence": data.get("evidence") or data.get("note")}, "evidence", "客户确认凭据")
        append_event(conn, issue_id, current, target, day, actor, "现场确认关闭：" + evidence,
                     "manual_closed", {"evidence": evidence})
        return

    # 旧客户端的上报表单可用接收凭据作为批注，附加字段仍存档。 / Keep evidence and optional details from older clients.
    note = data.get("note") or (data.get("contact") if target == "reported" else "")
    note = required({"note": note}, "note", "状态批注")
    legacy_keys = ("executor", "contact", "outcome", "expected", "followup", "resource", "order", "available_day", "obstacle")
    payload = {key: data[key] for key in legacy_keys if data.get(key)}
    payload["note"] = note
    local = decode(issue["local"])
    owner = supplied_owner(data)
    if owner:
        record_owner(conn, issue_id, local, owner, day, actor)
        payload["owner"] = owner
    if target == "planned" and data.get("plan"):
        payload["plan"] = valid_plan(data["plan"])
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
        conn.execute("UPDATE events SET day=? WHERE id=?",(day,event_id))
        payload = decode(row["payload"])
        if row["to_state"] == "planned" and payload.get("plan"):
            planrow = conn.execute("""SELECT id FROM plans WHERE issue_id=? AND day=? AND plan=?
                                   AND actor=? AND note=? ORDER BY ABS(julianday(recorded)-julianday(?)) LIMIT 1""",
                                   (issue_id,row["day"],payload["plan"],row["actor"],payload["note"],row["recorded"])).fetchone()
            if planrow:
                conn.execute("UPDATE plans SET day=? WHERE id=?",(day,planrow["id"]))
        audit(conn,issue_id,today(),actor,"event_date",dict(event=event_id,old=row["day"],new=day,note=reason))
        conn.execute("UPDATE issues SET revision=revision+1,state_day=(SELECT day FROM events WHERE issue_id=? ORDER BY id DESC LIMIT 1) WHERE id=?",(issue_id,issue_id))
        return
    raise LookupError("找不到要更正的状态事件。")
