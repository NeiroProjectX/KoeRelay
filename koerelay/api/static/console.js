const WEB_TOKEN_STORAGE_KEY = "koerelay_web_jwt";
const THEME_STORAGE_KEY = "koerelay_theme";
const BRAND_WITCH_URL = "/static/brand-witch.jpg";
const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
const state = {
  initData: tg ? (tg.initData || "") : "",
  webToken: localStorage.getItem(WEB_TOKEN_STORAGE_KEY) || "",
  theme: localStorage.getItem(THEME_STORAGE_KEY) || "",
  authMode: "telegram",
  coverToken: "",
  coverVersion: 1,
  tab: "works",
  sysAutoPoll: false,
  sysPollTimer: null,
  scope: "rj",       // 严格只保留 "rj" | "non_rj"
  viewMode: localStorage.getItem("koerelay_view_mode") || "list",
  quickFilter: "all",
  activeVa: "",      // 无番号内原地进入的声优名
  activeVaDetail: null,
  auditSub: "issues",
  auditFilter: "",
  expandedIssue: "",
  issueWorksCache: {},
  vaAliases: [],
  sort: "created_at",
  q: "",
  page: 1,
  totalCount: 0,
  pageSize: 20,
  works: [],
  facets: {
    known_vas: [], all_va_counts: [], known_tags: [], known_circles: [],
    va_buckets: [], circle_buckets: [], duplicate_rjs: [],
  },
  system: null,
  editing: null,
  forceShowRjBox: false,
  editVas: [],
  editTags: [],
  editNsfw: true,
  editDirMode: "auto",
  coverAction: "keep",
  showAllTracks: false,
  renamingTrackIdx: null,
  showCircleSuggest: false,
  showVaSuggest: false,
  showTagSuggest: false,
  renameTarget: null,
  player: {
    work: null,
    queue: [],
    pos: -1,
    speed: 1.0,
    npTab: "queue",
    lyrics: [],
    lyricsRaw: "",
    lyricsVisible: false,
    activeLyricIdx: -1,
  },
};

const $ = (id) => document.getElementById(id);

function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => el.classList.remove("show"), 2500);
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[c]));
}

function fmtDur(sec) {
  sec = Math.max(0, Math.round(Number(sec || 0)));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m`;
  return `${s}s`;
}

function fmtBytes(b) {
  b = Math.max(0, Number(b || 0));
  if (b >= 1024 * 1024 * 1024) return (b / (1024 * 1024 * 1024)).toFixed(2) + " GB";
  if (b >= 1024 * 1024) return (b / (1024 * 1024)).toFixed(1) + " MB";
  if (b >= 1024) return (b / 1024).toFixed(0) + " KB";
  return b + " B";
}

function authHeaders(extra = {}) {
  const h = { ...extra };
  if (state.initData) {
    h["X-Telegram-Init-Data"] = state.initData;
  } else if (state.webToken) {
    h["Authorization"] = `Bearer ${state.webToken}`;
  }
  return h;
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: authHeaders({
      "Content-Type": "application/json",
      ...(opts.headers || {}),
    }),
  });
  const text = await res.text();
  let data = {};
  try { data = text ? JSON.parse(text) : {}; } catch {}
  if (!res.ok) throw new Error(data.detail || `请求失败 (${res.status})`);
  return data;
}

function coverUrl(workId, override = "", version = "") {
  const ov = override ? `&override=${encodeURIComponent(override)}` : "";
  const v = version ? `&v=${encodeURIComponent(version)}` : "";
  return `/api/tg-admin/cover/${workId}?token=${encodeURIComponent(state.coverToken)}${ov}${v}`;
}
function streamUrl(workId, fileIndex) {
  return `/api/tg-admin/stream/${workId}/${fileIndex}?token=${encodeURIComponent(state.coverToken)}`;
}

function syncBgRgbVar() {
  try {
    const bgStr = getComputedStyle(document.body).backgroundColor || "";
    const m = bgStr.match(/rgba?\((\d+)[,\s]+(\d+)[,\s]+(\d+)/i);
    if (m) {
      document.documentElement.style.setProperty("--bg-rgb", `${m[1]}, ${m[2]}, ${m[3]}`);
    }
  } catch {}
}

function syncScrollMask() {
  const doc = document.documentElement;
  const y = window.scrollY || doc.scrollTop || 0;
  document.body.classList.toggle("is-scrolled", y > 4);
  const bar = $("navProgressBar");
  if (bar) {
    const maxScroll = Math.max(1, doc.scrollHeight - doc.clientHeight);
    const ratio = y > 2 ? Math.min(1, Math.max(0, y / maxScroll)) : 0;
    bar.style.transform = `scaleX(${ratio.toFixed(4)})`;
  }
}

function fmtUptime(sec) {
  sec = Math.max(0, Math.round(Number(sec || 0)));
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  const m = Math.floor((sec % 3600) / 60);
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m ${sec % 60}s`;
  return `${sec}s`;
}

function mediaFallbackCoverUrl() {
  if (state.coverToken && state.system && state.system.runtime && state.system.runtime.default_cover_configured) {
    return `/api/tg-admin/default-cover?token=${encodeURIComponent(state.coverToken)}`;
  }
  return BRAND_WITCH_URL;
}

document.addEventListener("error", (ev) => {
  const t = ev.target;
  if (!t || t.tagName !== "IMG") return;
  if (!t.dataset.fb) {
    t.dataset.fb = "1";
    const isMediaImg = t.classList.contains("thumb")
      || t.classList.contains("work-cover-img")
      || t.classList.contains("grid-cover")
      || t.classList.contains("mp-cover")
      || t.classList.contains("np-cover")
      || t.classList.contains("np-ambient-bg")
      || t.id === "editCoverImg";
    const fb = isMediaImg ? mediaFallbackCoverUrl() : BRAND_WITCH_URL;
    if (fb && !String(t.src || "").includes(fb)) {
      t.src = fb;
      return;
    }
  }
  if (!t.dataset.fb2) {
    t.dataset.fb2 = "1";
    t.src = BRAND_WITCH_URL;
  }
}, true);

function syncTgViewport() {
  const root = document.documentElement;
  const body = document.body;
  const inTg = Boolean(tg && tg.initData);
  body.classList.toggle("is-tg", inTg);
  body.classList.toggle("is-web", !inTg);
  syncBgRgbVar();
  syncScrollMask();
  if (!tg || !inTg) {
    body.classList.remove("tg-fullscreen", "tg-compact", "tg-fullsize");
    if ($("viewportModeBtn")) $("viewportModeBtn").classList.add("hidden");
    return;
  }
  const isFull = Boolean(tg.isFullscreen);
  const isExp = Boolean(tg.isExpanded);
  body.classList.toggle("tg-fullscreen", isFull);
  body.classList.toggle("tg-fullsize", !isFull && isExp);
  body.classList.toggle("tg-compact", !isFull && !isExp);

  const vh = Number(tg.viewportHeight || tg.viewportStableHeight || 0);
  root.style.setProperty("--tg-vh", vh > 0 ? `${vh}px` : "100vh");

  const sa = tg.safeAreaInset || {};
  const csa = tg.contentSafeAreaInset || {};
  const topSum = Math.max(0, Number(sa.top || 0) + Number(csa.top || 0));
  const botSum = Math.max(0, Number(sa.bottom || 0) + Number(csa.bottom || 0));
  const leftSum = Math.max(0, Number(sa.left || 0) + Number(csa.left || 0));
  const rightSum = Math.max(0, Number(sa.right || 0) + Number(csa.right || 0));
  if (tg.safeAreaInset || tg.contentSafeAreaInset) {
    const fallbackFsTop = isFull && topSum <= 0 ? 86 : topSum;
    root.style.setProperty("--sa-top", isFull ? `max(${fallbackFsTop}px, env(safe-area-inset-top, 0px))` : `${topSum}px`);
    root.style.setProperty("--sa-bottom", `max(${botSum}px, env(safe-area-inset-bottom, 0px))`);
    root.style.setProperty("--sa-left", `max(${leftSum}px, env(safe-area-inset-left, 0px))`);
    root.style.setProperty("--sa-right", `max(${rightSum}px, env(safe-area-inset-right, 0px))`);
  } else if (isFull) {
    root.style.setProperty("--sa-top", "max(86px, env(safe-area-inset-top, 0px))");
  }

  const modeBtn = $("viewportModeBtn");
  if (isFull && typeof tg.exitFullscreen === "function") {
    modeBtn.textContent = "收起全屏";
    modeBtn.classList.remove("hidden");
  } else if (!isFull && typeof tg.requestFullscreen === "function") {
    modeBtn.textContent = "全屏";
    modeBtn.classList.remove("hidden");
  } else if (!isFull && !isExp && typeof tg.expand === "function") {
    modeBtn.textContent = "展开";
    modeBtn.classList.remove("hidden");
  } else {
    modeBtn.classList.add("hidden");
  }
}

function syncSwipeLock() {
  if (!tg) return;
  const anyOpen = $("editBackdrop").classList.contains("open") || $("renameBackdrop").classList.contains("open");
  try {
    if (anyOpen && typeof tg.disableVerticalSwipes === "function") tg.disableVerticalSwipes();
    else if (!anyOpen && typeof tg.enableVerticalSwipes === "function") tg.enableVerticalSwipes();
  } catch {}
}

async function probeGateHealth() {
  const dot = $("gateHealthDot");
  const txt = $("gateHealthText");
  if (!dot || !txt) return;
  try {
    const res = await fetch("/api/health");
    if (res.ok) {
      dot.className = "dot";
      txt.textContent = "网关在线 · 就绪";
      return;
    }
  } catch {}
  dot.className = "dot off";
  txt.textContent = "网关暂时不可达";
}

function resolveInitialTheme() {
  if (state.theme === "light" || state.theme === "dark") return state.theme;
  if (tg && tg.colorScheme === "light") return "light";
  if (window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches) return "light";
  return "dark";
}

const _SUN_SVG = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32l1.41 1.41M2 12h2m16 0h2M4.93 19.07l1.41-1.41m11.32-11.32l1.41-1.41"/></svg>';
const _MOON_SVG = '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></svg>';

function applyTheme(themeName) {
  const resolved = themeName === "light" ? "light" : "dark";
  state.theme = resolved;
  document.documentElement.setAttribute("data-theme", resolved);
  document.documentElement.style.setProperty("--bg-rgb", resolved === "light" ? "246, 245, 247" : "12, 12, 15");
  localStorage.setItem(THEME_STORAGE_KEY, resolved);
  const nextLabel = resolved === "light" ? "切换至深色模式" : "切换至浅色模式";
  const iconSvg = resolved === "light" ? _MOON_SVG : _SUN_SVG;
  for (const id of ["themeToggleBtn", "gateThemeBtn"]) {
    const btn = $(id);
    if (!btn) continue;
    btn.innerHTML = iconSvg;
    btn.title = nextLabel;
    btn.setAttribute("aria-label", nextLabel);
  }
  if (tg) {
    try {
      const bg = resolved === "light" ? "#F6F5F7" : "#0C0C0F";
      if (typeof tg.setHeaderColor === "function") tg.setHeaderColor(bg);
      if (typeof tg.setBackgroundColor === "function") tg.setBackgroundColor(bg);
    } catch {}
  }
}

function switchThemeWithRipple(ev) {
  const targetTheme = state.theme === "light" ? "dark" : "light";
  const reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (!document.startViewTransition || reduceMotion || !ev || !ev.currentTarget) {
    applyTheme(targetTheme);
    return;
  }
  const rect = ev.currentTarget.getBoundingClientRect();
  const cx = Math.round(rect.left + rect.width / 2);
  const cy = Math.round(rect.top + rect.height / 2);
  const endR = Math.hypot(Math.max(cx, window.innerWidth - cx), Math.max(cy, window.innerHeight - cy));
  const vt = document.startViewTransition(() => applyTheme(targetTheme));
  vt.ready.then(() => {
    try {
      document.documentElement.animate(
        { clipPath: [`circle(0px at ${cx}px ${cy}px)`, `circle(${endR}px at ${cx}px ${cy}px)`] },
        { duration: 380, easing: "cubic-bezier(0.22, 1, 0.36, 1)", pseudoElement: "::view-transition-new(root)" }
      );
    } catch {}
  }).catch(() => {});
}

async function bootstrap() {
  window.addEventListener("scroll", syncScrollMask, { passive: true });
  applyTheme(resolveInitialTheme());
  syncViewModeUi();
  if (tg) {
    try {
      tg.ready();
      tg.expand();
      if (typeof tg.setHeaderColor === "function") tg.setHeaderColor("bg_color");
      if (typeof tg.setBackgroundColor === "function") tg.setBackgroundColor("bg_color");
      if (typeof tg.onEvent === "function") {
        tg.onEvent("viewportChanged", syncTgViewport);
        tg.onEvent("safeAreaChanged", syncTgViewport);
        tg.onEvent("contentSafeAreaChanged", syncTgViewport);
        tg.onEvent("fullscreenChanged", syncTgViewport);
        tg.onEvent("themeChanged", syncTgViewport);
      }
      setTimeout(() => {
        if (!tg.isFullscreen && !tg.isExpanded && typeof tg.expand === "function") tg.expand();
        syncTgViewport();
      }, 180);
    } catch {}
    syncTgViewport();
  }
  if (!state.initData && !state.webToken) {
    $("gateView").classList.remove("hidden");
    $("mainView").classList.add("hidden");
    $("webLoginForm").classList.remove("hidden");
    $("gateMsg").textContent = "请使用管理员账号密码登录，或在 Telegram 内打开。";
    probeGateHealth();
    return;
  }
  try {
    const res = await api("/api/tg-admin/bootstrap", { method: "POST", body: "{}" });
    state.coverToken = res.cover_token;
    state.facets = res.facets || state.facets;
    state.system = res.system;
    const admin = res.admin || {};
    state.authMode = admin.auth_mode || (state.initData ? "telegram" : "web");
    $("adminBadge").textContent = admin.username ? `@${admin.username}` : (admin.first_name || `ID:${admin.id}`);
    $("webLogoutBtn").classList.toggle("hidden", state.authMode !== "web");
    $("gateView").classList.add("hidden");
    $("mainView").classList.remove("hidden");
    renderSystem();
    renderAudit();
    await loadWorks(1);
  } catch (err) {
    if (!state.initData) {
      localStorage.removeItem(WEB_TOKEN_STORAGE_KEY);
      state.webToken = "";
      $("webLoginForm").classList.remove("hidden");
      probeGateHealth();
    }
    $("gateView").classList.remove("hidden");
    $("mainView").classList.add("hidden");
    $("gateMsg").textContent = err.message || "无权限访问管理面板";
  }
}

function syncSortOptions() {
  const sel = $("sortSelect");
  const inVaFolderRoot = state.scope === "non_rj" && !state.activeVa;
  const opts = inVaFolderRoot
    ? [
        ["created_at", "最新更新"],
        ["tracks", "文件最多"],
        ["duration", "时长最长"],
        ["title", "名字序"],
      ]
    : (state.scope === "non_rj"
        ? [
            ["created_at", "最新入库"],
            ["duration", "时长最长"],
            ["title", "标题序"],
          ]
        : [
            ["created_at", "最新入库"],
            ["duration", "时长最长"],
            ["release", "发售日期"],
            ["title", "标题序"],
            ["rj", "番号序"],
          ]);
  if (!opts.some(([v]) => v === state.sort)) state.sort = "created_at";
  sel.innerHTML = opts.map(([v, l]) => `<option value="${v}">${l}</option>`).join("");
  sel.value = state.sort;
}

function filteredVaBuckets() {
  let buckets = [...((state.facets && state.facets.va_buckets) || [])];
  if (state.q && !state.activeVa) {
    const kw = state.q.toLowerCase();
    buckets = buckets.filter((b) =>
      String(b.va_name || "").toLowerCase().includes(kw) ||
      String(b.latest_title || "").toLowerCase().includes(kw)
    );
  }
  if (state.sort === "tracks") {
    buckets.sort((a, b) => (b.track_count || 0) - (a.track_count || 0) || (b.latest_created_at || 0) - (a.latest_created_at || 0));
  } else if (state.sort === "duration") {
    buckets.sort((a, b) => (b.total_duration || 0) - (a.total_duration || 0) || (b.track_count || 0) - (a.track_count || 0));
  } else if (state.sort === "title") {
    buckets.sort((a, b) => String(a.va_name || "").localeCompare(String(b.va_name || ""), "zh-Hans-CN"));
  } else {
    buckets.sort((a, b) => (b.latest_created_at || 0) - (a.latest_created_at || 0) || (b.track_count || 0) - (a.track_count || 0));
  }
  return buckets;
}

function renderVaFolderCard(b) {
  const mediaParts = [];
  if (b.audio_count) mediaParts.push(`${b.audio_count} 音轨`);
  if (b.video_count) mediaParts.push(`${b.video_count} 视频`);
  const detailText = [
    `${b.work_count || 0} 部归档`,
    ...mediaParts,
    b.total_duration ? fmtDur(b.total_duration) : "",
  ].filter(Boolean).join(" · ");
  return `
    <div class="va-folder-card" data-open-va="${escapeHtml(b.va_name)}">
      <svg class="va-folder-svg" viewBox="0 0 24 24" fill="currentColor">
        <path d="M10 4H4c-1.1 0-2 .9-2 2v12c0 1.1.9 2 2 2h16c1.1 0 2-.9 2-2V8c0-1.1-.9-2-2-2h-8l-2-2z"></path>
      </svg>
      <div class="va-folder-body">
        <div class="va-folder-title">${escapeHtml(b.va_name)}</div>
        <div class="card-meta">${escapeHtml(detailText)}</div>
      </div>
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" style="color:var(--hint);flex-shrink:0;">
        <polyline points="9 18 15 12 9 6"></polyline>
      </svg>
    </div>
  `;
}

function syncViewModeUi() {
  const seg = $("viewModeSeg");
  if (!seg) return;
  seg.querySelectorAll("[data-view]").forEach((b) => b.classList.toggle("active", b.dataset.view === state.viewMode));
}

function applyQuickFilter(items) {
  if (state.quickFilter === "video") return items.filter((w) => (w.video_count || 0) > 0);
  if (state.quickFilter === "sub") return items.filter((w) => Boolean(w.has_subtitle) || (w.subtitle_count || 0) > 0);
  if (state.quickFilter === "pending") return items.filter((w) => Boolean(w.rj_code) && w.dlsite_status !== "done");
  return items;
}

function renderWorkCardHtml(w, { showVaSub = true } = {}) {
  const hasMedia = (w.audio_count || 0) + (w.video_count || 0) > 0;
  const covVer = `${w.cover_mode || ""}_${w.cover_override || ""}_${state.coverVersion}`;
  if (state.viewMode === "grid") {
    const vaLabel = showVaSub && w.vas && w.vas.length ? w.vas.join(" / ") : (w.circle_name || "");
    const metaRight = [
      w.audio_count ? `${w.audio_count}音轨` : "",
      w.video_count ? `${w.video_count}视频` : "",
    ].filter(Boolean).join(" · ");
    return `
      <div class="grid-card work-card" data-id="${w.id}">
        <div class="grid-cover-wrap">
          <img class="grid-cover" src="${coverUrl(w.id, "", covVer)}" loading="lazy" alt="" />
          ${w.rj_code ? `<span class="grid-badge-rj">${escapeHtml(w.rj_code)}</span>` : ""}
          ${w.duration ? `<span class="grid-badge-dur">${escapeHtml(fmtDur(w.duration))}</span>` : ""}
          ${hasMedia ? `<button type="button" class="grid-play-btn work-play-btn" data-play-work="${w.id}" title="播放">▶</button>` : ""}
        </div>
        <div class="grid-body">
          <div class="grid-title">${escapeHtml(w.title)}</div>
          <div class="grid-sub">${escapeHtml([vaLabel, metaRight].filter(Boolean).join(" · ") || "暂无标签")}</div>
        </div>
      </div>
    `;
  }

  const vaStr = showVaSub
    ? ((w.vas && w.vas.length) ? w.vas.join(" / ") : "未分配声优")
    : "";
  const circleStr = w.rj_code && w.circle_name ? w.circle_name : "";
  const authorHtml = [
    circleStr ? `<span class="txt-circle">${escapeHtml(circleStr)}</span>` : "",
    vaStr ? `<span style="color:var(--accent-soft);font-weight:500;">${escapeHtml(vaStr)}</span>` : "",
  ].filter(Boolean).join(`<span style="opacity:.45;margin:0 4px;">|</span>`) || `<span>未归类</span>`;

  const tags = w.tags || [];
  const visibleTags = tags.slice(0, 4);
  const tagHtml = visibleTags.length
    ? visibleTags.map((t) => `<span class="mini-tag-chip">${escapeHtml(t)}</span>`).join("")
      + (tags.length > 4 ? `<span class="mini-tag-chip">+${tags.length - 4}</span>` : "")
    : `<span class="mini-tag-chip">${w.video_count ? "视频档案" : "音声归档"}</span>`;

  const statParts = [];
  if (w.audio_count) statParts.push(`${w.audio_count}轨`);
  if (w.video_count) statParts.push(`${w.video_count}视`);
  if (!statParts.length && ((w.audio_count || 0) + (w.video_count || 0))) {
    statParts.push(`${(w.audio_count || 0) + (w.video_count || 0)}轨`);
  }
  if (w.duration) statParts.push(fmtDur(w.duration));

  const icons = [];
  if (w.rj_code && w.dlsite_status !== "done") {
    const tip = w.dlsite_status === "not_found" ? "DLsite 未命中" : "DLsite 待查";
    icons.push(`<span class="meta-icon-badge warn" title="${tip}" aria-label="${tip}">!</span>`);
  }
  if ((w.cover_mode === "default" && w.has_own_cover) || w.cover_mode === "thumb") {
    const tip = w.cover_mode === "thumb" ? "使用自带封面" : "检测到自带图可切换";
    icons.push(`<span class="meta-icon-badge ok" title="${tip}" aria-label="${tip}">图</span>`);
  }
  if (!w.rj_code && w.dir_mode === "subfolder") {
    icons.push(`<span class="meta-icon-badge dir" title="子目录：${escapeHtml(w.dir_folder_name || w.title)}">目</span>`);
  }
  const shortDate = w.release_date ? String(w.release_date).replace(/^20(\d{2})-(\d{2})-(\d{2}).*$/, "$1-$2-$3") : "";

  return `
    <div class="work-card" data-id="${w.id}">
      <div class="work-cover-bleed">
        <img class="work-cover-img" src="${coverUrl(w.id, "", covVer)}" loading="lazy" alt="" />
        <div class="work-cover-scrim"></div>
      </div>
      <div class="card-body">
        <div class="card-top-row">
          <div class="card-top-left">
            ${w.rj_code ? `<span class="txt-rj">${escapeHtml(w.rj_code)}</span>` : `<span class="txt-muted" style="font-size:11.5px;font-weight:600;">无番号</span>`}
          </div>
          <div class="card-top-right">
            ${shortDate ? `<span class="card-date">${escapeHtml(shortDate)}</span>` : ""}
            ${hasMedia ? `<button type="button" class="work-play-btn" data-play-work="${w.id}" title="${w.video_count && !w.audio_count ? "播放" : "试听"}">▶ ${w.video_count && !w.audio_count ? "播放" : "试听"}</button>` : ""}
          </div>
        </div>
        <div class="card-title" title="${escapeHtml(w.title)}">${escapeHtml(w.title)}</div>
        <div class="card-tags-row">${tagHtml}</div>
        <div class="card-foot-row">
          <div class="card-author-line">${authorHtml}</div>
          <div class="card-stat-line">
            <span>${escapeHtml(statParts.join(" · "))}</span>
            ${icons.join("")}
          </div>
        </div>
      </div>
    </div>
  `;
}

async function loadWorks(page = 1) {
  state.page = page;
  syncSortOptions();

  if (state.scope === "non_rj") {
    $("worksPager").classList.add("hidden");
    if (!state.activeVa) {
      $("vaNavBar").classList.add("hidden");
      state.activeVaDetail = null;
      renderWorks();
      return;
    }
    try {
      const detail = await api(`/api/tg-admin/voices/detail?name=${encodeURIComponent(state.activeVa)}`);
      state.activeVaDetail = detail;
      renderWorks();
    } catch (err) {
      state.activeVa = "";
      state.activeVaDetail = null;
      renderWorks();
      if (err.message && !err.message.includes("not found")) showToast(err.message);
    }
    return;
  }

  $("vaNavBar").classList.add("hidden");
  const params = new URLSearchParams({
    q: state.q,
    scope: "rj",
    sort: state.sort,
    issue: "all",
    page: String(page),
    pageSize: String(state.pageSize),
  });
  const data = await api(`/api/tg-admin/works?${params.toString()}`);
  state.works = data.items || [];
  state.totalCount = (data.pagination && data.pagination.totalCount) || 0;
  renderWorks();
}

function renderWorks() {
  const list = $("worksList");
  const isFolderRoot = state.scope === "non_rj" && !state.activeVa;
  list.classList.toggle("grid-mode", !isFolderRoot && state.viewMode === "grid");
  $("quickFilterRow").classList.toggle("hidden", isFolderRoot);
  if (isFolderRoot) {
    $("vaNavBar").classList.add("hidden");
    $("worksPager").classList.add("hidden");
    const buckets = filteredVaBuckets();
    const totalFiles = buckets.reduce((acc, b) => acc + (b.track_count || 0), 0);
    $("worksTotalLabel").textContent = `${buckets.length} 位声优 · ${totalFiles} 文件`;
    if (!buckets.length) {
      list.innerHTML = `<div class="empty">暂无无番号声优目录</div>`;
      return;
    }
    list.innerHTML = buckets.map((b) => renderVaFolderCard(b)).join("");
    list.querySelectorAll("[data-open-va]").forEach((el) => {
      el.addEventListener("click", () => {
        state.activeVa = el.dataset.openVa;
        loadWorks(1).catch((e) => showToast(e.message));
      });
    });
    return;
  }

  if (state.scope === "non_rj" && state.activeVa) {
    const d = state.activeVaDetail;
    if (!d) return;
    $("vaNavBar").classList.remove("hidden");
    $("vaNavTitle").textContent = d.va_name;
    $("vaRenameBtn").classList.toggle("hidden", d.va_name === "未分组");
    $("vaMergeBtn").classList.toggle("hidden", d.va_name === "未分组" || (d.mergeable_audio_works || 0) < 2);
    $("worksPager").classList.add("hidden");

    let items = applyQuickFilter([...(d.works || [])]);
    if (state.q) {
      const kw = state.q.toLowerCase();
      items = items.filter((w) =>
        String(w.title || "").toLowerCase().includes(kw) ||
        (w.tags || []).some((t) => String(t).toLowerCase().includes(kw))
      );
    }
    if (state.sort === "duration") {
      items.sort((a, b) => (b.duration || 0) - (a.duration || 0));
    } else if (state.sort === "title") {
      items.sort((a, b) => String(a.title || "").localeCompare(String(b.title || ""), "zh-Hans-CN"));
    } else {
      items.sort((a, b) => (b.created_at || 0) - (a.created_at || 0));
    }
    $("worksTotalLabel").textContent = `${items.length} 部归档 · ${d.track_count || 0} 文件`;
    list.innerHTML = items.length
      ? items.map((w) => renderWorkCardHtml(w, { showVaSub: false })).join("")
      : `<div class="empty">该声优下暂无匹配作品</div>`;
    list.querySelectorAll(".work-play-btn").forEach((btn) => {
      btn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        playWorkById(Number(btn.dataset.playWork));
      });
    });
    list.querySelectorAll(".work-card").forEach((el) => {
      el.addEventListener("click", () => openEditSheet(Number(el.dataset.id)));
    });
    return;
  }

  $("vaNavBar").classList.add("hidden");
  const visibleWorks = applyQuickFilter(state.works);
  $("worksTotalLabel").textContent = state.quickFilter === "all"
    ? `共 ${state.totalCount} 部`
    : `本页筛选 ${visibleWorks.length} / ${state.works.length} 部`;
  if (!visibleWorks.length) {
    list.innerHTML = `<div class="empty">没有匹配的 RJ 作品</div>`;
    $("worksPager").classList.toggle("hidden", state.totalCount <= state.pageSize);
    return;
  }
  list.innerHTML = visibleWorks.map((w) => renderWorkCardHtml(w)).join("");
  const totalPages = Math.max(1, Math.ceil(state.totalCount / state.pageSize));
  $("pageLabel").textContent = `${state.page} / ${totalPages}`;
  $("prevPageBtn").disabled = state.page <= 1;
  $("nextPageBtn").disabled = state.page >= totalPages;
  $("worksPager").classList.toggle("hidden", totalPages <= 1);
  list.querySelectorAll(".work-play-btn").forEach((btn) => {
    btn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      playWorkById(Number(btn.dataset.playWork));
    });
  });
  list.querySelectorAll(".work-card").forEach((el) => {
    el.addEventListener("click", () => openEditSheet(Number(el.dataset.id)));
  });
}

async function loadExpandedIssue(key) {
  if (!key) return;
  const res = await api(`/api/tg-admin/works?scope=all&issue=${encodeURIComponent(key)}&page=1&pageSize=30`);
  state.issueWorksCache[key] = res.items || [];
  renderAudit();
}

function renderAudit() {
  const f = state.facets || {};
  const body = $("auditBody");
  if (state.auditSub === "issues") {
    const dups = f.duplicate_rjs || [];
    const checks = [
      { key: "default_with_own", label: "检测到自带图", hint: "当前为默认图，可切换作品自带封面", count: f.default_with_own_count || 0 },
      { key: "duplicate_rj", label: "重复 RJ 番号分组", hint: `${dups.length} 组重号`, count: dups.length },
      { key: "dlsite_missing", label: "DLsite 未命中 / 待补全", hint: "可重查 DLsite 或手动补标签", count: f.dlsite_missing_count || 0 },
      { key: "ungrouped", label: "未分配声优归档", hint: "点开作品即可绑定声优与标签", count: f.ungrouped_count || 0 },
    ];
    const total = (f.default_with_own_count || 0) + dups.length + (f.dlsite_missing_count || 0) + (f.ungrouped_count || 0);
    $("auditCountLabel").textContent = `${total} 项待看`;
    const badge = $("auditTabBadge");
    if (badge) {
      badge.textContent = String(total);
      badge.classList.toggle("hidden", total <= 0);
    }

    body.innerHTML = checks.map((ck) => {
      const isOpen = state.expandedIssue === ck.key;
      const cached = state.issueWorksCache[ck.key];
      let innerHtml = "";
      if (isOpen) {
        if (cached === undefined) {
          innerHtml = `<div class="empty" style="padding:14px;">正在加载...</div>`;
        } else if (!cached.length) {
          innerHtml = `<div class="empty" style="padding:14px;">当前无异常记录</div>`;
        } else if (ck.key === "dlsite_missing") {
          const guideBar = `
            <div class="audit-guide-bar">
              <span class="total-label">待处理 ${ck.count} 部</span>
              <div style="display:flex;align-items:center;gap:6px;">
                <button type="button" id="auditMarkAllDoneBtn" class="btn xs">全部标为已补全</button>
                <button type="button" id="auditEnrichAllBtn" class="btn xs primary">重查与补全</button>
              </div>
            </div>
          `;
          innerHtml = guideBar + cached.map((w) => `
            <div class="audit-item-wrap">
              ${renderWorkCardHtml(w)}
              <div class="audit-item-actions" style="justify-content:flex-end;">
                <button type="button" class="text-btn" data-audit-enrich="${w.id}">重查 DLsite</button>
                <button type="button" class="text-btn ok" data-audit-done="${w.id}">标为已补全</button>
              </div>
            </div>
          `).join("");
          if (ck.count > cached.length) {
            innerHtml += `<div class="total-label" style="text-align:center;padding:4px 0;">仅展示前 ${cached.length} 条（共 ${ck.count} 条）</div>`;
          }
        } else {
          innerHtml = cached.map((w) => renderWorkCardHtml(w)).join("");
          if (ck.count > cached.length) {
            innerHtml += `<div class="total-label" style="text-align:center;padding:4px 0;">仅展示前 ${cached.length} 条（共 ${ck.count} 条）</div>`;
          }
        }
      }
      return `
        <div class="audit-group">
          <div class="audit-head" data-tog-issue="${ck.key}">
            <div style="min-width:0;flex:1;">
              <div class="va-name">${ck.label}（${ck.count}）</div>
              <div class="va-sub">${ck.hint}</div>
            </div>
            <span class="text-btn">${isOpen ? "收起" : "展开"}</span>
          </div>
          ${isOpen ? `<div class="audit-body">${innerHtml}</div>` : ""}
        </div>
      `;
    }).join("");

    body.querySelectorAll("[data-tog-issue]").forEach((el) => {
      el.addEventListener("click", () => {
        const key = el.dataset.togIssue;
        if (state.expandedIssue === key) {
          state.expandedIssue = "";
          renderAudit();
        } else {
          state.expandedIssue = key;
          renderAudit();
          loadExpandedIssue(key).catch((e) => showToast(e.message));
        }
      });
    });
    body.querySelectorAll(".work-card").forEach((el) => {
      el.addEventListener("click", () => openEditSheet(Number(el.dataset.id)));
    });
    const markAllDoneBtn = $("auditMarkAllDoneBtn");
    if (markAllDoneBtn) {
      markAllDoneBtn.addEventListener("click", async () => {
        try {
          const r = await api("/api/tg-admin/dlsite-mark-all-done", { method: "POST", body: "{}" });
          showToast(`已将 ${r.updated || 0} 部作品持久标为已补全`);
          await Promise.all([refreshSystem(), loadWorks(state.page)]);
          await loadExpandedIssue("dlsite_missing");
        } catch (e) { showToast(e.message); }
      });
    }
    const enrichAllBtn = $("auditEnrichAllBtn");
    if (enrichAllBtn) {
      enrichAllBtn.addEventListener("click", async () => {
        try {
          showToast("正在批量重查 DLsite...");
          const r = await api("/api/tg-admin/enrich-pending?include_failed=true", { method: "POST", body: "{}" });
          showToast(`重查完成：命中 ${r.done || 0} / 未命中 ${r.not_found || 0}`);
          await Promise.all([refreshSystem(), loadWorks(state.page)]);
          if (state.expandedIssue) await loadExpandedIssue(state.expandedIssue);
        } catch (e) { showToast(e.message); }
      });
    }
    body.querySelectorAll("[data-audit-enrich]").forEach((btn) => {
      btn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        try {
          showToast("正在查询 DLsite...");
          await api(`/api/tg-admin/works/${btn.dataset.auditEnrich}/enrich`, { method: "POST", body: "{}" });
          showToast("已补全 DLsite 元数据");
          await Promise.all([refreshSystem(), loadWorks(state.page)]);
          await loadExpandedIssue("dlsite_missing");
        } catch (e) { showToast(e.message); }
      });
    });
    body.querySelectorAll("[data-audit-done]").forEach((btn) => {
      btn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        try {
          await api(`/api/tg-admin/works/${btn.dataset.auditDone}`, {
            method: "PATCH",
            body: JSON.stringify({ dlsite_status: "done", manual_edited: true, sync_channel: false }),
          });
          showToast("已标为手动补全（移出未命中提醒）");
          await Promise.all([refreshSystem(), loadWorks(state.page)]);
          await loadExpandedIssue("dlsite_missing");
        } catch (e) { showToast(e.message); }
      });
    });
    return;
  }

  const filterKw = (state.auditFilter || "").trim().toLowerCase();
  const filterBarHtml = `
    <div class="search-row" style="margin-bottom:2px;">
      <div class="input-wrap">
        <input id="auditFilterInput" class="input" placeholder="筛选${state.auditSub === "circles" ? "社团" : "声优"}名称..." value="${escapeHtml(state.auditFilter)}" />
        <button id="clearAuditFilterBtn" class="clear-x ${state.auditFilter ? "show" : ""}" title="清空">×</button>
      </div>
    </div>
  `;

  if (state.auditSub === "circles") {
    const allCircles = f.circle_buckets || [];
    const circles = filterKw
      ? allCircles.filter((c) => String(c.circle_name || "").toLowerCase().includes(filterKw))
      : allCircles;
    $("auditCountLabel").textContent = filterKw ? `${circles.length} / ${allCircles.length} 个社团` : `${allCircles.length} 个社团`;
    body.innerHTML = filterBarHtml + (circles.length
      ? `<div class="va-cards-grid">` + circles.map((c) => `
          <div class="va-card">
            <div class="va-main">
              <div class="va-name">${escapeHtml(c.circle_name)}</div>
              <div class="va-sub">${c.work_count} 部作品（含 ${c.rj_count} 部 RJ）</div>
            </div>
            <button class="text-btn" data-ren-kind="circle" data-ren-name="${escapeHtml(c.circle_name)}">改名/合并</button>
          </div>
        `).join("") + `</div>`
      : `<div class="empty">${filterKw ? "无匹配社团" : "暂无社团记录"}</div>`);
  } else {
    const allVasRaw = (f.all_va_counts && f.all_va_counts.length)
      ? f.all_va_counts
      : (f.known_vas || []).map((name) => ({ va_name: name, work_count: null }));
    const allVas = filterKw
      ? allVasRaw.filter((v) => String(v.va_name || "").toLowerCase().includes(filterKw))
      : allVasRaw;
    const aliases = state.vaAliases || [];
    $("auditCountLabel").textContent = `${allVasRaw.length} 位声优 · ${aliases.length} 条别名`;
    const aliasRowsHtml = aliases.length
      ? aliases.map((al) => `
          <div class="slot-row" style="margin-bottom:6px;">
            <div style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">
              <span>${escapeHtml(al.alias_name)}</span>
              <span class="txt-muted"> → </span>
              <strong>${escapeHtml(al.canonical_name)}</strong>
            </div>
            <button class="text-btn muted" data-del-alias="${escapeHtml(al.alias_key)}">删除</button>
          </div>
        `).join("")
      : `<div class="total-label" style="margin-bottom:8px;">暂无长期别名规则，可在下方预设（新稿自动归类）</div>`;
    const aliasHtml = `
      <div class="panel" style="margin-bottom:2px;">
        <div class="panel-title"><span>声优别名规则（${aliases.length}）</span></div>
        ${aliasRowsHtml}
        <div class="inline-add" style="margin-top:6px;">
          <input id="aliasOldInput" class="input" placeholder="别名/马甲" />
          <input id="aliasNewInput" class="input" placeholder="归并正式名" />
          <button type="button" id="addAliasRuleBtn" class="btn sm">记住</button>
        </div>
      </div>
    `;
    body.innerHTML = filterBarHtml + aliasHtml + (allVas.length
      ? `<div class="va-cards-grid">` + allVas.map((v) => `
          <div class="va-card">
            <div class="va-main">
              <div class="va-name">${escapeHtml(v.va_name)}</div>
              <div class="va-sub">${v.work_count !== null ? `跨全部作品关联 ${v.work_count} 部` : "声优索引"}</div>
            </div>
            <button class="text-btn" data-ren-kind="va" data-ren-name="${escapeHtml(v.va_name)}">改名/合并</button>
          </div>
        `).join("") + `</div>`
      : `<div class="empty">${filterKw ? "无匹配声优" : "暂无声优记录"}</div>`);
  }

  const afInp = $("auditFilterInput");
  if (afInp) {
    afInp.addEventListener("input", (e) => {
      const pos = e.target.selectionStart;
      state.auditFilter = e.target.value;
      renderAudit();
      const nextInp = $("auditFilterInput");
      if (nextInp) {
        nextInp.focus();
        try { nextInp.setSelectionRange(pos, pos); } catch {}
      }
    });
  }
  const clearAf = $("clearAuditFilterBtn");
  if (clearAf) {
    clearAf.addEventListener("click", () => {
      state.auditFilter = "";
      renderAudit();
    });
  }
  const addAliasBtn = $("addAliasRuleBtn");
  if (addAliasBtn) {
    addAliasBtn.addEventListener("click", async () => {
      const oldVal = ($("aliasOldInput")?.value || "").trim();
      const newVal = ($("aliasNewInput")?.value || "").trim();
      if (!oldVal || !newVal) return showToast("请同时填写别名与正式声优名");
      if (oldVal === newVal) return showToast("别名和正式名不能相同");
      try {
        const res = await api("/api/tg-admin/entities/rename", {
          method: "POST",
          body: JSON.stringify({
            kind: "va",
            old_name: oldVal,
            new_name: newVal,
            remember_alias: true,
          }),
        });
        state.facets = res.facets || state.facets;
        state.vaAliases = res.va_aliases || state.vaAliases || [];
        showToast(`已记住别名：${oldVal} → ${newVal}` + (res.affected ? `（同步 ${res.affected} 部）` : ""));
        renderAudit();
        await loadWorks(state.page);
      } catch (e) { showToast(e.message); }
    });
  }

  body.querySelectorAll("[data-ren-kind]").forEach((btn) => {
    btn.addEventListener("click", () => openRenameSheet(btn.dataset.renKind, btn.dataset.renName));
  });
  body.querySelectorAll("[data-del-alias]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      try {
        const r = await api(`/api/tg-admin/va-aliases/${encodeURIComponent(btn.dataset.delAlias)}`, { method: "DELETE" });
        state.vaAliases = r.items || [];
        showToast("已删除该声优别名规则");
        renderAudit();
      } catch (e) { showToast(e.message); }
    });
  });
}

function renderSystem() {
  const sys = state.system;
  if (!sys) return;
  const c = sys.counts || {};
  const trf = sys.traffic || {};
  const host = sys.host || {};
  const rt = sys.runtime || {};

  $("kpiRj").textContent = c.rj_works_count ?? 0;
  $("kpiRjSub").textContent = c.total_duration_sec ? `总时长 ${fmtDur(c.total_duration_sec)}` : "已归档番剧与音声";
  $("kpiNonRj").textContent = c.non_rj_works_count ?? 0;
  $("kpiNonRjSub").textContent = c.total_media_bytes ? `总库容 ${fmtBytes(c.total_media_bytes)}` : "按声优自动聚合";
  $("kpiTracks").textContent = c.tracks_count ?? 0;
  $("kpiTracksSub").textContent = `${c.vas_count || 0} 声优 · ${c.circles_count || 0} 社团`;
  $("kpiPending").textContent = c.dlsite_pending ?? 0;
  $("kpiPendingSub").textContent = c.dlsite_failed ? `抓取失败 ${c.dlsite_failed} 部` : "元数据队列正常";

  $("kpiTraffic").textContent = fmtBytes(trf.total_read_bytes || 0);
  $("kpiTrafficSub").textContent = `${trf.total_reads || 0} 块 · 当前并发 ${trf.active_streams || 0}`;
  const rssLabel = host.process_rss_bytes ? fmtBytes(host.process_rss_bytes) : "-";
  $("kpiHost").textContent = rssLabel;
  $("kpiHostSub").textContent = `数据库 ${fmtBytes((host.db_bytes || 0) + (host.wal_bytes || 0))}`;

  $("opsUptimePill").textContent = `已运行 ${fmtUptime(host.uptime_sec || 0)}`;
  $("opsSubtitle").textContent = [
    `在线节点 ${trf.connected_slots || 0}/${(sys.slots || []).length}`,
    trf.cooling_slots ? `限流冷却 ${trf.cooling_slots}` : "全节点畅通",
    trf.total_floods ? `累计限流 ${trf.total_floods}` : null,
    c.tags_count ? `内容标签 ${c.tags_count}` : null,
  ].filter(Boolean).join(" · ");

  $("syncStatusTag").textContent = sys.sync_running ? "频道同步中..." : "";
  $("cleanupDraftsBtn").textContent = `清理空草稿 (${c.draft_works_count ?? 0})`;
  if ($("syncWatermarkSpan")) {
    $("syncWatermarkSpan").textContent = c.channel_last_msg_id ? `同步水位 #${c.channel_last_msg_id}` : "同步水位 -";
  }
  if ($("runtimePyBadge")) {
    $("runtimePyBadge").textContent = `Python ${host.python_version || "3.12"}`;
  }

  const slots = sys.slots || [];
  const cache = sys.cache || {};
  const ramPct = Math.min(100, Math.round(((cache.stream_ram?.bytes || 0) / Math.max(1, cache.stream_ram?.max_bytes || 1)) * 100));
  const diskPct = Math.min(100, Math.round(((cache.stream_disk?.bytes || 0) / Math.max(1, cache.stream_disk?.max_bytes || 1)) * 100));
  const hostPct = Math.min(100, Math.round(((host.disk_used_bytes || 0) / Math.max(1, host.disk_total_bytes || 1)) * 100));
  const poolHealthPct = slots.length ? Math.round(((trf.connected_slots || 0) / slots.length) * 100) : 0;

  const _ring = (pct, cls, centerTxt, label, sub) => {
    const circ = 113.1;
    const off = (circ * (1 - Math.max(0, Math.min(100, pct)) / 100)).toFixed(2);
    return `
      <div class="gauge-card">
        <div class="gauge-ring">
          <svg viewBox="0 0 46 46">
            <circle class="gauge-bg" cx="23" cy="23" r="18"></circle>
            <circle class="gauge-fg ${cls}" cx="23" cy="23" r="18" stroke-dasharray="${circ}" stroke-dashoffset="${off}"></circle>
          </svg>
          <div class="gauge-center">${escapeHtml(centerTxt)}</div>
        </div>
        <div class="gauge-info">
          <div class="gauge-label">${label}</div>
          <div class="gauge-sub">${escapeHtml(sub)}</div>
        </div>
      </div>
    `;
  };
  if ($("opsGaugeGrid")) {
    $("opsGaugeGrid").innerHTML = [
      _ring(poolHealthPct, "ok", `${trf.connected_slots || 0}/${slots.length}`, "节点池在线", trf.active_streams ? `${trf.active_streams} 流并发中` : "全节点就绪"),
      _ring(ramPct, "", `${ramPct}%`, "内存头保护", `${fmtBytes(cache.stream_ram?.bytes || 0)}`),
      _ring(diskPct, "blue", `${diskPct}%`, "流媒体磁盘", `${cache.stream_disk?.entries || 0} 个分块`),
      _ring(hostPct, "warn", `${hostPct}%`, "宿主机存储", `余 ${fmtBytes(host.disk_free_bytes || 0)}`),
    ].join("");
  }

  const botBytes = slots.filter((s) => s.is_bot).reduce((acc, s) => acc + Number(s.read_bytes || 0), 0);
  const userBytes = slots.filter((s) => !s.is_bot).reduce((acc, s) => acc + Number(s.read_bytes || 0), 0);
  const totalBytes = botBytes + userBytes;
  if ($("poolShareBots") && $("poolShareUser") && $("poolShareText")) {
    if (totalBytes > 0) {
      const bPct = Math.round((botBytes / totalBytes) * 100);
      const uPct = 100 - bPct;
      $("poolShareBots").style.width = `${bPct}%`;
      $("poolShareUser").style.width = `${uPct}%`;
      $("poolShareText").textContent = `Bot 分流 ${bPct}% (${fmtBytes(botBytes)}) · User ${uPct}% (${fmtBytes(userBytes)})`;
    } else {
      $("poolShareBots").style.width = "0%";
      $("poolShareUser").style.width = "0%";
      $("poolShareText").textContent = "等待取流请求 · 多 Bot 池待命中";
    }
  }

  const botTotal = slots.filter((s) => s.is_bot).length;
  const userTotal = slots.filter((s) => !s.is_bot).length;
  $("poolTitleSpan").textContent = `TG ${userTotal}+${botTotal} 节点池`;
  const ribbon = $("poolHealthRibbon");
  if (ribbon) {
    if (trf.active_streams > 0) {
      ribbon.className = "ops-pill ok";
      ribbon.textContent = `传输中 · ${trf.active_streams} 并发`;
    } else if (trf.cooling_slots > 0) {
      ribbon.className = "ops-pill warn";
      ribbon.textContent = `${trf.cooling_slots} 节点冷却中`;
    } else {
      ribbon.className = "ops-pill";
      ribbon.textContent = "待命就绪";
    }
  }

  const maxSlotBytes = Math.max(1, ...slots.map((s) => Number(s.read_bytes || 0)));
  const slotRows = [];
  const cur = sys.curator || {};
  slotRows.push(`
    <div class="slot-card ${cur.connected ? "" : "is-offline"}">
      <div class="slot-top">
        <div style="display:flex;align-items:center;gap:6px;"><span class="dot ${cur.connected ? "" : "off"}" style="margin-right:0;"></span><span class="slot-role-tag admin">Admin</span><span>curator_bot</span></div>
        <span class="ops-pill ${cur.connected ? "ok" : ""}">${cur.connected ? "在线" : "离线"}</span>
      </div>
      <div class="slot-seg-meter">${Array.from({ length: 10 }, (_, idx) => `<span class="slot-seg-cell ${cur.connected && idx < 4 ? "lit admin" : ""}"></span>`).join("")}</div>
      <div class="slot-meta">
        <span>白名单 ${cur.admins_count || 0} 位管理员</span>
        <span>${cur.enabled ? "投稿/后台运行中" : "未启用"}</span>
      </div>
    </div>
  `);
  for (const s of slots) {
    const cls = !s.connected ? "off" : (s.cooldown_sec > 0 ? "warn" : (s.active_streams > 0 ? "pulse" : ""));
    const cardCls = !s.connected ? "is-offline" : (s.cooldown_sec > 0 ? "is-cooling" : (s.active_streams > 0 ? "is-streaming" : ""));
    const roleKind = s.is_bot ? "bot" : "user";
    const roleLabel = s.is_bot ? "Bot" : "User";
    const rightText = !s.connected
      ? "离线"
      : (s.cooldown_sec > 0 ? `冷却 ${s.cooldown_sec}s` : (s.active_streams > 0 ? `并发 ${s.active_streams}` : "空闲"));
    const sharePct = totalBytes > 0 ? Math.round((Number(s.read_bytes || 0) / totalBytes) * 100) : 0;
    const segCount = !s.connected ? 0 : (s.active_streams > 0 ? Math.max(4, Math.min(10, Math.round((Number(s.read_bytes || 0) / maxSlotBytes) * 10))) : (s.read_bytes > 0 ? Math.max(2, Math.round((Number(s.read_bytes || 0) / maxSlotBytes) * 10)) : 1));
    const segHtml = Array.from({ length: 10 }, (_, idx) => {
      const lit = idx < segCount;
      const liveCls = lit && s.active_streams > 0 ? "live" : (lit ? roleKind : "");
      return `<span class="slot-seg-cell ${lit ? "lit " + liveCls : ""}"></span>`;
    }).join("");
    slotRows.push(`
      <div class="slot-card ${cardCls}">
        <div class="slot-top">
          <div style="display:flex;align-items:center;gap:6px;min-width:0;overflow:hidden;"><span class="dot ${cls}" style="margin-right:0;"></span><span class="slot-role-tag ${roleKind}">${roleLabel}</span><span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(s.key)}</span></div>
          <span class="ops-pill ${s.active_streams > 0 ? "active" : (s.cooldown_sec > 0 ? "warn" : "")}">${rightText}</span>
        </div>
        <div class="slot-seg-meter">${segHtml}</div>
        <div class="slot-meta">
          <span>拉取 ${fmtBytes(s.read_bytes || 0)}（${s.reads || 0} 块 · ${sharePct}%）</span>
          <span>${s.floods || s.failures ? `限流 ${s.floods || 0} · 异常 ${s.failures || 0}` : "零故障"}</span>
        </div>
      </div>
    `);
  }
  $("slotList").innerHTML = slotRows.join("");
  const blocks = [
    {
      label: "流媒体内存缓存 · 第 0 块头保护",
      cur: cache.stream_ram?.bytes || 0,
      max: cache.stream_ram?.max_bytes || 1,
      sub: `当前常驻 ${cache.stream_ram?.entries || 0} 个热分块`,
      barCls: "",
    },
    {
      label: "流媒体磁盘缓存",
      cur: cache.stream_disk?.bytes || 0,
      max: cache.stream_disk?.max_bytes || 1,
      sub: `本地 LRU ${cache.stream_disk?.entries || 0} 块`,
      barCls: "",
    },
    {
      label: "作品封面缓存（内存+磁盘）",
      cur: cache.cover?.disk_bytes || 0,
      max: cache.cover?.max_disk_bytes || 1,
      sub: `磁盘 ${cache.cover?.disk_entries || 0} 张 · 内存 ${cache.cover?.mem_entries || 0} 张`,
      barCls: "ok",
    },
    {
      label: "宿主机数据盘占存",
      cur: host.disk_used_bytes || 0,
      max: host.disk_total_bytes || 1,
      sub: `剩余可用 ${fmtBytes(host.disk_free_bytes || 0)} · DB ${fmtBytes((host.db_bytes || 0) + (host.wal_bytes || 0))}`,
      barCls: "warn",
    },
  ];
  $("cacheBars").innerHTML = blocks.map((b) => {
    const pct = Math.min(100, Math.round((b.cur / Math.max(1, b.max)) * 100));
    return `
      <div class="cache-card">
        <div class="cache-head"><span>${b.label}</span><strong>${pct}%</strong></div>
        <div class="bar"><div class="bar-fill ${b.barCls}" style="width:${pct}%"></div></div>
        <div class="cache-sub">${fmtBytes(b.cur)} / ${fmtBytes(b.max)} · ${b.sub}</div>
      </div>
    `;
  }).join("");

  if (rt.default_cover_configured && state.coverToken) {
    $("defaultCoverPreview").src = `/api/tg-admin/default-cover?token=${encodeURIComponent(state.coverToken)}`;
    $("defaultCoverStatus").textContent = "已配置自定义默认兜底封面";
  } else {
    $("defaultCoverPreview").src = BRAND_WITCH_URL;
    $("defaultCoverStatus").textContent = "使用内置女巫默认封面";
  }
  const policyParts = [];
  if (rt.dlsite_overwrite_title) policyParts.push("DLsite 覆盖标题");
  if (rt.dlsite_prefer_channel_cover) policyParts.push("优先频道图");
  if (c.no_cover_count) policyParts.push(`兜底封面 ${c.no_cover_count} 部`);
  $("runtimeSummaryLine").textContent = [
    `标志：${rt.alias_tag || "-"}`,
    `分块 ${rt.stream_chunk_size_kb || 0} KB × ${rt.stream_prefetch_blocks || 0} 预读`,
    `DLsite ${rt.dlsite_enabled ? "启用" : "关闭"}`,
    ...policyParts,
  ].join(" · ");
}

async function refreshSystem() {
  const data = await api("/api/tg-admin/system");
  state.facets = data.facets || state.facets;
  state.vaAliases = data.va_aliases || state.vaAliases || [];
  state.system = data.system || state.system;
  renderSystem();
  renderAudit();
}

async function openEditSheet(workId) {
  let w;
  try {
    w = await api(`/api/tg-admin/works/${workId}`);
  } catch (err) {
    showToast(err.message);
    return;
  }
  state.editing = w;
  state.forceShowRjBox = Boolean(w.rj_code);
  state.editVas = [...(w.vas || [])];
  state.editTags = [...(w.tags || [])];
  state.editNsfw = Boolean(w.nsfw);
  state.coverAction = "keep";
  state.editDirMode = w.dir_mode || "auto";
  state.showAllTracks = false;
  state.renamingTrackIdx = null;
  state.showCircleSuggest = false;
  state.showVaSuggest = false;
  state.showTagSuggest = false;

  $("editTitle").value = w.title || "";
  $("editRj").value = w.rj_code || "";
  $("editReleaseDate").value = w.release_date || "";
  $("editCircle").value = w.circle_name || "";
  $("editDirFolderName").value = w.dir_folder_name || "";
  $("newVaInput").value = "";
  $("newTagInput").value = "";
  $("delChannelCheck").checked = false;
  $("syncChannelCheck").checked = true;
  $("deleteActionRow").classList.remove("hidden");
  $("deleteConfirmBox").classList.add("hidden");
  $("audioPreviewBox").classList.add("hidden");
  $("audioPlayer").pause();
  $("audioPlayer").removeAttribute("src");
  $("audioPlayer").classList.add("hidden");
  $("videoPlayer").pause();
  $("videoPlayer").removeAttribute("src");
  $("videoPlayer").classList.add("hidden");

  syncEditVisuals();
  renderEditChips();
  renderTrackList();
  $("editBackdrop").classList.add("open");
  syncSwipeLock();
}

function syncEditVisuals() {
  const w = state.editing;
  if (!w) return;
  const rjTyped = $("editRj").value.trim().toUpperCase();
  const showRj = state.forceShowRjBox || Boolean(rjTyped);
  $("rjBindHintRow").classList.toggle("hidden", showRj);
  $("rjFieldsBox").classList.toggle("hidden", !showRj);
  $("enrichWorkBtn").classList.toggle("hidden", !rjTyped);
  if ($("markDlsiteDoneBtn")) {
    $("markDlsiteDoneBtn").classList.toggle("hidden", !(rjTyped && w.dlsite_status && w.dlsite_status !== "done"));
  }
  $("editSheetHeading").textContent = showRj ? "编辑 RJ 作品" : "编辑无番号归档";

  const effectiveOv = state.coverAction !== "keep" ? state.coverAction : "";
  $("editCoverImg").src = `${coverUrl(w.id, effectiveOv)}&t=${Date.now()}`;
  const metaBits = [
    `ID ${w.id}`,
    `${w.audio_count} 音轨`,
    `${w.video_count} 视频`,
  ];
  if (w.subtitle_count) metaBits.push(`${w.subtitle_count} 字幕`);
  metaBits.push(fmtDur(w.duration));
  if (w.msg_ids && w.msg_ids.length) metaBits.push(`频道 ${w.msg_ids.length} 条`);
  if (w.manual_edited) metaBits.push("已人工锁定");
  $("editMetaLine").textContent = metaBits.join(" · ");

  const coverMap = { photo: "频道自传图", dlsite: "DLsite 官方图", thumb: "音轨/视频自带图", default: "本地默认兜底" };
  const previewModeMap = { own: w.own_cover_kind === "photo" ? "频道自传图" : "自带封面", dlsite: "DLsite 官方图", default: "本地默认兜底" };
  const covDesc = state.coverAction !== "keep"
    ? `${previewModeMap[state.coverAction] || "预览中"}（待保存）`
    : (coverMap[w.cover_mode] || "默认兜底");
  $("editCoverNote").textContent = `当前封面：${covDesc}`;

  const opts = [];
  if (w.has_own_cover) opts.push({ key: "own", label: "自带封面" });
  if (w.has_dlsite_cover) opts.push({ key: "dlsite", label: "DLsite 图" });
  opts.push({ key: "default", label: "默认兜底" });

  const selectedCov = state.coverAction !== "keep"
    ? state.coverAction
    : (w.cover_mode === "dlsite" ? "dlsite" : (w.cover_mode === "default" ? "default" : "own"));
  const seg = $("coverSeg");
  if (opts.length <= 1) {
    seg.classList.add("hidden");
    seg.innerHTML = "";
  } else {
    seg.classList.remove("hidden");
    seg.innerHTML = opts.map((opt) => `
      <button type="button" data-cov="${opt.key}" class="cover-seg-btn ${selectedCov === opt.key ? "active" : ""}">${opt.label}</button>
    `).join("");
    seg.querySelectorAll("[data-cov]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.coverAction = btn.dataset.cov;
        syncEditVisuals();
        showToast(`已预览「${btn.textContent}」，点保存修改生效`);
      });
    });
  }

  $("ageR18Btn").classList.toggle("active", state.editNsfw);
  $("ageGenBtn").classList.toggle("active", !state.editNsfw);

  const dirCard = $("dirModeCard");
  const showDirCard = !showRj || state.editDirMode !== "auto";
  dirCard.classList.toggle("hidden", !showDirCard);
  const dm = state.editDirMode || "auto";
  document.querySelectorAll("[data-dir-mode]").forEach((b) => b.classList.toggle("active", b.dataset.dirMode === dm));
  $("dirFolderWrap").classList.toggle("hidden", dm !== "subfolder");
  const folderVal = $("editDirFolderName").value.trim();
  const dmDesc = dm === "flat"
    ? "声优下平铺"
    : (dm === "subfolder" ? `子文件夹：${folderVal || $("editTitle").value.trim() || "沿用标题"}` : "按多轨自动判断");
  $("dirModeHint").textContent = dmDesc;
}

function truncateText(text, maxLen = 10) {
  const s = String(text || "").trim();
  if (!s) return "";
  return s.length > maxLen ? `${s.slice(0, maxLen)}...` : s;
}

function syncCircleHeader() {
  const val = $("editCircle").value.trim();
  $("circleStatusTag").textContent = val ? `· ${truncateText(val, 10)}` : "· 未填";
  $("clearCircleBtn").classList.toggle("hidden", !val);
}

function renderEditChips() {
  syncCircleHeader();
  $("circleSuggestWrap").classList.toggle("hidden", !state.showCircleSuggest);
  $("toggleCircleSuggestBtn").textContent = state.showCircleSuggest ? "收起推荐" : "常用社团";
  const circles = (state.facets.known_circles || []).slice(0, 10);
  $("circleSuggestChips").innerHTML = circles.length
    ? circles.map((c) => {
        const isCur = $("editCircle").value.trim() === c;
        return `<button type="button" class="chip-suggest ${isCur ? "cur-circle" : ""}" data-pick-circle="${escapeHtml(c)}">${escapeHtml(c)}</button>`;
      }).join("")
    : `<span class="total-label">暂无社团记录</span>`;
  $("circleSuggestChips").querySelectorAll("[data-pick-circle]").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("editCircle").value = btn.dataset.pickCircle || "";
      renderEditChips();
    });
  });

  $("vaCountBadge").textContent = `${state.editVas.length} 位`;
  $("vaSuggestWrap").classList.toggle("hidden", !state.showVaSuggest);
  $("toggleVaSuggestBtn").textContent = state.showVaSuggest ? "收起选用" : "快捷选用";
  $("editVaChips").innerHTML = state.editVas.length
    ? state.editVas.map((v, i) => `
        <span class="chip-va">
          <span class="dot accent" style="width:6px;height:6px;margin-right:0;"></span>
          ${escapeHtml(v)}
          <button type="button" data-rm-va="${i}">×</button>
        </span>
      `).join("")
    : `<span class="total-label">未分配声优</span>`;
  $("editVaChips").querySelectorAll("[data-rm-va]").forEach((btn) => {
    btn.addEventListener("click", () => { state.editVas.splice(Number(btn.dataset.rmVa), 1); renderEditChips(); });
  });
  const knownVas = (state.facets.known_vas || []).filter((v) => !state.editVas.includes(v)).slice(0, 10);
  $("vaSuggestChips").innerHTML = knownVas.length
    ? knownVas.map((v) => `<button type="button" class="chip-suggest" data-add-va="${escapeHtml(v)}">+ ${escapeHtml(v)}</button>`).join("")
    : `<span class="total-label">无更多候选声优</span>`;
  $("vaSuggestChips").querySelectorAll("[data-add-va]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const val = btn.dataset.addVa;
      if (val && !state.editVas.includes(val)) { state.editVas.push(val); renderEditChips(); }
    });
  });

  $("tagCountBadge").textContent = `${state.editTags.length} 个`;
  $("clearTagsBtn").classList.toggle("hidden", !state.editTags.length);
  $("tagSuggestWrap").classList.toggle("hidden", !state.showTagSuggest);
  $("toggleTagSuggestBtn").textContent = state.showTagSuggest ? "收起推荐" : "常用标签";
  $("editTagChips").innerHTML = state.editTags.length
    ? state.editTags.map((t, i) => `
        <span class="chip-tag">
          <span class="txt-ok" style="font-weight:700;">#</span>${escapeHtml(t)}
          <button type="button" data-rm-tag="${i}">×</button>
        </span>
      `).join("")
    : `<span class="total-label">暂无内容标签</span>`;
  $("editTagChips").querySelectorAll("[data-rm-tag]").forEach((btn) => {
    btn.addEventListener("click", () => { state.editTags.splice(Number(btn.dataset.rmTag), 1); renderEditChips(); });
  });
  const knownTags = (state.facets.known_tags || []).filter((t) => !state.editTags.includes(t)).slice(0, 10);
  $("tagSuggestChips").innerHTML = knownTags.length
    ? knownTags.map((t) => `<button type="button" class="chip-suggest" data-add-tag="${escapeHtml(t)}"># ${escapeHtml(t)}</button>`).join("")
    : `<span class="total-label">无更多常用标签</span>`;
  $("tagSuggestChips").querySelectorAll("[data-add-tag]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const val = btn.dataset.addTag;
      if (val && !state.editTags.includes(val)) { state.editTags.push(val); renderEditChips(); }
    });
  });
}

function renderTrackList() {
  const w = state.editing;
  if (!w) return;
  const tracks = w.tracks || [];
  $("trackCountSpan").textContent = String(tracks.length);
  const togBtn = $("toggleTracksBtn");
  togBtn.classList.toggle("hidden", tracks.length <= 5);
  togBtn.textContent = state.showAllTracks ? "收起多余音轨" : `展开全部 (${tracks.length})`;

  const box = $("trackListBox");
  if (!tracks.length) {
    box.innerHTML = `<div class="total-label">暂无媒体记录</div>`;
    return;
  }
  const visible = (!state.showAllTracks && tracks.length > 5) ? tracks.slice(0, 4) : tracks;
  box.innerHTML = visible.map((tr) => {
    const editing = state.renamingTrackIdx === tr.file_index;
    return `
      <div class="track-row">
        <div class="track-main">
          <div class="track-info">
            <div class="track-name">${escapeHtml(tr.title)}</div>
            <div class="track-sub">${escapeHtml((tr.ext || tr.media_kind).toUpperCase())} · ${fmtBytes(tr.size)}${tr.duration ? " · " + fmtDur(tr.duration) : ""}</div>
          </div>
          <div class="track-btns">
            ${(tr.media_kind === "audio" || tr.media_kind === "video") ? `<button type="button" class="text-btn" data-play-idx="${tr.file_index}" data-play-kind="${escapeHtml(tr.media_kind)}" data-play-title="${escapeHtml(tr.title)}">${tr.media_kind === "video" ? "播放" : "试听"}</button>` : ""}
            <button type="button" class="text-btn muted" data-ren-idx="${tr.file_index}">改名</button>
            <button type="button" class="text-btn danger" data-del-idx="${tr.file_index}">删除</button>
          </div>
        </div>
        ${editing ? `
          <div class="inline-ren-row">
            <input id="inlineRenInput_${tr.file_index}" class="input" value="${escapeHtml(tr.title)}" />
            <button type="button" class="btn xs primary" data-save-ren="${tr.file_index}">保存</button>
            <button type="button" class="btn xs" data-cancel-ren="1">取消</button>
          </div>
        ` : ""}
      </div>
    `;
  }).join("");

  box.querySelectorAll("[data-play-idx]").forEach((btn) => {
    btn.addEventListener("click", () => {
      playWorkTrack(w, Number(btn.dataset.playIdx));
    });
  });

  box.querySelectorAll("[data-ren-idx]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.renamingTrackIdx = Number(btn.dataset.renIdx);
      renderTrackList();
      const inp = $(`inlineRenInput_${state.renamingTrackIdx}`);
      if (inp) inp.focus();
    });
  });

  box.querySelectorAll("[data-cancel-ren]").forEach((btn) => {
    btn.addEventListener("click", () => { state.renamingTrackIdx = null; renderTrackList(); });
  });

  box.querySelectorAll("[data-save-ren]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const idx = Number(btn.dataset.saveRen);
      const inp = $(`inlineRenInput_${idx}`);
      const next = inp ? inp.value.trim() : "";
      if (!next) return showToast("文件名不能为空");
      try {
        const res = await api(`/api/tg-admin/works/${w.id}/tracks/${idx}`, {
          method: "PATCH",
          body: JSON.stringify({ title: next }),
        });
        state.editing = res.item;
        state.renamingTrackIdx = null;
        renderTrackList();
        showToast("已修改轨道名称");
        await loadWorks(state.page);
      } catch (e) { showToast(e.message); }
    });
  });

  box.querySelectorAll("[data-del-idx]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const idx = Number(btn.dataset.delIdx);
      const delChan = $("delChannelCheck").checked;
      if (!confirm(delChan ? "确认移除该条轨道并删除频道消息？" : "确认从本作品中移除该条轨道？")) return;
      try {
        const res = await api(`/api/tg-admin/works/${w.id}/tracks/${idx}?delete_channel=${delChan}`, { method: "DELETE" });
        if (res.work_deleted) {
          showToast("最后一条媒体已移除，空作品已清理");
          closeEditSheet();
        } else {
          state.editing = res.item;
          renderTrackList();
          showToast("已移除该轨道");
        }
        await Promise.all([refreshSystem(), loadWorks(state.page)]);
        if (state.tab === "audit" && state.expandedIssue) await loadExpandedIssue(state.expandedIssue);
      } catch (e) { showToast(e.message); }
    });
  });
}

function addTokens(inputEl, targetList) {
  const raw = inputEl.value.trim();
  if (!raw) return;
  for (const part of raw.split(/[,，、/\s]+/)) {
    const clean = part.trim().replace(/^#/, "");
    if (clean && !targetList.includes(clean)) targetList.push(clean);
  }
  inputEl.value = "";
  renderEditChips();
}

function stopMediaPreview() {
  const a = $("audioPlayer");
  const v = $("videoPlayer");
  a.pause(); a.removeAttribute("src"); a.classList.add("hidden");
  v.pause(); v.removeAttribute("src"); v.classList.add("hidden");
  $("audioPreviewBox").classList.add("hidden");
}

function fmtClock(sec) {
  sec = Math.max(0, Math.floor(Number(sec || 0)));
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function stopGlobalPlayer() {
  const a = $("globalAudioEl");
  const v = $("globalVideoEl");
  a.pause(); a.removeAttribute("src");
  v.pause(); v.removeAttribute("src");
  $("videoModal").classList.remove("open");
  $("nowPlayingBackdrop").classList.remove("open");
  $("miniPlayerBar").classList.add("hidden");
  $("lyricsPanel").classList.add("hidden");
  document.body.classList.remove("has-player");
  state.player = { work: null, queue: [], pos: -1, speed: 1.0, npTab: "queue", lyrics: [], lyricsRaw: "", lyricsVisible: false, activeLyricIdx: -1 };
}

function updateMediaSessionMetadata(work, tr, covSrc) {
  if (!("mediaSession" in navigator)) return;
  try {
    navigator.mediaSession.metadata = new MediaMetadata({
      title: tr.title,
      artist: (work.vas && work.vas.length) ? work.vas.join(" / ") : (work.circle_name || "KoeRelay"),
      album: work.title,
      artwork: covSrc ? [{ src: covSrc, sizes: "512x512", type: "image/jpeg" }] : [],
    });
    navigator.mediaSession.setActionHandler("play", () => $("globalAudioEl").play().catch(() => {}));
    navigator.mediaSession.setActionHandler("pause", () => $("globalAudioEl").pause());
    navigator.mediaSession.setActionHandler("previoustrack", () => { if (state.player.pos > 0) playQueueAt(state.player.pos - 1); });
    navigator.mediaSession.setActionHandler("nexttrack", () => { if (state.player.pos + 1 < state.player.queue.length) playQueueAt(state.player.pos + 1); });
  } catch {}
}

function renderNowPlayingPanel() {
  const { work, queue, pos, npTab } = state.player;
  if (!work || pos < 0 || !queue[pos]) return;
  const tr = queue[pos];
  const covSrc = coverUrl(work.id, "", state.coverVersion);
  $("npCoverImg").src = covSrc;
  $("npAmbientBg").src = covSrc;
  $("npTrackTitle").textContent = tr.title;
  $("npWorkTitle").textContent = work.title;
  const metaParts = [work.rj_code || "", (work.vas && work.vas.length) ? work.vas.join(" / ") : (work.circle_name || "")].filter(Boolean);
  $("npSubMeta").textContent = metaParts.join(" · ");
  $("npSpeedBtn").textContent = `${state.player.speed}x`;
  $("npTabQueueBtn").classList.toggle("active", npTab === "queue");
  $("npTabLyricsBtn").classList.toggle("active", npTab === "lyrics");
  $("npQueueBox").classList.toggle("hidden", npTab !== "queue");
  $("npLyricsBox").classList.toggle("hidden", npTab !== "lyrics");

  $("npQueueBox").innerHTML = queue.map((item, i) => `
    <div class="np-q-row ${i === pos ? "active" : ""}" data-np-q="${i}">
      <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${i + 1}. ${escapeHtml(item.title)}</span>
      <span class="txt-muted" style="flex-shrink:0;font-size:11px;">${item.duration ? fmtClock(item.duration) : escapeHtml(item.media_kind)}</span>
    </div>
  `).join("");
  $("npQueueBox").querySelectorAll("[data-np-q]").forEach((el) => {
    el.addEventListener("click", () => playQueueAt(Number(el.dataset.npQ)));
  });
}

function findMatchingLrcTrack(work, mediaTrack) {
  const tracks = work.tracks || [];
  const subs = tracks.filter((t) => (t.media_kind === "subtitle" || t.media_kind === "text") && String(t.ext || "").toLowerCase() === "lrc");
  if (!subs.length) return null;
  const stem = (s) => String(s || "").replace(/\.[^.]+$/, "").trim().toLowerCase();
  const targetStem = stem(mediaTrack.title);
  return subs.find((t) => stem(t.title) === targetStem) || subs[0];
}

async function loadLyricsForCurrent(work, mediaTrack) {
  const btn = $("mpLyricsBtn");
  const lrcTrack = findMatchingLrcTrack(work, mediaTrack);
  state.player.lyrics = [];
  state.player.lyricsRaw = "";
  state.player.activeLyricIdx = -1;
  if (!lrcTrack) {
    btn.classList.add("hidden");
    $("lyricsPanel").classList.add("hidden");
    state.player.lyricsVisible = false;
    renderLyricsLines("");
    return;
  }
  btn.classList.remove("hidden");
  $("lyricsFileLabel").textContent = lrcTrack.title;
  try {
    const res = await api(`/api/tg-admin/works/${work.id}/lyrics/${lrcTrack.file_index}`);
    state.player.lyrics = res.lines || [];
    state.player.lyricsRaw = res.raw || "";
    renderLyricsLines(state.player.lyricsRaw);
  } catch {
    const errHtml = `<div class="total-label">歌词加载失败</div>`;
    $("lyricsScroll").innerHTML = errHtml;
    $("npLyricsBox").innerHTML = errHtml;
  }
}

function renderLyricsLines(rawFallback = "") {
  const targets = [$("lyricsScroll"), $("npLyricsBox")];
  const lines = state.player.lyrics || [];
  const html = !lines.length
    ? (rawFallback
        ? `<div class="lyric-line" style="white-space:pre-wrap;">${escapeHtml(rawFallback)}</div>`
        : `<div class="total-label">暂无同步歌词</div>`)
    : lines.map((ln, i) => `<div class="lyric-line" data-lrc-i="${i}" data-lrc-t="${ln.time}">${escapeHtml(ln.text)}</div>`).join("");

  for (const box of targets) {
    if (!box) continue;
    box.innerHTML = html;
    box.querySelectorAll("[data-lrc-t]").forEach((el) => {
      el.addEventListener("click", () => {
        const t = Number(el.dataset.lrcT || 0);
        $("globalAudioEl").currentTime = t;
        $("globalAudioEl").play().catch(() => {});
      });
    });
  }
}

function syncActiveLyric(curSec) {
  const lines = state.player.lyrics || [];
  if (!lines.length) return;
  let idx = -1;
  for (let i = 0; i < lines.length; i++) {
    if (lines[i].time <= curSec + 0.25) idx = i;
    else break;
  }
  if (idx === state.player.activeLyricIdx) return;
  state.player.activeLyricIdx = idx;
  for (const box of [$("lyricsScroll"), $("npLyricsBox")]) {
    if (!box) continue;
    box.querySelectorAll(".lyric-line").forEach((el, i) => el.classList.toggle("active", i === idx));
    if (idx >= 0 && !box.classList.contains("hidden")) {
      const activeEl = box.querySelector(`.lyric-line[data-lrc-i="${idx}"]`);
      if (activeEl) activeEl.scrollIntoView({ block: "center", behavior: "smooth" });
    }
  }
}

function playQueueAt(pos) {
  const { work, queue } = state.player;
  if (!work || pos < 0 || pos >= queue.length) return;
  state.player.pos = pos;
  const tr = queue[pos];
  const audioEl = $("globalAudioEl");
  const videoEl = $("globalVideoEl");
  audioEl.pause();
  videoEl.pause();

  if (tr.media_kind === "video") {
    audioEl.removeAttribute("src");
    $("miniPlayerBar").classList.add("hidden");
    $("lyricsPanel").classList.add("hidden");
    $("nowPlayingBackdrop").classList.remove("open");
    document.body.classList.remove("has-player");
    $("videoModalTitle").textContent = `${tr.title} · ${work.title}`;
    $("videoModal").classList.add("open");
    videoEl.src = streamUrl(work.id, tr.file_index);
    videoEl.play().catch(() => {});
    return;
  }

  videoEl.removeAttribute("src");
  $("videoModal").classList.remove("open");
  const covSrc = coverUrl(work.id, "", state.coverVersion);
  $("mpCoverImg").src = covSrc;
  $("mpTrackTitle").textContent = tr.title;
  $("mpWorkTitle").textContent = work.title;
  $("mpCurTime").textContent = "00:00";
  $("mpDurTime").textContent = fmtClock(tr.duration || 0);
  $("mpProgressRange").value = "0";
  $("npCurTime").textContent = "00:00";
  $("npDurTime").textContent = fmtClock(tr.duration || 0);
  $("npProgressRange").value = "0";
  $("mpToggleBtn").textContent = "暂停";
  $("npToggleBtn").textContent = "暂停";
  $("miniPlayerBar").classList.remove("hidden");
  document.body.classList.add("has-player");
  audioEl.playbackRate = state.player.speed || 1.0;
  audioEl.src = streamUrl(work.id, tr.file_index);
  audioEl.play().catch(() => { $("mpToggleBtn").textContent = "播放"; $("npToggleBtn").textContent = "播放"; });
  renderNowPlayingPanel();
  updateMediaSessionMetadata(work, tr, covSrc);
  loadLyricsForCurrent(work, tr);
}

function playWorkTrack(work, fileIndex) {
  const queue = (work.tracks || []).filter((t) => t.media_kind === "audio" || t.media_kind === "video");
  if (!queue.length) return showToast("该作品暂无可播放音视频");
  let pos = queue.findIndex((t) => t.file_index === fileIndex);
  if (pos < 0) pos = 0;
  state.player.work = work;
  state.player.queue = queue;
  playQueueAt(pos);
}

async function playWorkById(workId) {
  try {
    const w = await api(`/api/tg-admin/works/${workId}`);
    playWorkTrack(w, -1);
  } catch (e) {
    showToast(e.message);
  }
}

function closeEditSheet() {
  stopMediaPreview();
  $("editBackdrop").classList.remove("open");
  state.editing = null;
  syncSwipeLock();
}

function openRenameSheet(kind, oldName) {
  state.renameTarget = { kind, oldName };
  $("renameTitle").textContent = kind === "va" ? "重命名 / 合并声优" : "重命名 / 合并社团";
  $("renameOldInput").value = oldName;
  $("renameNewInput").value = oldName;
  $("rememberAliasRow").classList.toggle("hidden", kind !== "va");
  $("rememberAliasCheck").checked = kind === "va";
  $("renameBackdrop").classList.add("open");
  syncSwipeLock();
}

function closeRenameSheet() {
  $("renameBackdrop").classList.remove("open");
  state.renameTarget = null;
  syncSwipeLock();
}

function _stopSysAutoPoll() {
  if (state.sysPollTimer) {
    clearInterval(state.sysPollTimer);
    state.sysPollTimer = null;
  }
}

function _syncAutoPollBtn() {
  const btn = $("sysAutoPollBtn");
  if (!btn) return;
  btn.textContent = state.sysAutoPoll ? "实时监测：开" : "实时监测：关";
  btn.classList.toggle("primary", state.sysAutoPoll);
}

function switchTab(name) {
  state.tab = name;
  document.querySelectorAll(".tab-btn").forEach((b) => b.classList.toggle("active", b.dataset.tab === name));
  $("tabWorks").classList.toggle("hidden", name !== "works");
  $("tabAudit").classList.toggle("hidden", name !== "audit");
  $("tabSystem").classList.toggle("hidden", name !== "system");
  if (name === "system" || name === "audit") refreshSystem().catch(() => {});
  if (name !== "system") _stopSysAutoPoll();
  else if (state.sysAutoPoll && !state.sysPollTimer) {
    state.sysPollTimer = setInterval(() => refreshSystem().catch(() => {}), 5000);
  }
}

document.querySelectorAll(".tab-btn").forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));
document.querySelectorAll("[data-scope]").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.scope = btn.dataset.scope;
    state.activeVa = "";
    document.querySelectorAll("[data-scope]").forEach((b) => b.classList.toggle("active", b.dataset.scope === state.scope));
    loadWorks(1).catch((e) => showToast(e.message));
  });
});
document.querySelectorAll("[data-audit]").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.auditSub = btn.dataset.audit;
    document.querySelectorAll("[data-audit]").forEach((b) => b.classList.toggle("active", b.dataset.audit === state.auditSub));
    renderAudit();
  });
});

$("sortSelect").addEventListener("change", (e) => { state.sort = e.target.value; loadWorks(1).catch((err) => showToast(err.message)); });
let searchTimer = null;
$("searchInput").addEventListener("input", (e) => {
  state.q = e.target.value.trim();
  $("clearSearchBtn").classList.toggle("show", Boolean(state.q));
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    if (state.scope === "non_rj") renderWorks();
    else loadWorks(1).catch((err) => showToast(err.message));
  }, 240);
});
$("clearSearchBtn").addEventListener("click", () => {
  $("searchInput").value = "";
  state.q = "";
  $("clearSearchBtn").classList.remove("show");
  if (state.scope === "non_rj") renderWorks();
  else loadWorks(1).catch((err) => showToast(err.message));
});

$("prevPageBtn").addEventListener("click", () => state.page > 1 && loadWorks(state.page - 1));
$("nextPageBtn").addEventListener("click", () => loadWorks(state.page + 1));

$("vaBackBtn").addEventListener("click", () => { state.activeVa = ""; state.activeVaDetail = null; loadWorks(1); });
$("vaRenameBtn").addEventListener("click", () => { if (state.activeVa) openRenameSheet("va", state.activeVa); });
$("vaMergeBtn").addEventListener("click", async () => {
  if (!state.activeVa) return;
  try {
    const res = await api(`/api/tg-admin/voices/merge?name=${encodeURIComponent(state.activeVa)}`, { method: "POST", body: "{}" });
    state.facets = res.facets || state.facets;
    showToast(res.merged ? `已合并 ${res.merged_works} 条纯音频为统一合集` : "无需合并");
    await Promise.all([refreshSystem(), loadWorks(1)]);
  } catch (e) { showToast(e.message); }
});

$("editBackdrop").addEventListener("click", closeEditSheet);
$("closeSheetBtn").addEventListener("click", closeEditSheet);
$("renameBackdrop").addEventListener("click", closeRenameSheet);
$("closeRenameBtn").addEventListener("click", closeRenameSheet);

$("confirmRenameBtn").addEventListener("click", async () => {
  if (!state.renameTarget) return;
  const next = $("renameNewInput").value.trim();
  if (!next) return showToast("请输入目标名称");
  const targetKind = state.renameTarget.kind;
  const targetOld = state.renameTarget.oldName;
  const rememberAlias = targetKind === "va" ? $("rememberAliasCheck").checked : false;
  try {
    const res = await api("/api/tg-admin/entities/rename", {
      method: "POST",
      body: JSON.stringify({
        kind: targetKind,
        old_name: targetOld,
        new_name: next,
        remember_alias: rememberAlias,
      }),
    });
    state.facets = res.facets || state.facets;
    state.vaAliases = res.va_aliases || state.vaAliases || [];
    showToast(`已更新 ${res.affected || 0} 部作品归属` + (rememberAlias ? "（已记住别名）" : ""));
    closeRenameSheet();
    if (targetKind === "va" && state.activeVa === targetOld) state.activeVa = next;
    renderAudit();
    await loadWorks(state.page);
  } catch (e) { showToast(e.message); }
});

$("revealRjBtn").addEventListener("click", () => { state.forceShowRjBox = true; syncEditVisuals(); $("editRj").focus(); });
$("editRj").addEventListener("input", syncEditVisuals);
$("ageR18Btn").addEventListener("click", () => { state.editNsfw = true; syncEditVisuals(); });
$("ageGenBtn").addEventListener("click", () => { state.editNsfw = false; syncEditVisuals(); });
document.querySelectorAll("[data-dir-mode]").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.editDirMode = btn.dataset.dirMode || "auto";
    syncEditVisuals();
  });
});
$("editDirFolderName").addEventListener("input", syncEditVisuals);
$("toggleTracksBtn").addEventListener("click", () => { state.showAllTracks = !state.showAllTracks; renderTrackList(); });
$("viewportModeBtn").addEventListener("click", () => {
  if (!tg) return;
  try {
    if (tg.isFullscreen && typeof tg.exitFullscreen === "function") tg.exitFullscreen();
    else if (!tg.isFullscreen && typeof tg.requestFullscreen === "function") tg.requestFullscreen();
    else if (typeof tg.expand === "function") tg.expand();
    setTimeout(syncTgViewport, 80);
  } catch {}
});

$("stopAudioBtn").addEventListener("click", stopMediaPreview);

$("editCircle").addEventListener("input", syncCircleHeader);
$("clearCircleBtn").addEventListener("click", () => { $("editCircle").value = ""; renderEditChips(); });
$("clearTagsBtn").addEventListener("click", () => { state.editTags = []; renderEditChips(); });
$("toggleCircleSuggestBtn").addEventListener("click", () => { state.showCircleSuggest = !state.showCircleSuggest; renderEditChips(); });
$("toggleVaSuggestBtn").addEventListener("click", () => { state.showVaSuggest = !state.showVaSuggest; renderEditChips(); });
$("toggleTagSuggestBtn").addEventListener("click", () => { state.showTagSuggest = !state.showTagSuggest; renderEditChips(); });

$("addVaBtn").addEventListener("click", () => addTokens($("newVaInput"), state.editVas));
$("addTagBtn").addEventListener("click", () => addTokens($("newTagInput"), state.editTags));
$("newVaInput").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); addTokens($("newVaInput"), state.editVas); } });
$("newTagInput").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); addTokens($("newTagInput"), state.editTags); } });

$("enrichWorkBtn").addEventListener("click", async () => {
  if (!state.editing) return;
  try {
    showToast("正在查询 DLsite...");
    const res = await api(`/api/tg-admin/works/${state.editing.id}/enrich`, { method: "POST", body: "{}" });
    showToast("已刷新 DLsite 元数据（点保存可同步频道）");
    await Promise.all([refreshSystem(), loadWorks(state.page)]);
    if (state.tab === "audit" && state.expandedIssue) await loadExpandedIssue(state.expandedIssue);
    await openEditSheet(res.item.id);
  } catch (e) { showToast(e.message); }
});
if ($("markDlsiteDoneBtn")) {
  $("markDlsiteDoneBtn").addEventListener("click", async () => {
    if (!state.editing) return;
    try {
      await api(`/api/tg-admin/works/${state.editing.id}`, {
        method: "PATCH",
        body: JSON.stringify({ dlsite_status: "done", manual_edited: true, sync_channel: false }),
      });
      state.editing.dlsite_status = "done";
      syncEditVisuals();
      showToast("已标为手动补全（移出未命中提醒）");
      await Promise.all([refreshSystem(), loadWorks(state.page)]);
      if (state.tab === "audit" && state.expandedIssue) await loadExpandedIssue(state.expandedIssue);
    } catch (e) { showToast(e.message); }
  });
}

$("saveWorkBtn").addEventListener("click", async () => {
  if (!state.editing) return;
  const syncChannel = $("syncChannelCheck").checked;
  try {
    const res = await api(`/api/tg-admin/works/${state.editing.id}`, {
      method: "PATCH",
      body: JSON.stringify({
        title: $("editTitle").value.trim(),
        rj_code: $("editRj").value.trim(),
        release_date: $("editReleaseDate").value.trim(),
        circle_name: $("editCircle").value.trim(),
        vas: state.editVas,
        tags: state.editTags,
        nsfw: state.editNsfw,
        manual_edited: true,
        cover_action: state.coverAction,
        reset_cover: state.coverAction === "default",
        dir_mode: state.editDirMode || "auto",
        dir_folder_name: state.editDirMode === "subfolder" ? $("editDirFolderName").value.trim() : "",
        sync_channel: syncChannel,
      }),
    });
    if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("success");
    state.coverVersion += 1;
    showToast(res.channel_sync_note || "已保存作品修改");
    closeEditSheet();
    await Promise.all([refreshSystem(), loadWorks(state.page)]);
    if (state.tab === "audit" && state.expandedIssue) await loadExpandedIssue(state.expandedIssue);
  } catch (e) { showToast(e.message); }
});

$("deleteWorkBtn").addEventListener("click", () => {
  $("deleteActionRow").classList.add("hidden");
  $("deleteConfirmBox").classList.remove("hidden");
});
$("cancelDeleteBtn").addEventListener("click", () => {
  $("deleteConfirmBox").classList.add("hidden");
  $("deleteActionRow").classList.remove("hidden");
});
$("confirmDeleteBtn").addEventListener("click", async () => {
  if (!state.editing) return;
  const delChan = $("delChannelCheck").checked;
  try {
    await api(`/api/tg-admin/works/${state.editing.id}?delete_channel=${delChan}`, { method: "DELETE" });
    if (tg && tg.HapticFeedback) tg.HapticFeedback.notificationOccurred("warning");
    showToast(delChan ? "已删除作品及频道原消息" : "已从索引库移除作品");
    closeEditSheet();
    await Promise.all([refreshSystem(), loadWorks(1)]);
    if (state.tab === "audit" && state.expandedIssue) await loadExpandedIssue(state.expandedIssue);
  } catch (e) { showToast(e.message); }
});

$("refreshSysBtn").addEventListener("click", () => refreshSystem().then(() => showToast("已刷新状态")).catch((e) => showToast(e.message)));
$("syncIncBtn").addEventListener("click", async () => {
  try {
    showToast("正在增量同步频道...");
    const r = await api("/api/tg-admin/sync?full=false", { method: "POST", body: "{}" });
    showToast(`同步完成：新增 ${r.added || 0} / 更新 ${r.edited || 0} / 删除 ${r.deleted || 0}`);
    await Promise.all([loadWorks(1), refreshSystem()]);
  } catch (e) { showToast(e.message); }
});
$("syncFullBtn").addEventListener("click", async () => {
  try {
    showToast("正在全量核对频道...");
    const r = await api("/api/tg-admin/sync?full=true", { method: "POST", body: "{}" });
    showToast(`核对完成：新增 ${r.added || 0} / 更新 ${r.edited || 0} / 删除 ${r.deleted || 0}`);
    await Promise.all([loadWorks(1), refreshSystem()]);
  } catch (e) { showToast(e.message); }
});
$("enrichPendingBtn").addEventListener("click", async () => {
  try {
    showToast("正在补全待查 DLsite...");
    const r = await api("/api/tg-admin/enrich-pending", { method: "POST", body: "{}" });
    showToast(`补全完成：成功 ${r.done || 0} / 未找到 ${r.not_found || 0}`);
    await Promise.all([loadWorks(state.page), refreshSystem()]);
  } catch (e) { showToast(e.message); }
});
$("cleanupDraftsBtn").addEventListener("click", async () => {
  try {
    const r = await api("/api/tg-admin/cleanup-drafts", { method: "POST", body: "{}" });
    showToast(`已清理 ${r.removed || 0} 条无媒体空草稿`);
    await Promise.all([loadWorks(state.page), refreshSystem()]);
  } catch (e) { showToast(e.message); }
});
$("rebuildFtsBtn").addEventListener("click", async () => {
  try {
    showToast("正在重建全文检索索引...");
    const r = await api("/api/tg-admin/rebuild-fts", { method: "POST", body: "{}" });
    showToast(`索引重建完成：已收录 ${r.indexed || 0} 部作品`);
  } catch (e) { showToast(e.message); }
});
$("sendBackupBtn").addEventListener("click", async () => {
  try {
    showToast("正在生成并发送热备份到私聊...");
    const r = await api("/api/tg-admin/backup", { method: "POST", body: "{}" });
    showToast(`热备份已发往私聊（${r.size_kb || 0} KB）`);
  } catch (e) { showToast(e.message); }
});
$("downloadBackupBtn").addEventListener("click", async () => {
  try {
    showToast("正在打包热备份...");
    const res = await fetch("/api/tg-admin/backup/download", { headers: authHeaders() });
    if (!res.ok) {
      let detail = `下载失败 (${res.status})`;
      try { const j = await res.json(); detail = j.detail || detail; } catch {}
      throw new Error(detail);
    }
    const blob = await res.blob();
    const cd = res.headers.get("Content-Disposition") || "";
    const m = cd.match(/filename\*=UTF-8''([^;]+)/i);
    const fname = m ? decodeURIComponent(m[1]) : "koerelay_backup.zip";
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = fname;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
    showToast("已触发热备份下载");
  } catch (e) { showToast(e.message); }
});
$("togglePassBtn").addEventListener("click", () => {
  const inp = $("loginPassInput");
  const show = inp.type === "password";
  inp.type = show ? "text" : "password";
  $("togglePassBtn").textContent = show ? "隐藏" : "显示";
});
if ($("themeToggleBtn")) $("themeToggleBtn").addEventListener("click", switchThemeWithRipple);
if ($("gateThemeBtn")) $("gateThemeBtn").addEventListener("click", switchThemeWithRipple);
if ($("githubNavLink")) {
  $("githubNavLink").addEventListener("click", (ev) => {
    if (tg && state.initData && typeof tg.openLink === "function") {
      ev.preventDefault();
      tg.openLink("https://github.com/NeiroProjectX/KoeRelay");
    }
  });
}
if ($("sysAutoPollBtn")) {
  $("sysAutoPollBtn").addEventListener("click", () => {
    state.sysAutoPoll = !state.sysAutoPoll;
    _syncAutoPollBtn();
    _stopSysAutoPoll();
    if (state.sysAutoPoll && state.tab === "system") {
      refreshSystem().catch(() => {});
      state.sysPollTimer = setInterval(() => refreshSystem().catch(() => {}), 5000);
      showToast("已开启每 5 秒节点与缓存实时监测");
    } else {
      showToast("已暂停自动刷新");
    }
  });
}
document.querySelectorAll("[data-clear-target]").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const target = btn.dataset.clearTarget || "all";
    const labelMap = { ram: "流媒体内存缓存", disk: "流媒体磁盘缓存", cover: "作品封面缓存" };
    try {
      const r = await api(`/api/tg-admin/cache/clear?target=${encodeURIComponent(target)}`, { method: "POST", body: "{}" });
      if (target === "cover" || target === "all") state.coverVersion += 1;
      state.system = r.system;
      renderSystem();
      showToast(`已清空${labelMap[target] || "目标缓存"}`);
    } catch (e) { showToast(e.message); }
  });
});
$("viewModeSeg").querySelectorAll("[data-view]").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.viewMode = btn.dataset.view;
    localStorage.setItem("koerelay_view_mode", state.viewMode);
    syncViewModeUi();
    renderWorks();
  });
});
$("quickFilterRow").querySelectorAll("[data-qf]").forEach((btn) => {
  btn.addEventListener("click", () => {
    state.quickFilter = btn.dataset.qf;
    $("quickFilterRow").querySelectorAll("[data-qf]").forEach((b) => b.classList.toggle("active", b === btn));
    renderWorks();
  });
});
$("webLoginForm").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const errEl = $("loginErrorMsg");
  const subBtn = $("loginSubmitBtn");
  errEl.classList.add("hidden");
  const name = $("loginUserInput").value.trim();
  const password = $("loginPassInput").value;
  if (!name || !password) return;
  subBtn.disabled = true;
  subBtn.textContent = "登录中...";
  try {
    const res = await fetch("/api/auth/me", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name, password }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || "账号或密码错误");
    if (!data.user || data.user.group !== "administrator") {
      throw new Error("当前账号不是 administrator 管理员，无法登录控制台");
    }
    state.webToken = data.token;
    localStorage.setItem(WEB_TOKEN_STORAGE_KEY, state.webToken);
    $("loginPassInput").value = "";
    await bootstrap();
  } catch (e) {
    errEl.textContent = e.message || "登录失败";
    errEl.classList.remove("hidden");
  } finally {
    subBtn.disabled = false;
    subBtn.textContent = "进入控制台";
  }
});
$("webLogoutBtn").addEventListener("click", () => {
  stopGlobalPlayer();
  localStorage.removeItem(WEB_TOKEN_STORAGE_KEY);
  state.webToken = "";
  state.coverToken = "";
  bootstrap();
});

const _gAudio = $("globalAudioEl");
const _gVideo = $("globalVideoEl");
let _seekingRange = false;
function _bindSeek(rangeEl) {
  rangeEl.addEventListener("input", () => { _seekingRange = true; });
  rangeEl.addEventListener("change", () => {
    _seekingRange = false;
    if (_gAudio.duration && isFinite(_gAudio.duration)) {
      _gAudio.currentTime = (Number(rangeEl.value) / 1000) * _gAudio.duration;
    }
  });
}
_bindSeek($("mpProgressRange"));
_bindSeek($("npProgressRange"));
_gAudio.addEventListener("timeupdate", () => {
  const cur = _gAudio.currentTime || 0;
  const dur = isFinite(_gAudio.duration) ? _gAudio.duration : 0;
  const curStr = fmtClock(cur);
  $("mpCurTime").textContent = curStr;
  $("npCurTime").textContent = curStr;
  if (dur > 0) {
    const durStr = fmtClock(dur);
    const valStr = String(Math.round((cur / dur) * 1000));
    $("mpDurTime").textContent = durStr;
    $("npDurTime").textContent = durStr;
    if (!_seekingRange) {
      $("mpProgressRange").value = valStr;
      $("npProgressRange").value = valStr;
    }
  }
  if (state.player.lyricsVisible || ($("nowPlayingBackdrop").classList.contains("open") && state.player.npTab === "lyrics")) {
    syncActiveLyric(cur);
  }
});
_gAudio.addEventListener("play", () => { $("mpToggleBtn").textContent = "暂停"; $("npToggleBtn").textContent = "暂停"; });
_gAudio.addEventListener("pause", () => { $("mpToggleBtn").textContent = "播放"; $("npToggleBtn").textContent = "播放"; });
_gAudio.addEventListener("ended", () => {
  if (state.player.pos + 1 < state.player.queue.length) playQueueAt(state.player.pos + 1);
});
_gVideo.addEventListener("ended", () => {
  if (state.player.pos + 1 < state.player.queue.length) playQueueAt(state.player.pos + 1);
});
function _toggleAudioPlay() {
  if (_gAudio.paused) _gAudio.play().catch(() => {});
  else _gAudio.pause();
}
$("mpToggleBtn").addEventListener("click", _toggleAudioPlay);
$("npToggleBtn").addEventListener("click", _toggleAudioPlay);
$("mpPrevBtn").addEventListener("click", () => { if (state.player.pos > 0) playQueueAt(state.player.pos - 1); });
$("npPrevBtn").addEventListener("click", () => { if (state.player.pos > 0) playQueueAt(state.player.pos - 1); });
$("mpNextBtn").addEventListener("click", () => { if (state.player.pos + 1 < state.player.queue.length) playQueueAt(state.player.pos + 1); });
$("npNextBtn").addEventListener("click", () => { if (state.player.pos + 1 < state.player.queue.length) playQueueAt(state.player.pos + 1); });
$("mpLyricsBtn").addEventListener("click", () => {
  state.player.lyricsVisible = !state.player.lyricsVisible;
  $("lyricsPanel").classList.toggle("hidden", !state.player.lyricsVisible);
  if (state.player.lyricsVisible) syncActiveLyric(_gAudio.currentTime || 0);
});
$("closeLyricsBtn").addEventListener("click", () => {
  state.player.lyricsVisible = false;
  $("lyricsPanel").classList.add("hidden");
});
function openNowPlaying() {
  if (!state.player.work) return;
  $("lyricsPanel").classList.add("hidden");
  state.player.lyricsVisible = false;
  renderNowPlayingPanel();
  $("nowPlayingBackdrop").classList.add("open");
}
$("mpCoverImg").addEventListener("click", openNowPlaying);
$("mpInfoOpen").addEventListener("click", openNowPlaying);
$("mpExpandBtn").addEventListener("click", openNowPlaying);
$("closeNpBtn").addEventListener("click", () => $("nowPlayingBackdrop").classList.remove("open"));
$("nowPlayingBackdrop").addEventListener("click", () => $("nowPlayingBackdrop").classList.remove("open"));
$("npEditWorkBtn").addEventListener("click", () => {
  const wid = state.player.work && state.player.work.id;
  $("nowPlayingBackdrop").classList.remove("open");
  if (wid) openEditSheet(wid);
});
$("npTabQueueBtn").addEventListener("click", () => {
  state.player.npTab = "queue";
  renderNowPlayingPanel();
});
$("npTabLyricsBtn").addEventListener("click", () => {
  state.player.npTab = "lyrics";
  renderNowPlayingPanel();
  syncActiveLyric(_gAudio.currentTime || 0);
});
const _SPEED_STEPS = [1.0, 1.25, 1.5, 0.75];
$("npSpeedBtn").addEventListener("click", () => {
  const idx = _SPEED_STEPS.indexOf(state.player.speed);
  state.player.speed = _SPEED_STEPS[(idx + 1) % _SPEED_STEPS.length];
  _gAudio.playbackRate = state.player.speed;
  $("npSpeedBtn").textContent = `${state.player.speed}x`;
});
$("mpCloseBtn").addEventListener("click", stopGlobalPlayer);
$("videoPrevBtn").addEventListener("click", () => {
  if (state.player.pos > 0) playQueueAt(state.player.pos - 1);
});
$("videoNextBtn").addEventListener("click", () => {
  if (state.player.pos + 1 < state.player.queue.length) playQueueAt(state.player.pos + 1);
});
$("closeVideoModalBtn").addEventListener("click", stopGlobalPlayer);
$("videoModal").addEventListener("click", stopGlobalPlayer);
$("clearAllCacheBtn").addEventListener("click", async () => {
  try {
    const r = await api("/api/tg-admin/cache/clear?target=all", { method: "POST", body: "{}" });
    state.coverVersion += 1;
    state.system = r.system;
    renderSystem();
    showToast("已清空全部流媒体与封面缓存");
  } catch (e) { showToast(e.message); }
});

bootstrap();
