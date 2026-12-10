const byId = (id) => document.getElementById(id);
const navButtons = [...document.querySelectorAll("[data-page]")];
const tabButtons = [...document.querySelectorAll("[data-tab]")];
const modePlaceholders = {
  auto: "例如：查询未归还记录；或创建课程表(id, name, credit)；或插入测试数据",
  dml: "输入数据操作，例如：查询消费最高的 5 位客户",
  ddl: "输入结构修改，例如：创建课程表(id, name, credit)",
};
const stageLabels = {
  analysis: "问题分析", analysis_decision: "分析决策", thinking: "语义澄清",
  retrieval_refresh: "召回刷新", generation: "SQL 生成", validation: "SQL 校验",
  confirmation: "执行确认", execution: "SQL 执行", answer: "结果整理",
};
let state;
let currentPage = "chat";
let currentTab = "resources";
let busy = false;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (className) node.className = className;
  return node;
}

function action(text, handler) {
  const button = element("button", text);
  button.type = "button";
  button.disabled = busy;
  button.addEventListener("click", handler);
  return button;
}

function disclosure(title, ...content) {
  const node = element("details");
  node.append(element("summary", title), ...content);
  return node;
}

function setNotice(node, text) {
  node.textContent = text || "";
  node.hidden = !text;
}

async function request(path, method = "GET", data) {
  const headers = {};
  let body = data;
  if (method !== "GET") headers["X-NL2SQL-Request"] = "1";
  if (data !== undefined && !(data instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(data);
  }
  const response = await fetch(path, { method, headers, body });
  if (!response.ok) {
    const payload = response.headers.get("Content-Type")?.includes("application/json")
      ? await response.json() : null;
    throw new Error(payload?.error || `请求失败（HTTP ${response.status}）`);
  }
  return response;
}

async function json(path, method, data) {
  return (await request(path, method, data)).json();
}

function refreshControls() {
  const blocked = Boolean(state?.pending);
  for (const control of document.querySelectorAll("button, form input, select, textarea, #database-file")) {
    const paused = blocked && control.closest("#composer");
    control.disabled = busy || !state || Boolean(paused);
  }
  byId("sidebar-toggle").disabled = false;
  byId("delete-database").disabled ||= !state?.database;
  byId("table-form").querySelector("button").disabled ||= !byId("table-form").elements.name.value;
  byId("clear-api").disabled ||= !state?.api.configured;
}

async function run(work) {
  if (busy) return;
  busy = true;
  setNotice(byId("error"), "");
  refreshControls();
  try {
    await work();
  } catch (error) {
    setNotice(byId("error"), error.message || "操作失败，请重试。");
    byId("error").scrollIntoView({ block: "nearest" });
  } finally {
    busy = false;
    refreshControls();
  }
}

function tableView({ columns, rows }) {
  const wrap = element("div", null, "table-scroll");
  const table = element("table");
  const header = table.createTHead().insertRow();
  for (const column of columns) {
    const cell = element("th", column);
    cell.scope = "col";
    header.append(cell);
  }
  const body = table.createTBody();
  for (const row of rows) {
    const tr = body.insertRow();
    for (const cell of row) tr.insertCell().textContent = cell === null ? "" : String(cell);
  }
  wrap.append(table);
  return wrap;
}

function stepView(step) {
  const node = element("div", null, "panel");
  node.append(element("strong", `${step.succeeded ? "✓" : "✗"} ${step.description}`));
  node.append(element("p", step.message));
  if (step.sql) node.append(disclosure("查看 SQL", element("pre", step.sql)));
  if (step.table) node.append(tableView(step.table));
  return node;
}

function messageView(message) {
  const node = element("article", null, `message ${message.role}`);
  node.setAttribute("aria-label", message.role === "user" ? "用户消息" : "助手消息");
  if (message.stages?.length) {
    const entries = message.stages.map((update, index) => {
      const stage = element("div", null, "panel");
      stage.append(element("strong", `阶段 ${index + 1} · ${stageLabels[update.stage] || "处理中"}`),
        element("p", update.message));
      return stage;
    });
    node.append(disclosure("查看处理过程", ...entries));
  }
  if (message.status) node.append(element("span", message.status[1], `badge ${message.status[0]}`));
  node.append(element("p", message.content));
  if (message.guidance) node.append(element("p", `建议：${message.guidance}`, "muted"));
  if (message.diagnostic) node.append(disclosure("失效响应摘要", element("pre", message.diagnostic)));
  for (const diagnostic of message.diagnostics || []) {
    node.append(disclosure(
      `${diagnostic.stage} 诊断（${diagnostic.failure_type}）`,
      element("p", diagnostic.message),
    ));
  }
  if (message.routing) {
    const { name, tables } = message.routing;
    node.append(element("p",
      `数据库：${name} · 候选表：${tables.join(", ") || "无"} · 排序查询未指定 LIMIT 时自动限制为 100 行`,
      "muted"));
  }
  if (message.sql) node.append(element("strong", "最终 SQL"), element("pre", message.sql));
  if (message.table) node.append(tableView(message.table));
  for (const step of message.steps || []) node.append(stepView(step));
  return node;
}

function exportFile(name, content, type) {
  const url = URL.createObjectURL(new Blob([content], { type }));
  const anchor = element("a");
  anchor.href = url;
  anchor.download = name;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function csvCell(value) {
  let text = value === null ? "" : String(value);
  if (typeof value === "string" && /^[\t\r\n ]*[=+\-@\t\r\n]/.test(text)) text = "'" + text;
  return `"${text.replaceAll('"', '""')}"`;
}

function renderChat() {
  const { database_label: database, messages, pending, retry } = state;
  byId("chat-context").textContent = `NL2SQL Agent · ${database}`;
  byId("welcome-context").textContent = `已连接 ${database}，用自然语言查询数据或管理库表。`;
  const history = byId("messages");
  if (messages.length <= 2) {
    history.replaceChildren(...messages.map(messageView));
  } else {
    const older = messages.slice(0, -2);
    const previous = disclosure(`历史记录（${older.length} 条）`);
    previous.addEventListener("toggle", () => {
      if (previous.open && previous.childElementCount === 1) previous.append(...older.map(messageView));
    });
    history.replaceChildren(previous, ...messages.slice(-2).map(messageView));
  }
  const pendingNode = byId("pending");
  pendingNode.replaceChildren();
  pendingNode.hidden = !pending;
  if (pending) {
    const compound = pending.kind === "compound";
    pendingNode.append(element("strong", compound ? "复合任务执行计划" : pending.message));
    if (compound) {
      const list = element("ol");
      for (const description of pending.steps) list.append(element("li", description));
      pendingNode.append(list, element("p", "确认后按顺序执行。请核对计划中的数据或结构修改。"));
    }
    const buttons = element("div", null, "actions");
    for (const confirm of [true, false]) {
      const text = confirm ? (compound ? "确认执行全部步骤" : "确认执行 DDL") : "取消本次执行";
      buttons.append(action(text, () => run(() => chatStream("/api/chat/decision", { confirm }))));
    }
    pendingNode.append(buttons);
  }
  const retryNode = byId("retry");
  retryNode.hidden = !retry;
  retryNode.replaceChildren();
  if (retry) {
    retryNode.append(element("p", `复合任务在第 ${retry} 步中断。`),
      action("从失败步骤继续", () => run(() => chatStream("/api/chat/resume"))));
  }
  const latest = messages.findLast((message) => message.role === "assistant" && "sql" in message);
  byId("downloads").hidden = messages.length === 0;
  byId("export-history").onclick = () => {
    const content = messages.map((message) =>
      `${message.role === "user" ? "用户" : "助手"}：\n${message.content}${message.sql ? `\n\n${message.sql}` : ""}`,
    ).join("\n\n");
    exportFile("nl2sql-chat-history.txt", content, "text/plain;charset=utf-8");
  };
  const sql = byId("export-sql");
  sql.hidden = !latest?.sql;
  sql.onclick = () => exportFile("nl2sql-query.sql", latest.sql, "text/sql;charset=utf-8");
  const csv = byId("export-csv");
  csv.hidden = !latest?.table;
  csv.onclick = () => {
    const { columns, rows } = latest.table;
    const content = "\uFEFF" + [columns, ...rows].map((row) => row.map(csvCell).join(",")).join("\r\n");
    exportFile("nl2sql-results.csv", content, "text/csv;charset=utf-8");
  };
}

function updateState(next) {
  const databaseChanged = state?.database !== next.database;
  state = next;
  if (databaseChanged) byId("table-result").replaceChildren();
  renderChat();
  byId("database-context").textContent = `当前数据库：${state.database_label}`;
  setNotice(byId("database-notice"), state.notice);
}

async function chatStream(path, data) {
  const progress = byId("progress");
  const history = byId("messages");
  let streamError;
  let finished = false;
  try {
    setNotice(progress, "正在处理");
    const response = await request(path, "POST", data);
    if (!response.body) throw new Error("浏览器无法读取任务进度。");
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let buffer = "";
    const renderEvent = (line) => {
      const event = JSON.parse(line);
      if (event.event === "state") {
        updateState(event.state);
        finished = true;
      } else if (event.event === "stage") {
        setNotice(progress, event.message);
      } else if (event.event === "message") {
        history.append(messageView(event.message));
        progress.scrollIntoView({ block: "nearest" });
      } else if (event.event === "step") {
        history.append(stepView(event.step));
      } else if (event.event === "error") {
        streamError = event.message;
      }
    };
    try {
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        const lines = (buffer + value).split("\n");
        buffer = lines.pop();
        for (const line of lines) if (line) renderEvent(line);
      }
      if (buffer.trim()) renderEvent(buffer);
    } finally {
      reader.releaseLock();
    }
    if (!finished) throw new Error("连接中断，请检查会话状态后再重试。");
    if (streamError) throw new Error(streamError);
    byId("composer").scrollIntoView({ block: "nearest" });
  } finally {
    setNotice(progress, "");
    if (!finished && state) renderChat();
  }
}

function options(select, entries, selected = "") {
  select.replaceChildren(...entries.map(([value, title]) => {
    const choice = element("option", title);
    choice.value = value;
    return choice;
  }));
  if (entries.some(([value]) => value === selected)) select.value = selected;
}

function updateDatabases(payload) {
  updateState(payload.state);
  options(byId("database-select"), [["", "使用默认 Chinook 数据库"],
    ...payload.files.map((file) => [file, file])], state.database);
}

async function loadSchema() {
  const { description, tables } = await json("/api/databases/schema");
  const target = byId("schema");
  target.replaceChildren();
  if (description) target.append(element("p", description));
  if (!tables.length) target.append(element("p", "当前数据库没有数据表。", "muted"));
  else {
    target.append(tableView({
      columns: ["表名", "简介", "字段角色预览", "行数", "列数", "主键", "字段预览"],
      rows: tables.map((table) => [
        table.name, table.description, table.columns.slice(0, 3)
          .map((column) => [column.name, column.description].filter(Boolean).join("：")).join("；"),
        table.row_count, table.columns.length,
        table.columns.filter((column) => column.is_primary_key).map((column) => column.name).join(", "),
        table.columns.slice(0, 5).map((column) => column.name).join(", "),
      ]),
    }));
  }
  const select = byId("table-form").elements.name;
  options(select, tables.map((table) => [table.name, table.name]), select.value);
  byId("table-form").hidden = !tables.length;
  if (!tables.length) byId("table-result").replaceChildren(element("p", "当前数据库没有可浏览的数据表。", "muted"));
}

async function loadExecution() {
  const { details } = await json("/api/execution");
  const target = byId("execution");
  target.replaceChildren();
  if (!details) {
    target.append(element("p", "完成一次对话任务后，可在此查看执行详情。", "muted"));
    return;
  }
  const analysis = details.analysis;
  const values = (pairs) => pairs.map(([label, value]) => element("p", `${label}：${Array.isArray(value) ? value.join("、") || "无" : value ?? "无"}`));
  target.append(disclosure("问题分析", ...values([
    ["关键词", analysis.tokens], ["意图标签", analysis.intent_tags], ["指标提示", analysis.metric_hints],
    ["实体提示", analysis.entity_hints], ["模糊词", analysis.ambiguous_terms], ["时间粒度", analysis.time_grain],
    ["Top-K", analysis.top_k],
  ])));
  const semantic = details.semantic;
  target.append(disclosure("Thinking 语义解释", ...(semantic ? values([
    ["改写后问题", semantic.rewritten_question], ["解析指标", semantic.resolved_metric], ["解析实体", semantic.resolved_entity],
    ["置信度", semantic.confidence], ["假设", semantic.assumptions],
  ]) : [element("p", "本次未触发语义澄清。")])));
  target.append(disclosure("Schema 命中", ...(details.retrievals.length ? details.retrievals.flatMap((hit) => [
    element("strong", `${hit.table_name} · 分数 ${hit.score}`),
    ...values([["命中词", hit.matched_terms], ["原因", hit.reasons]]),
  ]) : [element("p", "本次没有召回相关表。")])));
  const draft = details.draft;
  target.append(disclosure("SQL 生成与校验", ...(draft ? [
    ...values([["生成来源", draft.source], ["生成说明", draft.rationale]]), element("pre", draft.sql),
  ] : []), ...values([["语句类型", details.validation.statement_type], ["校验结果", details.validation.message]]),
  ...(details.sql ? [element("strong", "最终 SQL"), element("pre", details.sql)] : [])));
  const diagnostics = details.diagnostics;
  if (diagnostics) target.append(disclosure("生成诊断", ...values([
    ["失败类型", diagnostics.strategy], ["诊断信息", diagnostics.message],
  ]), ...(diagnostics.raw_response_preview ? [element("pre", diagnostics.raw_response_preview)] : [])));
  target.append(disclosure("自动修复记录", ...(details.repairs.length ? details.repairs.flatMap((repair) => [
    element("p", repair.reason), element("pre", repair.sql_before), element("pre", repair.sql_after),
  ]) : [element("p", "本次没有修复记录。")])));
  target.append(disclosure("Agent Trace", ...details.traces.map((trace) =>
    element("p", `${trace.agent_name} · ${trace.strategy}：${trace.detail}`))));
  target.append(disclosure("Prompt", element("pre", details.prompt || "本次没有可展示的提示词。")));
}

function setSidebar(expanded) {
  const button = byId("sidebar-toggle");
  const label = expanded ? "收起侧栏" : "展开侧栏";
  button.setAttribute("aria-expanded", String(expanded));
  button.setAttribute("aria-label", label);
  button.title = label;
  document.querySelector(".workspace").classList.toggle("expanded", expanded);
}

function showPage(page) {
  currentPage = page;
  for (const button of navButtons) {
    const selected = button.dataset.page === page;
    if (selected) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
    byId(`${button.dataset.page}-page`).hidden = !selected;
  }
  byId("viewport").scrollTop = 0;
  if (matchMedia("(max-width: 768px)").matches) setSidebar(false);
}

async function showTab(tab) {
  currentTab = tab;
  for (const button of tabButtons) {
    const selected = button.dataset.tab === tab;
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
    byId(button.dataset.tab).hidden = !selected;
  }
  if (tab === "resources") updateDatabases(await json("/api/databases"));
  else if (tab === "execution") await loadExecution();
  else await loadSchema();
}

function renderApi() {
  const fields = byId("api-form").elements;
  const api = state.api;
  fields.base_url.value = api.base_url;
  fields.model.value = api.model;
  fields.timeout.value = api.timeout;
  fields.thinking.checked = api.thinking;
  fields.api_key.value = "";
  byId("api-status").textContent = api.configured ? "接口已配置" : "请配置 API 后开始对话";
}

async function detectOCR() {
  const status = byId("ocr-status");
  const { ok, label } = await json("/api/ocr");
  status.textContent = label;
  status.className = ok ? "success" : "pending";
}

byId("sidebar-toggle").onclick = (event) => setSidebar(event.currentTarget.getAttribute("aria-expanded") !== "true");
for (const button of navButtons) {
  button.onclick = () => run(async () => {
    showPage(button.dataset.page);
    if (currentPage === "database") await showTab(currentTab);
    if (currentPage === "help") {
      renderApi();
      await detectOCR();
    }
  });
}
for (const [index, button] of tabButtons.entries()) {
  button.onclick = () => run(() => showTab(button.dataset.tab));
  button.onkeydown = (event) => {
    const offsets = { ArrowRight: 1, ArrowLeft: -1 };
    if (!(event.key in offsets)) return;
    event.preventDefault();
    const next = tabButtons[(index + offsets[event.key] + tabButtons.length) % tabButtons.length];
    run(() => showTab(next.dataset.tab)).then(() => next.focus());
  };
}

const question = byId("question");
const mode = byId("mode");
mode.onchange = () => { question.placeholder = modePlaceholders[mode.value]; };
mode.onchange();
question.onkeydown = (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    byId("composer").requestSubmit();
  }
};
byId("composer").onsubmit = (event) => {
  event.preventDefault();
  const text = question.value.trim();
  if (!text) return;
  run(async () => {
    await chatStream("/api/chat", { question: text, mode: mode.value });
    question.value = "";
  });
};
byId("image-button").onclick = () => byId("image-file").click();
function sendImage(file) {
  const data = new FormData();
  data.append("mode", mode.value);
  data.append("image", file);
  run(() => chatStream("/api/chat", data));
}
byId("image-file").onchange = (event) => {
  const input = event.currentTarget;
  if (!input.files.length) return;
  sendImage(input.files[0]);
  input.value = "";
};
const composer = byId("composer");
composer.addEventListener("paste", (event) => {
  const file = [...event.clipboardData.files].find((item) => item.type.startsWith("image/"));
  if (!file || busy || state?.pending) return;
  event.preventDefault();
  sendImage(file);
});
composer.addEventListener("dragover", (event) => {
  if (event.dataTransfer.types.includes("Files")) event.preventDefault();
});
composer.addEventListener("drop", (event) => {
  if (!event.dataTransfer.files.length) return;
  event.preventDefault();
  if (!busy && !state?.pending) sendImage(event.dataTransfer.files[0]);
});

byId("database-select").onchange = (event) => {
  const select = event.currentTarget;
  const name = select.value;
  run(async () => {
    try {
      updateDatabases(await json("/api/databases", "PUT", { name }));
    } finally {
      select.value = state.database;
    }
  });
};
byId("database-file").onchange = (event) => {
  const input = event.currentTarget;
  if (!input.files.length) return;
  const data = new FormData();
  data.append("database", input.files[0]);
  input.value = "";
  run(async () => updateDatabases(await json("/api/databases", "POST", data)));
};
byId("database-create").onsubmit = (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  run(async () => {
    updateDatabases(await json("/api/databases", "POST", { name: form.elements.name.value }));
    form.reset();
  });
};
byId("refresh-databases").onclick = () => run(async () => {
  updateDatabases(await json("/api/databases/refresh", "POST"));
  setNotice(byId("database-notice"), "已刷新数据库列表和库表结构摘要。");
});
byId("delete-database").onclick = () => {
  if (!window.confirm(`删除本地数据库 ${state.database}？`)) return;
  run(async () => updateDatabases(await json("/api/databases", "DELETE")));
};
const tableForm = byId("table-form");
tableForm.elements.limit.oninput = (event) => { byId("table-limit").value = event.currentTarget.value; };
tableForm.onsubmit = (event) => {
  event.preventDefault();
  const query = new URLSearchParams(new FormData(tableForm));
  run(async () => {
    const data = await json(`/api/databases/table?${query}`);
    byId("table-result").replaceChildren(element("p", `${query.get("name")}（共 ${data.rows.length} 行）`), tableView(data));
  });
};
byId("api-form").onsubmit = (event) => {
  event.preventDefault();
  const fields = event.currentTarget.elements;
  run(async () => {
    updateState(await json("/api/config", "PUT", {
      base_url: fields.base_url.value, model: fields.model.value, api_key: fields.api_key.value,
      timeout: fields.timeout.valueAsNumber, thinking: fields.thinking.checked,
    }));
    renderApi();
    byId("api-status").textContent = state.notice;
  });
};
byId("clear-api").onclick = () => run(async () => {
  updateState(await json("/api/config", "DELETE"));
  renderApi();
  byId("api-status").textContent = state.notice;
});
byId("test-api").onclick = () => run(async () => {
  const resultNode = byId("api-test-result");
  resultNode.hidden = false;
  resultNode.className = "";
  resultNode.textContent = "正在测试 API 连接…";
  try {
    const result = await json("/api/config/test", "POST", {});
    resultNode.className = "success";
    resultNode.textContent = `API 连接成功：${result.message} · 模型 ${result.model} · ${result.elapsed_ms} ms`;
  } catch (error) {
    resultNode.className = "error";
    resultNode.textContent = `API 连接失败：${error.message}`;
    throw error;
  }
});
byId("refresh-ocr").onclick = () => run(detectOCR);

run(async () => updateState(await json("/api/state")));
