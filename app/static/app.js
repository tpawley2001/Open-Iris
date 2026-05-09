/* ── helpers ── */

async function api(url, options) {
  const res = await fetch(url, options);
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.detail || `HTTP ${res.status}`);
  }
  return res.json();
}

function esc(v) {
  return String(v ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function fmt(iso) {
  if (!iso) return "—";
  try {
    return new Date(iso).toLocaleString();
  } catch {
    return iso;
  }
}

/* ── tabs ── */

document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
  });
});

/* ── status bar ── */

async function refreshStatusBar() {
  try {
    const s = await api("/api/status");
    document.getElementById("statusBar").innerHTML =
      `<span>${s.camera_count} cam</span>` +
      `<span class="sep">|</span>` +
      `<span class="${s.online_count < s.camera_count ? "warn" : ""}">${s.online_count} online</span>` +
      `<span class="sep">|</span>` +
      `<span class="${s.recording_count ? "live-dot" : ""}">${s.recording_count} recording</span>` +
      `<span class="sep">|</span>` +
      `<span>${s.disk_used_mb} MB used</span>`;
  } catch {
    /* ignore */
  }
}

/* ── live view ── */

let hlsInstances = {};

function ensureVideoPlayback(video) {
  video.muted = true;
  video.defaultMuted = true;
  video.autoplay = true;
  video.playsInline = true;

  const tryPlay = () => video.play().catch(() => {});
  video.addEventListener("loadedmetadata", tryPlay);
  video.addEventListener("loadeddata", tryPlay);
  video.addEventListener("canplay", tryPlay);

  clearInterval(video._openIrisPlayTimer);
  video._openIrisPlayTimer = setInterval(() => {
    if (document.contains(video) && !video.paused) return;
    if (document.contains(video)) tryPlay();
    else clearInterval(video._openIrisPlayTimer);
  }, 2500);
}

function resolveHlsUrl(camera, hd = false) {
  if (hd) return camera.hls_url_web_hd || `/hls/${camera.id}-web-hd/index.m3u8`;
  return camera.hls_url_web || `/hls/${camera.id}-web/index.m3u8`;
}

function buildVideoEl(hlsUrl) {
  const video = document.createElement("video");
  video.controls = true;
  video.autoplay = false;
  video.muted = true;
  video.playsInline = true;
  ensureVideoPlayback(video);

  if (video.canPlayType("application/vnd.apple.mpegurl")) {
    video.src = hlsUrl;
    return video;
  }
  if (window.Hls?.isSupported()) {
    const hls = new window.Hls({ startLevel: -1 });
    hls.loadSource(hlsUrl);
    hls.attachMedia(video);
    hls.on(window.Hls.Events.ERROR, (_, data) => {
      if (data.fatal) reloadHls(hls, hlsUrl);
    });
    return video;
  }
  video.src = hlsUrl;
  return video;
}

function reloadHls(hls, url) {
  clearTimeout(hls._openIrisReloadTimer);
  hls.stopLoad();
  hls._openIrisReloadTimer = setTimeout(() => {
    hls.loadSource(url);
    hls.startLoad(-1);
  }, 1000);
}

function statusBadge(camera) {
  if (camera.online === false) return `<span class="badge badge-offline">Offline</span>`;
  if (camera.recording) return `<span class="badge badge-live">&#9679; Recording</span>`;
  if (!camera.enabled) return `<span class="badge badge-disabled">Disabled</span>`;
  return `<span class="badge badge-idle">Idle</span>`;
}

function ptzPanel(camera) {
  if (!camera.ptz?.enabled) return "";
  return `
    <div class="ptz-panel">
      <div class="ptz-row">
        <button class="ptz-btn" data-cam="${esc(camera.id)}" data-cmd="up">&#9650;</button>
      </div>
      <div class="ptz-row">
        <button class="ptz-btn" data-cam="${esc(camera.id)}" data-cmd="left">&#9668;</button>
        <button class="ptz-btn ptz-stop" data-cam="${esc(camera.id)}" data-cmd="stop">&#9632;</button>
        <button class="ptz-btn" data-cam="${esc(camera.id)}" data-cmd="right">&#9658;</button>
      </div>
      <div class="ptz-row">
        <button class="ptz-btn" data-cam="${esc(camera.id)}" data-cmd="down">&#9660;</button>
      </div>
      <div class="ptz-row ptz-zoom">
        <button class="ptz-btn" data-cam="${esc(camera.id)}" data-cmd="zoom_in">+</button>
        <button class="ptz-btn" data-cam="${esc(camera.id)}" data-cmd="zoom_out">-</button>
      </div>
    </div>`;
}

function createCameraCard(camera) {
  const card = document.createElement("article");
  card.className = "camera-card";
  card.dataset.id = camera.id;

  const thumb = document.createElement("div");
  thumb.className = "camera-thumb";

  const hlsUrl = resolveHlsUrl(camera, false);
  const video = document.createElement("video");
  video.className = "thumb-img";
  video.muted = true;
  video.autoplay = true;
  video.playsInline = true;
  ensureVideoPlayback(video);

  function attachHls(vid, url) {
    if (vid.canPlayType("application/vnd.apple.mpegurl")) {
      vid.src = url;
    } else if (window.Hls?.isSupported()) {
      const hls = new window.Hls({
        startLevel: -1,
        maxBufferLength: 10,
        maxBufferHole: 2,
        manifestLoadingMaxRetry: 6,
        levelLoadingMaxRetry: 6,
      });
      hls.loadSource(url);
      hls.attachMedia(vid);
      hls.on(window.Hls.Events.MANIFEST_PARSED, () => vid.play().catch(() => {}));
      hls.on(window.Hls.Events.FRAG_BUFFERED, () => vid.play().catch(() => {}));
      hls.on(window.Hls.Events.ERROR, (_, data) => {
        if (data.fatal) reloadHls(hls, url);
      });
      hlsInstances[camera.id] = hls;
    } else {
      vid.src = url;
    }
  }

  attachHls(video, hlsUrl);

  const playBtn = document.createElement("button");
  playBtn.className = "play-btn";
  playBtn.title = "Open HD stream";
  playBtn.innerHTML = "&#9654;";
  playBtn.addEventListener("click", () => openVideoModal(camera));

  const nameOverlay = document.createElement("div");
  nameOverlay.className = "cam-name-overlay";
  nameOverlay.textContent = camera.name;

  thumb.appendChild(video);
  thumb.appendChild(nameOverlay);
  thumb.appendChild(playBtn);

  card.appendChild(thumb);
  return card;
}

function optimizeGrid(n) {
  const grid = document.getElementById("grid");
  const cols = n <= 1 ? 1 : Math.ceil(Math.sqrt(n));
  grid.style.gridTemplateColumns = `repeat(${cols}, 1fr)`;
}

async function loadLive() {
  const status = document.getElementById("liveStatus");
  const grid = document.getElementById("grid");

  try {
    const data = await api("/api/cameras");
    const cameras = data.cameras || [];

    if (!cameras.length) {
      status.textContent = "No cameras configured. Go to the Cameras tab to add one.";
      grid.replaceChildren();
      optimizeGrid(0);
      return;
    }

    const existingIds = new Set([...grid.querySelectorAll(".camera-card")].map((c) => c.dataset.id));
    const newIds = new Set(cameras.map((c) => c.id));

    cameras.forEach((camera) => {
      if (existingIds.has(camera.id)) {
        updateCameraCard(camera);
      } else {
        grid.appendChild(createCameraCard(camera));
      }
    });

    grid.querySelectorAll(".camera-card").forEach((card) => {
      if (!newIds.has(card.dataset.id)) {
        const hls = hlsInstances[card.dataset.id];
        if (hls) { hls.destroy(); delete hlsInstances[card.dataset.id]; }
        card.remove();
      }
    });

    optimizeGrid(cameras.length);
    status.textContent = `${cameras.length} camera${cameras.length === 1 ? "" : "s"} — refreshed ${new Date().toLocaleTimeString()}`;
  } catch (err) {
    status.textContent = `Error: ${err.message}`;
  }
}

function updateCameraCard(camera) {
  const card = document.querySelector(`.camera-card[data-id="${camera.id}"]`);
  if (!card) return;
  const overlay = card.querySelector(".cam-name-overlay");
  if (overlay) overlay.textContent = camera.name;
}

/* PTZ */
document.getElementById("grid").addEventListener("click", async (e) => {
  const btn = e.target.closest(".ptz-btn");
  if (!btn) return;
  const cameraId = btn.dataset.cam;
  const command = btn.dataset.cmd;
  btn.disabled = true;
  try {
    await api(`/api/cameras/${cameraId}/ptz`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ command }),
    });
  } catch (err) {
    console.warn("PTZ error:", err.message);
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("reloadButton").addEventListener("click", async () => {
  try {
    await api("/api/reload", { method: "POST" });
    await loadLive();
  } catch (err) {
    document.getElementById("liveStatus").textContent = `Reload failed: ${err.message}`;
  }
});

/* ── video modal ── */

let activeHls = null;
let activeCamera = null;

function loadVideoStream(camera, hd = true) {
  const video = document.getElementById("modalVideo");
  if (activeHls) { activeHls.destroy(); activeHls = null; }
  video.src = "";
  ensureVideoPlayback(video);

  const hlsUrl = resolveHlsUrl(camera, hd);

  if (video.canPlayType("application/vnd.apple.mpegurl")) {
    video.src = hlsUrl;
  } else if (window.Hls?.isSupported()) {
    activeHls = new window.Hls({ startLevel: -1, maxBufferLength: 30 });
    activeHls.loadSource(hlsUrl);
    activeHls.attachMedia(video);
    activeHls.on(window.Hls.Events.MANIFEST_PARSED, () => video.play().catch(() => {}));
    activeHls.on(window.Hls.Events.FRAG_BUFFERED, () => video.play().catch(() => {}));
    activeHls.on(window.Hls.Events.ERROR, (_, data) => {
      if (data.fatal) reloadHls(activeHls, hlsUrl);
    });
  } else {
    video.src = hlsUrl;
  }
}

function openVideoModal(camera) {
  const modal = document.getElementById("videoModal");
  document.getElementById("videoModalTitle").textContent = camera.name;
  activeCamera = camera;

  const qualityBtns = document.querySelector(".stream-quality-btns");
  qualityBtns.style.display = "flex";
  document.getElementById("qualityHigh").classList.add("active");
  document.getElementById("qualityLow").classList.remove("active");

  loadVideoStream(camera, true);
  modal.classList.remove("hidden");
}

function closeVideoModal() {
  const modal = document.getElementById("videoModal");
  const video = document.getElementById("modalVideo");
  modal.classList.add("hidden");
  video.pause();
  video.src = "";
  if (activeHls) { activeHls.destroy(); activeHls = null; }
  activeCamera = null;
}

document.getElementById("qualityHigh").addEventListener("click", () => {
  if (!activeCamera) return;
  document.getElementById("qualityHigh").classList.add("active");
  document.getElementById("qualityLow").classList.remove("active");
  loadVideoStream(activeCamera, true);
});

document.getElementById("qualityLow").addEventListener("click", () => {
  if (!activeCamera) return;
  document.getElementById("qualityHigh").classList.remove("active");
  document.getElementById("qualityLow").classList.add("active");
  loadVideoStream(activeCamera, false);
});

document.getElementById("videoModalClose").addEventListener("click", closeVideoModal);
document.getElementById("videoModal").addEventListener("click", (e) => {
  if (e.target === e.currentTarget) closeVideoModal();
});

/* ── clips tab ── */

async function loadClips() {
  const status = document.getElementById("clipsStatus");
  const list = document.getElementById("clipsList");
  const cameraId = document.getElementById("filterCamera").value;
  const date = document.getElementById("filterDate").value;
  const clipStatus = document.getElementById("filterStatus").value;

  status.textContent = "Loading...";
  list.replaceChildren();

  try {
    const params = new URLSearchParams({ limit: 100 });
    if (cameraId) params.set("camera_id", cameraId);
    if (date) params.set("date", date);
    if (clipStatus) params.set("status", clipStatus);

    const data = await api(`/api/recordings?${params}`);
    const events = data.events || [];

    // Populate camera filter
    const sel = document.getElementById("filterCamera");
    const currentVal = sel.value;
    sel.replaceChildren();
    const all = document.createElement("option");
    all.value = ""; all.textContent = "All cameras";
    sel.appendChild(all);
    (data.camera_ids || []).forEach((id) => {
      const opt = document.createElement("option");
      opt.value = id; opt.textContent = id;
      if (id === currentVal) opt.selected = true;
      sel.appendChild(opt);
    });

    if (!events.length) {
      status.textContent = "No recording events found.";
      return;
    }

    events.forEach((event) => list.appendChild(createClipCard(event)));
    status.textContent = `${events.length} event${events.length === 1 ? "" : "s"}`;
  } catch (err) {
    status.textContent = `Error: ${err.message}`;
  }
}

function createClipCard(event) {
  const card = document.createElement("article");
  card.className = "clip-card";

  const statusClass = {
    completed: "badge-idle",
    recording: "badge-live",
    failed: "badge-offline",
  }[event.status] || "badge-idle";

  const clipLinks = (event.clips || []).map((clip) =>
    `<a class="clip-link" href="${esc(clip.url)}" download="${esc(clip.name)}">${esc(clip.name)}</a>`
  ).join("");

  const triggerHtml = event.trigger
    ? `<span class="tag">${esc(event.trigger)}</span>`
    : "";
  card.innerHTML = `
    <div class="clip-header">
      <div>
        <strong>${esc(event.camera_name)}</strong>
        <span class="badge ${statusClass}">${esc(event.status)}</span>
        ${triggerHtml}
      </div>
      <button class="btn btn-danger btn-sm" data-event-id="${esc(event.event_id)}">Delete</button>
    </div>
    <p class="clip-meta">Started: ${fmt(event.started_at)} &nbsp; Stopped: ${fmt(event.stopped_at)}</p>
    ${event.clips?.length
      ? `<div class="clip-files">${clipLinks}</div>`
      : `<p class="muted-text">No finalized clip segments yet.</p>`}
  `;

  const playFirst = event.clips?.[0];
  if (playFirst) {
    const playBtn = document.createElement("button");
    playBtn.className = "btn btn-secondary btn-sm clip-play";
    playBtn.textContent = "Play";
    playBtn.addEventListener("click", () => openClipPlayer(event.camera_name, playFirst.url));
    card.querySelector(".clip-header > div").appendChild(playBtn);
  }

  card.querySelector("[data-event-id]")?.addEventListener("click", async (e) => {
    const eventId = e.currentTarget.dataset.eventId;
    if (!confirm("Delete this recording event and all its clips?")) return;
    try {
      await api(`/api/recordings/${eventId}`, { method: "DELETE" });
      card.remove();
    } catch (err) {
      alert(`Delete failed: ${err.message}`);
    }
  });

  return card;
}

function openClipPlayer(title, url) {
  const modal = document.getElementById("videoModal");
  document.getElementById("videoModalTitle").textContent = title;
  const video = document.getElementById("modalVideo");
  if (activeHls) { activeHls.destroy(); activeHls = null; }
  video.src = url;
  video.load();
  modal.classList.remove("hidden");
}

document.getElementById("filterApply").addEventListener("click", loadClips);

/* ── camera management tab ── */

async function loadCameraTable() {
  const wrap = document.getElementById("cameraTable");
  const status = document.getElementById("cameraMgmtStatus");
  try {
    const data = await api("/api/cameras");
    const cameras = data.cameras || [];

    if (!cameras.length) {
      wrap.innerHTML = `<p class="muted-text">No cameras configured yet. Click "+ Add Camera" to get started.</p>`;
      return;
    }

    const table = document.createElement("table");
    table.className = "mgmt-table";
    table.innerHTML = `
      <thead>
        <tr>
          <th>Name</th>
          <th>ID</th>
          <th>Mode</th>
          <th>Detection</th>
          <th>Status</th>
          <th>Actions</th>
        </tr>
      </thead>`;
    const tbody = document.createElement("tbody");

    cameras.forEach((cam) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${esc(cam.name)}</td>
        <td class="mono">${esc(cam.id)}</td>
        <td>${esc(cam.record?.mode || "motion")}</td>
        <td>${cam.detect?.enabled ? "On" : "Off"}</td>
        <td>${cam.enabled ? (cam.online === false ? "Offline" : "Enabled") : "Disabled"}</td>
        <td class="action-cell">
          <button class="btn btn-secondary btn-sm" data-action="toggle" data-id="${esc(cam.id)}" data-enabled="${cam.enabled}">
            ${cam.enabled ? "Disable" : "Enable"}
          </button>
          <button class="btn btn-secondary btn-sm" data-action="edit" data-id="${esc(cam.id)}">Edit</button>
          <button class="btn btn-danger btn-sm" data-action="delete" data-id="${esc(cam.id)}">Delete</button>
        </td>`;
      tbody.appendChild(tr);
    });

    table.appendChild(tbody);
    wrap.replaceChildren(table);
    status.textContent = "";

    table.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-action]");
      if (!btn) return;
      const { action, id } = btn.dataset;

      if (action === "delete") {
        if (!confirm(`Delete camera "${id}"? This cannot be undone.`)) return;
        try {
          await api(`/api/cameras/${id}`, { method: "DELETE" });
          await loadCameraTable();
        } catch (err) {
          status.textContent = `Error: ${err.message}`;
        }
      } else if (action === "toggle") {
        const newEnabled = btn.dataset.enabled !== "true";
        try {
          await api(`/api/cameras/${id}`, {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ enabled: newEnabled }),
          });
          await loadCameraTable();
        } catch (err) {
          status.textContent = `Error: ${err.message}`;
        }
      } else if (action === "edit") {
        const cam = (data.cameras || []).find((c) => c.id === id);
        if (cam) openCameraModal(cam);
      }
    });
  } catch (err) {
    status.textContent = `Error loading cameras: ${err.message}`;
  }
}

/* ── camera modal ── */

function openCameraModal(camera = null) {
  const modal = document.getElementById("cameraModal");
  document.getElementById("modalTitle").textContent = camera ? "Edit Camera" : "Add Camera";
  document.getElementById("editCameraId").value = camera?.id || "";

  document.getElementById("fId").value = camera?.id || "";
  document.getElementById("fId").disabled = !!camera;
  document.getElementById("fName").value = camera?.name || "";
  document.getElementById("fRtsp").value = camera?.rtsp_url || "";
  document.getElementById("fRtspSub").value = camera?.rtsp_url_sub || "";
  document.getElementById("fSnapshot").value = camera?.snapshot_url || "";
  document.getElementById("fEnabled").checked = camera ? camera.enabled : true;

  document.getElementById("fRecordMode").value = camera?.record?.mode || "motion";
  document.getElementById("fSegment").value = camera?.record?.segment_seconds ?? 60;
  document.getElementById("fPreroll").value = camera?.record?.pre_roll_seconds ?? 0;
  document.getElementById("fRetention").value = camera?.record?.retention_days ?? 30;

  document.getElementById("fDetectEnabled").checked = camera?.detect?.enabled ?? false;
  document.getElementById("fLabels").value = (camera?.detect?.labels || ["person"]).join(", ");
  document.getElementById("fConfidence").value = camera?.detect?.min_confidence ?? 0.5;
  document.getElementById("fCooldown").value = camera?.detect?.cooldown_seconds ?? 20;
  document.getElementById("fPoll").value = camera?.detect?.poll_interval_seconds ?? 3;
  document.getElementById("fWebhook").value = camera?.detect?.webhook_url || "";

  document.getElementById("fPtzEnabled").checked = camera?.ptz?.enabled ?? false;
  document.getElementById("fPtzType").value = camera?.ptz?.type || "hikvision";
  document.getElementById("fPtzUrl").value = camera?.ptz?.base_url || "";
  document.getElementById("fPtzUser").value = camera?.ptz?.username || "";
  document.getElementById("fPtzPass").value = camera?.ptz?.password || "";

  modal.classList.remove("hidden");
}

function closeCameraModal() {
  document.getElementById("cameraModal").classList.add("hidden");
}

document.getElementById("addCameraButton").addEventListener("click", () => openCameraModal());
document.getElementById("modalClose").addEventListener("click", closeCameraModal);
document.getElementById("modalCancel").addEventListener("click", closeCameraModal);
document.getElementById("cameraModal").addEventListener("click", (e) => {
  if (e.target === e.currentTarget) closeCameraModal();
});

document.getElementById("cameraForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const saveBtn = document.getElementById("modalSave");
  saveBtn.disabled = true;

  const editId = document.getElementById("editCameraId").value;
  const labels = document.getElementById("fLabels").value
    .split(",").map((s) => s.trim()).filter(Boolean);

  const body = {
    id: document.getElementById("fId").value.trim(),
    name: document.getElementById("fName").value.trim(),
    rtsp_url: document.getElementById("fRtsp").value.trim(),
    rtsp_url_sub: document.getElementById("fRtspSub").value.trim() || null,
    snapshot_url: document.getElementById("fSnapshot").value.trim() || null,
    enabled: document.getElementById("fEnabled").checked,
    record: {
      enabled: true,
      mode: document.getElementById("fRecordMode").value,
      segment_seconds: parseInt(document.getElementById("fSegment").value),
      pre_roll_seconds: parseInt(document.getElementById("fPreroll").value),
      retention_days: parseInt(document.getElementById("fRetention").value),
    },
    detect: {
      enabled: document.getElementById("fDetectEnabled").checked,
      labels,
      min_confidence: parseFloat(document.getElementById("fConfidence").value),
      cooldown_seconds: parseInt(document.getElementById("fCooldown").value),
      poll_interval_seconds: parseInt(document.getElementById("fPoll").value),
      webhook_url: document.getElementById("fWebhook").value.trim() || null,
    },
    ptz: {
      enabled: document.getElementById("fPtzEnabled").checked,
      type: document.getElementById("fPtzType").value,
      base_url: document.getElementById("fPtzUrl").value.trim() || null,
      username: document.getElementById("fPtzUser").value.trim() || null,
      password: document.getElementById("fPtzPass").value || null,
    },
  };

  try {
    if (editId) {
      await api(`/api/cameras/${editId}`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } else {
      await api("/api/cameras", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    }
    closeCameraModal();
    await loadCameraTable();
    document.getElementById("cameraMgmtStatus").textContent = "Saved. Reload cameras in Live view to apply.";
  } catch (err) {
    alert(`Save failed: ${err.message}`);
  } finally {
    saveBtn.disabled = false;
  }
});

/* ── discovery tab ── */

async function loadDiscoveryDefaults() {
  try {
    const d = await api("/api/discovery/defaults");
    document.getElementById("cidrInput").value = d.cidr || "192.168.1.0/24";
  } catch {
    document.getElementById("cidrInput").value = "192.168.1.0/24";
  }
}

function createDiscoveryCard(host) {
  const card = document.createElement("article");
  card.className = "disc-card";
  const title = host.brand_hint ? `${host.ip} &mdash; ${esc(host.brand_hint)}` : esc(host.ip);
  const probable = host.probable_camera ? "&#10003; Likely camera" : "Responsive device";
  card.innerHTML = `
    <div class="disc-header">
      <strong>${title}</strong>
      <span class="muted-text">${probable}</span>
    </div>
    ${host.hostname ? `<p class="muted-text">Hostname: ${esc(host.hostname)}</p>` : ""}
    <p class="muted-text">Ports: ${esc((host.open_ports || []).join(", "))}</p>
    ${host.rtsp_hint ? `<p class="muted-text">RTSP: <code>${esc(host.rtsp_hint)}</code></p>` : ""}
    ${host.snapshot_hint ? `<p class="muted-text">Snapshot: <code>${esc(host.snapshot_hint)}</code></p>` : ""}
    ${host.probable_camera ? `<button class="btn btn-secondary btn-sm disc-add" data-ip="${esc(host.ip)}" data-rtsp="${esc(host.rtsp_hint || "")}" data-brand="${esc(host.brand_hint || "")}">Add Camera</button>` : ""}
  `;
  card.querySelector(".disc-add")?.addEventListener("click", (e) => {
    const { ip, rtsp, brand } = e.currentTarget.dataset;
    const mainUrl = rtsp || `rtsp://${ip}:554/`;
    const subUrl = mainUrl.includes("h264Preview_01_main")
      ? mainUrl.replace("h264Preview_01_main", "h264Preview_01_sub")
      : "";
    openCameraModal({
      id: ip.replaceAll(".", "-"),
      name: brand ? `${brand} ${ip}` : ip,
      rtsp_url: mainUrl,
      rtsp_url_sub: subUrl,
      snapshot_url: "",
      enabled: true,
    });
    document.querySelector('[data-tab="cameras"]').click();
  });
  return card;
}

async function scanLan() {
  const status = document.getElementById("discoveryStatus");
  const results = document.getElementById("discoveryResults");
  const cidr = document.getElementById("cidrInput").value.trim();
  status.textContent = `Scanning ${cidr}…`;
  results.replaceChildren();

  try {
    const data = await api("/api/discovery/scan", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ cidr }),
    });
    const hosts = data.hosts || [];
    if (!hosts.length) {
      status.textContent = `No responsive hosts found in ${data.cidr}.`;
      return;
    }
    hosts.forEach((host) => results.appendChild(createDiscoveryCard(host)));
    status.textContent = `Found ${data.camera_count} likely camera(s) across ${data.host_count} responsive host(s) in ${data.cidr}.`;
  } catch (err) {
    status.textContent = `Scan failed: ${err.message}`;
  }
}

document.getElementById("scanButton").addEventListener("click", scanLan);

/* ── init + polling ── */

loadDiscoveryDefaults();
loadLive();
loadClips();
loadCameraTable();
refreshStatusBar();

setInterval(loadLive, 15000);
setInterval(loadClips, 30000);
setInterval(refreshStatusBar, 10000);
