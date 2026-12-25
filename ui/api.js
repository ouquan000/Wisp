/**
 * Thin frontend-to-backend bridge.
 * All UI calls pass through window.wispApi so swapping the shell
 * (e.g. pywebview -> Tauri 2) only requires changing this file.
 */
(function () {
  async function request(path, options = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `请求失败 (HTTP ${res.status})`);
    }
    return data;
  }

  window.wispApi = {
    getHealth: () => request("/api/health"),
    getModelSettings: () => request("/api/model-settings"),
    saveModelSettings: (payload) =>
      request("/api/model-settings", {
        method: "POST",
        body: JSON.stringify(payload || {}),
      }),
    clearModelKey: (baseUrl) =>
      request("/api/model-settings/clear-key", {
        method: "POST",
        body: JSON.stringify(baseUrl ? { base_url: baseUrl } : {}),
      }),
    testModelConnection: (payload) =>
      request("/api/model-settings/test", {
        method: "POST",
        body: JSON.stringify(payload || {}),
      }),
    getHoudiniStatus: () => request("/api/houdini/status"),
    launchHoudiniPlayground: () =>
      request("/api/houdini/launch-playground", {
        method: "POST",
        body: JSON.stringify({}),
      }),
    listProfiles: () => request("/api/profiles"),
    listGuides: () => request("/api/guides"),
    getGuide: (guideId) => request(`/api/guides/${encodeURIComponent(guideId)}`),
    deleteGuide: (guideId) =>
      request(`/api/guides/${encodeURIComponent(guideId)}`, { method: "DELETE" }),
    updateStep: (guideId, stepIndex, patch) =>
      request(`/api/guides/${encodeURIComponent(guideId)}/steps/${stepIndex}`, {
        method: "PATCH",
        body: JSON.stringify(patch),
      }),
    deleteStep: (guideId, stepIndex) =>
      request(`/api/guides/${encodeURIComponent(guideId)}/steps/${stepIndex}`, {
        method: "DELETE",
      }),
    listGuideFrames: (guideId) =>
      request(`/api/guides/${encodeURIComponent(guideId)}/frames`),
    reviewGuide: (guideId) =>
      request(`/api/guides/${encodeURIComponent(guideId)}/review`, { method: "POST" }),
    launchWisp: (guideId, step = 1) =>
      request(`/api/guides/${encodeURIComponent(guideId)}/launch-wisp`, {
        method: "POST",
        body: JSON.stringify({ step }),
      }),
    startImport: (payload) =>
      request("/api/import", {
        method: "POST",
        body: JSON.stringify(payload),
      }),
    getJobStatus: (jobId) => request(`/api/jobs/${encodeURIComponent(jobId)}`),
    openGuideFolder: (guideId) =>
      request(`/api/open-folder${guideId ? `?guide_id=${encodeURIComponent(guideId)}` : ""}`, {
        method: "POST",
      }),
    openExternalUrl: (url) =>
      request("/api/open-url", {
        method: "POST",
        body: JSON.stringify({ url }),
      }),
    pickLocalVideo: async () => {
      if (window.pywebview && window.pywebview.api && window.pywebview.api.pick_video_file) {
        return await window.pywebview.api.pick_video_file();
      }
      return null;
    },
    frameUrl: (guideId, frameRelPath) =>
      `/guide-files/${encodeURIComponent(guideId)}/${frameRelPath.replace(/^\/+/, "")}`,
  };
})();
