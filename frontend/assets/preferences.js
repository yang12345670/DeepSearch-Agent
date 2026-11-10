/* The API is the only preference store. Drafts live only in this open page. */
(() => {
  "use strict";

  const opener = document.getElementById("preferencesBtn");
  if (!opener) return;
  let view = null;
  let selectedScope = "global";
  let busy = false;
  let returnFocus = opener;
  const drafts = new Map();
  const notices = new Map();

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function button(text, action, className = "") {
    const node = el("button", className, text);
    node.type = "button";
    node.addEventListener("click", action);
    return node;
  }
  const dialog = el("dialog", "preferences-dialog");
  dialog.id = "preferencesDialog";
  dialog.setAttribute("aria-labelledby", "preferencesTitle");
  dialog.setAttribute("aria-describedby", "preferencesIntro");
  const head = el("div", "preferences-head");
  const heading = el("div");
  const title = el("h2", "", "我的偏好");
  title.id = "preferencesTitle";
  const intro = el("p", "", "一份可查看、可修改的个人偏好 Wiki。");
  intro.id = "preferencesIntro";
  heading.append(title, intro);
  const close = button("关闭", () => dialog.close());
  close.setAttribute("aria-label", "关闭我的偏好");
  head.append(heading, close);
  const body = el("div", "preferences-body");
  const guide = el("div", "preferences-guide");
  guide.append(
    el("p", "", "生效顺序：本次明确要求 > 当前场景偏好 > 全局偏好。未设置的场景项会继承全局设置。"),
    el("p", "", "年数和研究重点用于默认研究范围；语言、篇幅与格式用于生成的说明。财务证据保留原样。修改只影响之后的请求。")
  );
  const tools = el("div", "preferences-actions");
  const refresh = button("刷新", () => load());
  const download = button("下载 Markdown", exportMarkdown);
  download.disabled = true;
  tools.append(refresh, download);
  const status = el("p", "preferences-status");
  status.setAttribute("role", "status");
  status.setAttribute("aria-live", "polite");
  const scopes = el("nav", "preferences-scopes");
  scopes.setAttribute("aria-label", "偏好场景");
  const content = el("section");
  body.append(guide, tools, status, scopes, content);
  dialog.append(head, body);
  document.body.append(dialog);
  opener.setAttribute("aria-controls", dialog.id);
  dialog.addEventListener("close", () => {
    if (returnFocus && returnFocus.isConnected) returnFocus.focus();
  });
  opener.addEventListener("click", () => {
    returnFocus = opener;
    if (!dialog.open) dialog.showModal();
    close.focus();
    if (!busy) load();
  });

  const identity = (scope, key) => JSON.stringify([scope, key]);
  function entryFor(scope, key) {
    return view.entries.find(entry => entry.scope === scope && entry.key === key);
  }
  function active(entry) { return entry && !entry.deleted && entry.value !== null; }
  function revision(entry) { return entry ? entry.revision : null; }
  function describeValue(field, value) {
    const choice = (field.choices || []).find(item => item.value === value);
    return choice ? choice.label : String(value);
  }
  function setStatus(message, error = false) {
    status.textContent = message;
    status.classList.toggle("preferences-error", error);
  }
  function endpoint() {
    const config = window.DEEPSEARCH_CONFIG;
    if (!config || typeof config.API_BASE !== "string") {
      throw new Error("无法加载服务配置，请从后端服务地址打开页面。");
    }
    return config.API_BASE.replace(/\/+$/, "") + "/memory/preferences";
  }
  async function request(options) {
    const response = await fetch(endpoint(), { cache: "no-store", ...options });
    let data;
    try { data = await response.json(); } catch (_) { data = null; }
    if (!response.ok) {
      const error = new Error(response.status === 409
        ? "此项已被其他操作更新。你的草稿已保留。"
        : `请求失败（${response.status}），请稍后重试。`);
      error.status = response.status;
      throw error;
    }
    if (!data || !Array.isArray(data.scopes) || !Array.isArray(data.fields) || !Array.isArray(data.entries)) {
      throw new Error("服务返回的数据格式不正确，请刷新后重试。");
    }
    return data;
  }
  function acceptView(next) {
    view = next;
    for (const [id, draft] of drafts) {
      const [scope, key] = JSON.parse(id);
      if (draft.expectedRevision !== revision(entryFor(scope, key))) draft.conflict = true;
      draft.needsRefresh = false;
    }
    download.disabled = typeof view.markdown !== "string";
  }
  async function load() {
    if (busy) return;
    busy = true;
    refresh.disabled = true;
    setStatus("正在读取偏好…");
    render();
    try {
      acceptView(await request());
      setStatus(drafts.size ? "已读取最新设置，未保存的草稿仍保留在页面中。" : "已读取最新设置。");
    } catch (error) {
      setStatus(error.message || "读取失败，请检查连接后重试。", true);
    } finally {
      busy = false;
      refresh.disabled = false;
      render();
    }
  }
  function provenance(entry, inherited = false) {
    const details = el("details", "preferences-provenance");
    details.append(el("summary", "", inherited ? "查看全局来源" : "查看来源与修改时间"));
    const info = el("dl");
    const sourceLabels = { explicit_ui: "偏好页手动修改", explicit_user: "对话中明确表达", llm_extraction: "对话中明确表达", explicit: "对话中明确表达" };
    const time = entry.updated_at ? new Date(entry.updated_at) : null;
    const updated = time && !Number.isNaN(time.getTime()) ? time.toLocaleString("zh-CN") : (entry.updated_at || "未记录");
    const pairs = [
      ["来源", sourceLabels[entry.source] || entry.source || "未记录"],
      [entry.source === "explicit_ui" ? "依据" : "用户原话", entry.source_quote || "未记录"],
      ["更新时间", updated],
      ["对话 ID", entry.session_id || "不适用"],
      ["消息 ID", entry.source_message_id || "不适用"],
      ["版本", String(entry.revision)]
    ];
    for (const [label, value] of pairs) info.append(el("dt", "", label), el("dd", "", value));
    details.append(info);
    return details;
  }
  function render() {
    // Restore focus when a refresh or save replaces the current controls.
    const focusId = dialog.contains(document.activeElement) ? document.activeElement.id : "";
    scopes.replaceChildren();
    content.replaceChildren();
    if (!view) return;
    if (!view.scopes.some(scope => scope.id === selectedScope)) selectedScope = view.scopes[0]?.id;
    for (const scope of view.scopes) {
      const tab = button(scope.label, () => { selectedScope = scope.id; render(); });
      tab.id = `preferences-scope-${scope.id}`;
      tab.setAttribute("aria-pressed", String(scope.id === selectedScope));
      scopes.append(tab);
    }
    const scope = view.scopes.find(item => item.id === selectedScope);
    if (!scope) return;
    const scopeTitle = el("h3", "preferences-scope-title", scope.label);
    scopeTitle.id = "preferencesScopeTitle";
    content.setAttribute("aria-labelledby", scopeTitle.id);
    content.append(scopeTitle, el("p", "preferences-muted", scope.description || ""));
    const cards = el("div", "preferences-cards");
    for (const field of view.fields) cards.append(renderField(scope, field));
    content.append(cards);
    if (focusId) document.getElementById(focusId)?.focus({ preventScroll: true });
  }
  function renderField(scope, field) {
    const id = identity(scope.id, field.key);
    const own = entryFor(scope.id, field.key);
    const global = scope.id === "global" ? null : entryFor("global", field.key);
    const draft = drafts.get(id);
    const card = el("article", "preferences-card");
    card.append(el("h4", "", field.label));
    if (field.description) card.append(el("p", "preferences-muted", field.description));
    card.append(el("p", "preferences-value", active(own) ? describeValue(field, own.value) : "未设置"));
    if (!active(own)) {
      card.append(el("p", "preferences-inherited", active(global)
        ? `继承全局：${describeValue(field, global.value)}`
        : scope.id === "global" ? "使用系统默认行为；不会自动填入示例偏好。" : "全局也未设置，使用系统默认行为。"));
    } else if (scope.id !== "global") {
      card.append(el("p", "preferences-inherited", "此场景已单独设置，优先于全局。"));
    }
    if (own) card.append(provenance(own));
    if (!active(own) && active(global)) card.append(provenance(global, true));
    const actions = el("div", "preferences-actions");
    if (!draft) {
      const edit = button("编辑", () => {
        drafts.set(id, { value: active(own) ? String(own.value) : "", expectedRevision: revision(own), conflict: false });
        notices.delete(id);
        render();
        document.getElementById(`preference-input-${scope.id}-${field.key}`)?.focus();
      });
      edit.id = `preference-edit-${scope.id}-${field.key}`;
      edit.disabled = busy;
      actions.append(edit);
      if (active(own)) {
        const reset = button(scope.id === "global" ? "清除设置" : "恢复继承全局", () => save(scope, field, null, revision(own)));
        reset.disabled = busy;
        actions.append(reset);
      }
      card.append(actions);
    } else {
      const form = el("form", "preferences-editor");
      const inputId = `preference-input-${scope.id}-${field.key}`;
      const label = el("label", "", `修改${field.label}`);
      label.htmlFor = inputId;
      let input;
      if (field.type === "enum" || (field.choices || []).length) {
        input = el("select");
        const empty = el("option", "", "请选择");
        empty.value = "";
        empty.disabled = true;
        input.append(empty);
        for (const choice of field.choices || []) {
          const option = el("option", "", choice.label);
          option.value = String(choice.value);
          input.append(option);
        }
      } else {
        input = el("input");
        input.type = field.type === "integer" ? "number" : "text";
        if (field.type === "integer") input.step = "1";
        if (field.min !== undefined) input.min = field.min;
        if (field.max !== undefined) input.max = field.max;
        if (field.max_length !== undefined) input.maxLength = field.max_length;
      }
      input.id = inputId;
      input.required = true;
      input.value = draft.value;
      input.disabled = busy;
      input.addEventListener("input", () => { draft.value = input.value; });
      input.addEventListener("change", () => { draft.value = input.value; });
      const submit = el("button", "preferences-primary", "保存此项");
      submit.type = "submit";
      submit.disabled = busy || draft.conflict;
      const cancel = button("放弃草稿", () => { drafts.delete(id); notices.delete(id); render(); document.getElementById(`preference-edit-${scope.id}-${field.key}`)?.focus(); });
      cancel.disabled = busy;
      actions.append(submit, cancel);
      form.append(label, input, actions);
      form.addEventListener("submit", event => {
        event.preventDefault();
        if (busy || draft.conflict || !form.reportValidity()) return;
        let value = draft.value;
        if (field.type === "integer") value = Number(value);
        else if ((field.choices || []).length) value = field.choices.find(choice => String(choice.value) === value)?.value;
        save(scope, field, value, draft.expectedRevision);
      });
      card.append(form);
      if (draft.conflict) {
        const conflict = el("div", "preferences-conflict");
        conflict.append(el("p", "", draft.needsRefresh
          ? "设置已更新，但读取最新值失败。草稿已保留，请先点击刷新。"
          : "设置已更新，上方显示最新值。你的草稿尚未保存；请核对后再选择是否继续。"));
        const rebase = button("保留草稿，基于最新版本继续编辑", () => {
          draft.expectedRevision = revision(entryFor(scope.id, field.key));
          draft.conflict = false;
          notices.delete(id);
          render();
          document.getElementById(inputId)?.focus();
        });
        rebase.disabled = busy || draft.needsRefresh;
        conflict.append(rebase);
        card.append(conflict);
      }
    }
    const notice = notices.get(id);
    if (notice) {
      const message = el("p", `preferences-card-status${notice.error ? " preferences-error" : ""}`, notice.text);
      message.setAttribute("role", notice.error ? "alert" : "status");
      card.append(message);
    }
    return card;
  }
  async function save(scope, field, value, expectedRevision) {
    if (busy) return;
    const id = identity(scope.id, field.key);
    busy = true;
    refresh.disabled = true;
    notices.set(id, { text: "正在保存…" });
    render();
    try {
      const next = await request({
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scope: scope.id, key: field.key, value, expected_revision: expectedRevision })
      });
      drafts.delete(id);
      acceptView(next);
      notices.set(id, { text: value === null ? "已清除这项设置。" : "已保存。" });
      setStatus("设置已更新，将用于之后的请求。");
    } catch (error) {
      notices.set(id, { text: error.message || "保存失败，草稿已保留，请重试。", error: true });
      if (error.status === 409) {
        const draft = drafts.get(id);
        if (draft) { draft.conflict = true; draft.needsRefresh = true; }
        else notices.set(id, { text: "此项已更新，本次清除未保存。请核对最新值后再操作。", error: true });
        try {
          acceptView(await request());
          setStatus("已读取最新设置。冲突的草稿需核对后继续编辑。", true);
        } catch (_) {
          setStatus("发生版本冲突，读取最新设置失败。请先刷新，再核对草稿。", true);
        }
      }
    } finally {
      busy = false;
      refresh.disabled = false;
      render();
      if (dialog.open) {
        const target = drafts.has(id) ? `preference-input-${scope.id}-${field.key}` : `preference-edit-${scope.id}-${field.key}`;
        document.getElementById(target)?.focus({ preventScroll: true });
      }
    }
  }
  function exportMarkdown() {
    if (!view || typeof view.markdown !== "string") return;
    const url = URL.createObjectURL(new Blob([view.markdown], { type: "text/markdown;charset=utf-8" }));
    const link = el("a");
    link.href = url;
    link.download = "我的偏好.md";
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
})();
