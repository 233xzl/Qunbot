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
  let tab, filter, start, busy;
  function reset() {
    tab = "tasks";
    filter = "";
    start = 0;
    busy = false;
  }
  reset();

  const pluginName = (id) => (id === builtin ? "定时文字" : id);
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
      <div class="status-line"><strong>当前运行版</strong>${badge(info.state, state)}
      <span>${info.task_count} 个任务</span>${info.live_send ? badge("running", "发送通道已开启") : badge("preview", "发送通道关闭")}</div>
      ${active ? `<button class="${info.paused ? "secondary" : "danger"}" id="auto-pause">${info.paused ? "恢复自动化" : "暂停自动化"}</button>` : ""}
      ${details.length ? `<small>${esc(details.join(" · "))}</small>` : ""}
    </div>`;
  }
  function tasksView(info, running, plugins) {
    const config = draft();
    const entries = Object.entries(config.tasks || {});
    const textOn = config.plugins?.[builtin]?.enabled;
    const settings = `<div class="auto-settings">
      ${toggle("启用自动化", 'id="auto-enable"', config.enabled)}
      ${toggle("启用定时文字插件", 'data-plugin="scheduled_message"', textOn)}
      ${toggle("允许正式发送", 'id="auto-live"', config.live_send)}
      <small>还需开启 Agent 发送和任务正式模式。手动预览始终不发群消息。</small>
      <small>修改先写入草稿，发布后停启 Agent 生效。</small></div>`;
    const rows = entries
      .map(([id, task]) => {
        const live = running.find((t) => t.task_id === id);
        const canRun =
          info.state === "running" && live?.next_run_at != null && !live.error;
        const targets = task.groups.map(groupName).join("、");
        const reader = plugins.find((p) => p.plugin_id === task.plugin)?.capabilities?.includes("groups.read");
        const grants = task.context_groups || [];
        const context = reader || grants.length
          ? `<details><summary>群背景读取授权 · 草稿 ${grants.length} 群</summary>
             <small>仅共享话题和另行允许共享的简介。撤权发布后立即生效，新增授权需停启 Agent。</small>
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
        return `<article class="auto-task">
        <div><div class="status-line"><strong>${esc(id)}</strong>${badge(reason === "已启用" ? "running" : "stopped", reason)}</div>
          <small>${esc(pluginName(task.plugin))} · ${esc(schedule(task.trigger))}</small>
          <p>${esc(targets)}</p>
          ${toggle("正式投递", 'data-live="' + esc(id) + '"', task.mode === "live")}
          <small>运行版模式 · ${live?.mode === "live" ? "正式" : live ? "预览" : "未加载"}</small>
          ${context}
          ${task.plugin === builtin ? `<div class="auto-excerpt">${esc(task.options.text)}</div>` : ""}
          <small>运行版下次执行：${esc(time(live?.next_run_at))} ${error ? " · " + esc(error) : ""}</small>
        </div>
        <div class="toolbar">
          ${task.plugin === builtin ? `<button class="secondary" data-local="${esc(id)}">预览草稿</button>` : ""}
          ${canRun ? `<button class="secondary" data-run="${esc(id)}">预览运行版</button>` : ""}
          ${task.plugin === builtin ? `<button class="secondary" data-edit="${esc(id)}">编辑</button>` : ""}
          <button class="secondary" data-switch="${esc(id)}">${task.enabled ? "停用" : "启用"}</button>
          <button class="danger" data-remove="${esc(id)}">删除</button>
        </div></article>`;
      })
      .join("");
    return panel(
      "任务草稿",
      settings +
        (rows || empty("还没有任务。新建定时文字，选择目标群和触发时间。")),
      '<button class="primary" id="auto-new">＋ 新建任务</button>',
    );
  }
  function pluginsView(plugins) {
    const configured = draft().plugins || {};
    const ids = new Set([
      builtin,
      ...Object.keys(configured),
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

  function editor(id) {
    const old = id ? draft().tasks[id] : null;
    const trigger = old?.trigger;
    const interval = trigger?.kind === "interval";
    const groups = groupChoices.filter(
      (g) => g.membership === "present" && g.enabled,
    );
    const missing = old?.groups.some(
      (gid) => !groups.some((g) => g.group_id === gid),
    );
    const targets = groups
      .map((g) =>
        toggle(
          groupLabel(g),
          `name="target" value="${esc(g.group_id)}"`,
          old?.groups.includes(g.group_id),
        ),
      )
      .join("");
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
      ${missing ? '<p class="notice">原目标中有不可用群，保存时将移除这些群。</p>' : ""}
      <label class="field">消息内容<textarea name="message" required maxlength="12000" placeholder="输入定时消息">${esc(old?.options.text)}</textarea></label>
      ${toggle("启用本任务", 'name="enabled"', old?.enabled)}
      <p class="auto-error" role="alert"></p>
    </form>`;
    modal(
      old ? "编辑定时文字" : "新建定时文字",
      body,
      () => {
        const form = $("#auto-form"),
          f = form.elements;
        const key = f.taskId.value,
          text = f.message.value;
        const selected = new FormData(form).getAll("target");
        let error = "";
        if (!form.reportValidity()) return false;
        if (!old && Object.hasOwn(draft().tasks || {}, key))
          error = "已有同名任务，请更换任务标识。";
        else if (!selected.length) error = "请至少选择一个目标群。";
        else if (!text.trim()) error = "消息内容不能为空。";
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
          config.plugins[builtin] ??= { enabled: false };
          config.tasks[key] = {
            plugin: builtin,
            mode: old?.mode || "preview",
            enabled: f.enabled.checked,
            groups: selected,
            trigger: next,
            options: { text },
          };
        });
      },
      "写入表单",
    );
    const form = $("#auto-form");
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
          "运行版预览 · " + execution.task_id,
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
    bind("[data-live]", "change", (el) =>
      update((c) => (c.tasks[el.dataset.live].mode = el.checked ? "live" : "preview")),
    );
    bind("[data-plugin]", "change", (el) =>
      update((c) => {
        const id = el.dataset.plugin;
        c.plugins[id] = { ...c.plugins[id], enabled: el.checked };
      }),
    );
    click("#auto-new", () => editor());
    bind("[data-context]", "change", (el) =>
      update((config) => {
        const task = config.tasks[el.dataset.context];
        const selected = new Set(task.context_groups || []);
        if (el.checked) selected.add(el.dataset.gid);
        else selected.delete(el.dataset.gid);
        task.context_groups = task.groups.filter((gid) => selected.has(gid));
      }),
    );
    click("[data-edit]", (el) => editor(el.dataset.edit));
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
