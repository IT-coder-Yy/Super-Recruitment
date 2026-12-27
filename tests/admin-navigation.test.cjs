const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../app/static/js/admin.js"), "utf8");

test("选中后只提交一次新类型，取消跳转或后退时保留原页面的类型", () => {
  const submissions = [];
  const filter = new EventTarget();
  filter.disabled = true;
  filter.value = "internship";
  filter.form = {
    requestSubmit() { submissions.push(filter.value); },
    reset() { filter.value = "autumn"; }
  };
  const document = {
    getElementById: id => id === "recruitment-type" ? filter : null,
    querySelector: () => null, querySelectorAll: () => [], addEventListener() {}
  };
  vm.runInNewContext(source, { document, window: { matchMedia: () => ({ addEventListener() {} }) } });
  assert.equal(filter.disabled, false);
  filter.dispatchEvent(new Event("input"));
  assert.equal(submissions.length, 0);
  filter.dispatchEvent(new Event("change"));
  assert.deepEqual(submissions, ["internship"]);
  assert.equal(filter.value, "autumn");
});

async function submitWith(redirect, { ok = true, editDuringSave = false, warning, formRedirect } = {}) {
  const listeners = {};
  let beforeUnload;
  let reloads = 0;
  const alerts = [];
  const callbacks = [];
  const button = { textContent: "查询并核实变更" };
  const form = {
    dataset: { redirect: formRedirect }, setAttribute() {}, removeAttribute() {}, appendChild() {},
    getAttribute: name => name === "action" ? "/api/interviews/1/meeting/reconcile" : "POST",
    querySelector: selector => selector === '[type="submit"]' ? button : null,
    addEventListener(name, handler) { (listeners[name] ??= []).push(handler); }
  };
  const document = {
    body: {}, getElementById: () => null, querySelector: () => null, addEventListener() {},
    querySelectorAll: selector => selector.startsWith("form[action^") || selector === "form[data-unsaved-warning]" ? [form] : [],
    createElement: () => ({ dataset: {}, setAttribute() {} })
  };
  const location = new URL("http://local.test/interviews#interview-1");
  location.reload = () => { reloads += 1; };
  const window = {
    location, matchMedia: () => ({ matches: false, addEventListener() {} }),
    alert: message => alerts.push(message),
    addEventListener(name, handler) { if (name === "beforeunload") beforeUnload = handler; },
    setTimeout: callback => callbacks.push(callback)
  };
  vm.runInNewContext(source, {
    document, window, URL, FormData: class {},
    fetch: async () => ({ ok, json: async () => ({ ok, redirect, warning: !!warning, message: warning }) })
  });
  window.AdminUI.showToast = () => {};
  const event = { preventDefault() { this.defaultPrevented = true; } };
  listeners.input.forEach(fn => fn());
  const saving = listeners.submit.map(fn => fn(event));
  if (editDuringSave) listeners.input.forEach(fn => fn());
  await Promise.all(saving);
  let warned = false;
  beforeUnload({ preventDefault() { warned = true; } });
  callbacks.forEach(callback => callback());
  return { href: location.href, reloads, buttonDisabled: button.disabled, warned, alerts };
}

test("提交生效但提醒失败时，刷新前须确认警告", async () => {
  const warning = "条款已提交审批。企业微信提醒发送失败，请手动通知审批人。";
  const result = await submitWith(undefined, { warning });
  assert.deepEqual(result.alerts, [warning]);
  assert.equal(result.reloads, 1);
  assert.deepEqual((await submitWith()).alerts, []);
});

test("保存失败或请求期间有新编辑时保留离开提醒，成功保存后才解除", async () => {
  const failed = await submitWith(undefined, { ok: false });
  assert.equal(failed.warned, true);
  assert.equal(failed.reloads, 0);
  assert.equal((await submitWith(undefined, { editDuringSave: true })).warned, true);
  assert.equal((await submitWith()).warned, false);
});

for (const redirect of ["/interviews#interview-1", "/interviews#interview-2"]) {
  test(`成功后跳转同页锚点仍刷新：${redirect}`, async () => {
    const result = await submitWith(redirect);
    assert.equal(result.href, "http://local.test" + redirect);
    assert.equal(result.reloads, 1);
    assert.equal(result.buttonDisabled, false);
  });
}
test("成功后跨页面跳转保留目标路径", async () => {
  const result = await submitWith("/candidates/1");
  assert.equal(result.href, "http://local.test/candidates/1");
  assert.equal(result.reloads, 0);
});
test("没有跳转地址时仍刷新当前页", async () => {
  assert.equal((await submitWith(undefined)).reloads, 1);
});

test("提交反馈后移除旧面试锚点，拟定 Offer 时优先前往服务端指定的页面", async () => {
  const options = { formRedirect: "/interviews" };
  const result = await submitWith(undefined, options);
  assert.equal(result.href, "http://local.test/interviews");
  assert.equal(result.reloads, 1);
  assert.equal((await submitWith("/offers?offer_id=2", options)).href, "http://local.test/offers?offer_id=2");
});
