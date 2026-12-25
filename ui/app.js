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
    routing: "自动识别领域与卡带",
    subtitles: "读取画面硬字幕",
    keyframes: "智能抽取关键帧",
    ocr: "本地抄录参数面板",
    planning: "大肥鱼看图拆步骤",
    reviewing: "二号质检官交叉审稿",
    saving: "生成图文笔记",
    done: "全部完成",
    error: "出现异常",
  };

  const state = {
    profiles: [],
    selectedProfileId: "auto",
    guides: [],
    currentGuide: null,
    currentFrames: [],
    onlyReview: false,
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
    const m = Math.floor(total / 60);
    const s = total % 60;
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }

  function applyProfileAccent(profileId) {
    if (profileId === "auto") {
      document.documentElement.style.setProperty("--accent", "#4FD1C5");
      return;
    }
    const prof = state.profiles.find((p) => p.id === profileId);
    const accent = (prof && prof.accent) || "#4FD1C5";
    document.documentElement.style.setProperty("--accent", accent);
  }

  function renderProfiles() {
    const host = $("profile-pills");
    host.innerHTML = "";

    const autoBtn = document.createElement("button");
    autoBtn.type = "button";
    autoBtn.className = "profile-pill" + (state.selectedProfileId === "auto" ? " active" : "");
    autoBtn.textContent = "✨ 自动识别";
    autoBtn.title = "自动判断视频软件/领域，遇到新领域自动生成专属卡带";
    autoBtn.addEventListener("click", () => {
      state.selectedProfileId = "auto";
      applyProfileAccent("auto");
      renderProfiles();
    });
    host.appendChild(autoBtn);

    state.profiles.forEach((p) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "profile-pill" + (p.id === state.selectedProfileId ? " active" : "");
      const shortName =
        p.id === "ae"
          ? "AE"
          : p.id === "blender"
            ? "Blender"
            : p.id === "houdini"
              ? "Houdini"
              : p.name;
      btn.textContent = shortName;
      btn.title = `${p.name} ${p.version || ""}${p.auto_generated ? " · 自动生成" : ""}`.trim();
      btn.addEventListener("click", () => {
        state.selectedProfileId = p.id;
        applyProfileAccent(p.id);
        renderProfiles();
      });
      host.appendChild(btn);
    });
  }

  function renderBookshelf() {
    const host = $("guide-list");
    $("guide-count").textContent = String(state.guides.length);
    host.innerHTML = "";

    if (!state.guides.length) {
      const p = document.createElement("div");
      p.className = "guide-empty-hint";
      p.textContent = "书架还是空的，贴一条 B 站链接开始第一篇备课吧。";
      host.appendChild(p);
      return;
    }

    state.guides.forEach((g) => {
      const btn = document.createElement("button");
      btn.type = "button";
      const isActive = state.currentGuide && state.currentGuide.id === g.id;
      btn.className = "guide-item" + (isActive ? " active" : "");

      const title = document.createElement("div");
      title.className = "guide-item-title";
      title.textContent = g.title;

      const meta = document.createElement("div");
      meta.className = "guide-item-meta";
      const tag = document.createElement("span");
      tag.className = "mini-tag";
      tag.textContent = g.profile_id;
      const stepsSpan = document.createElement("span");
      stepsSpan.textContent = `${g.step_count} 步 · ${formatDuration(g.duration_sec)}`;
      meta.append(tag, stepsSpan);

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

  function renderGuideView() {
    const guide = state.currentGuide;
    if (!guide) {
      $("empty-state").classList.remove("hidden");
      $("guide-view").classList.add("hidden");
      return;
    }

    $("empty-state").classList.add("hidden");
    $("guide-view").classList.remove("hidden");

    $("gv-title").textContent = guide.title;
    $("gv-summary").textContent = guide.summary || "";
    $("gv-summary").classList.toggle("hidden", !guide.summary);

    const reviewCount = (guide.steps || []).filter((s) => s.needs_review && !s.verified).length;
    const verifiedCount = (guide.steps || []).filter((s) => s.verified).length;

    const filterBtn = $("btn-filter-review");
    filterBtn.classList.toggle("active", state.onlyReview);
    filterBtn.textContent = reviewCount > 0 ? `只看待核对 (${reviewCount})` : "全部清晰";

    const meta = $("gv-meta");
    meta.innerHTML = "";
    const metaItems = [
      `软件：${guide.software_name}`,
      `UP 主：${guide.uploader || "未知"}`,
      `时长：${formatDuration(guide.duration_sec)}`,
      `字幕：${guide.subtitle_source || "无"}`,
      `进度：已核对 ${verifiedCount}/${(guide.steps || []).length}`,
    ];
    metaItems.forEach((t) => {
      const span = document.createElement("span");
      span.textContent = t;
      meta.appendChild(span);
    });

    const auditHost = $("gv-audit");
    const audit = guide.audit || {};
    if (audit && (typeof audit.score === "number" || audit.coverage_note)) {
      auditHost.classList.remove("hidden");
      auditHost.innerHTML = "";
      const head = document.createElement("div");
      head.className = "audit-head";
      const badge = document.createElement("span");
      badge.className = "audit-score-pill";
      badge.textContent =
        typeof audit.score === "number" ? `质检健康分 ${audit.score}/100` : "自动质检";
      const stats = document.createElement("span");
      stats.className = "audit-stats";
      const revName = (audit.reviewer_model || "").split(":").pop() || "二号模型";
      stats.textContent = `审稿：${revName} · 补参数 ${audit.patched_count || 0} · 补漏 ${audit.added_count || 0} · 去重 ${audit.removed_count || 0}`;
      head.append(badge, stats);
      auditHost.appendChild(head);

      if (audit.coverage_note) {
        const note = document.createElement("p");
        note.className = "audit-note";
        note.textContent = audit.coverage_note;
        auditHost.appendChild(note);
      }
      if ((audit.remaining_issues || []).length) {
        const ul = document.createElement("ul");
        ul.className = "audit-issues";
        audit.remaining_issues.forEach((iss) => {
          const li = document.createElement("li");
          li.textContent = iss;
          ul.appendChild(li);
        });
        auditHost.appendChild(ul);
      }
    } else {
      auditHost.classList.add("hidden");
    }

    const warnHost = $("gv-warnings");
    warnHost.innerHTML = "";
    (guide.warnings || []).forEach((w) => {
      const box = document.createElement("div");
      box.className = "notice-box";
      box.textContent = w;
      warnHost.appendChild(box);
    });

    const preHost = $("gv-prereqs");
    preHost.innerHTML = "";
    if ((guide.prerequisites || []).length) {
      preHost.classList.remove("hidden");
      const label = document.createElement("span");
      label.textContent = "开始前准备：";
      preHost.appendChild(label);
      guide.prerequisites.forEach((p) => {
        const chip = document.createElement("span");
        chip.className = "prereq-chip";
        chip.textContent = p;
        preHost.appendChild(chip);
      });
    } else {
      preHost.classList.add("hidden");
    }

    renderStepsList(guide);
  }

  function renderStepsList(guide) {
    const host = $("gv-steps");
    host.innerHTML = "";

    const allSteps = guide.steps || [];
    const steps = state.onlyReview
      ? allSteps.filter((s) => s.needs_review && !s.verified)
      : allSteps;

    state.lightboxFrames = allSteps
      .filter((s) => s.frame_file)
      .map((s) => ({
        url: window.wispApi.frameUrl(guide.id, s.frame_file),
        caption: `步骤 ${s.index} · ${s.title} [${s.timestamp_label}] (${s.frame_file})`,
      }));

    if (!steps.length) {
      const doneBox = document.createElement("div");
      doneBox.className = "notice-box";
      doneBox.textContent = "当前没有待核对的步骤，可以取消“只看待核对”查看完整笔记。";
      host.appendChild(doneBox);
      return;
    }

    steps.forEach((step) => {
      const card = document.createElement("article");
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

        const instr = document.createElement("p");
        instr.className = "step-instruction";
        instr.textContent = step.instruction;

        body.append(top, badges, instr);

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

        if (step.reason) {
          const reason = document.createElement("p");
          reason.className = "step-reason";
          reason.textContent = `作用：${step.reason}`;
          body.appendChild(reason);
        }

        if (step.needs_review && !step.verified) {
          const callout = document.createElement("div");
          callout.className = "review-callout";
          callout.textContent = `待核对：${step.review_note || "请对照右侧原视频截图确认数值或操作细节"}`;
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
        editBtn.textContent = "微调此步";
        editBtn.addEventListener("click", () => {
          state.editingStepIndex = step.index;
          renderStepsList(guide);
        });

        const guideFromHereBtn = document.createElement("button");
        guideFromHereBtn.type = "button";
        guideFromHereBtn.className = "ghost-btn sm";
        guideFromHereBtn.textContent = "✨ 从这步带路";
        guideFromHereBtn.title = "直接从这一步召唤透明小光灵悬浮引导";
        guideFromHereBtn.addEventListener("click", async () => {
          try {
            await window.wispApi.launchWisp(guide.id, step.index);
            showToast(`小光灵已从第 ${step.index} 步起飞！`);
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
        <label>参考截图（如模型配错了图，可切换同视频其他帧）</label>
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
        <button type="submit" class="primary-btn" style="height:30px;padding:0 14px;font-size:12.5px;">保存并同步笔记</button>
        <button type="button" class="ghost-btn sm" data-cancel>取消</button>
        <button type="button" class="ghost-btn sm danger" data-delete-step style="margin-left:auto;">删除此步</button>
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
    renderBookshelf();
  }

  async function openGuide(guideId) {
    try {
      hideError();
      state.editingStepIndex = null;
      state.onlyReview = false;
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
    hideError();
    setImportingUI(true, "queued", 4, "正在启动备课任务...");

    try {
      const { job_id } = await window.wispApi.startImport({
        source: raw,
        profile_id: state.selectedProfileId,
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
            renderProfiles();
          }
          await refreshBookshelfOnly();
          if (job.guide_id) {
            await openGuide(job.guide_id);
          }
          showToast(job.message || "备课完成！");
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
      txt.textContent = data.message || "一键打开空白 Houdini 并挂只读桥";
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
            showToast("Houdini 只读桥已就绪！");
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
      if (state.modelSettings && normalizeBaseUrl(state.modelSettings.base_url) === normalizeBaseUrl(baseUrl)) {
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

  function bindEvents() {
    $("btn-import").addEventListener("click", startImportFlow);
    $("source-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") startImportFlow();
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
        showToast("✨ 小光灵已起飞！可按 Alt+←/→ 切步、Alt+R 照亮、按住 Alt+S 聚光灯");
      } catch (err) {
        showError(err.message);
      }
    });

    $("btn-review-guide").addEventListener("click", async () => {
      if (!state.currentGuide || state.activeJobId) return;
      hideError();
      setImportingUI(true, "reviewing", 10, "正在召唤二号质检官交叉复检并精准补拍...");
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
      state.selectedProfileId = "auto";
      applyProfileAccent("auto");
      renderProfiles();

      state.guides = guideData.guides || [];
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
