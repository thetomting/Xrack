let allProfiles = [];
let currentFilter = "all";
let pageSize = 60;
let visibleLimit = pageSize;
let wasRunning = false;
let pollTimer = null;
const selectedUsers = new Set();

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, m => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  }[m]));
}

function showToast(msg, isErr = false) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.style.background = isErr ? "#f4212e" : "#1d9bf0";
  el.style.display = "block";
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = "none"; }, 3200);
}

async function loadProfiles() {
  const res = await fetch("/api/profiles");
  const data = await res.json();
  allProfiles = data.profiles || [];
  const inpFollow = document.getElementById("inpFollowingUser");
  if (inpFollow && !inpFollow.value.trim() && data.owner_account) {
    inpFollow.value = `https://x.com/${data.owner_account}/following`;
  }

  const followingCount = allProfiles.filter(p => p.is_following).length;
  const archivedCount = allProfiles.filter(p => Boolean(p.archived_user)).length;
  const changedCount = allProfiles.filter(p => (p.history || []).length > 0).length;

  document.getElementById("profCountBadge").textContent = `${allProfiles.length} 人`;
  document.getElementById("profStats").innerHTML =
    `总档案数: ${allProfiles.length}<br>关注中: ${followingCount}<br>已归档媒体: ${archivedCount}<br>有历史变更: ${changedCount}`;

  renderProfiles();
}

function getFilteredProfiles() {
  const q = document.getElementById("profSearch").value.trim().toLowerCase();
  const sortMode = document.getElementById("profSort").value;
  let list = allProfiles;

  if (currentFilter === "following") list = list.filter(p => p.is_following);
  else if (currentFilter === "archived") list = list.filter(p => Boolean(p.archived_user));
  else if (currentFilter === "changed") list = list.filter(p => (p.history || []).length > 0);

  if (q) {
    list = list.filter(p => {
      const c = p.current || {};
      const hitCur =
        (c.name || "").toLowerCase().includes(q) ||
        (c.nick || "").toLowerCase().includes(q) ||
        (c.description || "").toLowerCase().includes(q) ||
        (p.note || "").toLowerCase().includes(q) ||
        (c.linked_handles || []).join(" ").toLowerCase().includes(q);
      if (hitCur) return true;
      return (p.history || []).some(h =>
        (h.name || "").toLowerCase().includes(q) ||
        (h.nick || "").toLowerCase().includes(q) ||
        (h.description || "").toLowerCase().includes(q)
      );
    });
  }

  if (sortMode === "followers") {
    list = [...list].sort((a, b) => ((b.current?.followers_count || 0) - (a.current?.followers_count || 0)));
  } else if (sortMode === "changed") {
    list = [...list].sort((a, b) => ((b.history?.length || 0) - (a.history?.length || 0)));
  }

  return list;
}

function renderProfiles() {
  const list = getFilteredProfiles();
  const box = document.getElementById("profList");

  if (!list.length) {
    box.innerHTML = `<div class="row no-click" style="color:var(--muted);">暂无匹配的档案。如尚未导入关注列表，请在左侧输入你的 @用户名 点击「导入 / 更新全部关注」。</div>`;
    return;
  }

  const slice = list.slice(0, visibleLimit);
  const cards = slice.map(p => {
    const c = p.current || {};
    const hist = p.history || [];
    const initial = (c.nick || c.name || "?").slice(0, 1).toUpperCase();
    const avatarHtml = c.profile_image
      ? `<img class="profile-avatar" src="${esc(c.profile_image)}" alt="${esc(c.name)}" onerror="this.outerHTML='<div class=\\'avatar\\'>${esc(initial)}</div>'" />`
      : `<div class="avatar">${esc(initial)}</div>`;

    const handleChips = (c.linked_handles || []).map(h =>
      `<span class="chip" onclick="searchHandle('${esc(h)}')" title="点击检索 @${esc(h)}">关联 @${esc(h)}</span>`
    ).join("");
    const urlChips = (c.linked_urls || []).map(u =>
      `<a class="chip" href="${esc(u)}" target="_blank" rel="noopener noreferrer">${esc(u.replace(/^https?:\/\//, "").slice(0, 36))}</a>`
    ).join("");

    const histHtml = hist.length ? `
      <details class="hist-details">
        <summary>历史变更记录（${hist.length} 条旧版本：保留曾用名 / 旧简介 / 旧头像）</summary>
        ${hist.map(h => `
          <div class="hist-item">
            <div><strong>${esc(h.nick || "")}</strong> @${esc(h.name || "")} · <span style="color:var(--muted);">${esc((h.recorded_at || "").slice(0, 19).replace("T", " "))}</span></div>
            ${h.description ? `<div style="margin-top:4px;white-space:pre-wrap;">${esc(h.description)}</div>` : ""}
          </div>
        `).join("")}
      </details>
    ` : "";

    const checked = selectedUsers.has(c.name) ? "checked" : "";
    return `
      <article class="profile-card">
        <input type="checkbox" style="margin-top:14px;cursor:pointer;" ${checked} onchange="toggleSelectUser('${esc(c.name)}', this.checked)" />
        ${avatarHtml}
        <div class="row-body">
          <div class="meta">
            <span class="nick">${esc(c.nick || c.name)}</span>
            <span class="handle">@${esc(c.name)}</span>
            ${p.is_following ? `<span class="pill" style="background:#00ba7c22;color:#00ba7c;">关注中</span>` : ""}
            ${p.archived_user ? `<span class="pill">已归档</span>` : ""}
            ${hist.length ? `<span class="pill" style="background:#ff7a0022;color:#ff7a00;">变更 ${hist.length}</span>` : ""}
          </div>
          ${c.description ? `<div class="text" style="font-size:14px;">${esc(c.description)}</div>` : ""}
          <div class="metrics">
            ${c.followers_count != null ? `<span>粉丝 ${c.followers_count}</span>` : ""}
            ${c.following_count != null ? `<span>关注 ${c.following_count}</span>` : ""}
            ${c.media_count != null ? `<span>媒体 ${c.media_count}</span>` : ""}
            ${c.location ? `<span>📍 ${esc(c.location)}</span>` : ""}
          </div>
          ${(handleChips || urlChips) ? `<div class="chip-row">${handleChips}${urlChips}</div>` : ""}
          <div class="note-row">
            <input type="text" id="note_${esc(p.key)}" value="${esc(p.note || "")}" placeholder="添加备注（如：大号 / 小号 / 画师）" />
            <button class="btn" style="flex:0 0 auto;" onclick="saveNote('${esc(p.key)}')">保存备注</button>
          </div>
          <div class="btn-row" style="margin-top:8px;">
            <button class="btn" style="flex:0 0 auto;" onclick="refreshOneProfile('${esc(c.name)}')">刷新资料</button>
            <button class="btn primary" style="flex:0 0 auto;" onclick="fetchUserTweets('${esc(c.name)}', false)">抓取最新</button>
            <button class="btn warn" style="flex:0 0 auto;" onclick="fetchUserTweets('${esc(c.name)}', true)">拉取全部推特</button>
            ${p.archived_user
              ? `<a class="btn" style="flex:0 0 auto;text-decoration:none;text-align:center;" href="/?user=${encodeURIComponent(p.archived_user)}">查看本地归档</a>`
              : ""}
            <a class="btn" style="flex:0 0 auto;text-decoration:none;text-align:center;" href="${esc(c.homepage_url || `https://x.com/${c.name}`)}" target="_blank" rel="noopener noreferrer">X 主页</a>
          </div>
          ${histHtml}
        </div>
      </article>
    `;
  }).join("");

  const moreBtn = list.length > visibleLimit
    ? `<div style="padding:16px;text-align:center;"><button class="btn primary" onclick="loadMore()">加载更多（已显示 ${slice.length} / ${list.length}）</button></div>`
    : `<div style="padding:12px;text-align:center;color:var(--muted);font-size:12px;">已显示全部 ${list.length} 条档案</div>`;

  box.innerHTML = cards + moreBtn;
}

function toggleSelectUser(username, isChecked) {
  if (!username) return;
  if (isChecked) selectedUsers.add(username);
  else selectedUsers.delete(username);
  document.getElementById("selCountText").textContent = `已选 ${selectedUsers.size} 人`;
}

function selectAllVisible() {
  const list = getFilteredProfiles().slice(0, visibleLimit);
  for (const p of list) {
    const name = p.current?.name;
    if (name) selectedUsers.add(name);
  }
  document.getElementById("selCountText").textContent = `已选 ${selectedUsers.size} 人`;
  renderProfiles();
}

function clearSelection() {
  selectedUsers.clear();
  document.getElementById("selCountText").textContent = "已选 0 人";
  renderProfiles();
}

async function confirmWithEstimate(targetStr, fullScan) {
  try {
    const res = await fetch("/api/estimate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target: targetStr, full: fullScan }),
    });
    const est = await res.json();
    const msg =
      `【${est.mode} 预估数据量】\n` +
      `• 涉及账号: ${est.total_accounts} 个（已有归档 ${est.existing_accounts} / 新账号 ${est.new_accounts}）\n` +
      `• 本地已有: ${est.local_files} 个文件（${est.local_mb} MB）\n` +
      `• 预计扫描推文: 约 ${est.est_tweets_to_scan} 条\n` +
      `• 预计新增媒体: 约 ${est.est_media_to_fetch} 个（约 ${est.est_download_mb} MB）\n\n` +
      `确认开始执行吗？`;
    return window.confirm(msg);
  } catch (e) {
    return true;
  }
}

async function batchRefreshSelected() {
  if (!selectedUsers.size) return showToast("请先勾选要刷新的账号", true);
  const res = await fetch("/api/profiles/fetch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target: Array.from(selectedUsers).join("\n") }),
  });
  const data = await res.json();
  showToast(data.message || data.error || "已提交刷新", !res.ok);
  await refreshSyncStatus();
}

async function batchFetchSelected(fullScan) {
  if (!selectedUsers.size) return showToast("请先勾选要拉取的账号", true);
  const targetStr = Array.from(selectedUsers).join("\n");
  if (!(await confirmWithEstimate(targetStr, fullScan))) return;
  const res = await fetch("/api/fetch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target: targetStr, full: fullScan }),
  });
  const data = await res.json();
  showToast(data.message || data.error || "已加入抓取队列", !res.ok);
  await refreshSyncStatus();
}

function loadMore() {
  visibleLimit += pageSize;
  renderProfiles();
}

function searchHandle(handle) {
  document.getElementById("profSearch").value = handle;
  visibleLimit = pageSize;
  renderProfiles();
}

async function refreshOneProfile(username) {
  if (!username) return;
  const res = await fetch("/api/profiles/fetch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target: username }),
  });
  const data = await res.json();
  showToast(data.message || data.error || "已提交刷新", !res.ok);
  await refreshSyncStatus();
}

async function fetchUserTweets(username, fullScan) {
  if (!username) return;
  if (!(await confirmWithEstimate(username, fullScan))) return;
  const res = await fetch("/api/fetch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target: username, full: fullScan }),
  });
  const data = await res.json();
  showToast(data.message || data.error || "已加入抓取队列", !res.ok);
  await refreshSyncStatus();
}

async function saveNote(key) {
  const inp = document.getElementById(`note_${key}`);
  const note = inp ? inp.value : "";
  const res = await fetch("/api/profiles/note", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ key, note, tags: [] }),
  });
  if (res.ok) {
    showToast("备注已保存");
    await loadProfiles();
  } else {
    showToast("保存失败", true);
  }
}

async function refreshSyncStatus() {
  try {
    const res = await fetch("/api/sync-status");
    const st = await res.json();
    const badge = document.getElementById("syncBadge");
    const text = document.getElementById("syncStatusText");
    const logs = document.getElementById("syncLogs");

    if (st.running) {
      badge.textContent = "运行中";
      badge.style.background = "#ff7a0033";
      badge.style.color = "#ff7a00";
      const ss = st.sync_state || {};
      const prog = ss.running ? ` (${ss.completed || 0}/${ss.total || 0} ${ss.current_target || ""})` : "";
      text.textContent = `${st.task_name}${prog}...`;
      wasRunning = true;
      if (!pollTimer) pollTimer = setInterval(refreshSyncStatus, 2500);
    } else {
      badge.textContent = st.last_error ? "出错" : "空闲";
      badge.style.background = st.last_error ? "#f4212e33" : "#1d9bf022";
      badge.style.color = st.last_error ? "#f4212e" : "#1d9bf0";
      text.textContent = st.last_error ? `失败: ${st.last_error}` : "就绪";
      if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
      if (wasRunning) {
        wasRunning = false;
        showToast("任务完成，已刷新档案列表");
        await loadProfiles();
      }
    }
    if (st.recent_logs && st.recent_logs.length) {
      logs.textContent = st.recent_logs.join("\n");
      logs.scrollTop = logs.scrollHeight;
    }
  } catch (e) {}
}

document.querySelectorAll("#profTabs .nav-tab").forEach(btn => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("#profTabs .nav-tab").forEach(b => b.classList.remove("active"));
    btn.classList.add("active");
    currentFilter = btn.dataset.filter;
    visibleLimit = pageSize;
    renderProfiles();
  });
});

document.getElementById("profSearch").addEventListener("input", () => {
  visibleLimit = pageSize;
  renderProfiles();
});
document.getElementById("profSort").addEventListener("change", () => {
  visibleLimit = pageSize;
  renderProfiles();
});
document.getElementById("toggleLogs").addEventListener("click", () => {
  const el = document.getElementById("syncLogs");
  el.style.display = el.style.display === "block" ? "none" : "block";
});

document.getElementById("btnImportFollowing").addEventListener("click", async () => {
  const account = document.getElementById("inpFollowingUser").value.trim();
  if (!account) return showToast("请输入你的 X 用户名", true);
  const res = await fetch("/api/profiles/following", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ account }),
  });
  const data = await res.json();
  showToast(data.message || data.error || "已开始导入", !res.ok);
  await refreshSyncStatus();
});

document.getElementById("btnRefreshFollowing").addEventListener("click", async () => {
  const res = await fetch("/api/profiles/refresh-all", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ only_following: true }),
  });
  const data = await res.json();
  showToast(data.message || data.error || "已开始刷新", !res.ok);
  await refreshSyncStatus();
});

document.getElementById("btnRefreshAll").addEventListener("click", async () => {
  const res = await fetch("/api/profiles/refresh-all", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ only_following: false }),
  });
  const data = await res.json();
  showToast(data.message || data.error || "已开始刷新", !res.ok);
  await refreshSyncStatus();
});

document.getElementById("btnSyncLocal").addEventListener("click", async () => {
  const res = await fetch("/api/profiles/sync-local", { method: "POST" });
  const data = await res.json();
  showToast(`已扫描 ${data.scanned_json} 个文件，共 ${data.total_profiles} 个档案`);
  await loadProfiles();
});

document.getElementById("btnFetchProfiles").addEventListener("click", async () => {
  const target = document.getElementById("inpProfileFetch").value.trim();
  if (!target) return showToast("请输入至少一个用户名", true);
  const res = await fetch("/api/profiles/fetch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ target }),
  });
  const data = await res.json();
  showToast(data.message || data.error || "已提交", !res.ok);
  await refreshSyncStatus();
});

loadProfiles();
refreshSyncStatus();
