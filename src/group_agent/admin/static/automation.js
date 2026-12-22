"use strict";

// Configuration edits share the normal draft. Operational controls always act on the running copy.
const automationPage = (() => {
  const tabs = {
    tasks: "自动化任务",
    plugins: "插件管理",
    deliveries: "推送记录",
    executions: "运行日志",
  };
  const builtin = "scheduled_message";
  const size = 15;
  let tab, filter, start, busy, selectedType;
  let viewRequest = 0;
  function reset() {
    selectedType = builtin;
    viewRequest++;
    tab = "tasks";
    filter = "";
    start = 0;
    busy = false;
  }
  reset();

  const forms = () => cfg.automation_forms || {};
  const pluginName = (id) => id === builtin ? "定时文字" : forms()[id]?.title || id;
  function taskForm(plugin, task) {
    const form = Object.hasOwn(forms(), plugin) ? forms()[plugin] : null;
    if (!form || !task || !form.discriminator) return form;
    return task.groups.some((id) => Object.hasOwn(task.options?.groups?.[id] || {}, form.discriminator))
      ? form : null;
  }
  function fieldsHtml(schema, values) {
    return Object.entries(schema).map(([key, field]) => {
      const value = values?.[key] ?? field.default;
      const attrs = `data-option="${esc(key)}" ${field.required && field.type !== "boolean" ? "required" : ""}`;
      const title = esc(field.title);
      const help = field.description ? `<small>${esc(field.description)}</small>` : "";
      let input;
      if (field.type === "boolean")
        return `<div>${toggle(field.title, attrs, value)}${help}</div>`;
      if (field.type === "integer" || field.type === "number") {
        const min = field.minimum ?? field.exclusiveMinimum;
        input = `<input type="number" ${attrs} step="${field.type === "integer" ? "1" : "any"}" value="${esc(value)}"
          ${min == null ? "" : 'min="' + esc(min) + '"'} ${field.maximum == null ? "" : 'max="' + esc(field.maximum) + '"'}>`;
      } else if (field.enum.length) {
        input = `<select ${attrs}><option value="">请选择</option>${field.enum.map((v) =>
          `<option ${value === v ? "selected" : ""} value="${esc(v)}">${esc(v)}</option>`).join("")}</select>`;
      } else if (field.type === "array" || field.widget === "textarea") {
        input = field.type === "array"
          ? `<textarea ${attrs} placeholder="每行一项">${esc(Array.isArray(value) ? value.join("\n") : value)}</textarea>`
          : `<textarea ${attrs} maxlength="${field.maxLength}">${esc(value)}</textarea>`;
      } else {
        input = `<input ${attrs} maxlength="${field.maxLength}" value="${esc(value)}">`;
      }
      return `<label class="field">${title}${input}${help}</label>`;
    }).join("");
  }
  function readFields(root, schema, original) {
    const values = {...original};
    for (const el of root.querySelectorAll("[data-option]")) {
      const key = el.dataset.option, field = schema[key];
      if (field.type === "boolean") values[key] = el.checked;
      else if (!el.value && !field.required) delete values[key];
      else if (field.type === "array")
        values[key] = el.value.split("\n").map((v) => v.trim()).filter(Boolean);
      else if (el.type === "number") {
        const n = el.valueAsNumber;
        if (!Number.isFinite(n) || (field.exclusiveMinimum != null && n <= field.exclusiveMinimum))
          throw Error(`请检查「${field.title}」的取值范围`);
        values[key] = n;
      } else values[key] = el.value;
    }
    return values;
  }
  const groupName = (id) => {
    const row = groupChoices.find((g) => g.group_id === id);
    return row ? groupLabel(row) : "未同步 · " + id.slice(-4);
  };
  function draft() {
    return cfg.data.automation || {};
  }
  function update(change) {
    const config = (cfg.data.automation ??= {});
    config.plugins ??= {};
    config.tasks ??= {};
    change(config);
    changed();
    rerender();
  }
  function go(next) {
    tab = next;
    filter = "";
    start = 0;
    rerender();
  }
  function toggle(label, id, checked) {
    return `<label class="auto-toggle"><input type="checkbox" ${id} ${checked ? "checked" : ""}>${esc(label)}</label>`;
  }
  function schedule(trigger) {
    if (trigger.kind === "interval") return `每 ${trigger.every_seconds} 秒`;
    const zone = trigger.timezone || "Asia/Shanghai";
    return `每天 ${trigger.at} · ${zone === "Asia/Shanghai" ? "北京时间" : zone}`;
  }
  function statusBlock(info) {
    const active = ["running", "paused"].includes(info.state);
    const state =
      { disabled: "未启用", failed: "模块异常" }[info.state] ||
      stateNames[info.state];
    const details = [
      info.error,
      info.model_usage && ("今日模型请求 " + info.model_usage.requests + " 次，预算占用 ¥" +
        info.model_usage.used_cny.toFixed(4) + " / ¥" + info.model_usage.cap_cny +
        "，其中预留或待核对 ¥" + info.model_usage.held_cny.toFixed(4)),
      info.agent_paused && "Agent 已暂停",
      info.paused && "自动化已单独暂停",
      status.pending && "有已发布的配置待重启采用",
    ].filter(Boolean);
    return `<div class="monitor-toolbar auto-header">
      <div class="status-line"><strong>当前运行状态</strong>${badge(info.state, state)}
      <span>${info.task_count} 个任务</span>${info.live_send ? badge("running", "发送通道已开启") : badge("preview", "发送通道关闭")}</div>
      ${active ? `<button class="${info.paused ? "secondary" : "danger"}" id="auto-pause">${info.paused ? "恢复自动化" : "暂停自动化"}</button>` : ""}
      ${details.length ? `<small>${esc(details.join(" · "))}</small>` : ""}
    </div>`;
  }
  function tasksView(info, running, plugins) {
    const config = draft();
    const entries = Object.entries(config.tasks || {});
    const settings = `<div class="auto-settings">
      ${toggle("启用自动化", 'id="auto-enable"', config.enabled)}
      ${toggle("允许自动化发群消息（全局）", 'id="auto-live"', config.live_send)}
      <small>全局发群关闭时，发群任务会跳过执行。仅预览任务仍按计划运行，可能使用模型额度。</small>
      <small>插件开关在「插件管理」。保存并应用后，到总览停启 Agent。要立即停发，请用上方「暂停自动化」。</small></div>`;
    const rows = entries
      .map(([id, task]) => {
        const live = running.find((t) => t.task_id === id);
        const canRun =
          info.state === "running" && live?.next_run_at != null && !live.error &&
          (live.plugin_id === builtin || live.mode !== "live");
        const targets = task.groups.map(groupName).join("、");
        const reader = plugins.find((p) => p.plugin_id === task.plugin)?.capabilities?.includes("groups.read");
        const grants = task.context_groups || [];
        const schema = taskForm(task.plugin, task);
        const context = schema && (schema.summary_only || schema.model_role || reader || grants.length)
          ? `<small>群背景授权 · 草稿 ${grants.length} 群 · 当前 ${live?.context_groups?.length || 0} 群</small>`
          : reader || grants.length
          ? `<details><summary>群背景读取授权 · 草稿 ${grants.length} 群</summary>
             <small>宿主按授权提供群简介或话题。撤权发布后立即生效，新增授权需停启 Agent。</small>
             ${task.groups.map((gid) => toggle(groupName(gid),
               `data-context="${esc(id)}" data-gid="${esc(gid)}" ${!reader && !grants.includes(gid) ? "disabled" : ""}`,
               grants.includes(gid))).join("")}
             <small>运行版授权：${esc(live?.context_groups?.map(groupName).join("、") || "无")}</small>
             </details>`
          : "";
        const pluginOn = config.plugins?.[task.plugin]?.enabled;
        const reason = !task.enabled
          ? "任务已停用"
          : !config.enabled
            ? "全局未启用"
            : !pluginOn
              ? "插件未启用"
              : "已启用";
        const error =
          live?.error ||
          plugins.find((p) => p.plugin_id === task.plugin)?.error;
        const current = !live || live.next_run_at == null || error
          ? "未调度"
          : live.mode !== "live" ? "仅预览，不发群"
          : !info.live_send ? "发送通道关闭"
          : info.state === "paused" ? "已暂停" : "发到群聊";
        const descriptions = schema && Object.keys(schema.group).length ? task.groups.map((gid) => {
          const values = task.options?.groups?.[gid] || {};
          const labels = Object.entries(schema.group).filter(([, f]) => f.summary)
            .map(([k, f]) => f.title + " " + (values[k] ?? f.default ?? "未设置"));
          if (schema.enabled_field && !(values[schema.enabled_field] ?? schema.group[schema.enabled_field].default)) labels.splice(0, labels.length, "已停用");
          return [groupName(gid), ...labels].join(" · ");
        }) : [];
        return `<article class="auto-task">
        <div><div class="status-line"><strong>${esc(id)}</strong>${badge(reason === "已启用" ? "running" : "stopped", reason)}</div>
          <small>${esc(pluginName(task.plugin))} · ${esc(schedule(task.trigger))}</small>
          <p>${esc(descriptions.length ? descriptions.join("、") : targets)}</p>
          <label class="auto-mode">本任务
            <select data-mode="${esc(id)}">
              <option value="preview">仅预览，不发群</option>
              <option value="live" ${task.mode === "live" ? "selected" : ""}>发到群聊</option>
            </select>
          </label>
          ${task.mode === "live" && !config.live_send ? '<small class="auto-warning">全局发群开关已关闭，此任务不会发送。</small>' : ""}
          ${context}
          ${Object.entries(live?.access_issues || {}).filter(([,warnings]) => warnings.length)
            .map(([gid,warnings]) => `<small class="auto-warning">${esc(groupName(gid))} · ${esc(warnings.join("，"))}</small>`).join("")}
          ${!cfg.automation_forms && task.plugin !== builtin ? '<small class="auto-warning">管理服务待更新，已有任务按原配置运行。当前可编辑 JSON 参数。</small>' : ""}
          ${forms()[task.plugin] === null ? '<small class="auto-warning">请检查插件清单与受信版本。</small>' : ""}
          ${task.plugin === builtin ? `<div class="auto-excerpt">${esc(task.options.text)}</div>` : ""}
          <small>当前运行 · ${current}${live?.next_run_at != null ? " · 下次执行 " + esc(time(live.next_run_at)) : ""}${error ? " · " + esc(error) : ""}</small>
        </div>
        <div class="toolbar">
          ${task.plugin === builtin ? `<button class="secondary" data-local="${esc(id)}">预览草稿</button>` : ""}
          <button class="secondary" data-edit="${esc(id)}">编辑</button>
          ${live && Object.keys(live.access_issues || {}).length ? `<button class="secondary" data-panel="${esc(id)}">权限与运行</button>` : ""}
          ${canRun ? `<button class="secondary" data-run="${esc(id)}">试跑当前配置（不发群）</button>` : ""}
          <button class="secondary" data-records="${esc(id)}">查看推送记录</button>
          <button class="secondary" data-switch="${esc(id)}">${task.enabled ? "停用" : "启用"}</button>
          <button class="danger" data-remove="${esc(id)}">删除</button>
        </div></article>`;
      })
      .join("");
    return panel(
      "任务草稿",
      settings +
        (rows || empty("还没有任务。新建定时文字，选择目标群和触发时间。")),
      `<div class="toolbar"><select id="auto-type" aria-label="新任务插件">
        <option value="${builtin}">定时文字</option>
        ${Object.entries(forms()).filter(([,f]) => f).map(([id,f]) =>
          `<option value="${esc(id)}" ${selectedType === id ? "selected" : ""}>${esc(f.title)}</option>`).join("")}
        </select><button class="primary" id="auto-new">＋ 新建任务</button></div>`,
    );
  }
  function pluginsView(plugins) {
    const configured = draft().plugins || {};
    const ids = new Set([
      builtin,
      ...Object.keys(configured),
      ...Object.keys(forms()),
      ...plugins.map((p) => p.plugin_id),
    ]);
    return panel(
      "插件管理",
      Array.from(ids, (id) => {
        const live = plugins.find((p) => p.plugin_id === id);
        const detail =
          id === builtin
            ? "按固定间隔或每天指定时刻预览或投递文字"
            : "本机受信扩展，安装与授权由实例管理员维护";
        const version = live?.version || cfg.automation_plugins[id];
        return `<div class="provider-row"><div><strong>${esc(pluginName(id))}</strong> ${version ? badge("version", "v" + version) : ""}
        <small>${detail}</small><small>运行版：${esc(live?.error || (live?.enabled ? "已启用" : "未启用"))}</small></div>
        ${toggle("在草稿中启用", `data-plugin="${esc(id)}"`, configured[id]?.enabled)}</div>`;
      }).join(""),
    );
  }
  function historyView(rows, running) {
    const deliveries = tab === "deliveries";
    const ids = new Set([
      ...Object.keys(draft().tasks || {}),
      ...running.map((t) => t.task_id),
      ...rows.map((r) => r.task_id),
    ]);
    if (filter) ids.add(filter);
    const choices = Object.fromEntries([
      ["", "全部任务"],
      ...Array.from(ids, (id) => [id, id]),
    ]);
    const controls = `<div class="toolbar">${selectFilter("auto-filter", "任务", choices, filter)}
      <button class="secondary" id="auto-prev" ${start ? "" : "disabled"}>上一页</button>
      <button class="secondary" id="auto-next" ${rows.length > size ? "" : "disabled"}>下一页</button></div>`;
    const body = rows
      .slice(0, size)
      .map((r, i) => {
        const manual = r.trigger_key?.startsWith("manual:");
        const label =
          { skipped: "已跳过", failed: "执行失败" }[r.status] ||
          stateNames[r.status];
        const brief = deliveries
          ? groupName(r.group_id)
          : manual
            ? "手动预览"
            : "定时触发";
        const duration =
          r.ended_at == null
            ? ""
            : ` · ${Math.max(0, Math.round((r.ended_at - r.started_at) * 1000))} ms`;
        const note = deliveries ? r.text : r.error || "";
        return `<button class="auto-record" data-detail="${i}">
        <span><b>${esc(r.task_id)}</b> · ${esc(brief)}<small>${esc(time(r.created_at ?? r.started_at))}${duration}</small></span>
        <span class="auto-excerpt">${esc(note)}</span>
        ${deliveries ? badge(r.state, ({preview:"仅预览",pending:"待发送",sending:"发送中",sent:"已发送",uncertain:"结果未知",cancelled:"已取消",failed:"发送失败"})[r.state] || "未知") : badge(r.status, label)}</button>`;
      })
      .join("");
    return panel(
      tabs[tab] + " · 第 " + (start / size + 1) + " 页",
      body || empty("暂无记录"),
      controls,
    );
  }
  function previewContent(rows) {
    return rows
      .map(
        (r) =>
          `<div class="bubble"><strong>${esc(groupName(r.group_id))}</strong><p>${esc(r.text)}</p><small>${esc([r.kind === "image" ? "图片" : "文字", r.reason, r.message_id && "回执 " + r.message_id].filter(Boolean).join(" · "))}</small></div>`,
      )
      .join("");
  }
  function detail(row) {
    const text =
      tab === "deliveries"
        ? previewContent([row])
        : `<p>计划时间：${esc(time(row.scheduled_at))}</p><p>开始时间：${esc(time(row.started_at))}</p>
       <p>结束时间：${esc(time(row.ended_at))}</p><p>原因：${esc(row.error || "—")}</p>`;
    modal(
      row.task_id,
      text + `<small class="muted">执行编号：${esc(row.execution_id)}</small>`,
    );
  }

  function editor(id, plugins = [], newPlugin = builtin) {
    const old = id ? draft().tasks[id] : null;
    const plugin = old?.plugin || newPlugin;
    const textTask = plugin === builtin;
    const options = old?.options || {};
    const grants = old?.context_groups || [];
    const reader = plugins.find((p) => p.plugin_id === plugin)?.capabilities?.includes("groups.read");
    const byGroup = options.groups;
    const schema = taskForm(plugin, old);
    const grouped = schema && Object.keys(schema.group).length > 0;
    const trigger = old?.trigger ?? (schema?.default_interval_seconds
      ? {kind: "interval", every_seconds: schema.default_interval_seconds} : null);
    const interval = trigger?.kind === "interval";
    const groups = groupChoices.filter(
      (g) => g.membership === "present" && g.enabled,
    );
    // Preserve unavailable targets and their order until the operator removes them.
    const available = new Set(groups.map((g) => g.group_id));
    const ids = [...new Set([...(old?.groups || []), ...available])];
    const targets = ids.map((gid) => {
      const selected = old?.groups.includes(gid);
      const opts = selected && grouped ? byGroup?.[gid] : null;
      const name = groupName(gid) + (available.has(gid) ? "" : "（暂不可用）");
      return `<div class="auto-target">
        ${toggle(name, `name="target" value="${esc(gid)}"`, selected)}
        <div class="auto-target-options" ${selected ? "" : "hidden"}>
          ${reader || schema?.summary_only || schema?.model_role || grants.includes(gid) ? toggle("允许读取群背景", 'name="context"', grants.includes(gid)) : ""}
          ${grouped ? fieldsHtml(schema.group, opts) : ""}
        </div></div>`;
    }).join("");
    const fields = textTask
      ? `<label class="field">消息内容<textarea name="message" required maxlength="12000" placeholder="输入定时消息">${esc(options.text)}</textarea></label>`
      : schema
        ? `<div class="auto-options">${fieldsHtml(schema.task, options)}</div>
           ${schema.summary_only || schema.model_role ? '<p class="muted">选择群不会自动授权模型外发。发布并启用任务后，请逐群核对「权限与运行」。</p>' : ""}
           ${grouped ? '<small>取消勾选会移除该群参数和任务背景范围。若需撤回运行授权，请先到「权限与运行」操作。</small>' : ""}`
        : `<label class="field">插件参数（JSON 对象）<textarea name="options" required spellcheck="false">${esc(JSON.stringify(options, null, 2))}</textarea>
           <small>请按插件说明设置分群参数。修改目标群不会自动复制参数或模型授权。</small></label>`;
    const body = `<form id="auto-form">
      <div class="grid2">
        <label class="field">任务标识<input name="taskId" required maxlength="64" pattern="[a-z][a-z0-9_\\-]{0,63}" placeholder="evening_notice" value="${esc(id)}" ${old ? "readonly" : ""}>
          <small>小写字母开头，可含数字、下划线和短横线。创建后固定。</small></label>
        <label class="field">触发方式<select name="kind">
          <option value="daily">每天定时</option><option value="interval" ${interval ? "selected" : ""}>固定间隔</option>
        </select></label>
      </div>
      <div class="grid2" id="auto-daily">
        <label class="field">每日时间<input name="at" type="time" required value="${esc(trigger?.at || "20:00")}"></label>
        <label class="field">时区<select name="zone">${Array.from(
          new Set(["Asia/Shanghai", "UTC", trigger?.timezone].filter(Boolean)),
          (z) =>
            `<option value="${esc(z)}" ${z === trigger?.timezone ? "selected" : ""}>${esc(z === "Asia/Shanghai" ? "北京时间 · UTC+8" : z)}</option>`,
        ).join("")}</select></label>
      </div>
      <label class="field" id="auto-interval">间隔秒数<input name="seconds" required type="number" step="1" min="1" value="${esc(trigger?.every_seconds ?? 3600)}"></label>
      <fieldset class="auto-groups"><legend>目标群聊 · 可多选</legend>
        ${targets || '<p class="muted">没有可选群。请先启动 Agent，等待收到群消息并同步在群状态。</p>'}
      </fieldset>
      ${fields}
      ${toggle("启用本任务", 'name="enabled"', old?.enabled)}
      <small class="muted">确认后返回任务草稿。请在页面底部保存，发布并停启 Agent 后采用。</small>
      <p class="auto-error" role="alert"></p>
    </form>`;
    modal(
      (old ? "编辑任务 · " : "新建任务 · ") + pluginName(plugin),
      body,
      () => {
        const form = $("#auto-form"),
          f = form.elements;
        const key = f.taskId.value;
        const selected = new FormData(form).getAll("target");
        let nextOptions = structuredClone(options);
        const contexts = [];
        let error = "";
        if (!form.reportValidity()) return false;
        if (!old && Object.hasOwn(draft().tasks || {}, key))
          error = "已有同名任务，请更换任务标识。";
        else if (!selected.length) error = "请至少选择一个目标群。";
        else if (textTask && !f.message.value.trim()) error = "消息内容不能为空。";
        if (textTask) nextOptions.text = f.message.value;
        else if (schema) {
          try {
            nextOptions = readFields(form.querySelector(".auto-options"), schema.task, options);
            if (grouped) nextOptions.groups = Object.assign(Object.create(null), byGroup);
          } catch (e) {
            form.querySelector(".auto-error").textContent = e.message;
            return false;
          }
        } else {
          try {
            nextOptions = JSON.parse(f.options.value);
            if (!nextOptions || Array.isArray(nextOptions) || typeof nextOptions !== "object")
              error = "插件参数必须是 JSON 对象。";
          } catch {
            error = "插件参数格式有误，请检查 JSON 的引号、逗号和括号。";
          }
        }
        for (const row of form.querySelectorAll(".auto-target")) {
          const target = row.querySelector('[name="target"]');
          const gid = target.value;
          if (!target.checked) {
            if (grouped && old?.groups.includes(gid)) delete nextOptions.groups[gid];
            continue;
          }
          if (row.querySelector('[name="context"]')?.checked) contexts.push(gid);
          if (schema && !grouped && (schema.summary_only || schema.model_role) && !contexts.includes(gid))
            error = "请先允许读取群背景。";
          if (grouped) {
            try {
              const values = readFields(row, schema.group, old?.groups.includes(gid) ? byGroup?.[gid] : null);
              if ((schema.summary_only || schema.model_role) && !contexts.includes(gid)
                  && (!schema.enabled_field || values[schema.enabled_field]))
                error = "请先允许读取群背景，或停用该群。";
              nextOptions.groups[gid] = values;
            } catch (e) { error = e.message; }
          }
        }
        if (error) {
          form.querySelector(".auto-error").textContent = error;
          return false;
        }
        const next =
          f.kind.value === "daily"
            ? { kind: "daily", at: f.at.value, timezone: f.zone.value }
            : {
                ...(interval ? trigger : {}),
                kind: "interval",
                every_seconds: Number(f.seconds.value),
              };
        update((config) => {
          config.plugins[plugin] ??= { enabled: false };
          config.tasks[key] = {
            ...old,
            plugin,
            mode: old?.mode || "preview",
            enabled: f.enabled.checked,
            groups: selected,
            context_groups: contexts,
            trigger: next,
            options: nextOptions,
          };
        });
      },
      old ? "更新任务草稿" : "添加到草稿",
    );
    const form = $("#auto-form");
    for (const target of form.querySelectorAll('[name="target"]')) {
      const controls = target.closest(".auto-target").querySelector(".auto-target-options");
      target.onchange = () => {
        controls.hidden = !target.checked;
        controls.querySelectorAll("input, textarea, select").forEach((el) => (el.disabled = !target.checked));
      };
      target.onchange();
    }
    form.oninput = () => { form.querySelector(".auto-error").textContent = ""; };
    form.onsubmit = (e) => {
      e.preventDefault();
      $("#dialog-confirm").click();
    };
    const kind = form.elements.kind;
    kind.onchange = () => {
      const daily = kind.value === "daily";
      $("#auto-daily").hidden = !daily;
      $("#auto-interval").hidden = daily;
      form.elements.at.disabled = !daily;
      form.elements.seconds.disabled = daily;
    };
    kind.onchange();
  }

  async function inspectTask(id, live, gid) {
    const url = "automation/tasks/" + encodeURIComponent(id);
    const requestId = ++viewRequest;
    const selected = gid || live.groups[0];
    try {
      const result = await api(url + "/panel?" + new URLSearchParams({group: selected}));
      if (!cfg || page !== "automation" || tab !== "tasks" || requestId !== viewRequest ||
          (gid ? !$("#dialog").open || !$("#auto-group") : $("#dialog").open)) return;
      const {access, report, problems, needs_summary, needs_model} = result;
      const rows = report.rows || [];
      const metrics = {...report.metrics, "已送达": result.sent};
      const auth = needs_summary || needs_model;
      const body = `<label class="field">当前运行目标<select id="auto-group">
        ${live.groups.map((g) => `<option value="${esc(g)}" ${g === selected ? "selected" : ""}>${esc(groupName(g))}</option>`).join("")}
        </select></label>
        <p class="status-line">${problems.length ? problems.map((p) => badge("failed",p)).join("") : badge("running","检查通过")}
        ${badge("preview",live.mode === "live" ? "发到群聊" : "仅预览")}</p>
        ${auth && status.demo ? '<p class="muted">模拟实例仅供查看，不能修改运行授权。</p>' : auth ? `<section class="auto-permissions">
          <strong>此群授权</strong>
          ${needs_summary ? toggle("读取动态群简介及后续编辑", 'id="grant-summary"', access.summary) : ""}
          ${needs_model ? toggle("允许模型调用 · " + (access.alias || "未绑定模型"), 'id="grant-model"', access.model) : ""}
          <small>${needs_model ? "模型调用会向供应商发送授权内容并计费，共用每日限额 ¥" + esc(access.limit) + "。" : ""}授权立即作用于该任务的此群，独立于草稿。已发出的请求无法撤回。</small>
          <button class="secondary" id="grant-update">核对授权变更</button>
          </section>` : ""}
        <h3>今日统计 · 北京时间</h3>
        <div class="auto-metrics">${Object.entries(metrics).map(([label,value]) =>
          `<div><small>${esc(label)}</small><b>${esc(value ?? "—")}</b></div>`).join("")}</div>
        ${report.error ? empty(report.error) : ""}
        ${report.columns?.length ? `<h3>最近记录 · 今日最多 20 条</h3>${rows.length
          ? `<div class="table-wrap auto-results"><table><thead><tr>${report.columns.map((h) => `<th>${esc(h)}</th>`).join("")}</tr></thead>
            <tbody>${rows.map((row) => `<tr>${row.map((value) => `<td>${esc(value ?? "—")}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`
          : empty("今天还没有记录")}` : ""}
        <p class="auto-error" role="alert"></p>`;
      modal("权限与运行 · " + id,body);
      $("#auto-group").onchange = (e) => {
        if ($("#grant-update")) $("#grant-update").disabled = true;
        inspectTask(id,live,e.target.value);
      };
      if (!auth || status.demo) return;
      $("#grant-update").onclick = () => {
        const summary = !!$("#grant-summary")?.checked;
        const model = !!$("#grant-model")?.checked;
        const warn = $("#dialog-content .auto-error");
        if (model && needs_summary && !summary) {
          warn.textContent = "调用模型需要群简介。撤回简介时请同时关闭模型。";
          return;
        }
        if (summary === (needs_summary && access.summary) && model === (needs_model && access.model)) {
          warn.textContent = "权限没有变化。";
          return;
        }
        modal("确认变更 · " + groupName(selected),
          `<p>运行任务 ${esc(id)} · ${esc(pluginName(result.plugin))}</p>
          <p class="notice">${needs_summary ? "动态群简介 · " + (summary ? "允许读取" : "关闭") + "<br>" : ""}
          ${needs_model ? "模型外发 · " + (model ? "允许调用 " + esc(access.alias) : "关闭") : ""}</p>
          ${model ? `<p>允许向模型供应商发送${needs_summary ? "本群当前有效简介及后续编辑和" : ""}任务内容，计入共享日预算 ¥${esc(access.limit)}。</p>` : ""}
          <p>立即生效，仅适用于当前群和任务。不会改变发送模式或预算。</p>
          <p class="auto-error" role="alert"></p>`,
          async () => {
            try {
              await api(url+"/access",{plugin:result.plugin,group:selected,alias:access.alias,
                revision:access.revision,summary,model});
              toast("已更新该群的运行授权");
              rerender();
            } catch (e) {
              const err = $("#dialog-content .auto-error");
              if (err) err.textContent = e.message;
              return false;
            }
          },"确认变更");
      };
    } catch (e) {
      if (requestId !== viewRequest) return;
      if (gid && $("#auto-group")) $("#dialog").close();
      toast(e.message);
    }
  }

  async function operate(path, button) {
    if (busy) return;
    busy = true;
    button.disabled = true;
    try {
      const result = await api("automation/" + path, {});
      if (page !== "automation" || !cfg) return;
      if (result.execution) {
        const execution = result.execution;
        modal(
          "当前配置试跑 · " + execution.task_id,
          `<p class="notice">本次未发送群消息，也不改变下次定时执行时间。</p>` +
            (previewContent(result.deliveries) ||
              empty(execution.error || "没有预览内容")),
        );
      } else {
        toast(
          result.agent_paused
            ? "Agent 仍处于暂停状态"
            : result.paused
              ? "自动化已暂停"
              : "自动化已恢复",
        );
      }
    } catch (e) {
      toast(e.message);
    } finally {
      busy = false;
      button.disabled = false;
      if (page === "automation" && cfg) rerender();
    }
  }

  async function render(version) {
    if (!cfg.automation_plugins) {
      $("#editor-actions").hidden = true;
      $("#content").innerHTML = panel(
        "需更新管理服务",
        "<p>当前后台还没有加载自动化接口。请在方便停机时重启管理服务，然后重新登录。</p>",
      );
      return;
    }
    if (busy) return;
    const history = ["executions", "deliveries"].includes(tab);
    const query = new URLSearchParams({ limit: size + 1, offset: start });
    if (filter) query.set("task_id", filter);
    const [info, running, plugins, groups, rows] = await Promise.all([
      api("automation/status"),
      api("automation/tasks"),
      api("automation/plugins"),
      api("received-groups"),
      history ? api("automation/" + tab + "?" + query) : [],
    ]);
    if (version !== renderVersion || !cfg) return;
    groupChoices = groups;
    if (status.demo && !groups.some((g) => g.group_id === "DEMO"))
      groupChoices.push({
        group_id: "DEMO",
        name: "模拟群",
        membership: "present",
        enabled: true,
      });
    const nav = Object.entries(tabs)
      .map(
        ([key, label]) =>
          `<button data-tab="${key}" aria-pressed="${tab === key}">${label}</button>`,
      )
      .join("");
    const body = history
      ? historyView(rows, running)
      : tab === "plugins"
        ? pluginsView(plugins)
        : tasksView(info, running, plugins);
    const root = $("#content");
    root.innerHTML =
      statusBlock(info) + `<div class="auto-tabs">${nav}</div>` + body;
    const bind = (selector, event, fn) =>
      root
        .querySelectorAll(selector)
        .forEach((el) => el.addEventListener(event, () => fn(el)));
    const click = (selector, fn) => bind(selector, "click", fn);
    click("[data-tab]", (el) => go(el.dataset.tab));
    click("#auto-pause", (el) => operate(info.paused ? "resume" : "pause", el));
    bind("#auto-enable", "change", (el) =>
      update((c) => (c.enabled = el.checked)),
    );
    bind("#auto-live", "change", (el) => update((c) => (c.live_send = el.checked)));
    bind("[data-mode]", "change", (el) =>
      update((c) => (c.tasks[el.dataset.mode].mode = el.value)),
    );
    bind("[data-plugin]", "change", (el) =>
      update((c) => {
        const id = el.dataset.plugin;
        c.plugins[id] = { ...c.plugins[id], enabled: el.checked };
      }),
    );
    bind("#auto-type", "change", (el) => (selectedType = el.value));
    click("#auto-new", () => editor(null, plugins, $("#auto-type").value));
    bind("[data-context]", "change", (el) =>
      update((config) => {
        const task = config.tasks[el.dataset.context];
        const selected = new Set(task.context_groups || []);
        if (el.checked) selected.add(el.dataset.gid);
        else selected.delete(el.dataset.gid);
        task.context_groups = task.groups.filter((gid) => selected.has(gid));
      }),
    );
    click("[data-edit]", (el) => editor(el.dataset.edit, plugins));
    click("[data-panel]", (el) => inspectTask(el.dataset.panel, running.find((t) => t.task_id === el.dataset.panel)));
    click("[data-records]", (el) => {
      tab = "deliveries";
      filter = el.dataset.records;
      start = 0;
      rerender();
    });
    click("[data-local]", (el) => {
      const id = el.dataset.local;
      const task = draft().tasks[id];
      modal(
        "草稿预览 · " + id,
        '<p class="notice">仅查看表单中的内容，不执行任务，也不写入推送记录。</p>' +
          previewContent(
            task.groups.map((group_id) => ({
              group_id,
              text: task.options.text,
            })),
          ),
      );
    });
    click("[data-switch]", (el) =>
      update((c) => {
        const t = c.tasks[el.dataset.switch];
        t.enabled = !t.enabled;
      }),
    );
    click("[data-remove]", (el) => {
      const id = el.dataset.remove;
      modal(
        "删除任务",
        `<p>从表单移除「${esc(id)}」？已有记录会保留。</p>`,
        () => update((c) => delete c.tasks[id]),
        "移除任务",
      );
    });
    click("[data-run]", (el) =>
      operate("tasks/" + encodeURIComponent(el.dataset.run) + "/preview", el),
    );
    bind("#auto-filter", "change", (el) => {
      filter = el.value;
      start = 0;
      rerender();
    });
    click("#auto-prev", () => {
      start -= size;
      rerender();
    });
    click("#auto-next", () => {
      start += size;
      rerender();
    });
    click("[data-detail]", (el) => detail(rows[Number(el.dataset.detail)]));
  }
  return { render, reset };
})();
