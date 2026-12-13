let allTargets = [];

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

async function loadTargets() {
  const res = await fetch("/api/targets");
  allTargets = await res.json();

  const totalFiles = allTargets.reduce((s, r) => s + (r.present_files || 0), 0);
  const totalMb = allTargets.reduce((s, r) => s + (r.size_mb || 0), 0).toFixed(1);
  document.getElementById("mgrCountBadge").textContent = `${allTargets.length} 账号`;
  document.getElementById("mgrStats").innerHTML =
    `总账号数: ${allTargets.length}<br>本地文件总数: ${totalFiles}<br>总磁盘占用: ${totalMb} MB`;

  renderList();
}

function renderList() {
  const q = document.getElementById("mgrSearch").value.trim().toLowerCase();
  const list = q ? allTargets.filter(r => r.username.toLowerCase().includes(q)) : allTargets;
  const box = document.getElementById("mgrList");

  if (!list.length) {
    box.innerHTML = `<div class="row no-click" style="color:var(--muted);">暂无匹配的账号</div>`;
    return;
  }

  box.innerHTML = list.map(r => `
    <article class="profile-card" style="align-items:center;">
      <input type="checkbox" class="mgr-chk" value="${esc(r.username)}" style="cursor:pointer;" />
      <div class="avatar">${esc(r.username.slice(0, 1).toUpperCase())}</div>
      <div class="row-body">
        <div class="meta">
          <span class="nick">@${esc(r.username)}</span>
          ${r.in_targets ? `<span class="pill">在更新列表中</span>` : `<span class="pill" style="background:#71767b33;color:#71767b;">未在更新列表</span>`}
          ${r.has_dir ? `<span class="pill" style="background:#00ba7c22;color:#00ba7c;">${r.present_files} 文件 · ${r.size_mb} MB</span>` : ""}
        </div>
        <div class="footer-hint" style="color:var(--muted);">
          最近更新: ${r.updated_at ? esc(r.updated_at.slice(0, 19).replace("T", " ")) : "-"}
        </div>
      </div>
      <div class="btn-row" style="flex:0 0 auto;">
        ${r.has_dir ? `<a class="btn" style="text-decoration:none;" href="/?user=${encodeURIComponent(r.username)}">查看</a>` : ""}
        <button class="btn danger" onclick="deleteOne('${esc(r.username)}')">彻底移除</button>
      </div>
    </article>
  `).join("");
}

function toggleSelectAll() {
  const chks = Array.from(document.querySelectorAll(".mgr-chk"));
  const allChecked = chks.every(c => c.checked);
  chks.forEach(c => { c.checked = !allChecked; });
}

async function deleteOne(username) {
  const deleteFiles = document.getElementById("chkDeleteFiles").checked;
  const tip = deleteFiles
    ? `确定要删除 @${username} 的全部记录、记忆以及本地 ./content/${username} 文件夹吗？此操作不可恢复！`
    : `确定要将 @${username} 从更新列表、断点记忆与关注档案中全部移除吗？（保留本地文件）`;
  if (!window.confirm(tip)) return;

  const res = await fetch("/api/targets/delete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username, delete_files: deleteFiles }),
  });
  const data = await res.json();
  if (!res.ok) return showToast(data.error || "删除失败", true);
  showToast(`已移除 @${username}`);
  await loadTargets();
}

document.getElementById("btnBatchDelete").addEventListener("click", async () => {
  const selected = Array.from(document.querySelectorAll(".mgr-chk"))
    .filter(c => c.checked)
    .map(c => c.value);
  if (!selected.length) return showToast("请先勾选要删除的账号", true);

  const deleteFiles = document.getElementById("chkDeleteFiles").checked;
  const tip = deleteFiles
    ? `确定要删除选中的 ${selected.length} 个账号及其本地文件夹和数据库记忆吗？此操作不可恢复！`
    : `确定要将选中的 ${selected.length} 个账号从所有更新列表与记忆中移除吗？`;
  if (!window.confirm(tip)) return;

  for (const u of selected) {
    await fetch("/api/targets/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: u, delete_files: deleteFiles }),
    });
  }
  showToast(`已移除 ${selected.length} 个账号`);
  await loadTargets();
});

document.getElementById("mgrSearch").addEventListener("input", renderList);

loadTargets();
