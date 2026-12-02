// 验证带线体路径的浏览器导航和筛选。 / Exercise line switching, scoped links and station filtering.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

async function main() {
  const origin = process.argv[2];
  const browser = await chromium.launch({ channel: "msedge", headless: true,
    ...(process.env.OPL_TEST_BROWSER ? { executablePath: process.env.OPL_TEST_BROWSER } : {}) });
  try {
    const page = await browser.newPage();
    const errors = [];
    page.on("pageerror", e => errors.push(e.message));
    await page.goto(origin + "#issues?q=1405a");
    await page.locator(".desktop-issues tbody tr").first().waitFor();
    await page.getByLabel("切换线体").selectOption("/lines/pal_stator/");
    await page.getByText("PAL fixture", {exact:true}).first().waitFor();
    assert.match(page.url(), /\/lines\/pal_stator\/#issues$/);
    assert.equal(await page.locator("[data-picker=area], [data-picker=avo], [data-picker=machine]").count(), 0);
    await page.locator("[data-picker=station] summary").click();
    await page.locator("[data-picker=station] [data-pick=none]").click();
    await page.locator('[data-picker=station] input[value="201-051"]').check();
    await page.locator("[data-picker=station] [type=submit]").click();
    await page.waitForURL(/station=201-051/);
    const issue = page.locator(".desktop-issues [data-issue]").first();
    await issue.click();
    await page.locator("#detail-dialog[open]").getByText("PAL fixture",{exact:true}).waitFor();
    const drawer=page.locator("#detail-dialog"), edit=page.locator("#edit-dialog");
    async function selectState(to){
      await drawer.locator("[data-transition]").click();
      await edit.locator("[name=to]").selectOption(to);
    }
    async function saveNote(note){
      await edit.locator("[name=note]").fill(note);
      await edit.locator("[type=submit]").click();
      await edit.waitFor({state:"hidden"});
    }
    await selectState("waiting");
    assert(await edit.locator("[name=resource]").evaluate(el=>el.required));
    await edit.locator("[name=resource]").selectOption("物料");
    await edit.locator("[name=expected]").fill("2027-01-05");
    await saveNote("等待检具支架");
    await drawer.getByText("等待检具支架",{exact:true}).waitFor();
    await selectState("waiting");
    assert.equal(await edit.locator("[name=resource]").inputValue(),"物料");
    assert.equal(await edit.locator("[name=expected]").inputValue(),"2027-01-05");
    await edit.locator("[name=contact]").fill("采购组");
    await edit.locator("[name=resource]").selectOption("供应商");
    assert.equal(await edit.locator("[name=expected]").inputValue(),"");
    assert.equal(await edit.locator("[name=contact]").inputValue(),"采购组");
    await edit.locator("[name=resource]").selectOption("物料");
    assert.equal(await edit.locator("[name=expected]").inputValue(),"2027-01-05");
    await edit.locator("[name=order]").fill("PAL-WO-28");
    await saveNote("");
    await drawer.getByText(/新增投产单号\s+PAL-WO-28/).waitFor();
    await drawer.locator("[data-detail-tab=history]").click();
    await drawer.getByText(/新增投产单号\s+PAL-WO-28/).waitFor();
    await selectState("working");
    await edit.locator("[name=plan]").fill("2026-12-03");
    await edit.getByText("补充信息（选填）",{exact:true}).click();
    await edit.locator("[name=executor]").fill("装配班组");
    await saveNote("支架到位，开始安装");
    await drawer.locator("article").filter({has:page.locator("[data-correct-event]")}).getByText("支架到位，开始安装",{exact:true}).waitFor();
    await selectState("working");
    assert.equal(await edit.locator("[name=plan]").inputValue(),"2026-12-03");
    await edit.locator("[data-plan-type]").selectOption("week");
    await edit.locator("[name=plan]").fill("2026-W50");
    await saveNote("");
    await drawer.locator("[data-detail-tab=overview]").click();
    await drawer.getByText("PAL-WO-28",{exact:true}).waitFor();
    await drawer.getByText("2026-W50",{exact:true}).first().waitFor();
    await page.keyboard.press("Escape");
    await page.locator('[data-nav=report]').click();
    await page.getByText(/工位汇总/, {exact:false}).last().waitFor();
    assert(!((await page.locator(".report-output").innerText()).includes("分期统计")));
    await page.getByLabel("切换线体").selectOption("/");
    await page.locator(".report-output").getByText(/分期统计/).or(page.locator(".report-output").filter({hasText:"分期统计"})).first().waitFor();
    const audit=page.locator(".report-view details").filter({hasText:"一期（S1 + General）"}).first();
    await audit.locator("summary").click();
    const closure=audit.locator(".flow-line").filter({hasText:"本周已关闭"});
    assert.equal(await closure.locator("a[data-issue]").count(),1);
    await closure.getByText("#16",{exact:true}).click();
    await drawer.getByRole("heading",{name:"问题 #16",exact:true}).waitFor();
    await page.keyboard.press("Escape");
    await page.locator('[data-nav=issues]').click();
    await page.waitForURL(/q=1405a/);
    await page.getByLabel("切换线体").selectOption("/lines/pal_stator/");
    await page.waitForURL(/station=201-051/);
    await page.getByText("PAL fixture", {exact:true}).first().waitFor();
    assert.deepEqual(errors, []);
    console.log("PASS line switching, isolated filters and detail links, multi-station search and line reports");
  } finally { await browser.close(); }
}

main().catch(e=>{ console.error(e); process.exitCode=1; });
