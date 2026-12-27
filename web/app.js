/* ProjectHub 前端：原生 JS，无构建步骤。所有数据通过 JSON API 实时读取。 */

const STATUSES = ["待规划", "待执行", "进行中", "待审查", "需返工", "待体验", "阻塞", "已完成", "已取消", "待核实"];
const EDIT_STATUSES = ["待规划", "待执行", "进行中", "待审查", "待体验", "阻塞", "已完成", "已取消"];

function deliveryLabel(value) {
  return value === "standard" ? "正式" : "轻量";
}

// 导入的「待核实」不在可编辑列表里，但必须如实显示当前值，不能被下拉框吞成「待规划」。
function statusOptions(current) {
  const list = EDIT_STATUSES.includes(current) ? EDIT_STATUSES : [current, ...EDIT_STATUSES];
  return list.map(
    (s) => `<option value="${escapeHtml(s)}" ${s === current ? "selected" : ""}>${escapeHtml(s)}</option>`
  ).join("");
}
const PROJECT_NAMES = {};

const state = {
  projects: [],
  agents: [],
  overview: null,
  tasks: [],
  handoffs: [],
  currentView: "overview",
  taskPolicy: false,
  allowAiDelete: false,
  allowDesktopNotifications: true,
  latestByProject: {},
  loadingTasks: false,
  loadingOverview: false,
  loadingHandoffs: false,
  loadingRecent: false,
  overviewSignature: "",
  tasksSignature: "",
  handoffsSignature: "",
  editing: null,
  pollTimer: null,
  pollFailures: 0,
  consumerId: `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 9)}`,
  themeChoice: "system",
  recentCount: 5,
  recentProject: "",
  recentPool: [],
  health: null,
  undo: new Map(),
  undoTimer: null,
  pendingStatus: new Map(),
  bulkReviewTasks: [],
  bulkReviewBusy: false,
  errorUntil: 0,
};

const COMMENT_DRAFTS = new Map();
let EDITING_COMMENT = null;

const POLL_MS = 5000;
const POLL_MAX_MS = 30000;

const THEME_KEY = "projecthub.theme";
const RECENT_COUNT_KEY = "projecthub.recent.count";
const RECENT_PROJECT_KEY = "projecthub.recent.project";
const THEME_VALUES = ["system", "light", "dark"];
const RECENT_MIN = 1;
const RECENT_MAX = 99;

// 任务栏「直接完成」的撤回窗口；只保证当前页面内有效。
const UNDO_WINDOW_MS = 10000;
// 轮询成功会调用 clearError；错误提示至少停留这么久，避免一闪而过。
const ERROR_MIN_VISIBLE_MS = 4000;
// 默认排序：待审查最前，进行中第二，其余沿用接口的更新时间倒序。
const STATUS_SORT_GROUP = { "待审查": 0, "进行中": 1 };
const COMPLETABLE_STATUSES = ["待规划", "待执行", "进行中", "待审查", "待体验", "阻塞", "待核实"];

function clampRecentCount(value) {
  const count = Number.parseInt(value, 10);
  if (!Number.isFinite(count)) return state.recentCount || 5;
  return Math.min(RECENT_MAX, Math.max(RECENT_MIN, count));
}
const darkQuery = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

function readPreference(key, fallback = "") {
  try { return localStorage.getItem(key) ?? fallback; } catch (err) { return fallback; }
}

function writePreference(key, value) {
  try {
    if (value === null || value === undefined || value === "") localStorage.removeItem(key);
    else localStorage.setItem(key, String(value));
  } catch (err) { /* 隐私模式：仅本次会话生效 */ }
}

function resolvedTheme(choice) {
  if (choice === "light" || choice === "dark") return choice;
  return darkQuery && darkQuery.matches ? "dark" : "light";
}

function applyTheme(choice, persist = true) {
  const safe = THEME_VALUES.includes(choice) ? choice : "system";
  state.themeChoice = safe;
  const root = document.documentElement;
  root.dataset.theme = resolvedTheme(safe);
  root.dataset.themeChoice = safe;
  const select = document.getElementById("theme-select");
  if (select) select.value = safe;
  if (persist) writePreference(THEME_KEY, safe);
}

function initTheme() {
  const stored = readPreference(THEME_KEY, "system");
  applyTheme(THEME_VALUES.includes(stored) ? stored : "system", false);
  const onSystemChange = () => {
    if (state.themeChoice === "system") applyTheme("system", false);
  };
  if (darkQuery) {
    if (darkQuery.addEventListener) darkQuery.addEventListener("change", onSystemChange);
    else if (darkQuery.addListener) darkQuery.addListener(onSystemChange);
  }
}

function initRecentPreferences() {
  state.recentCount = clampRecentCount(readPreference(RECENT_COUNT_KEY, "5"));
  state.recentProject = readPreference(RECENT_PROJECT_KEY, "") || "";
  const countInput = document.getElementById("recent-count");
  if (countInput) countInput.value = String(state.recentCount);
}

function openDialog(dialog, trigger) {
  dialog._trigger = trigger || document.activeElement;
  dialog.showModal();
}

function installDialogFocus() {
  document.querySelectorAll("dialog").forEach((dialog) => {
    dialog.addEventListener("close", () => {
      if (document.querySelector("dialog[open]")) return;
      const trigger = dialog._trigger;
      if (trigger && trigger.isConnected) {
        trigger.focus({ preventScroll: true });
      }
    });
  });
}

function recentProjectName(projectId) {
  const project = state.projects.find((p) => p.id === projectId);
  return project ? project.name : projectId;
}

/* ---------- 基础工具 ---------- */

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

function fileUrl(path) {
  return "/api/file?path=" + encodeURIComponent(path);
}

function openFile(path) {
  if (!path) return;
  window.open(fileUrl(path), "_blank", "noopener");
}

function showError(message) {
  const banner = document.getElementById("error-banner");
  document.getElementById("error-text").textContent = message || "未知错误";
  banner.hidden = false;
  state.errorUntil = Date.now() + ERROR_MIN_VISIBLE_MS;
}

function clearError() {
  if (Date.now() < (state.errorUntil || 0)) return;
  document.getElementById("error-banner").hidden = true;
}

let toastTimer = null;
function toast(message, bad = false) {
  const el = document.getElementById("toast");
  el.textContent = message;
  el.classList.toggle("bad", bad);
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3200);
}

async function api(path, options = {}) {
  const { method = "GET", body, headers: extraHeaders = {} } = options;
  const headers = { ...extraHeaders };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET") headers["X-ProjectHub"] = "1";
  let response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
  } catch (err) {
    throw new Error("无法连接 ProjectHub 服务，请确认服务仍在运行。");
  }
  let data = null;
  try {
    data = await response.json();
  } catch (err) {
    throw new Error(`服务返回了非 JSON 响应（HTTP ${response.status}）`);
  }
  if (!response.ok || data.ok === false) {
    const message = data?.error?.message || `请求失败（HTTP ${response.status}）`;
    const error = new Error(message);
    error.code = data?.error?.code || "";
    error.details = data?.error?.details;
    throw error;
  }
  return data;
}

function statusBadge(status) {
  return `<span class="status s-${escapeHtml(status)}">${escapeHtml(status)}</span>`;
}

function repoBlock(repo) {
  const git = repo.git || {};
  let badge = "";
  if (!repo.exists) {
    badge = `<span class="badge bad">路径不存在</span>`;
  } else if (!git.is_repo) {
    badge = `<span class="badge muted">非 Git 仓库</span>`;
  } else if (!git.available) {
    badge = `<span class="badge bad">读取失败</span>`;
  } else if (git.dirty) {
    badge = `<span class="badge warn">脏 · ${git.change_count} 项未提交</span>`;
  } else {
    badge = `<span class="badge ok">工作区干净</span>`;
  }
  const branch = git.available ? `<span class="badge">${escapeHtml(git.branch || "?")}</span>` : "";
  const commit = git.available
    ? `<span class="commit" title="${escapeHtml(git.last_commit_subject || "")}">${escapeHtml(git.head_short || "")} · ${escapeHtml(git.last_commit_time || "")} ${escapeHtml(git.last_commit_subject || "")}</span>`
    : (git.error ? `<span class="commit" style="color:var(--danger)">${escapeHtml(git.error)}</span>` : "");
  return `
    <div class="repo">
      <div class="repo-row">
        <span class="repo-name">${escapeHtml(repo.name)}</span>
        ${badge}${branch}
      </div>
      <div class="path">${escapeHtml(repo.path)}</div>
      ${commit}
    </div>`;
}

function projectCard(project) {
  const counts = project.task_counts || { total: 0, in_progress: 0, in_review: 0, done: 0 };
  const repos = (project.repos || []).map(repoBlock).join("");
  const noRepo = (project.repos || []).length === 0
    ? `<div class="repo"><div class="repo-row"><span class="badge muted">该项目当前没有登记 Git 仓库（实际不是 Git 项目）</span></div></div>`
    : "";
  const issues = (project.issues || []).length
    ? `<ul class="issues">${project.issues.map((i) => `<li>${escapeHtml(i)}</li>`).join("")}</ul>`
    : "";
  const h = project.handoff || {};
  let handoff;
  if (h.mode === "structured") {
    handoff = `<span class="badge ${h.exists ? "ok" : "bad"}">${h.exists ? "结构化交接" : "结构化交接目录缺失"} · AI-HANDOFF</span>`;
  } else if (h.mode === "brief") {
    handoff = `<span class="badge warn">已接入单文件简报${h.brief_count ? `（${h.brief_count}）` : ""}</span>`;
  } else {
    handoff = `<span class="badge muted">未接入 AI-HANDOFF</span>`;
  }
  return `
    <article class="project-card ${project.configured ? "" : "is-unconfigured"}">
      <div class="project-head">
        <div>
          <div class="project-name">${escapeHtml(project.name)} <span class="project-id">${escapeHtml(project.id)}</span></div>
          <div class="muted">${escapeHtml(project.description || "")}</div>
        </div>
        <span class="badge ${project.configured ? "ok" : "bad"}">${project.configured ? "已配置" : "待配置"}</span>
      </div>
      <div class="path">${escapeHtml(project.root || "(未配置路径)")}</div>
      ${repos}${noRepo}
      <div>${handoff}</div>
      <div class="project-stats">
        <span>任务 <strong>${counts.total}</strong></span>
        <span>进行中 <strong>${counts.in_progress}</strong></span>
        <span>待审查 <strong>${counts.in_review}</strong></span>
        <span>已完成 <strong>${counts.done}</strong></span>
      </div>
      <div class="muted">最近活动：${escapeHtml(project.last_activity || "暂无")}</div>
      ${issues}
    </article>`;
}

async function loadSettings() {
  const unregistered = document.getElementById("allow-unregistered");
  const aiDelete = document.getElementById("allow-ai-delete");
  const desktopNotify = document.getElementById("allow-desktop-notifications");
  try {
    const data = await api("/api/settings");
    const policy = data.settings?.task_policy || {};
    state.taskPolicy = Boolean(policy.allow_unregistered_projects);
    state.allowAiDelete = Boolean(policy.allow_ai_delete);
    state.requireScopes = Boolean(policy.require_scopes);
    state.allowDesktopNotifications = policy.allow_desktop_notifications !== false;
    if (Array.isArray(data.settings?.agents)) {
      state.agents = data.settings.agents;
      renderAgentSettings();
      populateAgentSelects();
    }
    const requireScopes = document.getElementById("require-scopes");
    if (unregistered) { unregistered.checked = state.taskPolicy; unregistered.disabled = false; }
    if (aiDelete) { aiDelete.checked = state.allowAiDelete; aiDelete.disabled = false; }
    if (requireScopes) { requireScopes.checked = state.requireScopes; requireScopes.disabled = false; }
    if (desktopNotify) { desktopNotify.checked = state.allowDesktopNotifications; desktopNotify.disabled = false; }
    syncSecurityMode();
  } catch (err) {
    for (const el of [unregistered, aiDelete]) {
      if (!el) continue;
      el.disabled = true;
      el.title = `设置读取失败：${err.message}`;
    }
  }
}

function syncSecurityMode() {
  const mode = state.taskPolicy && state.allowAiDelete && !state.requireScopes ? "light" : "standard";
  const radio = document.querySelector(`input[name="security-mode"][value="${mode}"]`);
  if (radio) radio.checked = true;
}

async function saveSecurityMode(mode) {
  const light = mode === "light";
  const values = {
    allow_unregistered_projects: light,
    allow_ai_delete: light,
    require_scopes: !light,
  };
  try {
    const data = await api("/api/settings", { method: "PATCH", body: { task_policy: values } });
    const policy = data.settings.task_policy;
    state.taskPolicy = Boolean(policy.allow_unregistered_projects);
    state.allowAiDelete = Boolean(policy.allow_ai_delete);
    state.requireScopes = Boolean(policy.require_scopes);
    state.allowDesktopNotifications = policy.allow_desktop_notifications !== false;
    for (const [id, value] of [["allow-unregistered", state.taskPolicy], ["allow-ai-delete", state.allowAiDelete], ["require-scopes", state.requireScopes], ["allow-desktop-notifications", state.allowDesktopNotifications]]) {
      const el = document.getElementById(id);
      if (el) el.checked = value;
    }
    syncSecurityMode();
    toast(light ? "已切换到轻量策略。" : "已切换到标准策略：关闭放行，新任务要求范围。");
  } catch (err) {
    showError(`保存安全策略失败：${err.message}`);
    syncSecurityMode();
  }
}

async function saveTaskPolicy(key, allow) {
  const ids = { allow_ai_delete: "allow-ai-delete", require_scopes: "require-scopes", allow_desktop_notifications: "allow-desktop-notifications" };
  const checkbox = document.getElementById(ids[key] || "allow-unregistered");
  checkbox.disabled = true;
  try {
    const data = await api("/api/settings", {
      method: "PATCH",
      body: { task_policy: { [key]: allow } },
    });
    const policy = data.settings.task_policy;
    state.taskPolicy = Boolean(policy.allow_unregistered_projects);
    state.allowAiDelete = Boolean(policy.allow_ai_delete);
    state.requireScopes = Boolean(policy.require_scopes);
    state.allowDesktopNotifications = policy.allow_desktop_notifications !== false;
    checkbox.checked = Boolean(policy[key]);
    const requireScopes = document.getElementById("require-scopes");
    if (requireScopes) requireScopes.checked = state.requireScopes;
    syncSecurityMode();
    if (key === "allow_ai_delete") {
      toast(state.allowAiDelete ? "已允许 AI 授权删除：仍需逐张预览并由用户明确授权。" : "已禁止 AI 授权删除。");
    } else if (key === "require_scopes") {
      toast(state.requireScopes ? "新任务默认要求声明修改范围。" : "新任务按 legacy 处理，不强制声明范围。");
    } else if (key === "allow_desktop_notifications") {
      toast(state.allowDesktopNotifications ? "已允许新的桌面弹出提醒。" : "已关闭新的桌面弹出提醒；待审查状态与托盘不受影响。");
    } else {
      toast(state.taskPolicy ? "已允许无项目任务。" : "已禁止无项目任务：创建未登记项目任务时必须提供 project 元数据。");
    }
  } catch (err) {
    checkbox.checked = !allow;
    showError(`保存策略失败：${err.message}`);
  } finally {
    checkbox.disabled = false;
  }
}

/* ---------- 总览 ---------- */

async function openHelpDialog(trigger) {
  const dialog = document.getElementById("help-dialog");
  const version = document.getElementById("help-version");
  const dot = document.getElementById("help-dot");
  const root = document.getElementById("help-root");
  const message = document.getElementById("help-message");
  const offline = document.getElementById("help-offline");
  const readme = document.getElementById("help-readme");
  version.textContent = "正在读取版本…";
  root.textContent = "";
  message.textContent = "正在连接本机服务…";
  offline.hidden = true;
  readme.hidden = true;
  openDialog(dialog, trigger);
  const health = await loadHealth();
  if (!health) {
    version.textContent = "版本暂不可读";
    dot.className = "dot bad";
    message.textContent = "当前无法连接 ProjectHub 服务。页面里的数据来自本机 SQLite，服务恢复后刷新即可。";
    offline.hidden = false;
    return;
  }
  version.textContent = `ProjectHub v${health.version || "?"}`;
  dot.className = "dot ok";
  root.textContent = health.root_dir || "";
  message.textContent = `服务在线，数据库与版本均来自本机（${health.root_dir || "未知目录"}）。`;
  if (health.root_dir) {
    readme.href = fileUrl(health.root_dir.replace(/[\\/]+$/, "") + "\\README.md");
    readme.hidden = false;
  }
}

async function loadHealth() {
  try {
    const data = await api("/api/health");
    state.health = data;
    const dot = document.getElementById("health-dot");
    dot.className = "dot ok";
    dot.title = `服务在线 · v${data.version || "?"}`;
    return data;
  } catch (err) {
    state.health = null;
    const dot = document.getElementById("health-dot");
    dot.className = "dot bad";
    dot.title = "服务不可连接";
    return null;
  }
}

function statePanel(title, message, actions = []) {
  const buttons = actions.map((a) =>
    `<button type="button" class="btn ${a.primary ? "btn-primary" : "btn-ghost"}" data-state-action="${escapeHtml(a.action)}">${escapeHtml(a.label)}</button>`
  ).join("");
  return `<div class="empty state-panel"><h3>${escapeHtml(title)}</h3><p>${message}</p>${buttons ? `<div class="state-actions">${buttons}</div>` : ""}</div>`;
}

async function loadOverview() {
  if (state.loadingOverview) return false;
  state.loadingOverview = true;
  const grid = document.getElementById("project-grid");
  try {
    const data = await api("/api/overview");
    const signature = JSON.stringify({ totals: data.totals, projects: data.projects, recent: data.recent });
    if (signature === state.overviewSignature) {
      clearError();
      return true;
    }
    state.overviewSignature = signature;
    state.overview = data;
    state.projects = data.projects;
    state.recentPool = data.recent || [];
    state.latestByProject = Object.fromEntries(
      data.projects.filter((p) => p.latest_task_id).map((p) => [p.id, p.latest_task_id])
    );
    const dot = document.getElementById("health-dot");
    dot.className = "dot ok";
    dot.title = "服务在线";
    document.getElementById("generated-at").textContent = "更新于 " + (data.generated_at || "");
    document.getElementById("stat-projects").textContent = data.totals.projects;
    document.getElementById("stat-tasks").textContent = data.totals.tasks;
    document.getElementById("stat-progress").textContent = data.totals.in_progress;
    document.getElementById("stat-review").textContent = data.totals.in_review;
    document.getElementById("stat-done").textContent = data.totals.done;
    updateCompletedButton();
    grid.innerHTML = data.projects.length
      ? data.projects.map(projectCard).join("")
      : statePanel(
        "还没有登记项目",
        "先编辑 <code>config/projects.json</code> 登记一个项目，然后重启服务。项目路径必须是本机真实存在的目录。",
        [{ label: "查看帮助", action: "help" }, { label: "重新读取", action: "retry", primary: true }]
      );
    populateProjectSelects();
    renderRecent();
    if (data.totals.tasks > 0) loadRecent();
    clearError();
    return true;
  } catch (err) {
    document.getElementById("health-dot").className = "dot bad";
    document.getElementById("health-dot").title = "服务不可连接";
    if (!state.projects.length) {
      grid.innerHTML = statePanel(
        "连接不上 ProjectHub 服务",
        "服务可能没有启动。运行 <code>scripts\\start.ps1</code>，或双击项目根目录的 ProjectHub 快捷方式，然后重试。",
        [{ label: "查看帮助", action: "help" }, { label: "重新连接", action: "retry", primary: true }]
      );
      renderRecentOffline();
    }
    showError(`${err.message} 当前页面保留上次读取的数据。`);
    return false;
  } finally {
    state.loadingOverview = false;
  }
}

function renderRecentOffline() {
  const box = document.getElementById("recent-tasks");
  box.innerHTML = statePanel(
    "最近更新暂不可读",
    "无法连接本机服务，任务数据仍保存在 SQLite 中。启动服务后点击重试。",
    [{ label: "重新连接", action: "retry", primary: true }]
  );
}

async function loadRecent() {
  if (state.loadingRecent) return false;
  state.loadingRecent = true;
  try {
    const data = await api("/api/tasks?limit=100");
    state.recentPool = data.tasks || [];
    renderRecent();
    return true;
  } catch (err) {
    if (!state.recentPool.length) renderRecentOffline();
    return false;
  } finally {
    state.loadingRecent = false;
  }
}

function renderRecent() {
  const box = document.getElementById("recent-tasks");
  const all = state.recentPool || [];
  const filtered = state.recentProject
    ? all.filter((t) => (t.project_id || "") === state.recentProject)
    : all;
  const tasks = filtered.slice(0, state.recentCount);
  if (!tasks.length) {
    if (!state.projects.length) {
      box.innerHTML = statePanel(
        "还没有项目，所以也没有任务",
        "登记项目后就能创建任务。也可以先在任务页用「（无项目）」建一条临时任务，前提是看板已允许无项目任务。",
        [{ label: "查看帮助", action: "help" }, { label: "重新读取", action: "retry" }]
      );
      return;
    }
    if (state.recentProject) {
      box.innerHTML = statePanel(
        `「${recentProjectName(state.recentProject)}」还没有任务`,
        "这个项目目前没有可显示的任务。可以清除项目筛选查看其他项目，或直接为它新建任务。",
        [{ label: "查看全部项目", action: "recent-clear" }, { label: "新建任务", action: "new-task", primary: true }]
      );
      return;
    }
    if ((state.overview?.totals?.tasks || 0) === 0) {
      box.innerHTML = statePanel(
        "项目已登记，还没有任务",
        "到「任务」页创建第一条任务；如果已有 AI-HANDOFF 记录，也可以到「交接记录」页同步。",
        [{ label: "新建任务", action: "new-task", primary: true }, { label: "同步交接", action: "sync" }]
      );
      return;
    }
    box.innerHTML = `<div class="empty">没有可显示的最近任务。</div>`;
    return;
  }
  box.innerHTML = tasks.map(recentItemHtml).join("");
}

function recentItemHtml(t) {
  const undo = state.undo.get(t.task_id);
  const left = undo ? Math.max(1, Math.ceil((undo.deadline - Date.now()) / 1000)) : 0;
  const action = undo
    ? `<button class="btn btn-sm btn-undo" data-undo-task="${escapeHtml(t.task_id)}"${undo.pending ? " disabled" : ""} aria-label="撤回 ${escapeHtml(t.task_id)} 的完成操作，剩余 ${left} 秒">撤回（${left}s）</button>`
    : COMPLETABLE_STATUSES.includes(t.status)
      ? `<button class="btn btn-sm btn-success" data-complete-task="${escapeHtml(t.task_id)}" aria-label="直接完成 ${escapeHtml(t.task_id)}">直接完成</button>`
      : "";
  return `
    <div class="recent-item" data-recent-task="${escapeHtml(t.task_id)}">
      <span class="id">${escapeHtml(t.task_id)}</span>
      <span class="title">${escapeHtml(t.title)}</span>
      ${statusBadge(t.status)}
      <span class="time">${escapeHtml(t.updated_at)}</span>
      ${action}
      <button class="btn btn-sm btn-ghost" data-open-task="${escapeHtml(t.task_id)}">详情</button>
    </div>`;
}

function refreshRecentRow(taskId) {
  const task = (state.recentPool || []).find((t) => t.task_id === taskId);
  const row = document.querySelector(`.recent-item[data-recent-task="${CSS.escape(taskId)}"]`);
  if (!task || !row) return null;
  const holder = document.createElement("div");
  holder.innerHTML = recentItemHtml(task).trim();
  const next = holder.firstElementChild;
  row.replaceWith(next);
  return next;
}

function updateTaskTimestamps(task) {
  const taskId = CSS.escape(task.task_id);
  document.querySelectorAll(`tr[data-task-row="${taskId}"] .ttime`).forEach((el) => { el.textContent = task.updated_at || ""; });
  document.querySelectorAll(`.recent-item[data-recent-task="${taskId}"] .time`).forEach((el) => { el.textContent = task.updated_at || ""; });
}

// 与服务端 updated_at 同格式，仅用于乐观阶段的同组排序；确认后会被服务端时间覆盖。
function localTimestamp(date = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function findAnyTask(taskId) {
  return state.tasks.find((t) => t.task_id === taskId)
    || (state.recentPool || []).find((t) => t.task_id === taskId)
    || null;
}

function replaceAnyTask(task) {
  const i = state.tasks.findIndex((t) => t.task_id === task.task_id);
  if (i >= 0) state.tasks[i] = task;
  const j = (state.recentPool || []).findIndex((t) => t.task_id === task.task_id);
  if (j >= 0) state.recentPool[j] = task;
}

// 直接完成/撤回只原地改两份数据副本，不整表替换；轮询拿到的原始顺序通过规范化签名比较。
function patchAnyTask(taskId, changes) {
  for (const list of [state.tasks, state.recentPool || []]) {
    const task = list.find((t) => t.task_id === taskId);
    if (task) Object.assign(task, changes);
  }
}

function taskListSignature(tasks, latest) {
  const ordered = (tasks || []).slice().sort((a, b) => (a.task_id < b.task_id ? -1 : a.task_id > b.task_id ? 1 : 0));
  const stableLatest = Object.fromEntries(Object.entries(latest || {}).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)));
  return JSON.stringify({ tasks: ordered, latest: stableLatest });
}

function rememberTaskListSignature() {
  state.tasksSignature = taskListSignature(state.tasks, state.latestByProject);
}

function renderTaskSurfaces(taskId = "") {
  if (taskId) {
    refreshTaskRow(taskId);
    refreshRecentRow(taskId);
    return;
  }
  if (state.currentView === "tasks") renderTaskList();
  renderRecent();
}

function populateProjectSelects() {
  const projects = state.projects || [];
  for (const id of ["filter-project", "handoff-project"]) {
    const sel = document.getElementById(id);
    if (!sel) continue;
    const current = sel.value;
    const allLabel = id === "handoff-project" ? "全部项目" : "全部";
    sel.innerHTML = `<option value="">${allLabel}</option>` + projects.map(
      (p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`
    ).join("");
    sel.value = current;
  }
  const recentSelect = document.getElementById("recent-project");
  if (recentSelect) {
    const preferred = state.recentProject;
    recentSelect.innerHTML = `<option value="">全部</option>` + projects.map(
      (p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}</option>`
    ).join("");
    recentSelect.value = projects.some((p) => p.id === preferred) ? preferred : "";
    if (recentSelect.value !== preferred) {
      state.recentProject = "";
      writePreference(RECENT_PROJECT_KEY, "");
    }
  }
  const formProject = document.getElementById("form-project");
  if (formProject) {
    formProject.innerHTML = projects.map(
      (p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}（${escapeHtml(p.id)}）</option>`
    ).join("");
  }
}

/* ---------- 执行 Agent ---------- */

const FALLBACK_AGENTS = [
  { id: "DSH", name: "DSH", builtin: true, enabled: true, mode: "native", note: "" },
  { id: "Codex", name: "Codex", builtin: true, enabled: true, mode: "native", note: "" },
  { id: "人工", name: "人工", builtin: true, enabled: true, mode: "manual", note: "" },
  { id: "未指派", name: "未指派", builtin: true, enabled: true, mode: "unassigned", note: "" },
  { id: "MiniMax", name: "MiniMax", builtin: true, enabled: true, mode: "manual", note: "可用于 MiniMax M4；需要人工交接" },
];

function agentsAll() {
  return state.agents.length ? state.agents : FALLBACK_AGENTS;
}

function agentById(id) {
  return agentsAll().find((a) => a.id === id) || null;
}

function agentLabel(id) {
  return agentById(id)?.name || id || "未指派";
}

function agentIsManual(id) {
  const agent = agentById(id);
  return Boolean(agent && agent.mode === "manual" && !["人工", "未指派"].includes(agent.id));
}

function agentBadge(id) {
  return agentIsManual(id)
    ? ` <span class="badge agent-manual" title="没有原生执行连接，需要人工交接">人工交接</span>`
    : "";
}

function agentOptionHtml(agent, current, disabledMark = false) {
  const suffix = disabledMark || !agent.enabled ? "（已停用）" : "";
  return `<option value="${escapeHtml(agent.id)}" ${agent.id === current ? "selected" : ""}>${escapeHtml(agent.name)}${suffix}</option>`;
}

function fillAgentSelect(selectId, options = {}) {
  const sel = document.getElementById(selectId);
  if (!sel) return;
  const current = options.current ?? sel.value;
  const includeDisabled = Boolean(options.includeDisabled);
  const includeAll = Boolean(options.includeAll);
  const list = agentsAll().filter((a) => includeDisabled || a.enabled);
  const allOption = includeAll ? `<option value="">${escapeHtml(options.allLabel || "全部")}</option>` : "";
  sel.innerHTML = allOption + list.map((a) => agentOptionHtml(a, current, includeDisabled && !a.enabled)).join("");
  if (current && !list.some((a) => a.id === current)) {
    sel.insertAdjacentHTML("beforeend", `<option value="${escapeHtml(current)}" selected>${escapeHtml(current)}（未登记）</option>`);
  }
  sel.value = includeAll ? current : (current || list[0]?.id || "未指派");
}

function populateAgentSelects() {
  fillAgentSelect("filter-agent", { includeDisabled: true, includeAll: true, current: document.getElementById("filter-agent")?.value || "" });
  fillAgentSelect("form-agent", { current: document.getElementById("form-agent")?.value || "未指派" });
  const edit = document.getElementById("edit-agent");
  if (edit) fillAgentSelect("edit-agent", { includeDisabled: true, current: edit.value || "未指派" });
}

function renderAgentSettings() {
  const box = document.getElementById("agent-list");
  if (!box) return;
  const rows = agentsAll().map((a) => {
    const stateBadge = a.enabled ? "" : ' <span class="badge bad">已停用</span>';
    const kind = a.builtin ? "内置" : "自定义";
    const actions = a.builtin ? "" : `
      <span class="agent-actions">
        <button class="btn btn-xs btn-ghost" type="button" data-agent-edit="${escapeHtml(a.id)}">改名</button>
        <button class="btn btn-xs btn-ghost" type="button" data-agent-toggle="${escapeHtml(a.id)}">${a.enabled ? "停用" : "启用"}</button>
      </span>`;
    return `<div class="agent-row">
      <div class="agent-main">
        <strong>${escapeHtml(a.name)}</strong>${stateBadge}
        <code>${escapeHtml(a.id)}</code> <span class="muted">${kind}</span>
        ${a.note ? `<div class="hint">${escapeHtml(a.note)}</div>` : ""}
      </div>${actions}
    </div>`;
  }).join("");
  box.innerHTML = rows || '<div class="empty">还没有执行者</div>';
}

async function loadAgents(force = false) {
  if (state.agents.length && !force) {
    renderAgentSettings();
    populateAgentSelects();
    return true;
  }
  try {
    const data = await api("/api/agents");
    state.agents = Array.isArray(data.agents) ? data.agents : [];
    renderAgentSettings();
    populateAgentSelects();
    return true;
  } catch (err) {
    state.agents = FALLBACK_AGENTS.slice();
    renderAgentSettings();
    populateAgentSelects();
    showError(`执行者名单读取失败：${err.message}`);
    return false;
  }
}

async function createAgent(event) {
  event.preventDefault();
  const nameInput = document.getElementById("agent-name");
  const noteInput = document.getElementById("agent-note");
  const name = nameInput.value.trim();
  if (!name) {
    showError("执行者显示名不能为空。");
    nameInput.focus();
    return;
  }
  try {
    await api("/api/agents", { method: "POST", body: { name, note: noteInput.value.trim() } });
    nameInput.value = "";
    noteInput.value = "";
    toast(`已新增执行者「${name}」。`);
    await loadAgents(true);
    await loadTasks();
  } catch (err) {
    showError(`新增执行者失败：${err.message}`);
  }
}

async function renameAgent(agentId) {
  const agent = agentById(agentId);
  if (!agent) return;
  const name = window.prompt("新的执行者显示名（稳定 ID 不变）", agent.name);
  if (name === null || name.trim() === agent.name) return;
  try {
    await api(`/api/agents/${encodeURIComponent(agentId)}`, { method: "PATCH", body: { name: name.trim() } });
    toast("执行者名称已更新。");
    await loadAgents(true);
    await loadTasks();
    await loadOverview();
  } catch (err) {
    showError(`改名失败：${err.message}`);
  }
}

async function toggleAgent(agentId) {
  const agent = agentById(agentId);
  if (!agent) return;
  if (agent.enabled && !window.confirm(`停用「${agent.name}」？历史任务仍保留该执行者，但新建和改派时不再提供。`)) return;
  try {
    await api(`/api/agents/${encodeURIComponent(agentId)}`, { method: "PATCH", body: { enabled: !agent.enabled } });
    toast(agent.enabled ? `已停用「${agent.name}」。` : `已启用「${agent.name}」。`);
    await loadAgents(true);
    await loadTasks();
  } catch (err) {
    showError(`更新执行者失败：${err.message}`);
  }
}

/* ---------- 任务 ---------- */

function filterParams() {
  const params = new URLSearchParams();
  const map = {
    project_id: "filter-project",
    status: "filter-status",
    priority: "filter-priority",
    agent: "filter-agent",
    q: "filter-query",
  };
  for (const [key, id] of Object.entries(map)) {
    const value = document.getElementById(id).value.trim();
    if (value) params.set(key, value);
  }
  if (document.getElementById("filter-archived")?.checked) params.set("archived", "1");
  return params.toString();
}

function updateCompletedButton() {
  const count = state.overview?.totals?.done || 0;
  const reviewCount = state.overview?.totals?.in_review || 0;
  const completeReviewBtn = document.getElementById("complete-review-btn");
  const deleteBtn = document.getElementById("delete-completed-btn");
  const archiveBtn = document.getElementById("archive-completed-btn");
  if (completeReviewBtn) {
    completeReviewBtn.hidden = reviewCount <= 0;
    completeReviewBtn.disabled = state.bulkReviewBusy || reviewCount <= 0;
    completeReviewBtn.textContent = `全部完成待审查（${reviewCount}）`;
  }
  if (deleteBtn) {
    deleteBtn.hidden = count <= 0;
    deleteBtn.textContent = `清理已完成（${count}）`;
  }
  if (archiveBtn) {
    archiveBtn.hidden = count <= 0;
    archiveBtn.textContent = `归档已完成（${count}）`;
  }
}

async function deleteCompletedTasks() {
  const btn = document.getElementById("delete-completed-btn");
  const count = state.overview?.totals?.done || 0;
  if (!count || btn.disabled) return;
  const confirmed = window.confirm(
    `确认删除全部 ${count} 个已完成任务？

` +
    "这是逻辑删除：任务会从列表、最近更新和统计中移除，编号与历史报告保留；导入任务不会被同步重新创建。此操作不能在前端撤销。"
  );
  if (!confirmed) return;
  btn.disabled = true;
  const ids = [];
  let offset = 0;
  try {
    while (true) {
      const data = await api(`/api/tasks?status=${encodeURIComponent("已完成")}&limit=500&offset=${offset}`);
      const batch = data.tasks || [];
      ids.push(...batch.map((t) => t.task_id));
      if (batch.length < 500) break;
      offset += batch.length;
    }
    if (!ids.length) {
      toast("没有可删除的已完成任务");
      return;
    }
    let deleted = 0;
    const failed = [];
    for (const id of ids) {
      try {
        await api(`/api/tasks/${encodeURIComponent(id)}`, {
          method: "DELETE",
          headers: { "X-ProjectHub-Actor": "manual" },
        });
        deleted += 1;
      } catch (err) {
        failed.push(`${id}：${err.message}`);
      }
    }
    if (failed.length) showError(`已删除 ${deleted} 个，${failed.length} 个失败：${failed.slice(0, 3).join("；")}`);
    else toast(`已删除 ${deleted} 个已完成任务`);
  } catch (err) {
    showError(`清理已完成任务失败：${err.message}`);
  } finally {
    btn.disabled = false;
    await loadTasks();
    await loadOverview();
    updateCompletedButton();
  }
}

// 归档/恢复的唯一入口：行内「归档任务」与详情对话框共用，确认文案、接口与错误处理保持一致。
async function applyArchiveChange(task, archiving, button) {
  if (archiving && task.status === "进行中") {
    showError("进行中的任务不能归档；请先完成或改为阻塞。");
    return false;
  }
  if (archiving && !window.confirm(
    `归档 ${task.task_id}「${task.title}」？\n\n` +
    "归档不是删除：任务会离开默认列表和最近更新，但仍保留编号、状态、报告与证据，可在「归档区」恢复。"
  )) return false;
  if (button) button.disabled = true;
  try {
    await api(`/api/tasks/${encodeURIComponent(task.task_id)}/archive`, {
      method: "POST",
      body: { archived: archiving, expected_revision: task.revision },
    });
    toast(archiving ? `已归档 ${task.task_id}` : `已恢复 ${task.task_id}`);
    return true;
  } catch (err) {
    showError(`${archiving ? "归档" : "恢复"} ${task.task_id} 失败：${err.message}`);
    return false;
  } finally {
    if (button) button.disabled = false;
  }
}

async function archiveTaskFromRow(taskId, button) {
  const task = findAnyTask(taskId);
  if (!task) {
    showError(`未找到任务 ${taskId}，请刷新后重试`);
    return;
  }
  if (!(await applyArchiveChange(task, true, button))) return;
  await loadTasks();
  await loadOverview();
}

async function archiveCompletedTasks() {
  const btn = document.getElementById("archive-completed-btn");
  const count = state.overview?.totals?.done || 0;
  if (!count || (btn && btn.disabled)) return;
  const confirmed = window.confirm(
    `确认归档全部 ${count} 个已完成任务？\n\n` +
    "范围：全部项目中仍为「已完成」、未归档、未删除的任务（与「清理已完成」一致）。\n" +
    "归档不是删除：任务会离开默认列表和统计，编号、状态、报告与历史保留，可在「归档区」恢复。"
  );
  if (!confirmed) return;
  if (btn) btn.disabled = true;
  const tasks = [];
  let offset = 0;
  let archived = 0;
  const failed = [];
  try {
    while (true) {
      const data = await api(`/api/tasks?status=${encodeURIComponent("已完成")}&limit=500&offset=${offset}`);
      const batch = data.tasks || [];
      tasks.push(...batch);
      if (batch.length < 500) break;
      offset += batch.length;
    }
    if (!tasks.length) {
      toast("没有可归档的已完成任务");
      return;
    }
    for (const task of tasks) {
      try {
        await api(`/api/tasks/${encodeURIComponent(task.task_id)}/archive`, {
          method: "POST",
          body: { archived: true, expected_revision: task.revision },
        });
        archived += 1;
      } catch (err) {
        failed.push(`${task.task_id}：${err.message}`);
      }
    }
    if (failed.length) showError(`已归档 ${archived} 个，${failed.length} 个失败：${failed.slice(0, 3).join("；")}`);
    else toast(`已归档 ${archived} 个已完成任务`);
  } catch (err) {
    showError(`归档已完成任务失败：${err.message}`);
  } finally {
    if (btn) btn.disabled = false;
    await loadTasks();
    await loadOverview();
    updateCompletedButton();
  }
}

function taskSortGroup(task) {
  return Object.prototype.hasOwnProperty.call(STATUS_SORT_GROUP, task.status)
    ? STATUS_SORT_GROUP[task.status]
    : 2;
}

// 稳定排序：先按状态分组，再按更新时间倒序，最后用 task_id 兜底，保证轮询重绘不跳动。
function sortTasks(tasks) {
  return tasks.slice().sort((a, b) => {
    const groupA = taskSortGroup(a);
    const groupB = taskSortGroup(b);
    if (groupA !== groupB) return groupA - groupB;
    if (a.updated_at !== b.updated_at) return a.updated_at < b.updated_at ? 1 : -1;
    if (a.task_id !== b.task_id) return a.task_id < b.task_id ? 1 : -1;
    return 0;
  });
}

// PATCH 未返回前，轮询读到旧状态时用本地乐观状态覆盖，避免刚点完又被刷回去。
function applyPendingStatus(tasks) {
  if (!state.pendingStatus.size) return tasks;
  return tasks.map((task) => {
    const pending = state.pendingStatus.get(task.task_id);
    return pending ? { ...task, status: pending.status, revision: pending.revision } : task;
  });
}

function renderTaskList() {
  const rows = document.getElementById("task-rows");
  if (!rows) return;
  const active = document.activeElement;
  const focusTask = active && active.dataset
    ? (active.dataset.undoTask || active.dataset.completeTask || active.dataset.archiveTask || "")
    : "";
  state.tasks = sortTasks(state.tasks);
  rows.innerHTML = state.tasks.map(taskRow).join("");
  if (focusTask) {
    const next = document.querySelector(
      `[data-undo-task="${CSS.escape(focusTask)}"], [data-complete-task="${CSS.escape(focusTask)}"], [data-archive-task="${CSS.escape(focusTask)}"]`
    );
    if (next) next.focus();
  }
  const emptyBox = document.getElementById("task-empty");
  if (emptyBox) emptyBox.hidden = state.tasks.length > 0;
}

async function loadTasks() {
  if (state.loadingTasks) return false;
  state.loadingTasks = true;
  const rows = document.getElementById("task-rows");
  const emptyBox = document.getElementById("task-empty");
  const query = filterParams();
  try {
    const data = await api("/api/tasks?" + query);
    state.latestByProject = data.latest_by_project || {};
    checkEditingConflict(data.tasks);
    const signature = taskListSignature(data.tasks, state.latestByProject);
    if (state.currentView !== "tasks" || query !== filterParams() || signature === state.tasksSignature) {
      clearError();
      return true;
    }
    state.tasksSignature = signature;
    state.tasks = applyPendingStatus(data.tasks);
    renderTaskList();
    emptyBox.hidden = data.tasks.length > 0;
    emptyBox.className = "empty";
    emptyBox.textContent = "没有符合条件的任务。";
    clearError();
    return true;
  } catch (err) {
    if (!state.tasks.length) {
      rows.innerHTML = "";
      emptyBox.hidden = false;
      emptyBox.className = "empty error";
      emptyBox.textContent = `任务读取失败：${err.message}`;
    } else {
      emptyBox.hidden = true;
    }
    showError(`${err.message} 任务列表保留上次读取的数据。`);
    return false;
  } finally {
    state.loadingTasks = false;
  }
}

function taskRow(task) {
  const project = state.projects.find((p) => p.id === task.project_id);
  const name = project
    ? project.name
    : (task.project_id ? `${task.project_id}（未登记）` : "（无项目）");
  const options = statusOptions(task.status);
  const taskId = escapeHtml(task.task_id);
  const undo = state.undo.get(task.task_id);
  const undoLeft = undo ? Math.max(0, Math.ceil((undo.deadline - Date.now()) / 1000)) : 0;
  const archived = Boolean(task.archived_at);
  const canComplete = !archived && COMPLETABLE_STATUSES.includes(task.status);
  const canArchive = !archived && task.status === "已完成";
  const undoActive = Boolean(undo && undoLeft > 0);
  const actions = [
    `<button class="btn btn-sm btn-ghost" data-open-task="${taskId}">详情</button>`,
    // 撤回窗口内让「撤回」优先占位，避免第三个按钮把操作列撑出容器；到期后再显示归档。
    undoActive
      ? `<button class="btn btn-sm btn-undo" data-undo-task="${taskId}"${undo.pending ? " disabled" : ""} title="恢复到「${escapeHtml(undo.prevStatus)}」" aria-label="撤回 ${taskId} 的完成操作，剩余 ${undoLeft} 秒">撤回（${undoLeft}s）</button>`
      : canArchive
        ? `<button class="btn btn-sm btn-ghost" data-archive-task="${taskId}" aria-label="归档 ${taskId}">归档任务</button>`
        : canComplete
          ? `<button class="btn btn-sm btn-success" data-complete-task="${taskId}" aria-label="直接完成 ${taskId}">直接完成</button>`
          : "",
  ].filter(Boolean).join("");
  return `
    <tr data-task-row="${taskId}">
      <td class="tid">${taskId}</td>
      <td class="tproject">${escapeHtml(name)}</td>
      <td class="ttitle" title="${escapeHtml(task.title)}">${escapeHtml(task.title)}${state.latestByProject[task.project_id] === task.task_id ? ' <span class="badge latest">最新</span>' : ""}${task.rework_note ? ` <button class="btn btn-xs btn-ghost rework-chip" data-open-task="${taskId}" title="打开返工内容">返工：${escapeHtml(task.rework_note.slice(0, 24))}</button>` : ""}</td>
      <td>
        <select class="status status-select s-${escapeHtml(task.status)}" data-status-task="${taskId}" title="修改状态" aria-label="修改 ${taskId} 状态">${options}</select>
      </td>
      <td><span class="prio p-${escapeHtml(task.priority)}">${escapeHtml(task.priority)}</span></td>
      <td class="tproject">${escapeHtml(agentLabel(task.assigned_agent))}${agentBadge(task.assigned_agent)}</td>
      <td class="ttime">${escapeHtml(task.updated_at)}</td>
      <td class="tactions">${actions}</td>
    </tr>`;
}

async function changeStatus(taskId, status, selectEl) {
  selectEl.disabled = true;
  const known = state.tasks.find((t) => t.task_id === taskId);
  try {
    await api(`/api/tasks/${encodeURIComponent(taskId)}`, {
      method: "PATCH",
      body: { status, ...(known ? { expected_revision: known.revision } : {}) },
    });
    toast(`${taskId} → ${status}`);
    state.undo.delete(taskId);
    stopUndoTickerIfIdle();
    await loadTasks();
    if (state.overview) loadOverview();
  } catch (err) {
    showError(`修改 ${taskId} 状态失败：${err.message}`);
    await loadTasks();
  } finally {
    selectEl.disabled = false;
  }
}

/* ---------- 直接完成与 10 秒撤回 ---------- */

function refreshTaskRow(taskId) {
  const task = state.tasks.find((t) => t.task_id === taskId);
  const row = document.querySelector(`tr[data-task-row="${CSS.escape(taskId)}"]`);
  if (!task || !row) return null;
  const holder = document.createElement("tbody");
  holder.innerHTML = taskRow(task).trim();
  const next = holder.firstElementChild;
  row.replaceWith(next);
  positionTaskRow(next, taskId);
  return next;
}

function positionTaskRow(row, taskId) {
  // 只移动这一行到正确的排序位置，其他行和滚动位置保持不动。
  if (!row) return row;
  const body = row.parentElement;
  if (!body) return row;
  state.tasks = sortTasks(state.tasks);
  const index = state.tasks.findIndex((t) => t.task_id === taskId);
  let following = null;
  for (const other of state.tasks.slice(index + 1)) {
    const candidate = body.querySelector(`tr[data-task-row="${CSS.escape(other.task_id)}"]`);
    if (candidate) { following = candidate; break; }
  }
  if (following && row.nextElementSibling !== following) body.insertBefore(row, following);
  else if (!following && body.lastElementChild !== row) body.appendChild(row);
  return row;
}

function adjustOverviewTotals(fromStatus, toStatus) {
  const totals = state.overview && state.overview.totals;
  if (!totals) return;
  const move = (status, delta) => {
    if (status === "进行中") totals.in_progress = Math.max(0, (totals.in_progress || 0) + delta);
    else if (status === "待审查") totals.in_review = Math.max(0, (totals.in_review || 0) + delta);
    else if (status === "已完成") totals.done = Math.max(0, (totals.done || 0) + delta);
  };
  move(fromStatus, -1);
  move(toStatus, 1);
  const setText = (id, value) => {
    const el = document.getElementById(id);
    if (el) el.textContent = value;
  };
  setText("stat-progress", totals.in_progress);
  setText("stat-review", totals.in_review);
  setText("stat-done", totals.done);
  updateCompletedButton();
}

function stopUndoTickerIfIdle() {
  if (state.undo.size || !state.undoTimer) return;
  clearInterval(state.undoTimer);
  state.undoTimer = null;
}

function undoExpire() {
  const now = Date.now();
  const expired = [];
  for (const [taskId, entry] of state.undo) {
    if (entry.pending) continue;
    if (now >= entry.deadline) {
      state.undo.delete(taskId);
      expired.push(taskId);
    }
  }
  expired.forEach((taskId) => renderTaskSurfaces(taskId));
  stopUndoTickerIfIdle();
}

function undoTick() {
  undoExpire();
  const now = Date.now();
  for (const [taskId, entry] of state.undo) {
    const buttons = document.querySelectorAll(`[data-undo-task="${CSS.escape(taskId)}"]`);
    if (!buttons.length) continue;
    const left = Math.max(1, Math.ceil((entry.deadline - now) / 1000));
    const label = `撤回（${left}s）`;
    buttons.forEach((btn) => {
      if (btn.textContent !== label) btn.textContent = label;
      btn.setAttribute("aria-label", `撤回 ${taskId} 的完成操作，剩余 ${left} 秒`);
    });
  }
}

function ensureUndoTicker() {
  if (state.undoTimer || !state.undo.size) return;
  state.undoTimer = setInterval(undoTick, 250);
}

async function completeTask(taskId) {
  const task = findAnyTask(taskId);
  if (!task || !COMPLETABLE_STATUSES.includes(task.status)) return;
  const before = { status: task.status, revision: task.revision, updated_at: task.updated_at };
  const nextRevision = (Number(task.revision) || 0) + 1;
  state.pendingStatus.set(taskId, { status: "已完成", revision: nextRevision });
  patchAnyTask(taskId, { status: "已完成", revision: nextRevision, updated_at: localTimestamp() });
  state.undo.delete(taskId);
  // 先占住撤回按钮并禁用；服务端确认后只解锁，不重新渲染这一行。
  state.undo.set(taskId, { prevStatus: before.status, revision: nextRevision, deadline: Date.now() + UNDO_WINDOW_MS, pending: true });
  renderTaskSurfaces(taskId);
  adjustOverviewTotals(before.status, "已完成");
  ensureUndoTicker();
  try {
    const data = await api(`/api/tasks/${encodeURIComponent(taskId)}`, {
      method: "PATCH",
      body: { status: "已完成", expected_revision: before.revision, expected_status: before.status },
    });
    state.pendingStatus.delete(taskId);
    replaceAnyTask(data.task);
    const entry = state.undo.get(taskId);
    if (entry) {
      entry.pending = false;
      entry.revision = data.task.revision;
      entry.deadline = Date.now() + UNDO_WINDOW_MS;
    }
    document.querySelectorAll(`[data-undo-task="${CSS.escape(taskId)}"]`).forEach((btn) => { btn.disabled = false; });
    updateTaskTimestamps(data.task);
    positionTaskRow(document.querySelector(`#task-rows tr[data-task-row="${CSS.escape(taskId)}"]`), taskId);
    rememberTaskListSignature();
    toast(`${taskId} 已完成，10 秒内可撤回`);
    loadOverview();
  } catch (err) {
    state.pendingStatus.delete(taskId);
    const entry = state.undo.get(taskId);
    if (entry && entry.pending) state.undo.delete(taskId);
    replaceAnyTask({ ...task, status: before.status, revision: before.revision, updated_at: before.updated_at });
    renderTaskSurfaces(taskId);
    stopUndoTickerIfIdle();
    adjustOverviewTotals("已完成", before.status);
    showError(`完成 ${taskId} 失败：${err.message}`);
  }
}

async function undoTask(taskId) {
  const entry = state.undo.get(taskId);
  if (!entry || entry.pending) return;
  if (Date.now() >= entry.deadline) {
    state.undo.delete(taskId);
    renderTaskSurfaces(taskId);
    stopUndoTickerIfIdle();
    return;
  }
  const buttons = [...document.querySelectorAll(`[data-undo-task="${CSS.escape(taskId)}"]`)];
  buttons.forEach((b) => { b.disabled = true; });
  try {
    const data = await api(`/api/tasks/${encodeURIComponent(taskId)}`, {
      method: "PATCH",
      body: { status: entry.prevStatus, expected_revision: entry.revision, expected_status: "已完成" },
    });
    state.undo.delete(taskId);
    stopUndoTickerIfIdle();
    replaceAnyTask(data.task);
    renderTaskSurfaces(taskId);
    rememberTaskListSignature();
    adjustOverviewTotals("已完成", entry.prevStatus);
    toast(`${taskId} 已撤回为「${entry.prevStatus}」`);
    loadOverview();
  } catch (err) {
    if (err.code === "version_conflict" || err.code === "status_conflict") {
      state.undo.delete(taskId);
      stopUndoTickerIfIdle();
      await loadTasks();
      await loadOverview();
      showError(`任务已变化，未撤回：${err.message}`);
      toast(`任务已变化，未撤回`, true);
    } else {
      showError(`撤回 ${taskId} 失败：${err.message}`);
      buttons.forEach((b) => { if (b.isConnected) b.disabled = false; });
    }
  }
}

/* ---------- 批量标记完成待审查 ---------- */

async function fetchAllReviewTasks() {
  const tasks = [];
  let offset = 0;
  while (true) {
    const data = await api("/api/tasks?status=" + encodeURIComponent("待审查") + "&limit=500&offset=" + offset);
    const batch = data.tasks || [];
    tasks.push(...batch);
    if (batch.length < 500) break;
    offset += batch.length;
  }
  return sortTasks(tasks.filter((t) => t.status === "待审查" && !t.archived_at));
}

function selectedReviewIds() {
  return [...document.querySelectorAll("#complete-review-list input[data-review-complete]:checked")]
    .map((input) => input.dataset.reviewComplete);
}

function updateBulkReviewControls() {
  const tasks = state.bulkReviewTasks || [];
  const boxes = [...document.querySelectorAll("#complete-review-list input[data-review-complete]")];
  const selected = boxes.filter((box) => box.checked).length;
  const kept = Math.max(0, tasks.length - selected);
  const busy = state.bulkReviewBusy;
  const allBtn = document.getElementById("complete-review-all");
  const noneBtn = document.getElementById("complete-review-none");
  const cancelBtn = document.getElementById("complete-review-cancel");
  const submitBtn = document.getElementById("complete-review-submit");
  const summary = document.getElementById("complete-review-summary");
  boxes.forEach((box) => { box.disabled = busy; });
  if (allBtn) allBtn.disabled = busy || !tasks.length || selected === tasks.length;
  if (noneBtn) noneBtn.disabled = busy || !tasks.length || selected === 0;
  if (cancelBtn) cancelBtn.disabled = busy;
  if (submitBtn) {
    submitBtn.disabled = busy || selected === 0;
    submitBtn.textContent = busy ? "正在标记完成…" : (selected ? "标记完成 " + selected + " 个" : "标记完成");
  }
  if (summary) {
    summary.textContent = tasks.length
      ? "已勾选 " + selected + " 个将标记完成，保留 " + kept + " 个待审查"
      : "";
  }
  updateCompletedButton();
}

function renderBulkReviewList() {
  const list = document.getElementById("complete-review-list");
  const tasks = state.bulkReviewTasks || [];
  if (!list) return;
  if (!tasks.length) {
    list.innerHTML = '<div class="empty">当前没有待审查任务。</div>';
    updateBulkReviewControls();
    return;
  }
  list.innerHTML = tasks.map((task) => {
    const project = state.projects.find((item) => item.id === task.project_id);
    const projectName = project ? project.name : (task.project_id ? task.project_id + "（未登记）" : "（无项目）");
    const id = escapeHtml(task.task_id);
    const meta = [projectName, "revision " + (task.revision ?? 0), task.updated_at || ""].filter(Boolean).join(" · ");
    return '<label class="bulk-review-item">' +
      '<input type="checkbox" data-review-complete="' + id + '" checked aria-label="标记完成 ' + id + ' ' + escapeHtml(task.title) + '">' +
      '<span class="bulk-review-main"><span class="bulk-review-id">' + id + '</span><span class="bulk-review-title">' + escapeHtml(task.title) + '</span></span>' +
      '<span class="bulk-review-meta">' + escapeHtml(meta) + '</span>' +
      '</label>';
  }).join("");
  updateBulkReviewControls();
}

function setAllReviewChoices(checked) {
  if (state.bulkReviewBusy) return;
  document.querySelectorAll("#complete-review-list input[data-review-complete]").forEach((box) => {
    box.checked = checked;
  });
  updateBulkReviewControls();
}

async function openCompleteReviewDialog(trigger) {
  const dialog = document.getElementById("complete-review-dialog");
  if (!dialog || dialog.open) return;
  state.bulkReviewTasks = [];
  state.bulkReviewBusy = false;
  const list = document.getElementById("complete-review-list");
  const summary = document.getElementById("complete-review-summary");
  if (list) list.innerHTML = '<div class="empty">正在读取待审查任务…</div>';
  if (summary) summary.textContent = "正在读取…";
  ["complete-review-all", "complete-review-none", "complete-review-cancel", "complete-review-submit"].forEach((id) => {
    const button = document.getElementById(id);
    if (button) button.disabled = true;
  });
  updateCompletedButton();
  openDialog(dialog, trigger);
  try {
    const tasks = await fetchAllReviewTasks();
    if (!dialog.open) return;
    state.bulkReviewTasks = tasks;
    renderBulkReviewList();
  } catch (err) {
    if (!dialog.open) return;
    state.bulkReviewTasks = [];
    if (list) list.innerHTML = '<div class="empty error">读取待审查任务失败：' + escapeHtml(err.message) + '</div>';
    updateBulkReviewControls();
    showError("读取待审查任务失败：" + err.message);
  }
}

async function completeSelectedReviewTasks() {
  if (state.bulkReviewBusy) return;
  const selected = new Set(selectedReviewIds());
  if (!selected.size) return;
  const dialog = document.getElementById("complete-review-dialog");
  const tasks = (state.bulkReviewTasks || []).filter((task) => selected.has(task.task_id));
  state.bulkReviewBusy = true;
  updateBulkReviewControls();
  const completed = [];
  const failed = [];
  try {
    for (const task of tasks) {
      try {
        const data = await api("/api/tasks/" + encodeURIComponent(task.task_id), {
          method: "PATCH",
          body: { status: "已完成", expected_revision: task.revision, expected_status: "待审查" },
        });
        state.pendingStatus.delete(task.task_id);
        replaceAnyTask(data.task);
        state.undo.set(task.task_id, {
          prevStatus: "待审查",
          revision: data.task.revision,
          deadline: Date.now() + UNDO_WINDOW_MS,
        });
        completed.push(task.task_id);
        adjustOverviewTotals("待审查", "已完成");
      } catch (err) {
        failed.push(task.task_id + "：" + err.message);
      }
    }
  } finally {
    state.bulkReviewBusy = false;
    if (dialog && dialog.open) dialog.close();
    if (completed.length) {
      renderTaskSurfaces();
      ensureUndoTicker();
    }
    updateCompletedButton();
    await loadTasks();
    await loadOverview();
    updateCompletedButton();
  }
  if (failed.length) {
    showError("已标记完成 " + completed.length + " 个；" + failed.length + " 个未完成并保留待审查：" + failed.slice(0, 3).join("；"));
    if (completed.length) toast("已完成 " + completed.length + " 个，10 秒内可逐项撤回");
  } else if (completed.length) {
    toast("已将 " + completed.length + " 个待审查任务标为已完成，10 秒内可逐项撤回");
  }
}

/* ---------- 任务详情 ---------- */

async function openTaskDetail(taskId, trigger) {
  const dialog = document.getElementById("detail-dialog");
  const body = document.getElementById("detail-body");
  document.getElementById("detail-title").textContent = taskId;
  body.innerHTML = `<div class="empty">读取中…</div>`;
  if (!dialog.open) openDialog(dialog, trigger);
  try {
    const data = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
    renderDetail(data);
    return true;
  } catch (err) {
    body.innerHTML = `<div class="empty error">${escapeHtml(err.message)}</div>`;
    return false;
  }
}

function fileLink(label, info) {
  if (!info || !info.path) return `<span class="muted">未关联</span>`;
  if (!info.exists) return `<span class="badge bad">文件不存在</span> <code>${escapeHtml(info.path)}</code>`;
  if (info.is_dir) {
    const request = info.request && info.request.exists ? info.request : null;
    return `${request
      ? `<a href="${fileUrl(request.path)}" target="_blank" rel="noopener">${escapeHtml(label)} · REQUEST.md</a>`
      : `<span class="muted">交接目录（未找到 REQUEST.md）</span>`}
      <code>${escapeHtml(info.path)}</code>`;
  }
  return `<a href="${fileUrl(info.path)}" target="_blank" rel="noopener">${escapeHtml(label)}</a>
          <code>${escapeHtml(info.path)}</code>`;
}

function renderDetail(data) {
  const t = data.task;
  const project = data.project || {};
  const files = data.files || {};
  const handoff = data.handoff;
  const options = statusOptions(t.status);
  const canCreate = data.allowed_actions?.create_handoff && !t.source_handoff;
  document.getElementById("detail-title").textContent = `${t.task_id} · ${t.title}`;
  document.getElementById("detail-body").innerHTML = `
    <div class="detail-title">${escapeHtml(t.title)}</div>
    <dl class="kv-grid">
      <dt>项目</dt><dd>${escapeHtml(project.name || t.project_id || "（无项目）")} <span class="muted">${escapeHtml(project.root || "")}</span></dd>
      <dt>状态</dt><dd>
        <select id="detail-status" data-detail-task="${escapeHtml(t.task_id)}">${options}</select>
        <span class="muted">${t.status_source === "auto" ? "（随交接记录自动同步）" : "（人工设置）"}</span>
      </dd>
      <dt>优先级</dt><dd><span class="prio p-${escapeHtml(t.priority)}">${escapeHtml(t.priority)}</span></dd>
      <dt>交付模式</dt><dd>${escapeHtml(deliveryLabel(t.delivery_mode || t.review_tier || project.review_tier))}</dd>
      <dt>执行 Agent</dt><dd>${escapeHtml(agentLabel(t.assigned_agent))}${agentBadge(t.assigned_agent)}${agentById(t.assigned_agent)?.note ? ` <span class="muted">${escapeHtml(agentById(t.assigned_agent).note)}</span>` : ""}</dd>
      <dt>创建时间</dt><dd>${escapeHtml(t.created_at)}</dd>
      <dt>更新时间</dt><dd>${escapeHtml(t.updated_at)}</dd>
      <dt>交接请求</dt><dd>${fileLink("打开请求", files.source_handoff)}</dd>
      <dt>实现报告</dt><dd>${fileLink("打开报告", files.report)}</dd>
      <dt>交接状态</dt><dd>${handoff
        ? `${escapeHtml(handoff.status_text || "无状态")} / 报告 ${escapeHtml(handoff.report_state || "无")} ${statusBadge(handoff.derived_status)}`
        : `<span class="muted">未关联交接记录</span>`}</dd>
    </dl>
    <div>
      <div class="muted" style="margin-bottom:5px">任务描述</div>
      <div class="detail-desc">${escapeHtml(t.description || "（空）")}</div>
    </div>
    ${t.rework_note ? `<div class="rework-box" id="detail-rework">
      <div class="rework-head">当前返工要求 <span class="badge bad">需返工</span>
        <button class="btn btn-xs btn-ghost" id="rework-edit-btn" type="button">编辑</button></div>
      <div class="detail-desc" id="rework-view">${escapeHtml(t.rework_note)}</div>
      <form id="rework-edit-form" class="rework-form" hidden>
        <textarea id="rework-edit-note" rows="4" aria-label="返工要求">${escapeHtml(t.rework_note)}</textarea>
        <div class="dialog-actions" style="justify-content:flex-start">
          <button class="btn btn-sm" type="submit">保存</button>
          <button class="btn btn-sm btn-ghost" type="button" id="rework-edit-cancel">取消</button>
        </div>
      </form>
    </div>` : ""}
    ${t.notes ? `<div><div class="muted" style="margin-bottom:5px">备注</div><div class="detail-desc">${escapeHtml(t.notes)}</div></div>` : ""}
    <section class="collab-card">
      <div class="collab-head"><h3>修改范围</h3><span class="muted">只阻止其他任务同时改同一处；不会自动合并</span></div>
      <div id="detail-scopes" class="collab-list"></div>
      <form id="scope-form" class="collab-form">
        <select id="scope-repo" aria-label="仓库"></select>
        <input id="scope-path" placeholder="src/app.py 或 src" aria-label="仓库内相对路径">
        <select id="scope-kind" aria-label="类型"><option value="file">文件</option><option value="dir">目录</option></select>
        <button class="btn btn-sm" type="submit">登记范围</button>
      </form>
      <div class="hint">范围必须写在仓库内；登记后任务会变为「需要范围」。与他人重叠时默认拒绝。</div>
    </section>
    <section class="collab-card">
      <div class="collab-head"><h3>讨论</h3><span class="muted">留言不授予执行权</span></div>
      <div id="detail-comments" class="collab-list"></div>
      <form id="comment-form" class="collab-form">
        <select id="comment-kind" aria-label="留言类型">
          <option value="question">提问</option><option value="blocker">阻塞</option><option value="handoff">交接</option>
        </select>
        <textarea id="comment-body" placeholder="写一句可执行的提问、阻塞点或交接说明" aria-label="留言"></textarea>
        <button class="btn btn-sm" type="submit">发表留言</button>
      </form>
    </section>
    <section class="collab-card">
      <div class="collab-head"><h3>验证记录</h3><span class="muted">Hub 不执行命令，只记录证据与快照</span></div>
      <div id="detail-verifications" class="collab-list"></div>
      <form id="verify-form" class="collab-form">
        <select id="verify-command" aria-label="测试命令"></select>
        <input id="verify-evidence" placeholder="证据文件路径（可选）" aria-label="证据路径">
        <select id="verify-result" aria-label="结果"><option value="passed">通过</option><option value="failed">失败</option><option value="blocked">阻塞</option></select>
        <button class="btn btn-sm" type="submit">记录验证</button>
      </form>
    </section>
    <div class="dialog-actions" style="justify-content:flex-start">
      ${canCreate ? `<button class="btn" id="detail-create-handoff" data-task="${escapeHtml(t.task_id)}">生成 AI-HANDOFF 请求</button>` : ""}
      ${t.source_handoff ? `<span class="muted">已关联交接请求；如需重建请在「交接记录」页手动处理。</span>` : ""}
      <button class="btn btn-sm" id="detail-backup" data-task="${escapeHtml(t.task_id)}">备份任务</button>
      <button class="btn btn-sm" id="detail-archive" data-task="${escapeHtml(t.task_id)}">${t.archived_at ? "从归档恢复" : "归档任务"}</button>
      ${t.status === "待审查" ? `<button class="btn btn-sm" id="detail-rework-btn" data-task="${escapeHtml(t.task_id)}">退回返工</button>` : ""}
      <button class="btn btn-sm btn-danger" id="detail-delete" data-task="${escapeHtml(t.task_id)}">删除任务</button>
    </div>
    <form id="rework-form" class="rework-form" hidden>
      <label>返工内容（问题、期望改法、复验点；必填）</label>
      <textarea id="rework-note" rows="4" placeholder="例如：导出按钮点击后没有反馈；期望改成先校验再提交；复验点：导出成功提示与文件生成。"></textarea>
      <div class="dialog-actions" style="justify-content:flex-start">
        <button class="btn btn-sm" type="submit">确认退回返工</button>
        <button class="btn btn-sm btn-ghost" type="button" id="rework-cancel">取消</button>
      </div>
    </form>`;

  document.getElementById("detail-edit").addEventListener("click", () => {
    const dialog = document.getElementById("detail-dialog");
    const trigger = dialog._trigger;
    dialog.close();
    openEditDialog(t.task_id, trigger);
  });
  document.getElementById("detail-status").addEventListener("change", (event) => {
    changeStatus(t.task_id, event.target.value, event.target);
  });
  document.getElementById("detail-backup").addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    btn.disabled = true;
    try {
      const result = await api(`/api/tasks/${encodeURIComponent(t.task_id)}/backup`, { method: "POST", body: {} });
      const missing = (result.backup.missing || []).length;
      toast(`已备份 ${t.task_id}${missing ? `；${missing} 个关联文件缺失` : ""}`);
    } catch (err) {
      showError(`备份 ${t.task_id} 失败：${err.message}`);
    } finally {
      btn.disabled = false;
    }
  });

  const reworkBtn = document.getElementById("detail-rework-btn");
  if (reworkBtn) {
    reworkBtn.addEventListener("click", () => {
      document.getElementById("rework-form").hidden = false;
      document.getElementById("rework-note").focus();
    });
  }
  const reworkCancel = document.getElementById("rework-cancel");
  if (reworkCancel) {
    reworkCancel.addEventListener("click", () => {
      document.getElementById("rework-form").hidden = true;
    });
  }
  const reworkEditBtn = document.getElementById("rework-edit-btn");
  if (reworkEditBtn) {
    reworkEditBtn.addEventListener("click", () => {
      document.getElementById("rework-edit-form").hidden = false;
      document.getElementById("rework-edit-note").focus();
    });
  }
  const reworkEditCancel = document.getElementById("rework-edit-cancel");
  if (reworkEditCancel) {
    reworkEditCancel.addEventListener("click", () => {
      document.getElementById("rework-edit-form").hidden = true;
    });
  }
  const reworkEditForm = document.getElementById("rework-edit-form");
  if (reworkEditForm) {
    reworkEditForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const note = document.getElementById("rework-edit-note").value.trim();
      if (!note) { showError("返工要求不能为空"); return; }
      try {
        await api(`/api/tasks/${encodeURIComponent(t.task_id)}`, {
          method: "PATCH",
          body: { rework_note: note, expected_revision: t.revision },
        });
        toast("返工要求已更新");
        await openTaskDetail(t.task_id);
        await loadTasks();
      } catch (err) {
        showError(`保存返工要求失败：${err.message}`);
      }
    });
  }
  const reworkForm = document.getElementById("rework-form");
  if (reworkForm) {
    reworkForm.addEventListener("submit", async (event) => {
      event.preventDefault();
      const note = document.getElementById("rework-note").value.trim();
      if (!note) { showError("返工内容不能为空"); return; }
      const btn = event.submitter;
      if (btn) btn.disabled = true;
      try {
        await api(`/api/tasks/${encodeURIComponent(t.task_id)}/rework`, {
          method: "POST",
          body: { note, expected_revision: t.revision },
        });
        toast(`${t.task_id} 已退回返工`);
        document.getElementById("detail-dialog").close();
        await loadTasks();
        if (state.overview) loadOverview();
      } catch (err) {
        showError(`退回返工失败：${err.message}`);
        if (btn) btn.disabled = false;
      }
    });
  }
  document.getElementById("detail-archive").addEventListener("click", async (event) => {
    if (!(await applyArchiveChange(t, !t.archived_at, event.currentTarget))) return;
    document.getElementById("detail-dialog").close();
    await loadTasks();
    await loadOverview();
  });

  document.getElementById("detail-delete").addEventListener("click", async (event) => {
    const btn = event.currentTarget;
    const confirmed = window.confirm(
      `确认删除 ${t.task_id}「${t.title}」？\n\n这是逻辑删除：任务会从列表和统计中移除，编号与交接文件保留，导入任务不会被同步重新创建。`
    );
    if (!confirmed) return;
    btn.disabled = true;
    try {
      await api(`/api/tasks/${encodeURIComponent(t.task_id)}`, { method: "DELETE", headers: { "X-ProjectHub-Actor": "manual" } });
      document.getElementById("detail-dialog").close();
      toast(`已删除 ${t.task_id}`);
      await loadTasks();
      await loadOverview();
    } catch (err) {
      showError(`删除 ${t.task_id} 失败：${err.message}`);
    } finally {
      btn.disabled = false;
    }
  });

  const createBtn = document.getElementById("detail-create-handoff");
  if (createBtn) {
    createBtn.addEventListener("click", async () => {
      createBtn.disabled = true;
      try {
        const result = await api(`/api/tasks/${encodeURIComponent(t.task_id)}/handoff`, { method: "POST", body: {} });
        toast(`已生成交接请求：${result.request_path}`);
        await openTaskDetail(t.task_id);
        loadOverview();
      } catch (err) {
        showError(`生成交接请求失败：${err.message}`);
      } finally {
        createBtn.disabled = false;
      }
    });
  }
  bindCollaboration(t, data);
}

async function openBackups() {
  const dialog = document.getElementById("backup-dialog");
  openDialog(dialog, document.getElementById("task-backups-btn"));
  const box = document.getElementById("backup-list");
  box.innerHTML = `<div class="empty">读取中…</div>`;
  try {
    const data = await api("/api/task-backups");
    if (!data.backups.length) {
      box.innerHTML = `<div class="empty">还没有任务备份。打开任务详情，点「备份任务」。</div>`;
      return;
    }
    box.innerHTML = data.backups.map((b) => `
      <div class="collab-row">
        <div>
          <strong>${escapeHtml(b.task_id || "—")} · ${escapeHtml(b.title || "")}</strong>
          <div class="muted">${escapeHtml(b.created_at || "")} · ${escapeHtml(b.project_id || "")}${b.missing?.length ? ` · 缺失 ${b.missing.length} 个文件` : ""}</div>
        </div>
        <div class="actions">
          <button class="btn btn-sm" data-restore-backup="${escapeHtml(b.backup_id)}">预览并恢复</button>
        </div>
      </div>`).join("");
  } catch (err) {
    box.innerHTML = `<div class="empty error">读取备份失败：${escapeHtml(err.message)}</div>`;
  }
}

async function restoreBackup(backupId, button) {
  button.disabled = true;
  try {
    const preview = await api(`/api/task-backups/${encodeURIComponent(backupId)}`);
    const meta = preview.backup;
    const conflict = preview.mode === "new_task_id";
    const message = [
      `备份：${meta.task.task_id} · ${meta.task.title}`,
      `备份时间：${meta.created_at}`,
      conflict ? "原编号当前被占用；恢复会创建新编号，不会覆盖现有记录。" : "原编号可用；恢复会创建一张新任务（不会复用原编号）。",
      meta.report_file ? "附带报告会复制到新任务。" : "没有附带报告。",
      "",
      "确认恢复？",
    ].join("\n");
    if (!window.confirm(message)) return;
    const result = await api(`/api/task-backups/${encodeURIComponent(backupId)}/restore`, {
      method: "POST", body: { confirm: true },
    });
    toast(`已恢复为 ${result.restored.task_id}`);
    document.getElementById("backup-dialog").close();
    await loadTasks();
    await loadOverview();
  } catch (err) {
    showError(`恢复备份失败：${err.message}`);
  } finally {
    button.disabled = false;
  }
}

function collabRepoOptions(project) {
  const repos = project?.repos || [];
  if (!repos.length) return `<option value="root">项目根目录</option>`;
  return repos.map((repo) => `<option value="${escapeHtml(repo.id)}">${escapeHtml(repo.name || repo.id)}</option>`).join("");
}

function collabScopeLabel(scope) {
  return `${scope.repo_key} · ${scope.rel_path}${scope.kind === "dir" ? "/" : ""}`;
}

function collabTime(value) {
  return String(value || "").replace("T", " ").slice(0, 16);
}

function renderCommentList(task, comments) {
  const box = document.getElementById("detail-comments");
  if (!box) return;
  box.innerHTML = comments.length
    ? comments.map((comment) => {
        const isUser = comment.author === "用户";
        const editing = EDITING_COMMENT && EDITING_COMMENT.taskId === task.task_id
          && EDITING_COMMENT.commentId === comment.comment_id;
        const edited = comment.updated_at && comment.updated_at !== comment.created_at
          ? ` · 已编辑 ${escapeHtml(collabTime(comment.updated_at))}` : "";
        const body = editing
          ? `<textarea class="comment-edit" data-edit-body aria-label="编辑留言">${escapeHtml(EDITING_COMMENT.draft)}</textarea>
             <div class="comment-actions"><button class="btn btn-sm" type="button" data-save-comment>保存</button><button class="btn btn-sm btn-ghost" type="button" data-cancel-comment>取消</button></div>`
          : `<div class="comment-body">${escapeHtml(comment.body)}</div>`;
        return `<div class="collab-row collab-comment" data-comment-id="${escapeHtml(comment.comment_id)}">
          <div class="comment-head"><span class="comment-author ${isUser ? "user" : "agent"}">${isUser ? "用户（你）" : "Agent · " + escapeHtml(comment.author)}</span>
          <span class="muted">${escapeHtml(comment.kind)} · ${escapeHtml(collabTime(comment.created_at))}${edited}</span>
          ${isUser && !editing ? `<button class="btn btn-xs btn-ghost" type="button" data-edit-comment="${escapeHtml(comment.comment_id)}">编辑</button>` : ""}</div>
          ${body}${comment.related_task_id ? `<div class="muted">关联 ${escapeHtml(comment.related_task_id)}</div>` : ""}
        </div>`;
      }).join("")
    : `<div class="empty">还没有留言。发表后会区分「用户」与「Agent」署名；只能编辑自己写的内容。</div>`;
  box.onclick = async (event) => {
    const edit = event.target.closest("[data-edit-comment]");
    if (edit) {
      const id = edit.dataset.editComment;
      const comment = comments.find((item) => item.comment_id === id);
      if (!comment) return;
      EDITING_COMMENT = { taskId: task.task_id, commentId: id, draft: comment.body,
        updatedAt: comment.updated_at || comment.created_at, version: Number(comment.version || 1) };
      renderCommentList(task, comments);
      box.querySelector("[data-edit-body]")?.focus();
      return;
    }
    if (event.target.closest("[data-cancel-comment]")) {
      EDITING_COMMENT = null;
      renderCommentList(task, comments);
      return;
    }
    const save = event.target.closest("[data-save-comment]");
    if (!save || !EDITING_COMMENT) return;
    const textarea = box.querySelector("[data-edit-body]");
    const body = textarea ? textarea.value.trim() : "";
    EDITING_COMMENT.draft = textarea ? textarea.value : EDITING_COMMENT.draft;
    if (!body) return showError("留言不能为空。");
    save.disabled = true;
    try {
      await api(`/api/tasks/${encodeURIComponent(task.task_id)}/comments/${encodeURIComponent(EDITING_COMMENT.commentId)}`, {
        method: "PATCH",
        body: { body, author: "用户", expected_updated_at: EDITING_COMMENT.updatedAt,
          expected_version: EDITING_COMMENT.version },
      });
      EDITING_COMMENT = null;
      toast("留言已更新");
      const latest = await api(`/api/tasks/${encodeURIComponent(task.task_id)}`);
      renderDetail(latest);
    } catch (err) {
      save.disabled = false;
      showError(err.code === "comment_conflict"
        ? "留言已被另一个窗口更新；当前输入已保留，请复制内容后刷新再保存。"
        : `更新留言失败：${err.message}（输入已保留）`);
    }
  };
  box.querySelector("[data-edit-body]")?.addEventListener("input", (event) => {
    if (EDITING_COMMENT) EDITING_COMMENT.draft = event.target.value;
  });
}

function bindCollaboration(task, data) {
  const collab = data.collaboration || {};
  const scopes = collab.scopes || [];
  const comments = collab.comments || [];
  const scopesBox = document.getElementById("detail-scopes");
  scopesBox.innerHTML = scopes.length
    ? scopes.map((scope) => `<div class="collab-row"><code>${escapeHtml(collabScopeLabel(scope))}</code><span class="badge ${scope.state === "active" ? "ok" : "bad"}">${escapeHtml(scope.state)}</span></div>`).join("")
    : `<div class="empty">尚未登记修改范围${task.scope_policy === "required" ? "；领取前必须登记" : "（旧任务可按原方式领取）"}。</div>`;
  document.getElementById("scope-repo").innerHTML = collabRepoOptions(data.project);

  const commentsBox = document.getElementById("detail-comments");
  renderCommentList(task, comments);
  const commentBody = document.getElementById("comment-body");
  const draftKey = task.task_id;
  if (COMMENT_DRAFTS.has(draftKey)) commentBody.value = COMMENT_DRAFTS.get(draftKey);
  commentBody.oninput = () => COMMENT_DRAFTS.set(draftKey, commentBody.value);
  document.getElementById("comment-form").onsubmit = async (event) => {
    event.preventDefault();
    const body = commentBody.value.trim();
    if (!body) return showError("留言不能为空。");
    try {
      await api(`/api/tasks/${encodeURIComponent(task.task_id)}/comments`, {
        method: "POST",
        body: { body, kind: document.getElementById("comment-kind").value, author: "用户" },
      });
      COMMENT_DRAFTS.delete(draftKey);
      commentBody.value = "";
      toast("留言已发表");
      const latest = await api(`/api/tasks/${encodeURIComponent(task.task_id)}`);
      renderDetail(latest);
    } catch (err) {
      showError(`发表留言失败：${err.message}`);
    }
  };

  loadCommandsAndVerifications(task).catch((err) => {
    document.getElementById("detail-verifications").innerHTML = `<div class="empty error">${escapeHtml(err.message)}</div>`;
  });
}

async function loadCommandsAndVerifications(task) {
  const [commandsData, verifyData] = await Promise.all([
    api(`/api/projects/${encodeURIComponent(task.project_id)}/test-commands`).catch(() => ({ commands: [], config: {} })),
    api(`/api/tasks/${encodeURIComponent(task.task_id)}/verifications`).catch(() => ({ commands: [] })),
  ]);
  const commands = commandsData.commands || [];
  const box = document.getElementById("detail-verifications");
  const runs = verifyData.commands || [];
  box.innerHTML = runs.length
    ? runs.map((run) => `<div class="collab-row"><div><code>${escapeHtml(run.command_text)}</code>
        <span class="badge ${run.reusable ? "ok" : "bad"}">${escapeHtml(run.status)}</span></div>
        <div class="muted">${escapeHtml(run.result)} · ${escapeHtml(collabTime(run.executed_at))} · ${escapeHtml(run.executed_by)}</div></div>`).join("")
    : `<div class="empty">还没有验证记录。</div>`;
  const select = document.getElementById("verify-command");
  select.innerHTML = commands.length
    ? commands.map((cmd) => `<option value="${escapeHtml(cmd.command_id)}">${escapeHtml(cmd.name)} · ${escapeHtml(cmd.command)}</option>`).join("")
    : `<option value="">（该项目还没有登记测试命令）</option>`;
  document.getElementById("verify-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const commandId = select.value;
    if (!commandId) return showError("请先在项目配置中登记测试命令。");
    try {
      await api(`/api/tasks/${encodeURIComponent(task.task_id)}/verifications`, {
        method: "POST",
        body: {
          command_id: commandId,
          result: document.getElementById("verify-result").value,
          evidence_path: document.getElementById("verify-evidence").value.trim(),
          executed_by: "DSH",
        },
      });
      toast("验证记录已保存");
      await loadCommandsAndVerifications(task);
    } catch (err) {
      showError(`记录验证失败：${err.message}`);
    }
  });
}

/* ---------- 交接记录 ---------- */

async function loadHandoffs() {
  if (state.loadingHandoffs) return false;
  state.loadingHandoffs = true;
  const box = document.getElementById("handoff-list");
  const conflictBox = document.getElementById("handoff-conflicts");
  const projectId = document.getElementById("handoff-project").value;
  if (!state.handoffs.length) box.innerHTML = `<div class="empty">正在扫描…</div>`;
  try {
    const data = await api("/api/handoffs" + (projectId ? "?project_id=" + encodeURIComponent(projectId) : ""));
    const signature = JSON.stringify(data);
    if (state.currentView !== "handoffs" || signature === state.handoffsSignature) {
      clearError();
      return true;
    }
    state.handoffsSignature = signature;
    state.handoffs = data.handoffs;
    renderHandoffConflicts(data.conflicts || []);
    if (!data.handoffs.length) {
      box.innerHTML = `<div class="empty">没有扫描到交接记录。</div>`;
    } else {
      box.innerHTML = data.handoffs.map(handoffCard).join("");
    }
    clearError();
    return true;
  } catch (err) {
    conflictBox.hidden = true;
    box.innerHTML = `<div class="empty error">扫描失败：${escapeHtml(err.message)}</div>`;
    showError(err.message);
    return false;
  } finally {
    state.loadingHandoffs = false;
  }
}

function renderHandoffConflicts(conflicts) {
  const box = document.getElementById("handoff-conflicts");
  if (!conflicts.length) {
    box.hidden = true;
    box.innerHTML = "";
    return;
  }
  box.hidden = false;
  const cards = conflicts.map((conflict) => {
    const records = (conflict.records || []).map((record) => {
      const tasks = (record.tasks || []).map((task) =>
        `任务 ${escapeHtml(task.task_id)} · ${escapeHtml(task.status)}${task.deleted ? "（已删除）" : ""}`
      ).join("；") || "无关联任务";
      const exists = record.path_exists ? "文件存在" : "文件已不存在";
      return `<li><code>${escapeHtml(record.request_path)}</code><span>${exists} · ${tasks}</span></li>`;
    }).join("");
    const fallback = records ? "" : `<li><code>${escapeHtml(conflict.request_path)}</code><span>${conflict.path_exists ? "文件存在" : "文件已不存在"} · ${escapeHtml(conflict.reason || "未登记冲突明细")}</span></li>`;
    return `
      <article class="conflict-item">
        <div class="conflict-title">
          <strong>${escapeHtml(conflict.project_name || conflict.project_id)}</strong>
          <span class="badge bad">历史重复记录</span>
          <span class="muted">${escapeHtml(conflict.identity_key)}</span>
        </div>
        <div class="conflict-meta">检测于 ${escapeHtml(conflict.detected_at || "—")}。该包已跳过自动同步和导入，原有交接记录、任务与人工状态均保留。</div>
        <ul>${records || fallback}</ul>
      </article>`;
  }).join("");
  box.innerHTML = `
    <div class="conflict-head">
      <strong>需要人工核对：${conflicts.length} 个交接包存在历史重复记录</strong>
      <div>为避免覆盖原有任务关联，这些包不会自动归并。请按下方路径核对，决定保留哪一条记录后再处理。</div>
    </div>
    <div class="conflict-items">${cards}</div>`;
}

function handoffCard(item) {
  const requestLink = item.request_file
    ? `<a href="${fileUrl(item.request_file)}" target="_blank" rel="noopener">请求文件</a>`
    : "";
  const reportLink = item.report_exists
    ? `<a href="${fileUrl(item.report_path)}" target="_blank" rel="noopener">实现报告</a>`
    : `<span class="muted">无报告</span>`;
  const snapshotLink = item.snapshot_path
    ? `<a href="${fileUrl(item.snapshot_path)}" target="_blank" rel="noopener">快照</a>`
    : "";
  const taskLink = item.task_deleted
    ? `<span class="badge muted">任务 ${escapeHtml(item.task_id)} 已删除</span>`
    : item.imported
      ? `<button class="btn btn-sm btn-ghost" data-open-task="${escapeHtml(item.task_id)}">任务 ${escapeHtml(item.task_id)} · ${escapeHtml(item.task_status || "")}</button>`
      : item.can_import !== false
        ? `<button class="btn btn-sm" data-import-handoff="${escapeHtml(item.handoff_id)}">导入为任务</button>`
        : `<span class="badge muted">需人工核对</span>`;
  const conflictBadge = item.conflict
    ? `<span class="badge bad">历史冲突 · 已跳过自动同步</span>`
    : "";
  return `
    <article class="handoff-card">
      <div class="handoff-head">
        <div>
          <div class="handoff-title">${escapeHtml(item.title)} ${conflictBadge}</div>
          <div class="handoff-meta">
            <span>${escapeHtml(item.project_name)}</span>
            <span>${escapeHtml(item.kind === "brief" ? "单文件简报" : item.folder)}</span>
            <span>State: ${escapeHtml(item.status_text || "—")}</span>
            <span>Report: ${escapeHtml(item.report_state || "—")}</span>
            <span>证据 ${item.evidence_count} 项</span>
            <span>更新 ${escapeHtml(item.updated_at || "—")}</span>
          </div>
        </div>
        <div>${statusBadge(item.derived_status)}</div>
      </div>
      <div class="path">${escapeHtml(item.request_path)}</div>
      <div class="handoff-links">
        ${requestLink}${reportLink}${snapshotLink}${taskLink}
      </div>
    </article>`;
}

async function syncHandoffs() {
  const btn = document.getElementById("handoff-sync-btn");
  btn.disabled = true;
  try {
    const data = await api("/api/handoffs/sync", { method: "POST", body: {} });
    const conflictNote = data.conflict_count
      ? `，跳过 ${data.skipped_conflicts} 个历史冲突（共 ${data.conflict_count} 条待核对）`
      : "";
    toast(`扫描 ${data.scanned} 条：新导入 ${data.imported}，已存在 ${data.existing}${conflictNote}`);
    await loadHandoffs();
    await loadTasks();
    await loadOverview();
  } catch (err) {
    showError(`同步失败：${err.message}`);
  } finally {
    btn.disabled = false;
  }
}

async function importHandoff(handoffId) {
  try {
    const data = await api(`/api/handoffs/${encodeURIComponent(handoffId)}/import`, { method: "POST", body: {} });
    toast(`已导入任务 ${data.task.task_id}`);
    await loadHandoffs();
    await loadTasks();
    await loadOverview();
  } catch (err) {
    showError(`导入失败：${err.message}`);
  }
}

/* ---------- 新建任务 ---------- */

async function openCreateDialog() {
  await loadSettings();
  await loadAgents();
  document.getElementById("task-form").reset();
  fillAgentSelect("form-agent", { current: "未指派" });
  const projectOptions = state.projects.map(
    (p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.name)}（${escapeHtml(p.id)}）</option>`
  ).join("");
  const noneOption = state.taskPolicy
    ? `<option value="">（无项目）</option>`
    : "";
  const select = document.getElementById("form-project");
  select.innerHTML = projectOptions + noneOption;
  // 有已登记项目时默认仍选第一个项目；只有开启策略且项目列表为空时才落到“无项目”。
  select.selectedIndex = projectOptions ? 0 : (state.taskPolicy ? 0 : -1);
  syncDeliveryDefault();
  openDialog(document.getElementById("task-dialog"));
}

function syncDeliveryDefault() {
  const projectId = document.getElementById("form-project").value;
  const project = state.projects.find((item) => item.id === projectId);
  document.getElementById("form-delivery").value = project?.review_tier === "standard" ? "standard" : "lightweight";
}

async function submitTaskForm(event) {
  event.preventDefault();
  const submit = document.getElementById("task-submit");
  const projectId = document.getElementById("form-project").value;
  const title = document.getElementById("form-title").value.trim();
  const description = document.getElementById("form-description").value.trim();
  if ((!projectId && !state.taskPolicy) || !title || !description) {
    showError(state.taskPolicy
      ? "任务名称和任务描述都必须填写。"
      : "项目、任务名称和任务描述都必须填写。");
    return;
  }
  submit.disabled = true;
  let created = null;
  try {
    const data = await api("/api/tasks", {
      method: "POST",
      body: {
        project_id: projectId,
        title,
        description,
        priority: document.getElementById("form-priority").value,
        assigned_agent: document.getElementById("form-agent").value,
        status: document.getElementById("form-status").value,
        review_tier: document.getElementById("form-delivery").value,
        notes: document.getElementById("form-notes").value.trim(),
      },
    });
    created = data.task;
    document.getElementById("task-dialog").close();
    toast(`已创建 ${created.task_id}`);
    if (document.getElementById("form-with-handoff").checked) {
      try {
        const result = await api(`/api/tasks/${encodeURIComponent(created.task_id)}/handoff`, { method: "POST", body: {} });
        toast(`已生成交接请求：${result.request_path}`);
      } catch (err) {
        showError(`任务已创建，但交接请求生成失败：${err.message}`);
      }
    }
    await loadTasks();
    await loadOverview();
    if (document.getElementById("view-tasks").hidden === false) {
      // 保持当前筛选不变，新任务若不在结果里，用户可清空筛选查看
    }
  } catch (err) {
    showError(`创建任务失败：${err.message}`);
  } finally {
    submit.disabled = false;
  }
}

/* ---------- 编辑任务与冲突 ---------- */

function markEditConflict(task) {
  const banner = document.getElementById("edit-conflict");
  document.getElementById("edit-conflict-text").textContent =
    `当前任务已更新到 revision ${task.revision}，你的草稿基于 revision ${state.editing.baseRevision}。` +
    "草稿会保留；请先「保留草稿并载入最新」，确认后再保存。";
  banner.hidden = false;
  document.getElementById("edit-save").disabled = true;
  state.editing.conflict = true;
  state.editing.latest = task;
}

function checkEditingConflict(tasks) {
  if (!state.editing) return;
  const fresh = tasks.find((t) => t.task_id === state.editing.taskId);
  if (fresh && fresh.revision > state.editing.baseRevision) markEditConflict(fresh);
}

async function openEditDialog(taskId, trigger) {
  const dialog = document.getElementById("edit-dialog");
  try {
    const data = await api(`/api/tasks/${encodeURIComponent(taskId)}`);
    const t = data.task;
    state.editing = { taskId: t.task_id, baseRevision: t.revision, conflict: false, latest: null };
    await loadAgents();
    fillAgentSelect("edit-agent", { includeDisabled: true, current: t.assigned_agent });
    document.getElementById("edit-title").value = t.title;
    document.getElementById("edit-priority").value = t.priority;
    document.getElementById("edit-agent").value = t.assigned_agent;
    document.getElementById("edit-description").value = t.description || "";
    document.getElementById("edit-notes").value = t.notes || "";
    document.getElementById("edit-conflict").hidden = true;
    document.getElementById("edit-save").disabled = false;
    openDialog(dialog, trigger);
  } catch (err) {
    showError(`读取任务失败：${err.message}`);
  }
}

async function submitEditForm(event) {
  event.preventDefault();
  if (!state.editing || state.editing.conflict) return;
  const save = document.getElementById("edit-save");
  save.disabled = true;
  try {
    await api(`/api/tasks/${encodeURIComponent(state.editing.taskId)}`, {
      method: "PATCH",
      body: {
        title: document.getElementById("edit-title").value.trim(),
        priority: document.getElementById("edit-priority").value,
        assigned_agent: document.getElementById("edit-agent").value,
        description: document.getElementById("edit-description").value,
        notes: document.getElementById("edit-notes").value,
        expected_revision: state.editing.baseRevision,
      },
    });
    document.getElementById("edit-dialog").close();
    state.editing = null;
    toast("任务已保存");
    await loadTasks();
    await loadOverview();
  } catch (err) {
    if (err.code === "version_conflict") {
      const task = err.details?.task;
      if (task) {
        markEditConflict(task);
      } else {
        document.getElementById("edit-conflict-text").textContent = "任务已被外部修改，请重新载入后再保存。";
        document.getElementById("edit-conflict").hidden = false;
        document.getElementById("edit-save").disabled = true;
        state.editing.conflict = true;
      }
    } else {
      showError(`保存失败：${err.message}`);
      save.disabled = false;
    }
  }
}

async function reloadEditLatest() {
  if (!state.editing) return;
  try {
    const data = await api(`/api/tasks/${encodeURIComponent(state.editing.taskId)}`);
    state.editing.baseRevision = data.task.revision;
    state.editing.conflict = false;
    document.getElementById("edit-conflict").hidden = true;
    document.getElementById("edit-save").disabled = false;
    toast(`已载入 revision ${data.task.revision}，草稿保留，请确认后保存。`);
  } catch (err) {
    showError(`载入最新失败：${err.message}`);
  }
}


/* ---------- 通知（前台右下角 / 后台系统通知） ---------- */

function notificationSupported() {
  return typeof Notification !== "undefined";
}

function systemNotifyReady() {
  return notificationSupported() && Notification.permission === "granted";
}

function ensureNotifyStack() {
  let stack = document.getElementById("notify-stack");
  if (!stack) {
    stack = document.createElement("div");
    stack.id = "notify-stack";
    stack.className = "notify-stack";
    document.body.appendChild(stack);
  }
  return stack;
}

function pushToast(title, body, onClick) {
  const stack = ensureNotifyStack();
  const card = document.createElement("button");
  card.type = "button";
  card.className = "notify-card";
  card.innerHTML = `<strong>${escapeHtml(title)}</strong><span>${escapeHtml(body)}</span>`;
  card.addEventListener("click", () => {
    card.remove();
    window.focus();
    if (onClick) onClick();
  });
  stack.appendChild(card);
  setTimeout(() => card.remove(), 30000);
}

async function desktopNotify(title, body, url, notificationId) {
  try {
    const response = await fetch("/api/notify", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-ProjectHub": "1" },
      body: JSON.stringify({ title, body, url, notification_id: notificationId || "" }),
    });
    const data = await response.json();
    return Boolean(data && data.desktop);
  } catch (err) {
    return false;
  }
}

async function notifyUser(title, body, onClick, tag, taskId) {
  const notificationId = `${tag || "projecthub"}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;
  if (state.allowDesktopNotifications && document.hidden) {
    const query = taskId
      ? `#task=${encodeURIComponent(taskId)}&ntf=${encodeURIComponent(notificationId)}`
      : "";
    const url = location.origin + "/" + query;
    if (await desktopNotify(title, body, url, notificationId)) return;
  }
  if (state.allowDesktopNotifications && document.hidden && systemNotifyReady()) {
    try {
      const note = new Notification(title, { body, tag, silent: false });
      note.onclick = () => {
        window.focus();
        if (taskId) openTaskDetail(taskId, null);
        else if (onClick) onClick();
        note.close();
      };
      return;
    } catch (err) {
      /* 系统通知失败时退回页面内提醒 */
    }
  }
  pushToast(title, body, onClick);
}

function requestNotifyPermission() {
  if (!notificationSupported()) return;
  if (Notification.permission === "default") {
    try { Notification.requestPermission(); } catch (err) { /* 忽略 */ }
  }
}

document.addEventListener("click", requestNotifyPermission, { once: true });

/* ---------- 待审查 / AI 删除提醒 ---------- */

function seenKey(name) {
  return `projecthub.seen.${name}.v1.${location.port || "default"}`;
}

function readSeen(name) {
  try {
    const raw = localStorage.getItem(seenKey(name));
    return raw ? new Set(JSON.parse(raw)) : null;
  } catch (err) {
    return null;
  }
}

function writeSeen(name, seen) {
  try {
    localStorage.setItem(seenKey(name), JSON.stringify(Array.from(seen).slice(-800)));
  } catch (err) {
    /* 隐私模式或配额不足时忽略 */
  }
}

async function checkReviewAlerts() {
  let data;
  try {
    data = await api("/api/tasks?status=" + encodeURIComponent("待审查") + "&limit=200");
  } catch (err) {
    return;
  }
  const tasks = data.tasks || [];
  const stored = readSeen("review");
  const seen = stored ? new Set(stored) : new Set(tasks.map((t) => `${t.task_id}@${t.revision}`));
  if (stored) {
    tasks
      .filter((t) => !seen.has(`${t.task_id}@${t.revision}`))
      .forEach((t) => {
        notifyUser(
          "任务进入待审查",
          `${t.task_id} ${t.title}（${t.project_id}）`,
          () => openTaskDetail(t.task_id),
          `review-${t.task_id}-${t.revision}`,
          t.task_id
        );
      });
  }
  tasks.forEach((t) => seen.add(`${t.task_id}@${t.revision}`));
  writeSeen("review", seen);
}

async function checkDeleteAlerts() {
  let data;
  try {
    data = await api("/api/tasks?deleted_only=true&limit=200");
  } catch (err) {
    return;
  }
  const tasks = data.tasks || [];
  const stored = readSeen("deleted");
  const seen = stored ? new Set(stored) : new Set(tasks.map((t) => `${t.task_id}@${t.updated_at}`));
  if (stored) {
    tasks
      .filter((t) => !seen.has(`${t.task_id}@${t.updated_at}`))
      .forEach((t) => {
        const source =
          t.deleted_by === "manual" ? "已删除任务"
          : t.deleted_by === "AI" ? "AI 已删除任务"
          : "任务已删除";
        const suffix = t.deleted_by ? "" : " · 删除来源未记录";
        notifyUser(
          source,
          `${t.task_id} ${t.title}（${t.project_id}）${suffix}`,
          () => {
            setView("tasks");
            showError(`${t.task_id} 已被软删除，可在任务列表的「已删除」中恢复`);
          },
          `delete-${t.task_id}-${t.updated_at}`
        );
      });
  }
  tasks.forEach((t) => seen.add(`${t.task_id}@${t.updated_at}`));
  writeSeen("deleted", seen);
}

/* ---------- 自动刷新（前台 5 秒，隐藏暂停，失败退避） ---------- */

function pollDelay() {
  return Math.min(POLL_MAX_MS, POLL_MS * Math.pow(2, state.pollFailures));
}

function schedulePoll() {
  clearTimeout(state.pollTimer);
  state.pollTimer = null;
  if (document.hidden) return;
  state.pollTimer = setTimeout(pollTick, pollDelay());
}

async function refreshCurrentView() {
  if (state.currentView === "overview") {
    const ok = await loadOverview();
    if (state.currentView === "overview") loadRecent();
    return ok;
  }
  if (state.currentView === "tasks") return loadTasks();
  if (state.currentView === "handoffs") return loadHandoffs();
  return true;
}

async function reportPresence() {
  try {
    const response = await fetch("/api/presence", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-ProjectHub": "1" },
      body: "{}",
    });
    const data = await response.json();
    const pending = (data && data.focus_pending) || [];
    if (!pending.length) return;
    const claimResponse = await fetch("/api/focus/claim", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-ProjectHub": "1" },
      body: JSON.stringify({ consumer: state.consumerId }),
    });
    const claim = await claimResponse.json();
    const request = claim && claim.request;
    if (!request || !request.task_id) return;
    window.focus();
    const shown = await openTaskDetail(request.task_id, null);
    await fetch("/api/focus/receipt", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-ProjectHub": "1" },
      body: JSON.stringify({
        request_id: request.request_id,
        consumer: state.consumerId,
        shown: Boolean(shown),
      }),
    });
  } catch (err) {
    /* 离线时静默 */
  }
}

async function pollTick() {
  reportPresence();
  if (document.hidden) return;
  checkReviewAlerts();
  checkDeleteAlerts();
  const ok = await refreshCurrentView();
  state.pollFailures = ok ? 0 : Math.min(4, state.pollFailures + 1);
  schedulePoll();
}

function startPolling() {
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      clearTimeout(state.pollTimer);
      state.pollTimer = null;
      return;
    }
    checkReviewAlerts();
    checkDeleteAlerts();
    reportPresence();
    refreshCurrentView();
    schedulePoll();
  });
  schedulePoll();
}

/* ---------- 视图与事件 ---------- */

function setView(view) {
  state.currentView = view;
  document.querySelectorAll(".tab").forEach((tab) => {
    const active = tab.dataset.view === view;
    tab.classList.toggle("is-active", active);
    tab.setAttribute("aria-current", active ? "page" : "false");
  });
  for (const name of ["overview", "tasks", "handoffs", "settings"]) {
    document.getElementById("view-" + name).hidden = name !== view;
  }
  if (view === "tasks") { updateCompletedButton(); loadTasks(); }
  if (view === "handoffs") loadHandoffs();
  if (view === "overview") loadOverview();
  history.replaceState(null, "", "#" + view);
}

function bindEvents() {
  installDialogFocus();
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => setView(tab.dataset.view));
  });
  document.getElementById("refresh-btn").addEventListener("click", () => {
    loadHealth();
    if (state.currentView === "overview") loadOverview();
    if (state.currentView === "tasks") loadTasks();
    if (state.currentView === "handoffs") loadHandoffs();
  });
  document.getElementById("error-close").addEventListener("click", clearError);
  document.getElementById("filter-archived").addEventListener("change", () => loadTasks());
  document.getElementById("task-backups-btn").addEventListener("click", openBackups);
  document.getElementById("backup-list").addEventListener("click", (event) => {
    const button = event.target.closest("[data-restore-backup]");
    if (button) restoreBackup(button.dataset.restoreBackup, button);
  });

  document.getElementById("theme-select").addEventListener("change", (event) => {
    applyTheme(event.target.value, true);
    toast(`主题：${event.target.options[event.target.selectedIndex].text}`);
  });
  document.getElementById("help-btn").addEventListener("click", (event) => openHelpDialog(event.currentTarget));
  document.getElementById("recent-count").addEventListener("change", (event) => {
    state.recentCount = clampRecentCount(event.target.value);
    event.target.value = String(state.recentCount);
    writePreference(RECENT_COUNT_KEY, state.recentCount);
    renderRecent();
  });
  document.getElementById("recent-project").addEventListener("change", (event) => {
    state.recentProject = event.target.value || "";
    writePreference(RECENT_PROJECT_KEY, state.recentProject);
    renderRecent();
  });

  for (const id of ["filter-project", "filter-status", "filter-priority", "filter-agent"]) {
    document.getElementById(id).addEventListener("change", loadTasks);
  }
  let searchTimer = null;
  document.getElementById("filter-query").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(loadTasks, 260);
  });

  document.getElementById("agent-form").addEventListener("submit", createAgent);
  document.addEventListener("click", (event) => {
    const editBtn = event.target.closest("[data-agent-edit]");
    if (editBtn) {
      renameAgent(editBtn.dataset.agentEdit);
      return;
    }
    const toggleBtn = event.target.closest("[data-agent-toggle]");
    if (toggleBtn) toggleAgent(toggleBtn.dataset.agentToggle);
  });
  document.getElementById("new-task-btn").addEventListener("click", openCreateDialog);
  document.getElementById("complete-review-btn").addEventListener("click", (event) => openCompleteReviewDialog(event.currentTarget));
  document.getElementById("complete-review-all").addEventListener("click", () => setAllReviewChoices(true));
  document.getElementById("complete-review-none").addEventListener("click", () => setAllReviewChoices(false));
  document.getElementById("complete-review-list").addEventListener("change", updateBulkReviewControls);
  document.getElementById("complete-review-cancel").addEventListener("click", () => document.getElementById("complete-review-dialog").close());
  document.getElementById("complete-review-submit").addEventListener("click", completeSelectedReviewTasks);
  document.getElementById("complete-review-dialog").addEventListener("cancel", (event) => {
    if (state.bulkReviewBusy) event.preventDefault();
  });
  document.getElementById("delete-completed-btn").addEventListener("click", deleteCompletedTasks);
  document.getElementById("archive-completed-btn").addEventListener("click", archiveCompletedTasks);
  document.getElementById("allow-unregistered").addEventListener("change", (event) => {
    saveTaskPolicy("allow_unregistered_projects", event.target.checked);
  });
  document.getElementById("allow-ai-delete").addEventListener("change", (event) => {
    saveTaskPolicy("allow_ai_delete", event.target.checked);
  });
  document.getElementById("require-scopes").addEventListener("change", (event) => {
    saveTaskPolicy("require_scopes", event.target.checked);
  });
  document.getElementById("allow-desktop-notifications").addEventListener("change", (event) => {
    saveTaskPolicy("allow_desktop_notifications", event.target.checked);
  });
  document.querySelectorAll('input[name="security-mode"]').forEach((radio) => {
    radio.addEventListener("change", (event) => saveSecurityMode(event.target.value));
  });
  document.getElementById("edit-form").addEventListener("submit", submitEditForm);
  document.getElementById("edit-cancel").addEventListener("click", () => {
    state.editing = null;
    document.getElementById("edit-dialog").close();
  });
  document.getElementById("edit-reload").addEventListener("click", reloadEditLatest);
  document.getElementById("edit-discard").addEventListener("click", () => {
    state.editing = null;
    document.getElementById("edit-dialog").close();
  });
  document.getElementById("sync-handoff-btn").addEventListener("click", syncHandoffs);
  document.getElementById("handoff-sync-btn").addEventListener("click", syncHandoffs);
  document.getElementById("handoff-project").addEventListener("change", loadHandoffs);
  document.getElementById("task-cancel").addEventListener("click", () => document.getElementById("task-dialog").close());
  document.getElementById("form-project").addEventListener("change", syncDeliveryDefault);
  document.getElementById("task-form").addEventListener("submit", submitTaskForm);
  document.getElementById("detail-close").addEventListener("click", () => document.getElementById("detail-dialog").close());

  document.addEventListener("click", (event) => {
    const stateAction = event.target.closest("[data-state-action]");
    if (stateAction) {
      const action = stateAction.dataset.stateAction;
      if (action === "help") openHelpDialog(stateAction);
      if (action === "retry") {
        stateAction.disabled = true;
        loadHealth().finally(() => loadOverview());
      }
      if (action === "new-task") {
        setView("tasks");
        setTimeout(() => openCreateDialog(), 0);
      }
      if (action === "sync") {
        setView("handoffs");
        setTimeout(() => syncHandoffs(), 0);
      }
      if (action === "recent-clear") {
        state.recentProject = "";
        writePreference(RECENT_PROJECT_KEY, "");
        const select = document.getElementById("recent-project");
        if (select) select.value = "";
        renderRecent();
      }
      return;
    }
    const completeBtn = event.target.closest("[data-complete-task]");
    if (completeBtn) {
      completeTask(completeBtn.dataset.completeTask);
      return;
    }
    const undoBtn = event.target.closest("[data-undo-task]");
    if (undoBtn) {
      undoTask(undoBtn.dataset.undoTask);
      return;
    }
    const archiveBtn = event.target.closest("[data-archive-task]");
    if (archiveBtn) {
      archiveTaskFromRow(archiveBtn.dataset.archiveTask, archiveBtn);
      return;
    }
    const openTask = event.target.closest("[data-open-task]");
    if (openTask) {
      openTaskDetail(openTask.dataset.openTask, openTask);
      return;
    }
    const importBtn = event.target.closest("[data-import-handoff]");
    if (importBtn) {
      importBtn.disabled = true;
      importHandoff(importBtn.dataset.importHandoff);
    }
  });

  document.addEventListener("change", (event) => {
    const select = event.target.closest("[data-status-task]");
    if (select) {
      changeStatus(select.dataset.statusTask, select.value, select);
    }
  });

  window.addEventListener("hashchange", () => {
    const view = location.hash.slice(1);
    if (["overview", "tasks", "handoffs"].includes(view)) setView(view);
  });
}

async function boot() {
  initTheme();
  initRecentPreferences();
  bindEvents();
  await loadHealth();
  await loadOverview();
  await loadSettings();
  const initial = ["overview", "tasks", "handoffs"].includes(location.hash.slice(1))
    ? location.hash.slice(1) : "overview";
  setView(initial);
  startPolling();
  reportPresence();
  const hashTask = (location.hash.match(/[#&]task=([^&]+)/) || [])[1];
  const fromNotification = /[#&]ntf=/.test(location.hash);
  if (hashTask && !fromNotification) setTimeout(() => openTaskDetail(decodeURIComponent(hashTask)), 400);
  setInterval(reportPresence, 10000);
}

boot();
