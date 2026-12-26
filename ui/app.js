(function () {
  const ACTION_LABELS = {
    hotkey: "快捷键",
    quick_search: "快捷搜索",
    ocr_text: "界面 / 参数",
    icon: "图标按钮",
    hint: "画面参考",
  };

  const STAGE_LABELS = {
    queued: "排队中",
    download: "抓取视频与字幕",
    routing: "识别目标软件卡带",
    subtitles: "提取画面字幕",
    keyframes: "抽取高清关键帧",
    ocr: "识别参数面板文字",
    planning: "视觉模型拆解步骤",
    reviewing: "交叉审稿与质检",
    saving: "保存图文笔记",
    done: "全部完成",
    error: "处理异常",
  };

  const PIPELINE_LOG_PATTERNS = [
    /合并检查提示/,
    /超时|timeout/i,
    /降级|回退|fallback/i,
    /承接上一段|前一段已|本段从\s*\d+:\d+/,
    /分片|分段.*归属步骤为空/,
    /自动质检.*(?:失败|跳过|未启用)/,
    /字幕.*(?:截断|缺失|失败)/,
    /重抽帧|补拍失败|OCR.*失败/i,
    /模型.*(?:失败|异常|未返回)/,
  ];

  const state = {
    profiles: [],
    bookshelfFilterProfileId: "all",
    importProfileId: "auto",
    guides: [],
    currentGuide: null,
    currentFrames: [],
    onlyReview: false,
    summaryExpanded: false,
    openDisclosure: null,
    editingStepIndex: null,
    activeJobId: null,
    pollTimer: null,
    lightboxFrames: [],
    lightboxIndex: 0,
    modelSettings: null,
    availableModels: [],
    houdini: null,
    houdiniPollTimer: null,
    houdiniPollCount: 0,
    houdiniDetailExpanded: false,
  };

  const $ = (id) => document.getElementById(id);

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => el.classList.add("hidden"), 2400);
  }

  function showError(msg) {
    $("error-text").textContent = msg;
    $("error-banner").classList.remove("hidden");
  }

  function hideError() {
    $("error-banner").classList.add("hidden");
  }

  function formatDuration(sec) {
    const total = Math.max(0, Math.round(sec || 0));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) {
      return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
    }
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }

  function getProfileMeta(profileId) {
    const pid = String(profileId || "").trim();
    const prof = state.profiles.find((p) => p.id === pid);
    const shortName =
      pid === "ae"
        ? "AE"
        : pid === "blender"
          ? "Blender"
          : pid === "houdini"
            ? "Houdini"
            : pid === "shader"
              ? "Shader"
              : (prof && prof.name) || pid || "通用";
    return {
      id: pid,
      shortName,
      fullName: (prof && prof.name) || shortName,
      dotColor: (prof && prof.accent) || "#7D889B",
    };
  }

  /* ============================================================
     Pure View Helpers (Read-only, never mutate or write guide.json)
     ============================================================ */
  function normalizeCompareKey(text) {
    return String(text || "")
      .toLowerCase()
      .replace(/[\s，,。；;：:、！？!?（）()\[\]「」『』“”"'·—\-]+/g, "");
  }

  function tokenOverlapRatio(a, b) {
    if (!a || !b) return 0;
    if (a === b) return 1;
    if (a.length >= 10 && b.length >= 10 && (a.includes(b) || b.includes(a))) {
      return Math.min(a.length, b.length) / Math.max(a.length, b.length) >= 0.55 ? 0.9 : 0.72;
    }
    const grams = (str) => {
      const set = new Set();
      if (str.length < 2) {
        set.add(str);
        return set;
      }
      for (let i = 0; i < str.length - 1; i += 1) {
        set.add(str.slice(i, i + 2));
      }
      return set;
    };
    const ga = grams(a);
    const gb = grams(b);
    let inter = 0;
    ga.forEach((g) => {
      if (gb.has(g)) inter += 1;
    });
    return (2 * inter) / Math.max(1, ga.size + gb.size);
  }

  function cleanSummaryForDisplay(rawSummary) {
    const raw = String(rawSummary || "").trim();
    if (!raw) return "";

    const pieces = raw
      .replace(/[。]\s*[；;]+|[；;]+\s*[。]/g, "。")
      .split(/\s*[；;]\s*|\n+/)
      .map((seg) => {
        let s = seg.trim();
        s = s.replace(
          /^(?:本段|这一段|该段|第\s*\d+\s*(?:\/\s*\d+\s*)?段)(?:\s*[（(]\s*(?:第\s*)?\d+\s*\/\s*\d+\s*段?\s*[）)])?\s*[：:，,、]?\s*/,
          ""
        );
        s = s.replace(
          /(?:本段|第)\s*[（(]\s*(?:第\s*)?\d+\s*\/\s*\d+\s*段?\s*[）)]|第\s*\d+\s*\/\s*\d+\s*段/g,
          ""
        );
        s = s.replace(/([。！？!?])\s*(?:本段|这一段|该段)\s*[：:，,、]?\s*/g, "$1");
        s = s.replace(/[。]\s*[；;]+|[；;]+\s*[。]/g, "。");
        s = s.replace(/[。]{2,}/g, "。").replace(/[；;]{2,}/g, "；");
        s = s.replace(/^[\s，,；;：:。、]+|[\s，,；;：:。、]+$/g, "");
        return s.trim();
      })
      .filter(Boolean);

    const unique = [];
    const seenKeys = [];
    pieces.forEach((seg) => {
      const key = normalizeCompareKey(seg);
      if (!key) return;
      let dupIdx = -1;
      for (let i = 0; i < seenKeys.length; i += 1) {
        if (tokenOverlapRatio(key, seenKeys[i]) >= 0.72) {
          dupIdx = i;
          break;
        }
      }
      if (dupIdx === -1) {
        unique.push(seg);
        seenKeys.push(key);
      } else if (seg.length > unique[dupIdx].length) {
        unique[dupIdx] = seg;
        seenKeys[dupIdx] = key;
      }
    });

    if (!unique.length) return raw;
    const sep = unique.some((seg) => seg.includes("。")) ? "。" : "；";
    let joined = unique.join(sep);
    joined = joined.replace(/[。]\s*[；;]+|[；;]+\s*[。]/g, "。").replace(/[。]{2,}/g, "。");
    joined = joined.replace(/[；;，,：:]+$/, "");
    if (joined && !/[。！？.!?]$/.test(joined)) {
      joined += "。";
    }
    return joined;
  }

  function dedupeTextItems(items, threshold = 0.76) {
    const result = [];
    const keys = [];
    (items || []).forEach((raw) => {
      const text = String(raw || "").replace(/\s+/g, " ").trim();
      if (!text) return;
      const key = normalizeCompareKey(text);
      if (!key) return;
      let dupIdx = -1;
      for (let i = 0; i < keys.length; i += 1) {
        if (tokenOverlapRatio(key, keys[i]) >= threshold) {
          dupIdx = i;
          break;
        }
      }
      if (dupIdx === -1) {
        result.push(text);
        keys.push(key);
      } else if (text.length > result[dupIdx].length) {
        result[dupIdx] = text;
        keys[dupIdx] = key;
      }
    });
    return result;
  }

  function dedupePrerequisites(items) {
    const raw = (items || []).map((x) => String(x || "").replace(/\s+/g, " ").trim()).filter(Boolean);
    if (!raw.length) return [];
    const carryOverRe = /(?:前文|前一段|上一段|已完成前\s*\d+\s*步)/;
    const nonCarry = raw.filter((text) => !carryOverRe.test(text));
    const base = nonCarry.length ? nonCarry : raw;
    return dedupeTextItems(base, 0.62);
  }

  function classifyWarnings(warnings) {
    const practicalRaw = [];
    const logsRaw = [];
    (warnings || []).forEach((item) => {
      const text = String(item || "").trim();
      if (!text) return;
      const isLog = PIPELINE_LOG_PATTERNS.some((re) => re.test(text));
      if (isLog) {
        logsRaw.push(text);
      } else {
        practicalRaw.push(text);
      }
    });
    return {
      practicalWarnings: dedupeTextItems(practicalRaw, 0.78),
      pipelineLogs: dedupeTextItems(logsRaw, 0.82),
    };
  }

  function extractExpectedStateView(expectedState) {
    if (!expectedState || typeof expectedState !== "object") return null;
    const req =
      expectedState.required && typeof expectedState.required === "object"
        ? expectedState.required
        : {};
    const adj = Array.isArray(expectedState.adjustable) ? expectedState.adjustable : [];

    const requiredItems = [];
    if (Array.isArray(req.node_types) && req.node_types.length) {
      requiredItems.push(`节点: ${req.node_types.join(", ")}`);
    }
    if (Array.isArray(req.connections) && req.connections.length) {
      const conns = req.connections
        .filter((c) => c && typeof c === "object")
        .map((c) => `${c.from_type || "?"} → ${c.to_type || "?"}[in ${c.to_input ?? 0}]`);
      if (conns.length) requiredItems.push(`连线: ${conns.join(" · ")}`);
    }
    if (req.display_node_type) {
      requiredItems.push(`显示旗标(蓝灯): ${req.display_node_type}`);
    }
    if (Array.isArray(req.params) && req.params.length) {
      const ps = req.params
        .filter((p) => p && typeof p === "object")
        .map((p) => {
          const name = p.label || p.parm || "?";
          if (p.expected !== undefined && p.expected !== null && p.op !== "truthy") {
            const val = Array.isArray(p.expected) ? `[${p.expected.join(", ")}]` : String(p.expected);
            return `${name}=${val}`;
          }
          return name;
        });
      if (ps.length) requiredItems.push(`必要参数: ${ps.join(" · ")}`);
    }

    const adjustableItems = adj
      .filter((a) => a && typeof a === "object")
      .map((a) => {
        const name = a.label || a.parm || "?";
        const ref =
          a.reference !== undefined && a.reference !== null ? ` (参考 ${a.reference})` : "";
        return `${name}${ref}`;
      });

    if (!requiredItems.length && !adjustableItems.length) return null;
    return {
      context: String(expectedState.context || "").trim(),
      requiredItems,
      adjustableItems,
    };
  }

  function buildChapterAnchors(steps) {
    const list = Array.isArray(steps) ? steps : [];
    if (list.length < 10) return [];
    const bucketCount = list.length >= 36 ? 6 : list.length >= 24 ? 5 : list.length >= 16 ? 4 : 3;
    const anchors = [];
    for (let b = 0; b < bucketCount; b += 1) {
      const startIdx = Math.floor((b * list.length) / bucketCount);
      const endIdx = Math.floor(((b + 1) * list.length) / bucketCount) - 1;
      if (startIdx >= list.length || startIdx > endIdx) continue;
      const first = list[startIdx];
      const last = list[Math.min(endIdx, list.length - 1)];
      const shortTopic = String(first.title || "").slice(0, 10);
      anchors.push({
        targetStepIndex: first.index,
        rangeLabel: `${String(first.index).padStart(2, "0")}–${String(last.index).padStart(2, "0")}`,
        tsLabel: first.timestamp_label || formatDuration(first.timestamp_sec),
        topic: shortTopic,
      });
    }
    return anchors;
  }

  /* ============================================================
     Sidebar: Decoupled Bookshelf Filter + Import Software Select
     ============================================================ */
  function renderProfileFilterPills() {
    const host = $("profile-pills");
    host.innerHTML = "";

    const counts = {};
    state.guides.forEach((g) => {
      const pid = String(g.profile_id || "").trim();
      counts[pid] = (counts[pid] || 0) + 1;
    });

    const knownIds = state.profiles.map((p) => p.id);
    Object.keys(counts).forEach((pid) => {
      if (pid && !knownIds.includes(pid)) {
        knownIds.push(pid);
      }
    });

    if (
      state.bookshelfFilterProfileId !== "all" &&
      !knownIds.includes(state.bookshelfFilterProfileId)
    ) {
      state.bookshelfFilterProfileId = "all";
    }

    const allBtn = document.createElement("button");
    allBtn.type = "button";
    allBtn.className = "profile-pill" + (state.bookshelfFilterProfileId === "all" ? " active" : "");
    allBtn.innerHTML = `<span>全部</span><span class="profile-pill-count">${state.guides.length}</span>`;
    allBtn.title = "显示书架中的全部笔记";
    allBtn.addEventListener("click", () => {
      state.bookshelfFilterProfileId = "all";
      renderProfileFilterPills();
      renderBookshelf();
    });
    host.appendChild(allBtn);

    knownIds.forEach((pid) => {
      const meta = getProfileMeta(pid);
      const count = counts[pid] || 0;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "profile-pill" + (state.bookshelfFilterProfileId === pid ? " active" : "");
      btn.title = `仅查看 ${meta.fullName} 笔记（共 ${count} 篇，不影响顶部导入设置）`;

      const dot = document.createElement("span");
      dot.className = "profile-dot";
      dot.style.background = meta.dotColor;

      const label = document.createElement("span");
      label.textContent = meta.shortName;

      const cnt = document.createElement("span");
      cnt.className = "profile-pill-count";
      cnt.textContent = String(count);

      btn.append(dot, label, cnt);
      btn.addEventListener("click", () => {
        state.bookshelfFilterProfileId = pid;
        renderProfileFilterPills();
        renderBookshelf();
      });
      host.appendChild(btn);
    });
  }

  function renderImportProfileSelect() {
    const sel = $("import-profile-select");
    const prev = state.importProfileId || "auto";
    sel.innerHTML = "";

    const autoOpt = document.createElement("option");
    autoOpt.value = "auto";
    autoOpt.textContent = "导入软件：自动识别";
    sel.appendChild(autoOpt);

    state.profiles.forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = `导入：${p.name}`;
      sel.appendChild(opt);
    });

    const hasPrev = prev === "auto" || state.profiles.some((p) => p.id === prev);
    state.importProfileId = hasPrev ? prev : "auto";
    sel.value = state.importProfileId;
  }

  function renderBookshelf() {
    const host = $("guide-list");
    const filterId = state.bookshelfFilterProfileId;
    const filtered =
      filterId === "all"
        ? state.guides
        : state.guides.filter((g) => String(g.profile_id || "") === filterId);

    $("guide-count").textContent =
      filterId === "all"
        ? String(state.guides.length)
        : `${filtered.length}/${state.guides.length}`;
    host.innerHTML = "";

    if (!state.guides.length) {
      const p = document.createElement("div");
      p.className = "guide-empty-hint";
      p.textContent = "书架暂无笔记，在顶部粘贴教程链接或选择本地视频开始备课。";
      host.appendChild(p);
      return;
    }

    if (!filtered.length) {
      const meta = getProfileMeta(filterId);
      const card = document.createElement("div");
      card.className = "bookshelf-empty-card";
      const msg = document.createElement("p");
      msg.textContent = `「${meta.fullName}」分类下暂无笔记。`;
      const resetBtn = document.createElement("button");
      resetBtn.type = "button";
      resetBtn.className = "ghost-btn sm";
      resetBtn.textContent = "查看全部笔记";
      resetBtn.addEventListener("click", () => {
        state.bookshelfFilterProfileId = "all";
        renderProfileFilterPills();
        renderBookshelf();
      });
      card.append(msg, resetBtn);
      host.appendChild(card);
      return;
    }

    filtered.forEach((g) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const isActive = state.currentGuide && state.currentGuide.id === g.id;
      btn.className = "guide-item" + (isActive ? " active" : "");

      const title = document.createElement("div");
      title.className = "guide-item-title";
      title.textContent = g.title;

      const meta = document.createElement("div");
      meta.className = "guide-item-meta";

      const profMeta = getProfileMeta(g.profile_id);
      const swWrap = document.createElement("span");
      swWrap.className = "guide-item-sw";
      const dot = document.createElement("span");
      dot.className = "profile-dot";
      dot.style.background = profMeta.dotColor;
      const swText = document.createElement("span");
      swText.textContent = profMeta.shortName;
      swWrap.append(dot, swText);

      const stepsSpan = document.createElement("span");
      stepsSpan.textContent = `${g.step_count} 步 · ${formatDuration(g.duration_sec)}`;
      meta.append(swWrap, stepsSpan);

      if (typeof g.audit_score === "number") {
        const sc = document.createElement("span");
        sc.className = "audit-dot";
        sc.textContent = `${g.audit_score}分`;
        meta.appendChild(sc);
      }

      if (g.review_count > 0) {
        const rev = document.createElement("span");
        rev.className = "review-dot";
        rev.textContent = `${g.review_count} 待核对`;
        meta.appendChild(rev);
      }

      btn.append(title, meta);
      btn.addEventListener("click", () => openGuide(g.id));
      host.appendChild(btn);
    });
  }

  /* ============================================================
     Right Workspace: Header + Disclosure Bar + Chapters + Steps
     ============================================================ */
  function renderDisclosureBar(guide) {
    const bar = $("gv-disclosure-bar");
    const panelsWrap = $("gv-disclosure-panels");
    const prereqBtn = $("btn-disc-prereqs");
    const warnBtn = $("btn-disc-warnings");
    const auditBtn = $("btn-disc-audit");
    const prereqPanel = $("gv-prereqs");
    const warnPanel = $("gv-warnings");
    const auditPanel = $("gv-audit");

    const dedupedPrereqs = dedupePrerequisites(guide.prerequisites || []);
    const { practicalWarnings, pipelineLogs } = classifyWarnings(guide.warnings || []);
    const audit = guide.audit && typeof guide.audit === "object" ? guide.audit : {};
    const hasAudit = Boolean(
      typeof audit.score === "number" ||
        audit.coverage_note ||
        (audit.remaining_issues || []).length ||
        pipelineLogs.length
    );

    const availableKeys = [];
    if (dedupedPrereqs.length) availableKeys.push("prereqs");
    if (practicalWarnings.length) availableKeys.push("warnings");
    if (hasAudit) availableKeys.push("audit");

    if (!availableKeys.length) {
      bar.classList.add("hidden");
      state.openDisclosure = null;
      return;
    }
    bar.classList.remove("hidden");

    if (state.openDisclosure && !availableKeys.includes(state.openDisclosure)) {
      state.openDisclosure = null;
    }

    // 1. Prerequisites pill & panel
    if (dedupedPrereqs.length) {
      prereqBtn.classList.remove("hidden");
      prereqBtn.classList.toggle("active", state.openDisclosure === "prereqs");
      prereqBtn.setAttribute("aria-expanded", String(state.openDisclosure === "prereqs"));
      prereqBtn.innerHTML =
        `<span>开始前准备</span>` +
        `<span class="disc-count">(${dedupedPrereqs.length})</span>` +
        `<span class="disc-chevron" aria-hidden="true">▾</span>`;

      prereqPanel.innerHTML = "";
      const head = document.createElement("div");
      head.className = "disclosure-panel-head";
      head.textContent = `已归并分段重复条件，共 ${dedupedPrereqs.length} 项`;
      const list = document.createElement("div");
      list.className = "prereq-list";
      dedupedPrereqs.forEach((p) => {
        const chip = document.createElement("span");
        chip.className = "prereq-chip";
        chip.textContent = p;
        list.appendChild(chip);
      });
      prereqPanel.append(head, list);
    } else {
      prereqBtn.classList.add("hidden");
      prereqPanel.innerHTML = "";
    }

    // 2. Practical warnings pill & panel
    if (practicalWarnings.length) {
      warnBtn.classList.remove("hidden");
      warnBtn.classList.toggle("active", state.openDisclosure === "warnings");
      warnBtn.setAttribute("aria-expanded", String(state.openDisclosure === "warnings"));
      warnBtn.innerHTML =
        `<span>避坑与提醒</span>` +
        `<span class="disc-count">(${practicalWarnings.length})</span>` +
        `<span class="disc-chevron" aria-hidden="true">▾</span>`;

      warnPanel.innerHTML = "";
      const head = document.createElement("div");
      head.className = "disclosure-panel-head";
      head.textContent = `实操注意事项（共 ${practicalWarnings.length} 条）`;
      const ul = document.createElement("ul");
      ul.className = "tip-list";
      practicalWarnings.forEach((w) => {
        const li = document.createElement("li");
        li.className = "tip-item";
        li.textContent = w;
        ul.appendChild(li);
      });
      warnPanel.append(head, ul);
    } else {
      warnBtn.classList.add("hidden");
      warnPanel.innerHTML = "";
    }

    // 3. Audit report + routed pipeline logs pill & panel
    if (hasAudit) {
      const remainingIssues = Array.isArray(audit.remaining_issues)
        ? audit.remaining_issues.filter(Boolean)
        : [];
      const pendingAuditCount = remainingIssues.length + pipelineLogs.length;

      auditBtn.classList.remove("hidden");
      auditBtn.classList.toggle("active", state.openDisclosure === "audit");
      auditBtn.setAttribute("aria-expanded", String(state.openDisclosure === "audit"));
      const scoreHtml =
        typeof audit.score === "number"
          ? `<span>质检报告</span><span class="disc-score-tag">· ${audit.score}分</span>`
          : `<span>质检与日志</span>`;
      const issueHtml =
        pendingAuditCount > 0
          ? `<span class="disc-issue-badge">${pendingAuditCount} 项疑点</span>`
          : "";
      auditBtn.innerHTML = `${scoreHtml}${issueHtml}<span class="disc-chevron" aria-hidden="true">▾</span>`;

      auditPanel.innerHTML = "";
      if (typeof audit.score === "number" || audit.coverage_note || audit.reviewer_model) {
        const head = document.createElement("div");
        head.className = "audit-head";
        const badge = document.createElement("span");
        badge.className = "audit-score-pill";
        badge.textContent =
          typeof audit.score === "number" ? `质检 ${audit.score}/100` : "自动质检";
        const stats = document.createElement("span");
        stats.className = "audit-stats";
        const revName = (audit.reviewer_model || "").split(":").pop() || "交叉审稿模型";
        stats.textContent = `审稿：${revName} · 补参数 ${audit.patched_count || 0} · 补漏 ${audit.added_count || 0} · 去重 ${audit.removed_count || 0}`;
        head.append(badge, stats);
        auditPanel.appendChild(head);
      }

      if (audit.coverage_note) {
        const note = document.createElement("p");
        note.className = "audit-note";
        note.textContent = audit.coverage_note;
        auditPanel.appendChild(note);
      }

      if (remainingIssues.length) {
        const sub = document.createElement("div");
        sub.className = "audit-subhead";
        sub.textContent = `未决疑点（${remainingIssues.length}）`;
        const ul = document.createElement("ul");
        ul.className = "audit-issues";
        remainingIssues.forEach((iss) => {
          const li = document.createElement("li");
          li.textContent = iss;
          ul.appendChild(li);
        });
        auditPanel.append(sub, ul);
      }

      if (pipelineLogs.length) {
        const sub = document.createElement("div");
        sub.className = "audit-subhead";
        sub.textContent = `分流出的系统与模型日志（${pipelineLogs.length}）`;
        const ul = document.createElement("ul");
        ul.className = "pipeline-log-list";
        pipelineLogs.forEach((log) => {
          const li = document.createElement("li");
          li.textContent = log;
          ul.appendChild(li);
        });
        auditPanel.append(sub, ul);
      }
    } else {
      auditBtn.classList.add("hidden");
      auditPanel.innerHTML = "";
    }

    const activeKey = state.openDisclosure;
    panelsWrap.classList.toggle("hidden", !activeKey);
    prereqPanel.classList.toggle("hidden", activeKey !== "prereqs");
    warnPanel.classList.toggle("hidden", activeKey !== "warnings");
    auditPanel.classList.toggle("hidden", activeKey !== "audit");
  }

  function toggleDisclosure(key) {
    state.openDisclosure = state.openDisclosure === key ? null : key;
    if (state.currentGuide) {
      renderDisclosureBar(state.currentGuide);
    }
  }

  function renderChapterBar(steps) {
    const host = $("gv-chapter-bar");
    host.innerHTML = "";
    const anchors = buildChapterAnchors(steps);
    if (!anchors.length) {
      host.classList.add("hidden");
      return;
    }

    host.classList.remove("hidden");
    const lbl = document.createElement("span");
    lbl.className = "chapter-bar-label";
    lbl.textContent = "阶段快跳";
    host.appendChild(lbl);

    anchors.forEach((a) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "chapter-pill";
      btn.title = `跳转到第 ${a.targetStepIndex} 步（${a.tsLabel}）`;
      btn.innerHTML =
        `<span class="chapter-pill-ts">${a.tsLabel}</span>` +
        `<span>${a.rangeLabel} · ${a.topic}</span>`;
      btn.addEventListener("click", () => {
        const el = document.getElementById(`step-card-${a.targetStepIndex}`);
        if (!el) return;
        el.scrollIntoView({ behavior: "smooth", block: "start" });
        el.classList.remove("flash-focus");
        void el.offsetWidth;
        el.classList.add("flash-focus");
        setTimeout(() => el.classList.remove("flash-focus"), 1100);
      });
      host.appendChild(btn);
    });
  }

  function renderGuideView() {
    const guide = state.currentGuide;
    if (!guide) {
      $("empty-state").classList.remove("hidden");
      $("guide-view").classList.add("hidden");
      return;
    }

    $("empty-state").classList.add("hidden");
    $("guide-view").classList.remove("hidden");

    const allSteps = guide.steps || [];
    const reviewCount = allSteps.filter((s) => s.needs_review && !s.verified).length;
    const verifiedCount = allSteps.filter((s) => s.verified).length;
    const profMeta = getProfileMeta(guide.profile_id);

    // 1. Compact property meta bar with 6px software color dot
    const meta = $("gv-meta");
    meta.innerHTML = "";

    const swItem = document.createElement("span");
    swItem.className = "meta-item meta-sw";
    const swDot = document.createElement("span");
    swDot.className = "profile-dot";
    swDot.style.background = profMeta.dotColor;
    const swTxt = document.createElement("span");
    swTxt.textContent = guide.software_name || profMeta.fullName;
    swItem.append(swDot, swTxt);
    meta.appendChild(swItem);

    const addMetaItem = (text, cls = "") => {
      const sep = document.createElement("span");
      sep.className = "meta-sep";
      sep.textContent = "·";
      const span = document.createElement("span");
      span.className = `meta-item ${cls}`.trim();
      span.textContent = text;
      meta.append(sep, span);
    };

    if (guide.uploader) addMetaItem(`UP ${guide.uploader}`);
    addMetaItem(formatDuration(guide.duration_sec));
    addMetaItem(`${allSteps.length} 步`);
    if (guide.subtitle_source && guide.subtitle_source !== "none") {
      addMetaItem(`字幕 ${guide.subtitle_source}`);
    }

    const progSep = document.createElement("span");
    progSep.className = "meta-sep";
    progSep.textContent = "·";
    const prog = document.createElement("span");
    prog.className = "meta-item meta-progress";
    prog.innerHTML = `已核对 <strong>${verifiedCount}/${allSteps.length}</strong>`;
    meta.append(progSep, prog);

    if (reviewCount > 0) {
      addMetaItem(`${reviewCount} 步待核对`, "meta-review-flag");
    }

    // 2. Title & actions
    $("gv-title").textContent = guide.title;

    const filterBtn = $("btn-filter-review");
    filterBtn.classList.toggle("active", state.onlyReview);
    filterBtn.textContent = reviewCount > 0 ? `只看待核对 (${reviewCount})` : "只看待核对 (0)";
    filterBtn.disabled = reviewCount === 0 && !state.onlyReview;

    const sourceBtn = $("btn-open-source");
    sourceBtn.disabled = !guide.source_url;

    // 3. Purified read-only summary (clamped to 3 lines by default)
    const cleanedSummary = cleanSummaryForDisplay(guide.summary);
    const summaryWrap = $("gv-summary-wrap");
    const summaryEl = $("gv-summary");
    const toggleBtn = $("btn-toggle-summary");
    if (cleanedSummary) {
      summaryWrap.classList.remove("hidden");
      summaryEl.textContent = cleanedSummary;
      summaryEl.classList.toggle("is-clamped", !state.summaryExpanded);
      const needsToggle = cleanedSummary.length > 110;
      toggleBtn.classList.toggle("hidden", !needsToggle);
      toggleBtn.textContent = state.summaryExpanded ? "收起摘要" : "展开摘要";
    } else {
      summaryWrap.classList.add("hidden");
      summaryEl.textContent = "";
      toggleBtn.classList.add("hidden");
    }

    // 4. Compact disclosure bar (default collapsed)
    renderDisclosureBar(guide);

    // 5. Chapter quick-jump bar + steps list
    renderStepsList(guide);
  }

  function renderStepsList(guide) {
    const host = $("gv-steps");
    host.innerHTML = "";

    const allSteps = guide.steps || [];
    const steps = state.onlyReview
      ? allSteps.filter((s) => s.needs_review && !s.verified)
      : allSteps;

    renderChapterBar(steps);

    state.lightboxFrames = allSteps
      .filter((s) => s.frame_file)
      .map((s) => ({
        url: window.wispApi.frameUrl(guide.id, s.frame_file),
        caption: `步骤 ${s.index} · ${s.title} [${s.timestamp_label}] (${s.frame_file})`,
      }));

    if (!steps.length) {
      const doneBox = document.createElement("div");
      doneBox.className = "empty-filter-notice";
      const txt = document.createElement("span");
      txt.textContent = "当前没有待核对的步骤，全部步骤已核对清晰。";
      const showAllBtn = document.createElement("button");
      showAllBtn.type = "button";
      showAllBtn.className = "ghost-btn sm";
      showAllBtn.textContent = "显示全部步骤";
      showAllBtn.addEventListener("click", () => {
        state.onlyReview = false;
        renderGuideView();
      });
      doneBox.append(txt, showAllBtn);
      host.appendChild(doneBox);
      return;
    }

    steps.forEach((step) => {
      const card = document.createElement("article");
      card.id = `step-card-${step.index}`;
      card.className =
        "step-card" +
        (step.verified ? " verified" : step.needs_review ? " needs-review" : "");

      const body = document.createElement("div");
      body.className = "step-body";

      if (state.editingStepIndex === step.index) {
        body.appendChild(buildStepEditor(guide.id, step));
      } else {
        const top = document.createElement("div");
        top.className = "step-top";
        const idxEl = document.createElement("span");
        idxEl.className = "step-index";
        idxEl.textContent = `STEP ${String(step.index).padStart(2, "0")}`;
        const titleEl = document.createElement("h2");
        titleEl.className = "step-title";
        titleEl.textContent = step.title;
        const tsEl = document.createElement("span");
        tsEl.className = "ts-chip";
        tsEl.textContent = step.timestamp_label || formatDuration(step.timestamp_sec);
        top.append(idxEl, titleEl, tsEl);

        if (step.verified) {
          const st = document.createElement("span");
          st.className = "step-status-badge is-verified";
          st.textContent = "已核对";
          top.appendChild(st);
        } else if (step.needs_review) {
          const st = document.createElement("span");
          st.className = "step-status-badge is-pending";
          st.textContent = "待核对";
          top.appendChild(st);
        }
        body.appendChild(top);

        if (step.goal) {
          const goalEl = document.createElement("p");
          goalEl.className = "step-goal";
          const strong = document.createElement("strong");
          strong.textContent = "目标：";
          goalEl.append(strong, document.createTextNode(step.goal));
          body.appendChild(goalEl);
        }

        if (Array.isArray(step.ui_path) && step.ui_path.length) {
          const pathRow = document.createElement("div");
          pathRow.className = "step-ui-path";
          step.ui_path.forEach((seg, idx) => {
            if (idx > 0) {
              const sep = document.createElement("span");
              sep.className = "ui-path-sep";
              sep.textContent = "›";
              pathRow.appendChild(sep);
            }
            const crumb = document.createElement("span");
            crumb.className = "ui-path-crumb";
            crumb.textContent = seg;
            pathRow.appendChild(crumb);
          });
          body.appendChild(pathRow);
        }

        const badges = document.createElement("div");
        badges.className = "step-badges";
        const actChip = document.createElement("span");
        actChip.className = "action-chip";
        actChip.textContent = ACTION_LABELS[step.action_type] || step.action_type;
        badges.appendChild(actChip);

        if (step.target) {
          const targetEl = document.createElement("span");
          targetEl.className = "keycap";
          targetEl.textContent = step.target;
          badges.appendChild(targetEl);
        }
        if (step.panel) {
          const panelEl = document.createElement("span");
          panelEl.className = "panel-chip";
          panelEl.textContent = `面板：${step.panel}`;
          badges.appendChild(panelEl);
        }
        body.appendChild(badges);

        const instr = document.createElement("p");
        instr.className = "step-instruction";
        instr.textContent = step.instruction;
        body.appendChild(instr);

        if ((step.params || []).length) {
          const table = document.createElement("table");
          table.className = "param-table";
          table.innerHTML = "<thead><tr><th>参数</th><th>数值</th><th>备注</th></tr></thead>";
          const tbody = document.createElement("tbody");
          step.params.forEach((p) => {
            const tr = document.createElement("tr");
            const td1 = document.createElement("td");
            td1.textContent = p.name;
            const td2 = document.createElement("td");
            td2.className = "param-val";
            td2.textContent = p.value;
            const td3 = document.createElement("td");
            td3.textContent = p.note || "";
            tr.append(td1, td2, td3);
            tbody.appendChild(tr);
          });
          table.appendChild(tbody);
          body.appendChild(table);
        }

        const principleText = String(step.principle || step.reason || "").trim();
        if (principleText) {
          const quote = document.createElement("blockquote");
          quote.className = "step-principle";
          const strong = document.createElement("strong");
          strong.textContent = "原理 / 作用：";
          quote.append(strong, document.createTextNode(principleText));
          body.appendChild(quote);
        }

        const expectedView = extractExpectedStateView(step.expected_state);
        if (expectedView) {
          const details = document.createElement("details");
          details.className = "step-expected";
          const summary = document.createElement("summary");
          const parts = [];
          if (expectedView.requiredItems.length) {
            parts.push(`必要条件 ${expectedView.requiredItems.length} 项`);
          }
          if (expectedView.adjustableItems.length) {
            parts.push(`可自由调节 ${expectedView.adjustableItems.length} 项`);
          }
          summary.innerHTML =
            `<span class="expected-chevron" aria-hidden="true">▸</span>` +
            `<span>核验规则 · ${parts.join(" / ")}</span>`;

          const expBody = document.createElement("div");
          expBody.className = "expected-body";
          if (expectedView.requiredItems.length) {
            const grp = document.createElement("div");
            grp.className = "expected-group";
            const tag = document.createElement("span");
            tag.className = "expected-tag required";
            tag.textContent = "必要条件";
            const vals = document.createElement("span");
            vals.className = "expected-items";
            vals.textContent = expectedView.requiredItems.join(" ； ");
            grp.append(tag, vals);
            expBody.appendChild(grp);
          }
          if (expectedView.adjustableItems.length) {
            const grp = document.createElement("div");
            grp.className = "expected-group";
            const tag = document.createElement("span");
            tag.className = "expected-tag adjustable";
            tag.textContent = "可自由调节";
            const vals = document.createElement("span");
            vals.className = "expected-items";
            vals.textContent = expectedView.adjustableItems.join(" · ");
            grp.append(tag, vals);
            expBody.appendChild(grp);
          }

          details.append(summary, expBody);
          body.appendChild(details);
        }

        if (step.needs_review && !step.verified) {
          const callout = document.createElement("div");
          callout.className = "review-callout";
          const lbl = document.createElement("span");
          lbl.className = "review-callout-label";
          lbl.textContent = "待核对：";
          callout.append(
            lbl,
            document.createTextNode(
              step.review_note || "请对照右侧原视频截图确认数值或操作细节"
            )
          );
          body.appendChild(callout);
        }

        const tools = document.createElement("div");
        tools.className = "step-tools";

        const verifyBtn = document.createElement("button");
        verifyBtn.type = "button";
        verifyBtn.className = "ghost-btn sm verify-btn" + (step.verified ? " is-verified" : "");
        verifyBtn.textContent = step.verified ? "已核对" : "标记已核对";
        verifyBtn.addEventListener("click", async () => {
          try {
            const updated = await window.wispApi.updateStep(guide.id, step.index, {
              verified: !step.verified,
            });
            state.currentGuide = updated;
            await refreshBookshelfOnly();
            renderGuideView();
          } catch (err) {
            showError(err.message);
          }
        });

        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "ghost-btn sm";
        editBtn.textContent = "编辑步骤";
        editBtn.addEventListener("click", () => {
          state.editingStepIndex = step.index;
          renderStepsList(guide);
        });

        const guideFromHereBtn = document.createElement("button");
        guideFromHereBtn.type = "button";
        guideFromHereBtn.className = "ghost-btn sm";
        guideFromHereBtn.textContent = "从此步跟练";
        guideFromHereBtn.title = "从当前步骤启动悬浮引导层";
        guideFromHereBtn.addEventListener("click", async () => {
          try {
            await window.wispApi.launchWisp(guide.id, step.index);
            showToast(`已从第 ${step.index} 步启动悬浮跟练`);
          } catch (err) {
            showError(err.message);
          }
        });

        tools.append(verifyBtn, editBtn, guideFromHereBtn);
        body.appendChild(tools);
      }

      const media = document.createElement("div");
      media.className = "step-media";
      if (step.frame_file) {
        const imgUrl = window.wispApi.frameUrl(guide.id, step.frame_file);
        const thumbBtn = document.createElement("button");
        thumbBtn.type = "button";
        thumbBtn.className = "frame-thumb-btn";
        thumbBtn.title = "点击放大核对原视频截图";

        const img = document.createElement("img");
        img.loading = "lazy";
        img.src = imgUrl;
        img.alt = `步骤 ${step.index} 截图`;
        thumbBtn.appendChild(img);

        thumbBtn.addEventListener("click", () => {
          const lbIdx = state.lightboxFrames.findIndex((f) => f.url === imgUrl);
          openLightbox(lbIdx >= 0 ? lbIdx : 0);
        });

        const cap = document.createElement("div");
        cap.className = "frame-caption";
        cap.innerHTML = `<span>${step.timestamp_label}</span><span>点击放大原图</span>`;
        media.append(thumbBtn, cap);
      }

      card.append(body, media);
      host.appendChild(card);
    });
  }

  function buildStepEditor(guideId, step) {
    const form = document.createElement("form");
    form.className = "edit-form";

    const paramsText = (step.params || [])
      .map((p) => `${p.name}=${p.value}${p.note ? ` | ${p.note}` : ""}`)
      .join("\n");

    form.innerHTML = `
      <div class="edit-grid">
        <div class="field">
          <label>步骤标题</label>
          <input name="title" type="text" value="" required />
        </div>
        <div class="field">
          <label>动作类型</label>
          <select name="action_type">
            <option value="hotkey">快捷键 (hotkey)</option>
            <option value="quick_search">快捷搜索 (quick_search)</option>
            <option value="ocr_text">界面 / 参数 (ocr_text)</option>
            <option value="icon">图标按钮 (icon)</option>
            <option value="hint">画面参考 (hint)</option>
          </select>
        </div>
        <div class="field">
          <label>按键 / 目标名称</label>
          <input name="target" type="text" value="" />
        </div>
        <div class="field">
          <label>所在面板</label>
          <input name="panel" type="text" value="" />
        </div>
      </div>
      <div class="field">
        <label>参考截图（如配图偏差，可切换同视频其他帧）</label>
        <select name="frame_file"></select>
      </div>
      <div class="field">
        <label>操作说明</label>
        <textarea name="instruction"></textarea>
      </div>
      <div class="field">
        <label>参数表（每行一条，格式：参数名=数值 | 备注）</label>
        <textarea name="params_raw"></textarea>
      </div>
      <div class="step-tools">
        <button type="submit" class="primary-btn edit-save-btn">保存并同步笔记</button>
        <button type="button" class="ghost-btn sm" data-cancel>取消</button>
        <button type="button" class="ghost-btn sm danger edit-delete-btn" data-delete-step>删除此步</button>
      </div>
    `;

    form.elements.title.value = step.title || "";
    form.elements.action_type.value = step.action_type || "hint";
    form.elements.target.value = step.target || "";
    form.elements.panel.value = step.panel || "";
    form.elements.instruction.value = step.instruction || "";
    form.elements.params_raw.value = paramsText;

    const frameSel = form.elements.frame_file;
    const frameOpts = state.currentFrames.length
      ? state.currentFrames
      : step.frame_file
        ? [step.frame_file]
        : [];
    const emptyOpt = document.createElement("option");
    emptyOpt.value = "";
    emptyOpt.textContent = "（无截图）";
    frameSel.appendChild(emptyOpt);
    frameOpts.forEach((fp) => {
      const opt = document.createElement("option");
      opt.value = fp;
      opt.textContent = fp.replace(/^frames\//, "");
      frameSel.appendChild(opt);
    });
    frameSel.value = step.frame_file || "";

    form.querySelector("[data-cancel]").addEventListener("click", () => {
      state.editingStepIndex = null;
      renderStepsList(state.currentGuide);
    });

    form.querySelector("[data-delete-step]").addEventListener("click", async () => {
      if (!window.confirm(`确定删除第 ${step.index} 步「${step.title}」吗？`)) return;
      try {
        const updated = await window.wispApi.deleteStep(guideId, step.index);
        state.editingStepIndex = null;
        state.currentGuide = updated;
        await refreshBookshelfOnly();
        renderGuideView();
        showToast("已删除该步骤并重新编号");
      } catch (err) {
        showError(err.message);
      }
    });

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      const parsedParams = form.elements.params_raw.value
        .split(/\r?\n/)
        .map((line) => line.trim())
        .filter(Boolean)
        .map((line) => {
          const [left, note = ""] = line.split("|").map((s) => s.trim());
          const eqIdx = left.indexOf("=");
          if (eqIdx === -1) return { name: left, value: "", note };
          return {
            name: left.slice(0, eqIdx).trim(),
            value: left.slice(eqIdx + 1).trim(),
            note,
          };
        });

      try {
        const updated = await window.wispApi.updateStep(guideId, step.index, {
          title: form.elements.title.value.trim(),
          action_type: form.elements.action_type.value,
          target: form.elements.target.value.trim(),
          panel: form.elements.panel.value.trim(),
          frame_file: form.elements.frame_file.value,
          instruction: form.elements.instruction.value.trim(),
          params: parsedParams,
          needs_review: false,
          verified: true,
        });
        state.editingStepIndex = null;
        state.currentGuide = updated;
        await refreshBookshelfOnly();
        renderGuideView();
        showToast("已保存修改，并同步更新 guide.json 与 guide.md");
      } catch (err) {
        showError(err.message);
      }
    });

    return form;
  }

  /* ============================================================
     Lightbox, Guide Loading & Import Flow
     ============================================================ */
  function openLightbox(index) {
    if (!state.lightboxFrames.length) return;
    state.lightboxIndex = (index + state.lightboxFrames.length) % state.lightboxFrames.length;
    const item = state.lightboxFrames[state.lightboxIndex];
    $("lb-img").src = item.url;
    $("lb-caption").textContent = `${state.lightboxIndex + 1}/${state.lightboxFrames.length} · ${item.caption}`;
    $("lightbox").classList.remove("hidden");
  }

  function closeLightbox() {
    $("lightbox").classList.add("hidden");
  }

  async function refreshBookshelfOnly() {
    const data = await window.wispApi.listGuides();
    state.guides = data.guides || [];
    renderProfileFilterPills();
    renderBookshelf();
  }

  async function openGuide(guideId) {
    try {
      hideError();
      state.editingStepIndex = null;
      state.onlyReview = false;
      state.summaryExpanded = false;
      state.openDisclosure = null;
      const [guide, frameData] = await Promise.all([
        window.wispApi.getGuide(guideId),
        window.wispApi.listGuideFrames(guideId).catch(() => ({ frames: [] })),
      ]);
      state.currentGuide = guide;
      state.currentFrames = frameData.frames || [];
      renderBookshelf();
      renderGuideView();
      $("content-scroll").scrollTop = 0;
    } catch (err) {
      showError(err.message);
    }
  }

  function setImportingUI(active, stage = "", pct = 0, msg = "") {
    $("btn-import").disabled = active;
    $("source-input").disabled = active;
    $("import-profile-select").disabled = active;
    const panel = $("progress-panel");
    if (!active) {
      panel.classList.add("hidden");
      return;
    }
    panel.classList.remove("hidden");
    $("progress-stage").textContent = STAGE_LABELS[stage] || stage || "处理中";
    $("progress-msg").textContent = msg;
    $("progress-pct").textContent = `${Math.max(0, Math.min(100, pct))}%`;
    $("progress-fill").style.width = `${Math.max(2, Math.min(100, pct))}%`;
  }

  async function startImportFlow() {
    const raw = $("source-input").value.trim();
    if (!raw) {
      showError("请先粘贴 B 站 / YouTube 链接、BV 号，或点击「本地文件」选择一个视频。");
      $("source-input").focus();
      return;
    }
    const selectedImportProfile = $("import-profile-select").value || "auto";
    state.importProfileId = selectedImportProfile;
    hideError();
    setImportingUI(true, "queued", 4, "正在启动备课任务...");

    try {
      const { job_id } = await window.wispApi.startImport({
        source: raw,
        profile_id: selectedImportProfile,
        use_cookies: $("chk-cookies").checked,
      });
      state.activeJobId = job_id;
      pollJob(job_id);
    } catch (err) {
      setImportingUI(false);
      showError(err.message);
    }
  }

  function pollJob(jobId) {
    clearInterval(state.pollTimer);
    state.pollTimer = setInterval(async () => {
      try {
        const job = await window.wispApi.getJobStatus(jobId);
        if (job.status === "running") {
          setImportingUI(true, job.stage, job.pct, job.message);
          return;
        }
        clearInterval(state.pollTimer);
        state.activeJobId = null;

        if (job.status === "done") {
          setImportingUI(false);
          $("source-input").value = "";
          if (job.profile_created) {
            const profData = await window.wispApi.listProfiles();
            state.profiles = profData.profiles || [];
            renderImportProfileSelect();
          }
          await refreshBookshelfOnly();
          if (job.guide_id) {
            await openGuide(job.guide_id);
          }
          showToast(job.message || "备课完成");
        } else {
          setImportingUI(false);
          showError(job.error || "备课失败，请检查链接或网络。");
        }
      } catch (err) {
        clearInterval(state.pollTimer);
        setImportingUI(false);
        showError(err.message);
      }
    }, 600);
  }

  /* ============================================================
     Gateway Status, Houdini Playground & Model Settings Modal
     ============================================================ */
  function normalizeBaseUrl(url) {
    return String(url || "").trim().replace(/\/+$/, "");
  }

  function storageBadgeMeta(hasKey, storageMode) {
    const mode = String(storageMode || "none").toLowerCase();
    if (!hasKey || mode === "none") {
      return { text: "尚未保存凭据", cls: "none" };
    }
    if (
      mode === "session_only" ||
      mode === "memory" ||
      mode === "session" ||
      mode === "ephemeral"
    ) {
      return { text: "仅当前会话内存保存", cls: "memory" };
    }
    return { text: "系统凭据库安全保存", cls: "secure" };
  }

  function renderStorageBadge(hasKey, storageMode) {
    const badge = $("ms-storage-badge");
    const meta = storageBadgeMeta(hasKey, storageMode);
    badge.className = `storage-badge ${meta.cls}`;
    badge.textContent = meta.text;
  }

  function renderGatewayStatus(health) {
    const el = $("gateway-status");
    const txt = el.querySelector(".status-text");
    const status = String(health.gateway_status || (health.magpie_online ? "ready" : "offline"));
    const count = Number(health.model_count || 0);
    const baseUrl = health.base_url || "";
    const msg = health.gateway_message || "";

    if (status === "ready") {
      el.className = "status-pill status-pill-btn online";
      txt.textContent = `已就绪（${count} 模型）`;
    } else if (status === "auth_required") {
      el.className = "status-pill status-pill-btn auth-required";
      txt.textContent = "需授权（点此填 Key）";
    } else {
      el.className = "status-pill status-pill-btn offline";
      txt.textContent = status === "error" ? "连接异常（点此设置）" : "服务离线";
    }
    el.title = [baseUrl ? `地址：${baseUrl}` : "", msg || "点击打开模型连接设置"]
      .filter(Boolean)
      .join("\n");
  }

  function renderHoudiniCard(info) {
    const data = info || { status: "idle", message: "未启动" };
    state.houdini = data;

    const card = $("houdini-card");
    const dot = $("houdini-status-dot");
    const txt = $("houdini-status-text");
    const btn = $("btn-houdini-playground");
    const btnLabel = btn.querySelector("span");
    const box = $("houdini-unbridged-box");
    const unbridgedMsg = $("houdini-unbridged-msg");
    const snippetWrap = $("houdini-snippet-wrap");
    const snippetEl = $("houdini-shell-snippet");

    const status = String(data.status || "idle");
    card.className = `sidebar-block houdini-card state-${status}`;
    dot.className = `houdini-dot ${status}`;

    if (status === "connected") {
      const rawVer = String(data.bridge_version || "").trim();
      const verSuffix = rawVer ? `（${rawVer.startsWith("v") ? rawVer : `v${rawVer}`}）` : "";
      txt.textContent = `Houdini 只读桥已就绪${verSuffix}`;
      btn.disabled = false;
      btnLabel.textContent = "只读桥已就绪";
      state.houdiniDetailExpanded = false;
      box.classList.add("hidden");
    } else if (status === "starting") {
      txt.textContent = data.message || "正在启动并连接只读桥...";
      btn.disabled = true;
      btnLabel.textContent = "正在启动练习场...";
      box.classList.add("hidden");
    } else if (status === "existing_unbridged") {
      txt.textContent = "检测到已有 Houdini 窗口（未接桥）";
      btn.disabled = false;
      btnLabel.textContent = state.houdiniDetailExpanded ? "收起接入说明" : "查看接入说明";
      unbridgedMsg.textContent =
        data.message ||
        "为保护已有工程，Wisp 不会强行接管当前窗口。可关闭旧窗口后重开练习场，或在 Houdini Python Shell 中粘贴下方代码手动连接：";
      const snippet = String(data.shell_snippet || "").trim();
      if (snippet) {
        snippetEl.textContent = snippet;
        snippetWrap.classList.remove("hidden");
      } else {
        snippetEl.textContent = "";
        snippetWrap.classList.add("hidden");
      }
      box.classList.toggle("hidden", !state.houdiniDetailExpanded);
    } else if (status === "not_installed") {
      txt.textContent = "未检测到本机 Houdini";
      btn.disabled = true;
      btnLabel.textContent = "未安装 Houdini";
      state.houdiniDetailExpanded = false;
      box.classList.add("hidden");
    } else {
      txt.textContent = data.message || "一键打开空白 Houdini 并挂载只读桥";
      btn.disabled = false;
      btnLabel.textContent = "启动 Houdini 练习场";
      state.houdiniDetailExpanded = false;
      box.classList.add("hidden");
    }
  }

  function stopHoudiniPolling() {
    if (state.houdiniPollTimer) {
      clearInterval(state.houdiniPollTimer);
      state.houdiniPollTimer = null;
    }
    state.houdiniPollCount = 0;
  }

  function startHoudiniPolling() {
    stopHoudiniPolling();
    state.houdiniPollCount = 0;
    state.houdiniPollTimer = setInterval(async () => {
      state.houdiniPollCount += 1;
      try {
        const info = await window.wispApi.getHoudiniStatus();
        renderHoudiniCard(info);
        if (info.status !== "starting") {
          stopHoudiniPolling();
          if (info.status === "connected") {
            showToast("Houdini 只读桥已就绪");
          } else if (info.status === "existing_unbridged") {
            state.houdiniDetailExpanded = true;
            renderHoudiniCard(info);
          }
          return;
        }
        if (state.houdiniPollCount >= 40) {
          stopHoudiniPolling();
          renderHoudiniCard({
            ...info,
            status: "idle",
            message: "等待只读桥连接超时，如 Houdini 仍在加载可稍后刷新重试",
          });
          showToast("Houdini 启动耗时较长，可稍后再点检测或启动");
        }
      } catch {
        if (state.houdiniPollCount >= 5) {
          stopHoudiniPolling();
        }
      }
    }, 2000);
  }

  async function refreshHoudiniStatus() {
    try {
      const info = await window.wispApi.getHoudiniStatus();
      renderHoudiniCard(info);
      if (info.status === "starting") {
        startHoudiniPolling();
      } else {
        stopHoudiniPolling();
      }
    } catch {
      renderHoudiniCard({ status: "idle", message: "暂无法检测 Houdini 状态" });
    }
  }

  async function handleHoudiniLaunchClick() {
    const current = state.houdini || { status: "idle" };
    if (current.status === "starting") return;
    if (current.status === "connected") {
      showToast("Houdini 只读桥已就绪，无需重复启动");
      return;
    }
    if (current.status === "existing_unbridged") {
      state.houdiniDetailExpanded = !state.houdiniDetailExpanded;
      renderHoudiniCard(current);
      return;
    }
    if (current.status === "not_installed") {
      showToast("未检测到本机 Houdini 安装");
      return;
    }

    renderHoudiniCard({
      ...current,
      status: "starting",
      message: "正在启动并连接只读桥...",
    });

    try {
      const res = await window.wispApi.launchHoudiniPlayground();
      if (res.status === "connected") {
        stopHoudiniPolling();
        await refreshHoudiniStatus();
        showToast(res.message || "Houdini 只读桥已就绪");
      } else if (res.status === "existing_unbridged") {
        stopHoudiniPolling();
        state.houdiniDetailExpanded = true;
        await refreshHoudiniStatus();
        showToast(res.message || "检测到已有 Houdini 窗口，已保留原工程");
      } else if (res.status === "not_installed") {
        stopHoudiniPolling();
        await refreshHoudiniStatus();
        showToast(res.message || "未检测到本机 Houdini");
      } else if (res.launched || res.status === "starting") {
        renderHoudiniCard({
          ...(state.houdini || {}),
          status: "starting",
          message: res.message || "正在启动并连接只读桥...",
        });
        startHoudiniPolling();
      } else {
        stopHoudiniPolling();
        await refreshHoudiniStatus();
        showError(res.message || "启动 Houdini 练习场失败");
      }
    } catch (err) {
      stopHoudiniPolling();
      await refreshHoudiniStatus();
      showError(err.message);
    }
  }

  async function copyTextToClipboard(text) {
    if (!text) return false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch {
      // Fallback below for restricted WebView contexts
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.focus();
      ta.select();
      const ok = document.execCommand("copy");
      document.body.removeChild(ta);
      return ok;
    } catch {
      return false;
    }
  }

  function populateModelPickers(models) {
    const list = Array.isArray(models) ? models.filter(Boolean) : [];
    state.availableModels = list;

    const datalist = $("ms-models-datalist");
    datalist.innerHTML = "";
    list.forEach((m) => {
      const opt = document.createElement("option");
      opt.value = m;
      datalist.appendChild(opt);
    });

    const pairs = [
      ["ms-planner-model", "ms-planner-select"],
      ["ms-reviewer-model", "ms-reviewer-select"],
      ["ms-advisor-model", "ms-advisor-select"],
    ];
    pairs.forEach(([inputId, selectId]) => {
      const inputEl = $(inputId);
      const selEl = $(selectId);
      selEl.innerHTML = "";
      if (!list.length) {
        selEl.classList.add("hidden");
        return;
      }
      const placeholder = document.createElement("option");
      placeholder.value = "";
      placeholder.textContent = `从列表选择 (${list.length})`;
      selEl.appendChild(placeholder);
      list.forEach((m) => {
        const opt = document.createElement("option");
        opt.value = m;
        opt.textContent = m;
        selEl.appendChild(opt);
      });
      selEl.value = list.includes(inputEl.value.trim()) ? inputEl.value.trim() : "";
      selEl.classList.remove("hidden");
    });
  }

  function renderTestResult(result) {
    const box = $("ms-test-result");
    const badge = $("ms-test-badge");
    const msg = $("ms-test-msg");
    if (!result) {
      box.classList.add("hidden");
      return;
    }
    const status = String(result.status || (result.ok ? "ready" : "error"));
    box.className = `test-result ${status}`;
    box.classList.remove("hidden");

    if (status === "ready") {
      const count = Number(result.model_count || (result.models || []).length || 0);
      badge.textContent = "已就绪";
      msg.textContent = result.message || `连接成功，拉取到 ${count} 个可用模型`;
    } else if (status === "auth_required") {
      badge.textContent = result.http_status ? `需授权 (${result.http_status})` : "需授权";
      msg.textContent = result.message || "该服务需要 API Key，请在上方填写后重试";
    } else if (status === "offline") {
      badge.textContent = "服务离线";
      msg.textContent = result.message || "无法连接到该地址，请确认模型服务已启动";
    } else {
      badge.textContent = "连接失败";
      msg.textContent = result.message || "连接测试未通过，请检查地址与网络";
    }
  }

  function updateKeyHintForCurrentUrl() {
    const saved = state.modelSettings || {};
    const savedUrl = normalizeBaseUrl(saved.base_url);
    const currentUrl = normalizeBaseUrl($("ms-base-url").value);
    const hint = $("ms-key-hint");

    if (savedUrl && currentUrl !== savedUrl) {
      $("ms-api-key").value = "";
      hint.textContent = "切换了服务地址，不会带出原地址凭据，如需授权请重新输入";
      hint.classList.add("is-warning");
      renderStorageBadge(false, "none");
      renderTestResult(null);
    } else {
      hint.classList.remove("is-warning");
      renderStorageBadge(Boolean(saved.has_key), saved.storage_mode || "none");
      hint.textContent = saved.has_key
        ? "当前地址已保存凭据；留空将保持不变，输入新值可覆盖。"
        : "凭据与服务地址绑定，仅存于本机安全存储区。";
    }
  }

  async function openModelSettingsModal() {
    $("ms-api-key").value = "";
    renderTestResult(null);
    populateModelPickers([]);
    $("model-settings-modal").classList.remove("hidden");

    try {
      const settings = await window.wispApi.getModelSettings();
      state.modelSettings = settings;
      $("ms-base-url").value = settings.base_url || "";
      $("ms-planner-model").value = settings.planner_model || "";
      $("ms-reviewer-model").value = settings.reviewer_model || "";
      $("ms-advisor-model").value = settings.advisor_model || "";
      $("ms-strict-lock").checked = settings.strict_channel_lock !== false;
      $("ms-api-key").value = "";
      updateKeyHintForCurrentUrl();
    } catch (err) {
      showError("加载模型设置失败：" + err.message);
    }
  }

  function closeModelSettingsModal() {
    $("ms-api-key").value = "";
    $("model-settings-modal").classList.add("hidden");
  }

  async function handleTestModelConnection() {
    const btn = $("btn-ms-test");
    const baseUrl = $("ms-base-url").value.trim();
    const apiKey = $("ms-api-key").value.trim();
    const plannerModel = $("ms-planner-model").value.trim();
    if (!baseUrl) {
      renderTestResult({ status: "error", message: "请先输入模型服务地址（Base URL）" });
      $("ms-base-url").focus();
      return;
    }

    btn.disabled = true;
    btn.textContent = "正在测试连接...";
    try {
      const payload = { base_url: baseUrl };
      if (apiKey) payload.api_key = apiKey;
      if (plannerModel) payload.model = plannerModel;
      const res = await window.wispApi.testModelConnection(payload);
      renderTestResult(res);
      if (Array.isArray(res.models) && res.models.length) {
        populateModelPickers(res.models);
      }
    } catch (err) {
      renderTestResult({ status: "error", message: err.message });
    } finally {
      btn.disabled = false;
      btn.textContent = "测试连接并拉取模型";
    }
  }

  async function handleClearModelKey() {
    const baseUrl = $("ms-base-url").value.trim();
    const btn = $("btn-ms-clear-key");
    btn.disabled = true;
    try {
      const res = await window.wispApi.clearModelKey(baseUrl);
      $("ms-api-key").value = "";
      if (
        state.modelSettings &&
        normalizeBaseUrl(state.modelSettings.base_url) === normalizeBaseUrl(baseUrl)
      ) {
        state.modelSettings = {
          ...state.modelSettings,
          ...(res && typeof res === "object" ? res : {}),
          has_key: false,
          storage_mode: "none",
        };
      }
      renderStorageBadge(false, "none");
      $("ms-key-hint").textContent = "已清除该服务地址的本地凭据。";
      $("ms-key-hint").classList.remove("is-warning");
      showToast("已清除当前地址凭据");
      checkGateway();
    } catch (err) {
      showError("清除凭据失败：" + err.message);
    } finally {
      btn.disabled = false;
    }
  }

  async function handleSaveModelSettings(e) {
    e.preventDefault();
    const baseUrl = $("ms-base-url").value.trim();
    if (!baseUrl) {
      renderTestResult({ status: "error", message: "请输入有效的 Base URL" });
      $("ms-base-url").focus();
      return;
    }
    const saveBtn = $("btn-ms-save");
    saveBtn.disabled = true;
    saveBtn.textContent = "保存中...";

    const payload = {
      base_url: baseUrl,
      planner_model: $("ms-planner-model").value.trim(),
      reviewer_model: $("ms-reviewer-model").value.trim(),
      advisor_model: $("ms-advisor-model").value.trim(),
      strict_channel_lock: $("ms-strict-lock").checked,
    };
    if (state.modelSettings && state.modelSettings.auto_profile_model) {
      payload.auto_profile_model = state.modelSettings.auto_profile_model;
    }
    const rawKey = $("ms-api-key").value.trim();
    if (rawKey) {
      payload.api_key = rawKey;
    }

    try {
      const saved = await window.wispApi.saveModelSettings(payload);
      state.modelSettings = saved;
      $("ms-api-key").value = "";
      closeModelSettingsModal();
      showToast("模型连接设置已保存");
      await checkGateway();
    } catch (err) {
      renderTestResult({ status: "error", message: err.message });
    } finally {
      saveBtn.disabled = false;
      saveBtn.textContent = "保存设置";
    }
  }

  async function checkGateway() {
    const el = $("gateway-status");
    const txt = el.querySelector(".status-text");
    try {
      const h = await window.wispApi.getHealth();
      renderGatewayStatus(h);
      if (h.houdini) {
        renderHoudiniCard(h.houdini);
        if (h.houdini.status === "starting") {
          startHoudiniPolling();
        } else {
          stopHoudiniPolling();
        }
      } else {
        await refreshHoudiniStatus();
      }
    } catch {
      el.className = "status-pill status-pill-btn offline";
      txt.textContent = "本地服务连接异常";
      await refreshHoudiniStatus();
    }
  }

  /* ============================================================
     Event Bindings & Init
     ============================================================ */
  function bindEvents() {
    $("btn-import").addEventListener("click", startImportFlow);
    $("source-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") startImportFlow();
    });
    $("import-profile-select").addEventListener("change", (e) => {
      state.importProfileId = e.target.value || "auto";
    });
    $("btn-close-error").addEventListener("click", hideError);

    $("btn-pick-file").addEventListener("click", async () => {
      const picked = await window.wispApi.pickLocalVideo();
      if (picked) {
        $("source-input").value = picked;
        $("source-input").focus();
      } else {
        showToast("也可以直接把本地视频路径粘贴进输入框");
      }
    });

    $("btn-open-root").addEventListener("click", () => {
      window.wispApi.openGuideFolder("").catch((e) => showError(e.message));
    });

    $("btn-open-folder").addEventListener("click", () => {
      if (!state.currentGuide) return;
      window.wispApi.openGuideFolder(state.currentGuide.id).catch((e) => showError(e.message));
    });

    $("btn-open-source").addEventListener("click", () => {
      if (!state.currentGuide || !state.currentGuide.source_url) return;
      window.wispApi.openExternalUrl(state.currentGuide.source_url).catch((e) => showError(e.message));
    });

    $("btn-start-wisp").addEventListener("click", async () => {
      if (!state.currentGuide) return;
      try {
        await window.wispApi.launchWisp(state.currentGuide.id, 1);
        showToast("悬浮跟练已启动：Alt+←/→ 切步，Alt+R 照亮目标，按住 Alt+S 聚光灯");
      } catch (err) {
        showError(err.message);
      }
    });

    $("btn-review-guide").addEventListener("click", async () => {
      if (!state.currentGuide || state.activeJobId) return;
      hideError();
      setImportingUI(true, "reviewing", 10, "正在启动交叉复检与高清补拍...");
      try {
        const { job_id } = await window.wispApi.reviewGuide(state.currentGuide.id);
        state.activeJobId = job_id;
        pollJob(job_id);
      } catch (err) {
        setImportingUI(false);
        showError(err.message);
      }
    });

    $("btn-filter-review").addEventListener("click", () => {
      state.onlyReview = !state.onlyReview;
      renderGuideView();
    });

    $("btn-toggle-summary").addEventListener("click", () => {
      state.summaryExpanded = !state.summaryExpanded;
      renderGuideView();
    });

    $("btn-disc-prereqs").addEventListener("click", () => toggleDisclosure("prereqs"));
    $("btn-disc-warnings").addEventListener("click", () => toggleDisclosure("warnings"));
    $("btn-disc-audit").addEventListener("click", () => toggleDisclosure("audit"));

    $("btn-delete-guide").addEventListener("click", async () => {
      if (!state.currentGuide) return;
      const title = state.currentGuide.title;
      if (!window.confirm(`确定删除攻略「${title}」及其截图文件夹吗？`)) return;
      try {
        await window.wispApi.deleteGuide(state.currentGuide.id);
        state.currentGuide = null;
        await refreshBookshelfOnly();
        if (state.guides.length) {
          await openGuide(state.guides[0].id);
        } else {
          renderGuideView();
        }
        showToast("已删除攻略");
      } catch (err) {
        showError(err.message);
      }
    });

    $("gateway-status").addEventListener("click", openModelSettingsModal);
    $("btn-ms-close").addEventListener("click", closeModelSettingsModal);
    $("btn-ms-cancel").addEventListener("click", closeModelSettingsModal);
    $("model-settings-modal").addEventListener("click", (e) => {
      if (e.target === $("model-settings-modal")) {
        closeModelSettingsModal();
      }
    });
    $("ms-base-url").addEventListener("input", updateKeyHintForCurrentUrl);
    $("btn-ms-test").addEventListener("click", handleTestModelConnection);
    $("btn-ms-clear-key").addEventListener("click", handleClearModelKey);
    $("ms-form").addEventListener("submit", handleSaveModelSettings);

    [
      ["ms-planner-model", "ms-planner-select"],
      ["ms-reviewer-model", "ms-reviewer-select"],
      ["ms-advisor-model", "ms-advisor-select"],
    ].forEach(([inputId, selectId]) => {
      $(selectId).addEventListener("change", (e) => {
        if (e.target.value) {
          $(inputId).value = e.target.value;
        }
      });
    });

    $("btn-houdini-playground").addEventListener("click", handleHoudiniLaunchClick);
    $("houdini-status-text").addEventListener("click", () => {
      if (state.houdini && state.houdini.status === "existing_unbridged") {
        state.houdiniDetailExpanded = !state.houdiniDetailExpanded;
        renderHoudiniCard(state.houdini);
      }
    });
    $("btn-copy-houdini-snippet").addEventListener("click", async () => {
      const snippet = ($("houdini-shell-snippet").textContent || "").trim();
      const ok = await copyTextToClipboard(snippet);
      if (ok) {
        showToast("已复制手动连接代码，请粘贴到 Houdini Python Shell 执行");
      } else {
        showError("自动复制失败，请手动选中代码框内的内容复制");
      }
    });

    $("lb-prev").addEventListener("click", () => openLightbox(state.lightboxIndex - 1));
    $("lb-next").addEventListener("click", () => openLightbox(state.lightboxIndex + 1));
    $("lb-close").addEventListener("click", closeLightbox);
    $("lightbox").addEventListener("click", (e) => {
      if (e.target === $("lightbox") || e.target === document.querySelector(".lightbox-stage")) {
        closeLightbox();
      }
    });

    document.addEventListener("keydown", (e) => {
      if (!$("model-settings-modal").classList.contains("hidden")) {
        if (e.key === "Escape") closeModelSettingsModal();
        return;
      }
      if ($("lightbox").classList.contains("hidden")) return;
      if (e.key === "Escape") closeLightbox();
      if (e.key === "ArrowLeft") openLightbox(state.lightboxIndex - 1);
      if (e.key === "ArrowRight") openLightbox(state.lightboxIndex + 1);
    });
  }

  async function init() {
    bindEvents();
    try {
      const [profData, guideData] = await Promise.all([
        window.wispApi.listProfiles(),
        window.wispApi.listGuides(),
      ]);
      state.profiles = profData.profiles || [];
      state.bookshelfFilterProfileId = "all";
      state.importProfileId = "auto";
      renderImportProfileSelect();

      state.guides = guideData.guides || [];
      renderProfileFilterPills();
      renderBookshelf();
      if (state.guides.length) {
        await openGuide(state.guides[0].id);
      } else {
        renderGuideView();
      }
    } catch (err) {
      showError("初始化失败：" + err.message);
    }
    checkGateway();
  }

  window.addEventListener("DOMContentLoaded", init);
})();
