
const PLATFORM_LABEL = {douyin:"抖音", tencent:"视频号", kuaishou:"快手",
                        xiaohongshu:"小红书", bilibili:"B站"};

/* B站投稿必须指定分区（tid）。这里是常用分区，id 可在 B 站投稿页分区列表里核对。 */
const BILI_TIDS = [
  [202, "资讯"], [160, "生活"], [181, "影视"], [188, "科技"],
  [36,  "知识"], [4,   "游戏"], [3,   "音乐"], [211, "美食"],
  [5,   "娱乐"], [138, "搞笑"], [223, "汽车"], [234, "运动"],
  [21,  "日常"], [76,  "动物圈"], [129, "舞蹈"], [155, "时尚"],
];
const BILI_TID_NAME = Object.fromEntries(BILI_TIDS);

/* 各平台标题字数上限由服务端 platform_info 下发，前端只做展示 */
const TASK_STATUS = {
  queued:["待发布","run"], approved:["待发布","run"], running:["发布中","run"],
  done:["已完成","ok"], partial:["部分成功","warn"], failed:["失败","err"]
};
const TARGET_STATUS = {pending:["排队中",""], running:["发布中","run"],
  success:["成功","ok"], failed:["失败","err"]};

/* 登录态：服务端 account_state 已按 cookie 文件 + 上次校验算出结论，
   前端只负责上色。状态顺序就是"需要处理的紧迫度"。 */
const LOGIN_TONE = {ok:"ok", unverified:"", stale:"warn", unknown:"warn",
                    invalid:"err", broken:"err", missing:"warn"};
const LOGIN_BLOCKED = ["missing", "broken"];

let ME = null, META = null, CURRENT = "submit", ACCOUNTS = [], LOGIN_POLL = null, SMS_CODE = "";
// 提交视图常驻：切到别的页面再回来时保留已填内容（含选中的文件），只在账号变化/提交后重建
let SUBMIT_BUILT = false, SUBMIT_DIRTY = true;
// 当前是否正在看某条发布记录详情；详情打开时不再刷新列表，避免把详情顶掉
let OPEN_TASK_ID = null;

/* ---------- 基础工具 ---------- */
async function api(path, opts = {}) {
  const res = await fetch(path, {credentials:"same-origin", ...opts});
  // 登录接口的 401 是「用户名或密码不正确」，要原样告诉用户；其他接口的 401
  // 才是会话失效，需要弹回登录页。
  if (res.status === 401 && !path.startsWith("/api/login")) {
    showLogin(); throw new Error("未登录");
  }
  const ct = res.headers.get("content-type") || "";
  const data = ct.includes("json") ? await res.json() : await res.text();
  if (!res.ok) throw new Error((data && data.detail) || data || "请求失败");
  return data;
}
function toast(msg, isErr) {
  const el = document.getElementById("toast");
  el.textContent = msg; el.className = "toast on" + (isErr ? " err" : "");
  clearTimeout(el._t); el._t = setTimeout(() => el.className = "toast", 3600);
}
const esc = s => String(s ?? "").replace(/[&<>"']/g, c =>
  ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const pad = n => String(n).padStart(2, "0");
function fmt(d = new Date()) {
  return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

async function copyText(text, okMsg) {
  try {
    await navigator.clipboard.writeText(text);
    toast(okMsg || "已复制");
  } catch (e) {
    toast("浏览器不允许自动复制，请手动选中文本复制", true);
  }
}

/* ---------- 登录态辅助 ---------- */
const pInfo = p => (META && META.platform_info && META.platform_info[p]) || {};
function acctOf(platform, alias) {
  return (META.accounts || []).find(a => a.platform === platform && a.alias === alias) || null;
}
function loginTag(login) {
  if (!login) return "";
  return `<span class="tag ${LOGIN_TONE[login.state] || ""}">${esc(login.state_label)}</span>`;
}
function goAccounts() {
  switchView("accounts");
  setTimeout(() => {
    const el = document.getElementById("view-accounts");
    if (el) el.scrollIntoView({behavior: "smooth", block: "start"});
  }, 60);
}
/* 导航上挂个红点：有几条账号没登录好，一眼能看到 */
function updateAccountBadge(list) {
  const el = document.getElementById("acct-badge");
  if (!el) return;
  const src = list || (META && META.accounts) || [];
  const n = src.filter(a => a.login && a.login.state !== "ok").length;
  el.textContent = String(n);
  el.style.display = n ? "inline-block" : "none";
  el.title = n ? `${n} 个账号登录态待处理` : "";
}

/* ---------- 登录 ---------- */
function showLogin() {
  document.getElementById("app").style.display = "none";
  document.getElementById("login").style.display = "block";
}
async function doLogin() {
  const username = document.getElementById("lg-user").value.trim();
  const password = document.getElementById("lg-pass").value;
  try {
    await api("/api/login", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({username, password})});
    await boot();
  } catch (e) { toast(e.message, true); }
}
async function doLogout() {
  await api("/api/logout", {method:"POST"});
  ME = null; showLogin();
}

/* ---------- 启动与导航 ---------- */
async function boot() {
  try { ME = await api("/api/me"); }
  catch { return showLogin(); }
  META = await api("/api/meta");
  document.getElementById("login").style.display = "none";
  document.getElementById("app").style.display = "block";
  document.getElementById("who-name").textContent = `${ME.display_name}（${ME.role_label}）`;
  document.getElementById("nav-audit").style.display =
    ME.role === "admin" ? "" : "none";
  document.querySelectorAll("nav a").forEach(a => {
    a.onclick = () => switchView(a.dataset.view);
  });
  updateAccountBadge();
  switchView("submit");
}
function switchView(v) {
  CURRENT = v;
  clearTimeout(window._taskTimer);
  document.querySelectorAll("nav a").forEach(a => a.classList.toggle("on", a.dataset.view === v));
  ["submit","tasks","accounts","audit"].forEach(k => {
    document.getElementById("view-" + k).style.display = (k === v ? "block" : "none");
  });
  if (v === "submit") {
    // 已填好的表单不重复重建：切到别的页面再回来时保留输入内容与已选文件。
    // 只有首次进入、或账号增删/登录态变化/提交成功后（SUBMIT_DIRTY）才重建。
    if (!SUBMIT_BUILT || SUBMIT_DIRTY) {
      renderSubmit();
      SUBMIT_BUILT = true;
      SUBMIT_DIRTY = false;
    }
  } else if (v === "tasks") {
    OPEN_TASK_ID = null;
    renderTasks();
  } else if (v === "accounts") {
    renderAccounts();
  } else if (v === "audit") {
    renderAudit();
  }
}

/* ---------- 视图：提交 ---------- */
function renderSubmit() {
  const platforms = Object.keys(PLATFORM_LABEL).filter(p =>
    META.accounts.some(a => a.platform === p));

  if (!platforms.length) {
    document.getElementById("view-submit").innerHTML = `<div class="card">
      <h3>还没有可用账号</h3>
      <div class="sub">请先在「账号」页添加平台账号，并在这台机器上完成一次扫码登录。</div>
    </div>`;
    return;
  }

  const plats = platforms.map(p => {
    const accts = META.accounts.filter(a => a.platform === p);
    const info = pInfo(p);
    return `<div class="plat p-${p}" id="plat-${p}">
      <div class="plat-head">
        <input type="checkbox" id="on-${p}" onchange="togglePlat('${p}')">
        <span class="pdot">${PLATFORM_LABEL[p][0]}</span>
        <b>${PLATFORM_LABEL[p]}</b>
        <span class="tag">${accts.length} 个账号</span>
        <span id="st-${p}"></span>
      </div>
      <div class="plat-body">
        <div class="tip">${esc(info.tip || "")}${info.cover ? ` 　封面建议：${esc(info.cover)}。` : ""}</div>
        <div class="field"><label>发布账号（可多选，同平台多个账号会依次发布）</label>
          <div id="accts-${p}" style="display:flex;flex-wrap:wrap;gap:6px 16px;padding:2px 0">
            ${accts.map((a, i) => `<label style="display:flex;align-items:center;gap:6px;margin:0;font-weight:400">
              <input type="checkbox" class="acct-chk" value="${esc(a.alias)}" ${i === 0 ? "checked" : ""}
                onchange="updateAccountHint('${p}')" style="width:auto">
              ${esc(a.display_name || ("账号#" + a.id))}（${esc(a.login ? a.login.state_label : "状态未知")}）
            </label>`).join("")}
          </div></div>
        <div class="field"><label>标题（该平台单独填写）</label>
          <input id="title-${p}" maxlength="${info.title_limit || 80}"
            placeholder="不超过 ${info.title_limit || 80} 字"></div>
        <div class="statehint" id="sh-${p}"></div>
        <div class="field"><label>描述 / 正文</label>
          <textarea id="desc-${p}" placeholder="可留空，建议按平台习惯调整"></textarea></div>
        <div class="grid">
          <div class="field"><label>话题标签（逗号分隔，不加 # 也会自动处理）</label>
            <input id="tags-${p}" placeholder="品牌, 活动名"></div>
          <div class="field"><label>定时发布（可选，留空为立即发布）</label>
            <input id="schedule-${p}" type="datetime-local"></div>
        </div>
        ${p === "bilibili" ? `<div class="grid">
          <div class="field"><label>投稿分区（B站必填，投错分区会被限流）</label>
            <select id="tid-${p}">${BILI_TIDS.map(([id, name]) =>
              `<option value="${id}" data-id="${id}">${name}（tid ${id}）</option>`).join("")}
            </select></div>
          <div class="field"><label>封面说明</label>
            <div class="hint" style="padding-top:8px">封面统一用上面上传的那张。B站偏好 16:10 横版（1146×717），
              传 3:4 竖版会被自动裁剪，建议本次优先用横版封面。</div></div>
        </div>` : ""}
        ${p === "tencent" ? `<div class="grid">
          <div class="field"><label>短标题（可选）</label><input id="short-${p}"></div>
          <div class="field"><label>原创分类（可选）</label><input id="cat-${p}" placeholder="如：企业宣传"></div>
        </div>
        <div class="row" style="margin-bottom:12px">
          <label style="display:flex;align-items:center;gap:6px;margin:0">
            <input type="checkbox" id="draft-${p}" style="width:auto"> 仅存为草稿，不直接发布
          </label>
        </div>` : ""}
      </div>
    </div>`;
  }).join("");

  document.getElementById("view-submit").innerHTML = `
    <div class="card">
      <h3>提交发布任务</h3>
      <div class="sub">提交后立即进入发布队列，由这台机器串行发布到勾选的平台，无需审核。</div>
      <div class="field"><label>任务名称（仅内部识别用，不会发到平台）</label>
        <input id="task-title" placeholder="如：2026 春季新品宣传片"></div>
      <div class="grid">
        <div class="field"><label>视频文件</label>
          <input id="video" type="file" accept="video/*"></div>
        <div class="field"><label>竖版封面（可选，3:4，如 1080×1440）</label>
          <input id="cover" type="file" accept="image/*"></div>
      </div>
      <div class="field"><label>备注（自己看，可选）</label>
        <textarea id="task-note" placeholder="如：2026 春季新品宣传片，竖版 15 秒"></textarea></div>
    </div>
    <div class="card">
      <h3>发布平台</h3>
      <div class="sub">每个平台的标题、描述、标签建议分别填写，避免多平台同文案被判为机器发布。</div>
      ${plats}
      <button class="primary" style="margin-top:8px" onclick="submitTask(this)">提交并发布</button>
    </div>`;

  platforms.forEach(updateAccountHint);
}

/* 选中账号的登录态即时提示：避免"提交了才发现这个号根本没登录" */
const _STATE_WEIGHT = s => LOGIN_BLOCKED.includes(s) ? 0
  : s === "invalid" ? 1
  : ["stale", "unknown"].includes(s) ? 2 : 3;

function updateAccountHint(p) {
  const wrap = document.getElementById("accts-" + p);
  const tag = document.getElementById("st-" + p);
  const box = document.getElementById("sh-" + p);
  if (!tag || !box) return;

  const aliases = wrap ? [...wrap.querySelectorAll("input:checked")].map(el => el.value) : [];
  if (!aliases.length) {
    tag.innerHTML = "";
    box.className = "statehint on warn";
    box.textContent = "请至少选择一个发布账号";
    return;
  }
  const infos = aliases.map(al => ({ al, login: (acctOf(p, al) || {}).login })).filter(x => x.login);
  if (!infos.length) { tag.innerHTML = ""; box.className = "statehint"; box.innerHTML = ""; return; }

  // 取最严重的一个作为整体提示；多个账号时给一句汇总
  infos.sort((x, y) => _STATE_WEIGHT(x.login.state) - _STATE_WEIGHT(y.login.state));
  const worst = infos[0].login;
  const blocked = LOGIN_BLOCKED.includes(worst.state);
  const tone = worst.state === "ok" ? "ok"
             : (blocked || worst.state === "invalid") ? "err" : "warn";
  const needLink = blocked || ["invalid", "stale", "unknown"].includes(worst.state);
  tag.innerHTML = loginTag(worst);

  let text;
  if (infos.length === 1) {
    text = worst.hint;
  } else {
    const ready = infos.filter(x => ["ok", "unverified"].includes(x.login.state)).length;
    text = `已选 ${infos.length} 个账号，${ready} 个就绪。`;
    if (tone !== "ok") {
      const bad = infos.filter(x => !["ok", "unverified"].includes(x.login.state))
        .map(x => `${(acctOf(p, x.al) || {}).display_name || x.al}（${x.login.state_label}）`);
      text += `需处理：${bad.join("、")}。`;
    }
  }
  box.className = "statehint on " + tone;
  box.innerHTML = esc(text) +
    (needLink ? `<span class="lnk" onclick="goAccounts()">去账号页处理</span>` : "");
}

function togglePlat(p) {
  document.getElementById("plat-" + p)
    .classList.toggle("on", document.getElementById("on-" + p).checked);
}

async function submitTask(btn) {
  const title = document.getElementById("task-title").value.trim();
  const file = document.getElementById("video").files[0];
  if (!title) return toast("请填写任务名称", true);
  if (!file) return toast("请选择视频文件", true);

  const targets = [];
  for (const p of Object.keys(PLATFORM_LABEL)) {
    const box = document.getElementById("on-" + p);
    if (!box || !box.checked) continue;
    const wrap = document.getElementById("accts-" + p);
    const aliases = wrap ? [...wrap.querySelectorAll("input:checked")].map(el => el.value) : [];
    if (!aliases.length) return toast(`「${PLATFORM_LABEL[p]}」没有选择发布账号`, true);
    const sched = document.getElementById("schedule-" + p).value;
    const base = {
      platform: p,
      title: document.getElementById("title-" + p).value.trim() || title,
      desc: document.getElementById("desc-" + p).value.trim(),
      tags: document.getElementById("tags-" + p).value.trim(),
      schedule: sched ? sched.replace("T", " ") : "",
    };
    if (p === "tencent") {
      base.short_title = (document.getElementById("short-" + p)?.value || "").trim();
      base.category = (document.getElementById("cat-" + p)?.value || "").trim();
      base.as_draft = !!document.getElementById("draft-" + p)?.checked;
    }
    if (p === "bilibili") {
      base.tid = parseInt(document.getElementById("tid-" + p).value, 10);
    }
    // 同一个平台勾了几个账号，就各生成一条发布目标（后端按平台串行依次执行）
    for (const al of aliases) targets.push({ ...base, account: al });
  }
  if (!targets.length) return toast("请至少勾选一个平台", true);

  const fd = new FormData();
  fd.append("video", file);
  const cover = document.getElementById("cover").files[0];
  if (cover) fd.append("cover", cover);
  fd.append("payload", JSON.stringify({
    title, note: document.getElementById("task-note").value.trim(), targets
  }));

  btn.disabled = true; btn.textContent = "上传中…";
  try {
    const r = await api("/api/tasks", {method:"POST", body: fd});
    toast(`已提交，任务编号 #${r.task_id}，正在发布`);
    SUBMIT_DIRTY = true;   // 提交成功后清空表单：下次进入提交页重建为空白
    switchView("tasks");
  } catch (e) {
    toast(e.message, true);
    btn.disabled = false; btn.textContent = "提交并发布";
  }
}

/* ---------- 视图：任务记录 ---------- */
async function renderTasks() {
  OPEN_TASK_ID = null;   // 回到列表视图，详情关闭
  const tasks = await api("/api/tasks");
  const box = document.getElementById("view-tasks");
  if (!tasks.length) { box.innerHTML = `<div class="card"><div class="empty">还没有发布记录</div></div>`; return; }
  box.innerHTML = `<div class="card">
    <h3>发布记录</h3>
    <div class="sub">「已完成」表示 CLI 返回成功，仍建议到平台后台核对一次，确认没有重复或遗漏。</div>
    <table><thead><tr><th>编号</th><th>任务</th><th>平台</th><th>状态</th><th>提交人</th><th>时间</th><th></th></tr></thead>
    <tbody>${tasks.map(t => {
      const [label, cls] = TASK_STATUS[t.status] || [t.status, ""];
      return `<tr>
        <td>#${t.id}</td>
        <td>${esc(t.title)}</td>
        <td>${t.success_count}/${t.target_count} 成功</td>
        <td><span class="tag ${cls}">${label}</span></td>
        <td>${esc(t.created_by)}</td>
        <td>${esc(t.created_at)}</td>
        <td><button onclick="openTask(${t.id})">详情</button></td></tr>`;
    }).join("")}</tbody></table></div>`;
}

async function openTask(id) {
  OPEN_TASK_ID = id;   // 标记正在看详情：全局刷新不再把详情顶回列表
  const t = await api("/api/tasks/" + id);
  const hadSmsFocus = document.activeElement && document.activeElement.id === "sms-code";
  // 记录用户手动展开/收起的 <details>（执行输出、实际命令），重渲染后按 key 恢复，
  // 否则发布中的任务每 3 秒自动刷新会把已展开的内容又收回去。
  const openMap = {};
  document.querySelectorAll("#view-tasks details[data-k]").forEach(d => {
    openMap[d.dataset.k] = d.open;
  });
  const rows = t.targets.map(g => {
    const gk = esc(g.platform + ":" + g.account);
    const [label, cls] = TARGET_STATUS[g.status] || [g.status, ""];
    return `<div class="plat p-${g.platform}">
      <div class="plat-head"><span class="pdot">${(PLATFORM_LABEL[g.platform] || g.platform)[0]}</span><b>${PLATFORM_LABEL[g.platform] || g.platform}</b>
        <span class="tag">${esc(g.account)}</span>
        <span class="tag ${cls}">${label}</span>
        ${g.status === "failed" && g.login ? loginTag(g.login) : ""}
        ${g.platform === "bilibili" && g.tid ? `<span class="tag">分区 ${esc(BILI_TID_NAME[g.tid] || g.tid)}</span>` : ""}
        ${g.attempt > 1 ? `<span class="tag">第 ${g.attempt} 次尝试</span>` : ""}</div>
      <div style="font-size:13px;margin-bottom:6px">${esc(g.title)}</div>
      <div class="hint">${esc(g.schedule) || "立即发布"}　开始 ${esc(g.started_at) || "-"}　结束 ${esc(g.finished_at) || "-"}</div>
      ${g.error ? `<pre>${esc(g.error)}</pre>` : ""}
      ${g.failure_hint ? `<div class="statehint on err">失败原因与登录态有关：${esc(g.failure_hint)}
        <span class="lnk" onclick="goAccounts()">去账号页处理</span></div>` : ""}
      ${(g.output || g.status === "running")
        ? `<details data-k="out:${gk}" ${g.status === "running" ? "open" : ""}><summary>执行输出${g.status === "running" ? "（实时刷新中）" : ""}</summary><pre>${esc(g.output) || "等待输出…"}</pre></details>`
        : ""}
      <details data-k="cmd:${gk}"><summary>实际命令</summary><pre>${esc(g.command)}</pre></details>
    </div>`;
  }).join("");

  const [label, cls] = TASK_STATUS[t.status] || [t.status, ""];
  const running = t.targets.find(g => g.status === "running");
  const waiting = !!(running && running.needs_code === 1);
  document.getElementById("view-tasks").innerHTML = `
    <div class="card"><h3>任务 #${t.id} ${esc(t.title)}
      <span class="tag ${cls}" style="margin-left:6px">${label}</span></h3>
      <div class="sub">提交人 ${esc(t.created_by)}，${esc(t.created_at)}
        ${t.note ? `；备注：${esc(t.note)}` : ""}</div>
      ${running ? `<div class="alertbox">
        <b>${waiting ? "需要短信验证码，请立即填写" : "短信验证码（备用）"}</b>
        <div class="hint" style="margin-top:4px">${
          waiting
            ? `平台已向 ${esc(PLATFORM_LABEL[running.platform] || running.platform)} 账号绑定的手机号发送验证码，填入后几秒内会继续发布。超过 ${META.settings.sms_wait_seconds} 秒不填会中断。`
            : `任务正在执行。如果平台弹出验证码，这里填入的码会自动被使用；平台没要求就不用管。`
        }</div>
        <div class="row" style="margin-top:10px">
          <input id="sms-code" inputmode="numeric" maxlength="8" placeholder="${waiting ? "6 位验证码" : "等平台要求后再填"}"
            value="${esc(SMS_CODE)}" oninput="SMS_CODE=this.value" ${waiting ? "" : "disabled"}>
          <button class="primary" onclick="submitCode(${t.id})" ${waiting ? "" : "disabled"}>提交验证码</button>
        </div></div>` : ""}
      ${rows}
      <div class="row" style="margin-top:12px">
        ${META.permissions.operate && ["failed","partial"].includes(t.status)
          ? `<button class="primary" onclick="retryTask(${t.id})">重试失败项</button>` : ""}
        <button onclick="switchView('tasks')">返回列表</button>
      </div></div>`;

  // 恢复用户之前手动展开/收起的折叠块（按 key 对齐，避免自动刷新把它们重置）
  document.querySelectorAll("#view-tasks details[data-k]").forEach(d => {
    if (d.dataset.k in openMap) d.open = openMap[d.dataset.k];
  });

  // 发布中的任务自动刷新，方便直接看到进度和报错
  const smsEl = document.getElementById("sms-code");
  if (hadSmsFocus && smsEl) smsEl.focus();
  clearTimeout(window._taskTimer);
  if (["running", "queued", "approved"].includes(t.status)) {
    window._taskTimer = setTimeout(() => {
      // 仍停在这条详情上才刷新；若已返回列表或切走，就不再重开详情
      if (CURRENT === "tasks" && OPEN_TASK_ID === id) openTask(id).catch(() => {});
    }, 3000);
  }
}

async function retryTask(id) {
  try { await api(`/api/tasks/${id}/retry`, {method:"POST"}); toast("已重新排队"); switchView("tasks"); }
  catch (e) { toast(e.message, true); }
}

/* 短信验证码：交给还在运行的上传进程 */
async function submitCode(taskId) {
  const el = document.getElementById("sms-code");
  if (!el) return;
  const code = (el.value || "").trim();
  if (!/^\d{4,8}$/.test(code)) { toast("请输入 4–8 位数字验证码", true); return; }
  el.disabled = true;
  try {
    await api(`/api/tasks/${taskId}/verify-code`, {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify({code})});
    el.value = "";
    SMS_CODE = "";
    toast("验证码已提交，正在验证…");
    openTask(taskId);
  } catch (e) {
    toast(e.message, true);
    el.disabled = false;
  }
}

/* 发布设置：有头模式 + 等待验证码时长 */
async function saveSettings() {
  const headed = document.getElementById("set-headed").checked;
  const wait = parseInt(document.getElementById("set-wait").value, 10) || 240;
  const upwait = parseInt(document.getElementById("set-upload-wait").value, 10) || 300;
  const autoc = document.getElementById("set-autocheck").checked;
  const autoh = parseInt(document.getElementById("set-autocheck-hours").value, 10) || 24;
  try {
    META.settings = await api("/api/settings", {method:"POST",
      headers:{"Content-Type":"application/json"},
      body: JSON.stringify({headed, sms_wait_seconds: wait, upload_wait_seconds: upwait,
        auto_check_enabled: autoc, auto_check_hours: autoh})});
    toast("设置已保存");
  } catch (e) { toast(e.message, true); }
}

/* ---------- 视图：账号 ---------- */
function scrollAcct(p) {
  const el = document.getElementById("acct-plat-" + p);
  if (el) el.scrollIntoView({behavior: "smooth", block: "start"});
}

/* 单个账号行：状态 + 依据 + 该平台专属的下一步动作 */
function acctRow(a, canLogin) {
  const lg = a.login || {};
  const btns = [];
  if (canLogin) {
    btns.push(`<button class="${lg.state === "ok" ? "" : "primary"}"
      onclick="openLoginModal(${a.id}, true)">扫码登录</button>`);
  }
  if (canLogin) {
    // 识别默认只读本地文件；这个按钮才真的到平台在线确认一次
    btns.push(`<button onclick="checkAcct(${a.id}, this)">在线校验</button>`);
  }
  if (META.permissions.manage) {
    btns.push(`<button onclick="deleteAcct(${a.id})">删除</button>`);
  }
  const meta = [];
  if (lg.cookie_updated_at) meta.push(`登录文件 ${esc(lg.cookie_updated_at)} 更新`);
  if (lg.last_check_at && lg.cookie_exists) meta.push(`上次在线校验 ${esc(lg.last_check_at)}`);
  if (!lg.cookie_exists) meta.push("本机没有该账号的登录文件");
  return `<tr>
    <td>${esc(a.display_name || ("账号#" + a.id))}
      ${a.owner ? `<div class="hint">${esc(a.owner)}</div>` : ""}</td>
    <td>${loginTag(lg)}
      <div class="hint" style="margin-top:5px">${esc(lg.hint || "")}</div>
      ${meta.length ? `<div class="hint">${meta.join("　·　")}</div>` : ""}</td>
    <td><div class="row">${btns.join("")}</div></td>
  </tr>`;
}

async function renderAccounts() {
  const accounts = await api("/api/accounts");
  ACCOUNTS = accounts;
  updateAccountBadge(accounts);
  const canLogin = META.permissions.operate;
  const order = Object.keys(PLATFORM_LABEL);
  const problems = accounts.filter(a => a.login && !["ok", "unverified"].includes(a.login.state));

  const chips = order.map(p => {
    const list = accounts.filter(a => a.platform === p);
    const ready = list.filter(a => ["ok", "unverified"].includes(a.login.state)).length;
    const bad = list.filter(a => !["ok", "unverified"].includes(a.login.state));
    const tone = !list.length ? "" : !bad.length ? "ok"
      : bad.some(a => ["invalid", "broken"].includes(a.login.state)) ? "err" : "warn";
    const sub = !list.length ? "添加后即可识别"
      : bad.length ? `${bad[0].login.state_label}：${bad[0].display_name || ("账号#" + bad[0].id)}`
      : "全部可用";
    return `<div class="chip p-${p}" onclick="scrollAcct('${p}')">
      <b><span class="pdot sm">${PLATFORM_LABEL[p][0]}</span>${PLATFORM_LABEL[p]}</b>
      <div class="st"><span class="dot ${tone}"></span>${list.length ? `${ready}/${list.length} 可用` : "暂无账号"}</div>
      <div class="hint" style="margin-top:6px">${esc(sub)}</div>
    </div>`;
  }).join("");

  const overview = problems.length ? `<div class="alertbox">
      <b>${problems.length} 个账号需要处理</b>
      <div class="hint" style="margin-top:5px">${problems.map(a =>
        `${PLATFORM_LABEL[a.platform]} · ${esc(a.display_name || ("账号#" + a.id))}：${esc(a.login.state_label)}`
      ).join("　｜　")}</div>
      <div class="hint" style="margin-top:4px">到下面对应平台卡片点「扫码登录」，处理完回来会自动重新识别。</div>
    </div>`
    : accounts.length ? `<div class="statehint on ok">已识别的账号登录态都正常，可以直接提交发布任务。</div>`
    : `<div class="statehint on warn">还没有任何账号。请先在下方「添加账号」里加一个，再用手机扫码登录。</div>`;

  const groups = order.map(p => {
    const list = accounts.filter(a => a.platform === p);
    const ready = list.filter(a => ["ok", "unverified"].includes(a.login.state)).length;
    const badge = !list.length ? `<span class="tag">暂无账号</span>`
      : ready === list.length ? `<span class="tag ok">${ready}/${list.length} 可用</span>`
      : `<span class="tag warn">${ready}/${list.length} 可用</span>`;
    const body = list.length
      ? `<table><thead><tr><th style="width:24%">账号</th>
           <th>登录态（自动识别）</th><th style="width:28%">操作</th></tr></thead>
           <tbody>${list.map(a => acctRow(a, canLogin)).join("")}</tbody></table>`
      : `<div class="empty" style="padding-bottom:14px">还没有${PLATFORM_LABEL[p]}账号${
          META.permissions.manage ? "，添加后这里会自动识别登录态" : "，请联系管理员添加"}</div>
         ${META.permissions.manage
           ? `<div style="text-align:center"><button onclick="jumpAdd('${p}')">添加${PLATFORM_LABEL[p]}账号</button></div>`
           : ""}`;
    return `<div class="card p-${p}" id="acct-plat-${p}">
      <h3><span class="pdot">${PLATFORM_LABEL[p][0]}</span>${PLATFORM_LABEL[p]} ${badge}</h3>
      <div class="sub">${esc(pInfo(p).tip || "")}</div>
      ${body}
    </div>`;
  }).join("");

  document.getElementById("view-accounts").innerHTML = `
    <div class="card">
      <h3>登录态总览</h3>
      <div class="sub">打开页面即自动识别：读本机 cookies 目录里的登录文件，叠加最近一次在线校验结果，不用先点按钮。
        识别只做判断、不发请求；想立刻确认某个账号，点该账号行里的「在线校验」，会真启动一次无头浏览器到平台验证。
        后台也会按「发布设置」里的间隔自动校验。</div>
      <div class="chips">${chips}</div>
      ${overview}
      <button onclick="refreshAccounts(this)">重新识别</button>
    </div>
    ${groups}
    ${META.permissions.manage ? `<div class="card" id="card-add">
      <h3>添加账号</h3>
      <div class="sub">添加后点该账号的「扫码登录」，二维码会直接显示在页面上，用对应平台的手机 App 扫即可。</div>
      <div class="grid">
        <div class="field"><label>平台</label><select id="new-platform">
          ${Object.entries(PLATFORM_LABEL).map(([k,v]) => `<option value="${k}">${v}</option>`).join("")}
        </select></div>
        <div class="field"><label>显示名</label><input id="new-name"></div>
      </div>
      <div class="field"><label>负责人</label><input id="new-owner"></div>
      <button class="primary" onclick="addAcct()">添加</button>
    </div>` : ""}
    ${META.permissions.manage ? `<div class="card">
      <h3>发布设置</h3>
      <div class="sub">抖音、快手首次发布或触发风控时会要求短信验证码。开启窗口后，浏览器会显示出来，
        既能在页面填验证码，也能直接在窗口里人工完成验证。</div>
      <div class="field"><label style="display:flex;gap:8px;align-items:center;color:inherit;font-size:14px">
        <input type="checkbox" id="set-headed" ${META.settings.headed ? "checked" : ""}
          style="width:auto;margin:0"> 发布时显示浏览器窗口（推荐）</label></div>
      <div class="field" style="max-width:260px"><label>等待验证码的最长秒数</label>
        <input id="set-wait" type="number" min="30" max="1800" value="${META.settings.sms_wait_seconds}"></div>
      <div class="field" style="max-width:260px"><label>上传阶段最长秒数（超过则中断）</label>
        <input id="set-upload-wait" type="number" min="60" max="1800" value="${META.settings.upload_wait_seconds}"></div>
      <div class="sub" style="margin-top:14px">后台每隔一段时间自动用无头浏览器校验一次登录态，
        5 个平台轮流跑、不弹窗，有发布任务时自动让路。发现失效会在账号页标红并记入审计日志。</div>
      <div class="field"><label style="display:flex;gap:8px;align-items:center;color:inherit;font-size:14px">
        <input type="checkbox" id="set-autocheck" ${META.settings.auto_check_enabled ? "checked" : ""}
          style="width:auto;margin:0"> 自动检查登录态</label></div>
      <div class="field" style="max-width:260px"><label>自动检查间隔（小时）</label>
        <input id="set-autocheck-hours" type="number" min="1" max="168" value="${META.settings.auto_check_hours}"></div>
      ${META.settings.auto_check_last_run ? `<div class="sub">上次自动检查：${esc(META.settings.auto_check_last_run)}</div>` : ""}
      <button class="primary" onclick="saveSettings()">保存设置</button>
    </div>` : ""}`;
}

function jumpAdd(p) {
  const sel = document.getElementById("new-platform");
  if (!sel) return;
  sel.value = p;
  document.getElementById("card-add").scrollIntoView({behavior: "smooth", block: "start"});
  setTimeout(() => document.getElementById("new-name")?.focus(), 300);
}

/* 手动在线校验：真启动一次无头浏览器到平台确认，结果写回后自动刷新账号页 */
async function checkAcct(id, btn) {
  if (btn) { btn.disabled = true; btn.textContent = "校验中…"; }
  try {
    await api(`/api/accounts/${id}/check`, {method:"POST"});
  } catch (e) {
    toast(e.message, true);
    if (btn) { btn.disabled = false; btn.textContent = "在线校验"; }
    return;
  }
  toast("已开始在线校验（约 10–30 秒）…");
  const before = (ACCOUNTS.find(a => a.id === id) || {}).login || {};
  clearInterval(window._acctCheckTimer);
  let waited = 0;
  window._acctCheckTimer = setInterval(async () => {
    waited += 3000;
    let list;
    try { list = await api("/api/accounts"); } catch { return; }
    const now = (list.find(a => a.id === id) || {}).login || {};
    // last_check_at 变了说明后台已写回结果
    if (now.last_check_at !== before.last_check_at || waited >= 36000) {
      clearInterval(window._acctCheckTimer);
      try {
        META = await api("/api/meta");
        SUBMIT_DIRTY = true;
        if (CURRENT === "accounts") await renderAccounts();
      } catch {}
      toast(now.last_check_at !== before.last_check_at
        ? "在线校验完成，登录态已更新" : "校验较慢，请稍后再刷新查看");
    }
  }, 3000);
}

async function refreshAccounts(btn, quiet) {
  if (btn) { btn.disabled = true; btn.textContent = "识别中…"; }
  try {
    META = await api("/api/meta");
    SUBMIT_DIRTY = true;   // 账号变化后，下次进入提交页重建账号列表
    await renderAccounts();
    if (!quiet) toast("已重新识别 5 个平台的登录态");
  } catch (e) { toast(e.message, true); }
}

async function addAcct() {
  const display_name = document.getElementById("new-name").value.trim();
  if (!display_name) { toast("请填写显示名", true); return; }
  const body = {
    platform: document.getElementById("new-platform").value,
    display_name,
    owner: document.getElementById("new-owner").value.trim(),
  };
  try {
    await api("/api/accounts", {method:"POST",
      headers:{"Content-Type":"application/json"}, body: JSON.stringify(body)});
    toast("已添加，点「扫码登录」用手机扫码");
    META = await api("/api/meta");
    SUBMIT_DIRTY = true;   // 账号变化后，下次进入提交页重建账号列表
    renderAccounts();
  } catch (e) { toast(e.message, true); }
}

async function deleteAcct(id) {
  const a = ACCOUNTS.find(x => x.id === id) || {};
  const name = a.display_name || ("账号#" + id);
  if (!confirm(`确定删除账号「${name}」？\n会同时删除它的本地登录文件，且不可恢复。`)) return;
  try {
    await api(`/api/accounts/${id}`, {method: "DELETE"});
    toast(`已删除账号「${name}」`);
    META = await api("/api/meta");
    SUBMIT_DIRTY = true;   // 账号变化后，下次进入提交页重建账号列表
    await renderAccounts();
  } catch (e) { toast(e.message, true); }
}

/* ---------- 扫码登录弹层 ---------- */
function openLoginModal(accountId, showWindow) {
  closeLoginModal();
  const acct = ACCOUNTS.find(a => a.id === accountId) || {};
  const platform = PLATFORM_LABEL[acct.platform] || "";
  const isBili = acct.platform === "bilibili";
  const el = document.createElement("div");
  el.id = "login-modal";
  el.className = "overlay";
  el.innerHTML = `<div class="modal">
    <h3>扫码登录 · ${esc(platform)} ${esc(acct.display_name || "")}</h3>
    <div class="sub" id="lm-msg">${isBili ? "正在向 B站获取二维码…" : "正在启动浏览器…"}</div>
    <div class="qrbox" id="lm-qr">
      <div class="ph">${isBili
        ? "正在向 B站申请二维码…"
        : "正在打开登录页并获取二维码<br>首次启动浏览器大约需要 10–20 秒"}</div>
    </div>
    <div class="hint" style="margin-bottom:12px">${isBili
      ? "用手机上的 <b>B站 App</b> 扫上方二维码，并在手机上确认登录。"
      : `桌面会同时打开一个浏览器窗口，<b>请不要关闭它</b>，登录成功后它会自动关闭。扫码请扫上方网页里的二维码。`}</div>
    <div class="row" id="lm-actions">
      <button onclick="cancelLogin(${accountId})">取消登录</button>
      <button onclick="closeLoginModal()">关掉弹层（后台继续）</button>
    </div>
  </div>`;
  document.body.appendChild(el);

  api(`/api/accounts/${accountId}/login`, {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({show_window: !!showWindow}),
  }).catch(e => setLoginMsg(e.message));

  LOGIN_POLL = setInterval(() => pollLogin(accountId, showWindow), 800);
  pollLogin(accountId, showWindow);
}

function setLoginMsg(text) {
  const el = document.getElementById("lm-msg");
  if (el) el.textContent = text;
}

function closeLoginModal() {
  if (LOGIN_POLL) { clearInterval(LOGIN_POLL); LOGIN_POLL = null; }
  const el = document.getElementById("login-modal");
  if (el) el.remove();
}

async function pollLogin(accountId, showWindow) {
  let s;
  try { s = await api(`/api/accounts/${accountId}/login-state`); }
  catch { return; }

  const msg = document.getElementById("lm-msg");
  const qr = document.getElementById("lm-qr");
  const actions = document.getElementById("lm-actions");
  if (!msg || !qr) { closeLoginModal(); return; }

  if (s.qrcode) {
    if (!qr.querySelector("img")) {
      qr.innerHTML = `<img alt="登录二维码"><div class="ph">用手机 App 扫一扫<br>扫码后请在手机上点确认</div>`;
    }
    const qrImg = qr.querySelector("img");
    if (qrImg.dataset.src !== s.qrcode) {          // 二维码刷新时同步更新
      qrImg.src = s.qrcode;
      qrImg.dataset.src = s.qrcode;
    }
  } else if (qr.querySelector("img")) {
    // 后端在超时 / 取消 / 失败时会清空 qrcode，页面不能继续挂着那张已经过期的二维码
    qr.innerHTML = `<div class="ph">二维码已失效</div>`;
  }

  const spent = s.elapsed ? `（已等待 ${s.elapsed} 秒）` : "";
  const mayExpire = s.status === "waiting" && (s.elapsed || 0) > 90;
  setLoginMsg(s.message + spent +
    (mayExpire ? "　二维码有效期有限，扫不动就点下面「取消并重扫」" : ""));

  if (s.status === "success") {
    if (LOGIN_POLL) { clearInterval(LOGIN_POLL); LOGIN_POLL = null; }
    qr.innerHTML = `<div class="ph" style="color:var(--ok);font-size:15px">登录成功</div>`;
    setLoginMsg("登录态已保存，页面会自动重新识别");
    setActions(actions, `<button class="primary"
      onclick="closeLoginModal(); switchView('accounts'); refreshAccounts(null, true);">完成</button>`);
    toast("登录成功");
  } else if (s.status === "failed") {
    if (LOGIN_POLL) { clearInterval(LOGIN_POLL); LOGIN_POLL = null; }
    setLoginMsg(s.message);
    if (!qr.querySelector("img")) qr.innerHTML = `<div class="ph">没有可用的二维码</div>`;
    setActions(actions, `
      <button class="primary" onclick="restartLogin(${accountId})">重新获取二维码</button>
      <button onclick="closeLoginModal()">关闭</button>`);
  } else if (s.status === "waiting" || s.status === "running") {
    setActions(actions, `
      <button onclick="cancelLogin(${accountId})">${s.cancelling ? "正在取消…" : "取消并重扫"}</button>
      <button onclick="closeLoginModal()">关掉弹层（后台继续）</button>`);
  }
}

/* 每 0.8 秒刷新一次，按钮区只在内容真的变了才重绘，
   否则用户点下去的那一瞬间元素被替换，点击会被吞掉。 */
function setActions(el, html) {
  if (!el || el._sig === html) return;
  el.innerHTML = html;
  el._sig = html;
}

async function cancelLogin(accountId) {
  try {
    await api(`/api/accounts/${accountId}/login/cancel`, {method: "POST"});
    setLoginMsg("正在取消登录，稍等一两秒…");
  } catch (e) { toast(e.message, true); }
}

/* 取消 → 等后台协程真正退出（它会关浏览器、放锁）→ 再重新发起，
   否则立刻重开会被 409「正在登录中」挡住。 */
async function restartLogin(accountId) {
  try { await api(`/api/accounts/${accountId}/login/cancel`, {method: "POST"}); } catch (e) {}
  for (let i = 0; i < 12; i++) {
    await new Promise(r => setTimeout(r, 700));
    let s = null;
    try { s = await api(`/api/accounts/${accountId}/login-state`); } catch { break; }
    if (!s || !["running", "waiting"].includes(s.status)) break;
  }
  openLoginModal(accountId, true);
}

/* ---------- 视图：审计 ---------- */
async function renderAudit() {
  const logs = await api("/api/audit");
  document.getElementById("view-audit").innerHTML = `<div class="card">
    <h3>操作日志</h3><div class="sub">谁在什么时候提交、发布、重试了什么，全部留痕。</div>
    <table><thead><tr><th>时间</th><th>操作人</th><th>动作</th><th>对象</th><th>说明</th></tr></thead>
    <tbody>${logs.map(l => `<tr><td>${esc(l.ts)}</td><td>${esc(l.actor)}</td>
      <td>${esc(l.action)}</td><td>${esc(l.object)}</td>
      <td style="color:var(--muted)">${esc(l.detail)}</td></tr>`).join("")}</tbody></table></div>`;
}

/* ---------- 启动 ---------- */
document.getElementById("lg-pass").addEventListener("keydown", e => {
  if (e.key === "Enter") doLogin();
});
boot();
setInterval(() => {
  if (!ME) return;
  // 只在任务列表（未打开任何详情）时刷新；详情页有自己的 3 秒刷新节奏
  if (CURRENT === "tasks" && OPEN_TASK_ID === null) renderTasks().catch(() => {});
}, 8000);
