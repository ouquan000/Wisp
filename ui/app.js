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
      showError("请先粘贴 B 站链接、BV 号，或点击「本地文件」选择一个视频。");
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

  async function checkGateway() {
    const el = $("gateway-status");
    const txt = el.querySelector(".status-text");
    try {
      const h = await window.wispApi.getHealth();
      if (h.magpie_online) {
        el.className = "status-pill online";
        txt.textContent = `大肥鱼在线 (${h.model_count} 模型)`;
      } else {
        el.className = "status-pill offline";
        txt.textContent = "magpie 网关未启动";
      }
    } catch {
      el.className = "status-pill offline";
      txt.textContent = "本地服务连接异常";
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

    $("lb-prev").addEventListener("click", () => openLightbox(state.lightboxIndex - 1));
    $("lb-next").addEventListener("click", () => openLightbox(state.lightboxIndex + 1));
    $("lb-close").addEventListener("click", closeLightbox);
    $("lightbox").addEventListener("click", (e) => {
      if (e.target === $("lightbox") || e.target === document.querySelector(".lightbox-stage")) {
        closeLightbox();
      }
    });

    document.addEventListener("keydown", (e) => {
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
