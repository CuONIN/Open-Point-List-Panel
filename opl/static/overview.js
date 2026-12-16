// 呈现每周变更、计划与工位统计。 / Present weekly changes, work plans and station counts.
import {line,api,areaToken,context,count,empty,esc,href,icon,issueLink,pageTitle,qs,stateName,statePill,weekLabel,weekTools} from "./core.js";

const clarificationStates = ["clarify_zf","approve_zf","confirm_internal"];
// 两排用相同的前五列，分别显示截至日存量和本周流转。 / Align the five shared state groups across both rows.
const sharedGroups = [
  [clarificationStates,"待澄清／确认","#8871a3"],
  [["working"],"整改中","#4c9a7e","进入整改"],[["ready"],"完成待上报","#c6904d"],
  [["reported"],"已上报待核查","#5d79ab"],[["rework"],"需返工","#ba7158"]
];
const milestones = [
  ...sharedGroups.map(([states,label,color,eventLabel])=>[states,eventLabel || label,color]),
  [["closed"],"客户已关闭","#608972"],[["zf_only"],"转纯 ZF","#798b98"]
];
const backlogGroups = [
  ...sharedGroups, [["planned"],"已列入计划","#67869b"], [["triage","waiting","negotiate"],"其他未结","#798b98"]
];

function withIssues(params, label, cls="text-btn", accessibleLabel="") {
  const name=accessibleLabel?' aria-label="'+esc(accessibleLabel)+'"':"";
  return '<a class="'+cls+'" href="'+esc(href("issues",params))+'"'+name+'>'+label+'</a>';
}

// 原生可聚焦滚动区支持滚轮、滚动条和方向键。 / A focusable native region supports wheel, scrollbar and keyboard input.
function weeklyList(items, heading, renderItem, emptyMessage, emptyIcon) {
  if (!items.length) return empty(emptyMessage, emptyIcon);
  return '<div class="overview-scroll" role="region" aria-labelledby="'+heading+'" tabindex="0">'+
    '<ul class="flow-list">'+items.map(renderItem).join("")+'</ul></div>';
}

function metricTiles(groups, counts, filters, carried) {
  const sum=(states, values)=>states.reduce((total,key)=>total+(values?.[key] || 0),0);
  return groups.map(([states,label,color])=>{
    const breakdown=states.map(state=>stateName(state)+" "+count(counts?.[state])).join(" · ");
    const params={...filters,state:states};
    const total=withIssues(params,
      '<span class="metric-caption" title="'+esc(breakdown)+'"><i class="swatch" style="--swatch:'+color+'"></i>'+label+
      '</span><b class="big-number">'+count(sum(states,counts))+'</b>',"metric");
    if(!carried)return total;
    const caption="周前已在此状态 "+count(sum(states,carried));
    const since=withIssues({...params,mode:"carried"},caption,"metric-carried",label+" · "+caption);
    return '<div class="backlog-tile">'+total+since+'</div>';
  }).join("");
}

// 期初与期末用各自快照。净变化是一笔差额，明细列出全部增减项。
// Use dated balances. Net change is a difference, while its link lists both inflows and outflows.
function balancePanel(data) {
  const b=data.balance, t=data.totals;
  if(!b)return "";
  const query=mode=>({mode,scope:"all",week:data.week});
  const value=(label,n,params,sign="",cls="")=>withIssues(params,
    '<span>'+label+'</span><b>'+(n?sign:"")+count(n)+'</b>',"balance-value "+cls);
  const detail=(mode,label)=>withIssues(query(mode),label+' '+count(b[mode]),"balance-link");
  const delta=t.delta<0?"净减少":t.delta>0?"净增加":"净变化";
  const closed=withIssues({...query("latest"),state:"closed"},"客户已关闭 "+count(data.counts.closed),"balance-link");
  const closureParts=[detail("balance_closed","上周我方未结"),detail("balance_zf_closed","上周纯 ZF")];
  if(b.balance_other_closed)closureParts.push(detail("balance_other_closed","其他关闭"));
  return '<section class="card balance" aria-labelledby="balance-title">'+
    '<div class="card-head"><div class="head-area">'+icon("production")+'<h2 id="balance-title">我方未结对账</h2></div>'+
    withIssues(query("balance_changed"),"查看增减明细 · "+count(b.balance_changed)+" 条")+'</div>'+
    '<div class="balance-grid">'+
    value("上周末未结",b.opening,{mode:"asof",scope:"ours",as_of:b.prior})+
    value("新增未结",b.balance_new,query("balance_new"),"+")+
    value("重开／转回未结",b.balance_return,query("balance_return"),"+")+
    value("实际消减",b.balance_out,query("balance_out"),"−","decrease")+
    value("截至日未结",t.ours,{mode:"asof",scope:"ours",week:data.week,as_of:data.as_of},"","closing")+
    '<div class="balance-value"><span>'+delta+'</span><b>'+count(Math.abs(t.delta))+'</b></div></div>'+
    '<div class="balance-notes"><div>'+closed+' = '+closureParts.join(" ＋ ")+'</div>'+
    '<div>实际消减 = '+detail("balance_closed","我方转关闭")+' ＋ '+detail("balance_zf","我方转纯 ZF")+'</div>'+
    '<small>按上周末与截至日对比，同周多次变化只计一次。</small></div></section>';
}

function planItem(item) {
  const dates = [];
  if (item.working_since) {
    dates.push('<span><b>'+(item.carried_work?'跨周整改，开工于':'本周开工')+'</b> <time datetime="'+esc(item.working_since)+'">'+esc(item.working_since)+'</time></span>');
  }
  // 正式计划可能精确到日或周，也可能落在所选周之外。 / A formal plan can be a date or ISO week outside the selected week.
  const planLabel = item.is_week_plan ? "本周正式计划" : "正式计划";
  const planValue = item.plan
    ? '<time datetime="'+esc(item.plan)+'">'+esc(weekLabel(item.plan))+'</time>' : '待安排';
  dates.push('<span><b>'+planLabel+'</b> '+planValue+'</span>');
  const owner = item.is_week_plan ? (item.plan_owner || item.owner) : (item.owner || item.plan_owner);
  return '<li><div class="flow-line">'+issueLink(item.id,item.number)+'<b>'+esc(item.station)+'</b>'+
    (item.state ? statePill(item.state,item.state_label) : '')+'</div>'+
    '<div class="overview-dates">'+dates.join('')+'</div>'+
    '<div class="flow-detail">'+esc([owner || item.tracker,item.zh || item.problem].filter(Boolean).join(" · "))+'</div></li>';
}

export function distributionTable(rows, type="area", linkParams={}) {
  if(!rows?.length)return empty("当前筛选范围内没有问题。");
  const typeLabel=type==="area"?"区域":"工位";
  return '<div class="table-scroll plain"><table class="area-summary"><thead><tr><th>'+typeLabel+'</th><th class="numeric">总数</th><th class="numeric">High</th><th class="numeric">Medium</th><th class="numeric">Low</th><th class="distribution">优先级分布</th></tr></thead><tbody>'+rows.map(r=>{
    const params={...linkParams,[type]:r[type]}, total=Number(r.total || 0);
    delete params.page;
    delete params.issue;
    const cell=(key,value)=>withIssues({...params,...(key?{priority:key}:{})},esc(count(value)),"linklike num");
    const bars=["High","Medium","Low"].map(k=>'<i style="width:'+(total?Math.min(100,Number(r[k] || 0)/total*100):0)+'%"></i>').join("");
    const name=type==="area"?areaToken(r[type]):esc(r[type] || "未映射工位");
    return '<tr><td>'+withIssues(params,name,"linklike")+'</td><td class="numeric">'+cell("",total)+'</td>'+["High","Medium","Low"].map(k=>'<td class="numeric">'+cell(k,r[k])+'</td>').join("")+'<td class="distribution"><span class="bar" aria-hidden="true">'+bars+'</span></td></tr>';
  }).join("")+'</tbody></table></div>';
}

export async function overview(params, signal) {
  const week=params.week || context.config.week;
  const data=await api("overview"+qs({week}),{signal});
  const w=data.week || week, stocks=data.stocks || {}, t=data.totals || {};
  const weekLink={week:w,mode:"latest",scope:"all"};
  const metrics=metricTiles(milestones,data.counts,weekLink);
  const asof={mode:"asof",scope:"ours",week:w,as_of:data.as_of};
  const backlog=data.backlog
    ? '<div class="slab">'+metricTiles(backlogGroups,data.backlog,asof,data.carried || {})+'</div>'
    : empty("请重新启动 OPL 本地服务，加载跨周待办统计。","clock");
  const later=data.subsequent || [];
  const laterPanel=later.length?'<section class="card"><div class="card-head"><h2 id="subsequent-title">所选周之后的状态进展</h2><span class="card-text">'+count(later.length)+' 条</span></div><div class="card-body">'+
    weeklyList(later,"subsequent-title",ev=>'<li><div class="flow-line">'+issueLink(ev.issue_id,ev.number)+
      '<span>周末</span>'+statePill(ev.then_state)+'<span>现为</span>'+statePill(ev.to_state)+
      '<time class="stamp">'+esc(ev.day)+'</time></div><div class="flow-detail">'+esc(ev.note)+'</div></li>')+'</div></section>':"";
  const eventBody=weeklyList(data.events || [], "weekly-events-title", ev=>
    '<li><div class="flow-line">'+issueLink(ev.issue_id,ev.number)+statePill(ev.to_state)+'<time class="stamp" datetime="'+esc(ev.day)+'">'+esc(ev.day)+'</time></div><div class="flow-detail">'+esc([ev.from_state && stateName(ev.from_state)+" → "+stateName(ev.to_state),ev.station,ev.actor,ev.note].filter(Boolean).join(" · "))+'</div></li>',
    "本周暂无状态变更。","clock");
  const planBody=weeklyList(data.plans || [], "weekly-plans-title", planItem,
    "本周暂无正式计划或仍在整改的事项。","calendar");
  let deltaLabel="较上周末",deltaValue="缺上周基线";
  if(t.delta!==null && t.delta!==undefined){const change=Number(t.delta);deltaLabel=change<0?"较上周净减少":change>0?"较上周净增加":"较上周净变化";deltaValue=count(Math.abs(change));}
  const tiles=[
    ["我方未结",count(t.ours),href("issues",asof)],["客户未结",count(t.customer),href("issues",{...asof,scope:"customer"})],
    ...(!data.balance?[[deltaLabel,deltaValue]]:[]),
    ["全部新增",count(t.new),href("issues",{...weekLink,mode:"occurred",event_kind:"new"})],["发生重开／转回",count(t.reopened)]
  ];
  const overall='<div class="overall-numbers">'+tiles.map(([label,value,url])=>{
    const inside='<span>'+esc(label)+'</span><b'+(value==="缺上周基线"?' class="no-data"':"")+'>'+esc(value)+'</b>';
    return url?'<a class="overall-num" href="'+esc(url)+'">'+inside+'</a>':'<div class="overall-num">'+inside+'</div>';
  }).join("")+'</div>';
  const pending=[...clarificationStates,"working","ready"].map(k=>withIssues({...asof,state:k},esc(stateName(k))+" "+count(stocks[k]),"inline-count")).join("");
  return pageTitle("项目概览",(data.start || "")+" 至 "+(data.end || "")+" · "+weekLabel(w),weekTools(w))+
    '<div class="stack" data-overview-revision="'+esc(data.revision ?? "")+'"><section class="card" aria-labelledby="backlog-title"><div class="card-head"><h2 id="backlog-title">待跟进问题（含往周未结）</h2><span class="card-text">截至 '+esc(data.as_of)+'</span></div>'+backlog+'</section>'+
    '<section class="card" aria-label="本周状态更新"><div class="card-head"><div class="head-area">'+icon("dashboard")+'<h2>本周状态更新</h2></div>'+withIssues(weekLink,"查看本周更新")+'</div><div class="slab">'+metrics+'</div></section>'+balancePanel(data)+laterPanel+
    '<div class="dashboard-grid"><section class="card"><div class="card-head"><h2 id="weekly-events-title">状态变更记录</h2><span class="card-text">'+esc(weekLabel(w))+'</span></div><div class="card-body">'+eventBody+'<div class="hint-row"><small>截至所选日</small>'+pending+'</div></div></section>'+
    '<section class="card"><div class="card-head"><h2 id="weekly-plans-title">本周实施计划与整改</h2>'+withIssues({mode:"planned",week:w,scope:"all"},"查看全部")+'</div><div class="card-body">'+planBody+'<div class="hint-row">'+withIssues({mode:"unreported",week:w,scope:"all"},"查看计划中尚未上报的项")+'</div></div></section></div>'+
    '<section class="card"><div class="card-head"><div class="head-area">'+icon("production")+'<h2>'+esc(line.name)+'整体情况</h2></div><span class="card-text">截至 '+esc(data.as_of || data.end)+'</span></div>'+overall+
    (line.phased?'<div class="table-caption"><h3>按区域类型</h3></div>'+distributionTable(data.areas,"area",asof):"")+
    '<details class="collapse"'+(line.phased?"":" open")+'><summary>查看各工位统计</summary>'+distributionTable(data.stations,"station",asof)+'</details></section></div>';
}
