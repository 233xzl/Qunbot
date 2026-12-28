"use strict";

function briefPanel(detail) {
  const review = detail.brief;
  if (!review)
    return panel("群简介审核", empty("需要本群开启文字归档、记忆和消息采集，并已有归档库。"));
  const { active, pending, past = [] } = review;
  const locked = !!detail.profile?.locked;
  const draft = !pending
    ? `<button type="button" data-review="draft" class="secondary" ${locked ? "disabled" : ""}>从近 30 天归档生成草稿</button>`
    : "";
  const current = active
    ? `<p><b>已确认 · 版本 ${esc(active.id)}</b>　${esc(time(active.reviewed_at))}</p>
       <p>${esc(active.summary)}</p>
       <p class="muted">${active.shared ? "当前版本已向本群获授权的自动化任务共享。" : "当前版本仅供群聊回答使用。"}</p>
       <button class="secondary" data-review="${active.shared ? "unshare" : "share"}" data-version="${active.id}">${active.shared ? "停止共享简介" : "共享此版给自动化任务"}</button>
       <button class="delete" data-review="withdraw" data-version="${active.id}">撤下简介</button>`
    : `<p>${detail.profile?.summary ? "当前沿用下方群背景画像。" : "当前没有生效的群简介。"}确认简介后，回答将优先读取该简介。</p>`;
  const candidate = pending
    ? `<h4>待审 · 版本 ${esc(pending.id)}${pending.origin ? " · 来自历史版本 " + esc(pending.origin) : ""}</h4>
       <label class="field">建议写明群定位、共同兴趣与交流习惯，避免加入个人资料
       <textarea id="brief-summary" rows="5" maxlength="300">${esc(pending.summary)}</textarea></label>
       <details><summary>核对抽样依据 · ${pending.evidence.length} 条</summary>
         <div class="table-wrap" style="max-height:18rem;overflow:auto"><table><tbody>
         ${pending.evidence.map((r) => `<tr><td>${esc(time(r.time))}</td><td>${esc(r.excerpt)}</td></tr>`).join("")}
         </tbody></table></div></details>
       <div class="toolbar">
       <button class="primary" data-review="approve" data-version="${pending.id}" ${locked ? "disabled" : ""}>确认使用</button>
       <button class="secondary" data-review="reject" data-version="${pending.id}">拒绝草稿</button></div>`
    : "";
  const history = past.length && !pending
    ? `<details><summary>历史版本</summary>${past.map((r) =>
        `<p>版本 ${esc(r.id)} · ${esc(time(r.reviewed_at))}
        <button class="secondary" data-review="restore" data-version="${r.id}" ${locked ? "disabled" : ""}>恢复为待审草稿</button></p>`
      ).join("")}</details>`
    : "";
  return panel("群简介审核",
    `<div id="brief-review">${current}${candidate}${history}
    <p class="muted">本地统计，不调用模型，费用为零。首次生成会备份记忆库并建立本群归档索引。
    ${!detail.profile && !active && !pending && !past.length ? "生成草稿后将转为人工审核，即使拒绝也不再提供上方的模型初始化。若想用模型，请先在上方初始化。" : ""}
    ${locked ? "群画像已锁定，解锁后可生成和采纳。" : ""}
    ${active ? "撤下或依据失效后恢复下方群背景画像。" : ""}</p>
    <p id="brief-coverage" role="status"></p>${draft}</div>`) +
    panel("群兴趣与动态话题",
      `<p class="muted">按最近 30 个完整自然日统计长期兴趣。动态热度每 6 小时减半，72 小时后移除。</p>
      <p class="muted">首次预览建立本群索引，仅统计建索引后实时收到的消息。近期话题按本地词表和发言时间统计，全程不调用模型。</p>
      <button class="secondary" id="topic-preview">更新并预览话题</button>
      <div id="topic-results" role="status"></div>`);
}

function bindBriefReview(group) {
  const root = $("#brief-review");
  if (!root) return;
  const preview = $("#topic-preview");
  const output = $("#topic-results");
  preview.onclick = async () => {
    preview.disabled = true;
    output.textContent = "正在核对归档…";
    try {
      const data = await api("memory/" + encodeURIComponent(group) + "/brief/topics", {});
      const long = data.long_term_topics.map(esc).join("、");
      const dynamic = data.dynamic_topics.map((s) =>
        `${esc(s.topic)} · ${(s.strength * 100).toFixed(2)}%`).join("　");
      output.innerHTML = `<p><b>长期兴趣</b>　${long || "暂无跨日、多人的讨论"}</p>
        <p><b>动态话题</b>　${dynamic || "暂无多人讨论的话题"}</p>
        <p class="muted">截至 ${esc(new Date(data.as_of).toLocaleString("zh-CN"))}</p>`;
    } catch (e) {
      output.textContent = e.message;
    } finally {
      preview.disabled = false;
    }
  };
  const buttons = root.querySelectorAll("[data-review]");
  for (const button of buttons) {
    button.onclick = async () => {
      const action = button.dataset.review;
      if (action === "share" && !confirm("允许本群获授权的自动化任务读取上方整段简介？请先确认不含个人资料和私密备注。")) return;
      if (action === "withdraw" && !confirm("撤下当前简介并恢复下方群背景画像？")) return;
      const data = { id: Number(button.dataset.version) || undefined };
      if (action === "approve") data.summary = $("#brief-summary").value;
      const states = [...buttons].map((b) => b.disabled);
      buttons.forEach((b) => (b.disabled = true));
      try {
        const result = await api("memory/" + encodeURIComponent(group) + "/brief/" + action, data);
        if (!root.isConnected) return;
        const c = result.coverage;
        const report = c ? `近 30 天 ${c.total} 条有效文字 · ${c.speakers} 人 · ${c.days} 天 · 抽样 ${c.sampled} 条` : "";
        if (result.reason) {
          $("#brief-coverage").textContent = report + "。" + result.reason;
          return;
        }
        toast(report || "群简介已更新");
        rerender();
      } catch (e) {
        toast(e.message);
      } finally {
        buttons.forEach((b, i) => (b.disabled = states[i]));
      }
    };
  }
}
