(async function assignDesktopChats(api, plan) {
  // Run inside the Codex desktop tool host with listProjects, listThreads and moveThread.
  const uuid = /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i;
  if (plan?.format !== "codex-sidebar-plan/1" || !/^[a-f0-9]{64}$/i.test(plan.sha256) ||
      !Array.isArray(plan.projects) || !plan.projects.length) throw Error("无效的侧栏计划");

  function pathKey(value) {
    if (typeof value !== "string" || !value) throw Error("缺少项目或聊天的绝对路径");
    let path = value.replace(/\\/g, "/").replace(/^\/\/\?\/UNC\//i, "//").replace(/^\/\/\?\//, "");
    if (path.split("/").some(part => part === ".." || part === ".")) throw Error("路径中存在目录跳转");
    if (/^(?:[a-z]:\/|\/\/[^/]+\/[^/]+)/i.test(path)) path = path.toLowerCase();
    else if (!path.startsWith("/")) throw Error("工作目录不是绝对路径");
    return path.replace(/\/+$/, "") || "/";
  }

  function unpack(reply) {
    if (reply?.isError) throw Error(reply.content?.[0]?.text || "桌面工具返回错误");
    if (reply?.structuredContent != null) return reply.structuredContent;
    if (!Array.isArray(reply?.content)) return reply;
    const item = reply.content.find(item => item.type === "text");
    if (!item) throw Error("无法读取桌面端结果");
    return JSON.parse(item.text);
  }

  const wanted = new Set();
  const usedRoots = new Set();
  const usedProjects = new Set();
  const output = [];
  const issues = [];
  const projects = unpack(await api.listProjects({})).projects;
  for (const g of plan.projects) {
    if (!Array.isArray(g.roots) || !g.roots.length || !Array.isArray(g.chat_ids)) throw Error("项目清单缺少根目录或聊天 ID");
    const roots = g.roots.map(pathKey);
    for (const root of roots) {
      if (usedRoots.has(root)) throw Error("项目根目录重复");
      usedRoots.add(root);
    }
    for (const id of g.chat_ids) {
      if (!uuid.test(id) || wanted.has(id)) throw Error("聊天 ID 无效或重复");
      wanted.add(id);
    }
    const candidates = projects.filter(p => p.projectKind === "local" && p.hostId === "local" &&
      typeof p.path === "string" && pathKey(p.path) === roots[0]);
    // Desktop list exposes the primary path. Python matched the full ordered root list for multi-root projects.
    const match = candidates.length === 1 && candidates[0];
    const target = match && (!g.desktop_project_id || match.projectId === g.desktop_project_id) &&
      (roots.length === 1 || g.desktop_project_id === match.projectId) ? match.projectId : null;
    if (!target) issues.push({project:g.name, reason:"请在桌面端确认相同根目录的唯一本地项目"});
    if (target && usedProjects.has(target)) throw Error("多个导入项目匹配到同一个桌面项目");
    if (target) usedProjects.add(target);
    output.push({name:g.name, roots, target, ids:g.chat_ids, moved:0});
  }

  async function history(selected = wanted, firstArchived = false) {
    const found = new Map();
    for (const archived of [firstArchived, !firstArchived]) {
      let cursor;
      const cursors = new Set();
      do {
        const args = {source:"codex", hostId:"local", mode:"history", archived, limit:50};
        if (cursor) args.cursor = cursor;
        const page = unpack(await api.listThreads(args));
        if (!Array.isArray(page.threads)) throw Error("无法读取聊天列表");
        for (const t of page.threads) {
          const id = t.id ?? t.threadId;
          if (!selected.has(id) || (t.hostId != null && t.hostId !== "local")) continue;
          if (found.has(id) && found.get(id).projectId !== t.projectId) throw Error("读取期间聊天归属发生变化，请重跑");
          found.set(id, {...t, listedArchived:archived});
        }
        if (found.size === selected.size) return found;
        cursor = page.nextCursor;
        if (cursor && cursors.has(cursor)) throw Error("桌面端返回重复分页游标");
        if (cursor) cursors.add(cursor);
      } while (cursor);
    }
    return found;
  }

  function disposition(g, t) {
    if (!t) return "桌面端找不到这段本地聊天";
    if (!t.cwd || !g.roots.some(r => pathKey(t.cwd) === r || pathKey(t.cwd).startsWith(r + "/"))) return "聊天工作目录不在目标项目中";
    if (t.projectId === g.target) return "verified";
    if (t.projectId != null) return "聊天已经归属其他项目";
    return "move";
  }

  const snapshot = await history();
  for (const g of output) {
    if (!g.target) continue;
    for (const id of g.ids) {
      const state = disposition(g, snapshot.get(id));
      if (state !== "verified" && state !== "move") issues.push({project:g.name, chat:id, reason:state});
    }
  }
  if (!issues.length) {
    for (const g of output) {
      for (const id of g.ids) {
        const original = snapshot.get(id);
        if (original.projectId === g.target) continue;
        const one = new Set([id]);
        const current = await history(one, original.listedArchived);
        const state = disposition(g, current.get(id));
        if (state === "verified") continue;
        if (state !== "move") {
          issues.push({project:g.name, chat:id, reason:state});
          break;
        }
        try {
          const reply = await api.moveThread({source:"codex", hostId:"local", threadId:id, projectId:g.target});
          const receipt = unpack(reply);
          if (receipt?.threadId !== id || receipt?.projectId !== g.target) {
            const observed = await history(one, original.listedArchived);
            if (disposition(g, observed.get(id)) !== "verified") throw Error("桌面端未确认这次移动，请重新核验");
          }
          g.moved++;
        } catch (error) {
          issues.push({project:g.name, chat:id, reason:String(error.message || error)});
          break;
        }
      }
      if (issues.length) break;
    }
  }
  const final = await history();
  const saved = unpack(await api.listProjects({})).projects;
  const results = output.map(g => {
    const present = g.target && saved.some(p => p.projectId === g.target && p.hostId === "local" &&
      p.projectKind === "local" && typeof p.path === "string" && pathKey(p.path) === g.roots[0]);
    const pending_ids = g.ids.filter(id => !present || disposition(g, final.get(id)) !== "verified");
    return {name:g.name, project_id:present ? g.target : null, total:g.ids.length, moved:g.moved,
            verified:g.ids.length-pending_ids.length, pending_ids};
  });
  return {status:results.every(g => g.project_id && !g.pending_ids.length) ? "verified" : "pending",
          sha256:plan.sha256, projects:results, issues};
})
