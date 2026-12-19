(function () {
  "use strict";

  const SVG_NS = "http://www.w3.org/2000/svg";
  const THEME_STORAGE_KEY = "wble_organizer_theme";
  const FOCUSABLE_SELECTOR =
    'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

  const VIEW_META = {
    courses: {
      title: "Courses & Extract",
      subtitle: "Pick your subjects and pull new WBLE materials straight into sorted folders.",
    },
    files: {
      title: "Files & Organize",
      subtitle: "Find, open in Edge, re-categorize, or ignore files across all courses and subfolders.",
    },
    pastpapers: {
      title: "Past Year Papers",
      subtitle: "Search and download UTAR Student Intranet exam papers straight into each course folder.",
    },
    sync: {
      title: "Sync & History",
      subtitle: "Keep your laptop and home PC in sync and restore any earlier version safely.",
    },
    conflicts: {
      title: "Conflicts",
      subtitle: "Review overlapping PDF annotations or edits before finishing the merge.",
    },
  };

  const ICON_TEMPLATES = {};

  const state = {
    appState: null,
    activeView: "courses",
    settingsOpen: false,
    filesPayload: { files: [], ignored_items: [], course_folders: [], categories: [] },
    visibleFiles: [],
    history: [],
    statusChip: "all",
    lastExtractResult: null,
    lastSyncResult: null,
    conflictResolutions: {},
    movingPath: "",
    confirmAction: null,
    lastModalTrigger: null,
    searchTimer: null,
    syncBusy: false,
    renderedLogCount: 0,
    renderedPypLogCount: 0,
    pypSearchResult: null,
    dirty: { courses: true, files: true, pastpapers: true, sync: true, conflicts: true },
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function el(tag, options, children) {
    const node = document.createElement(tag);
    if (options) {
      if (options.className) {
        node.className = options.className;
      }
      if (options.text !== undefined && options.text !== null) {
        node.textContent = String(options.text);
      }
      if (options.attrs) {
        Object.keys(options.attrs).forEach(function (key) {
          const val = options.attrs[key];
          if (val !== undefined && val !== null) {
            node.setAttribute(key, String(val));
          }
        });
      }
      if (options.onClick) {
        node.addEventListener("click", options.onClick);
      }
      if (options.onChange) {
        node.addEventListener("change", options.onChange);
      }
    }
    if (children) {
      children.forEach(function (child) {
        if (child === null || child === undefined) {
          return;
        }
        if (typeof child === "string") {
          node.appendChild(document.createTextNode(child));
        } else {
          node.appendChild(child);
        }
      });
    }
    return node;
  }

  function buildSvgIcon(paths, size) {
    const px = size || 15;
    const svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("viewBox", "0 0 24 24");
    svg.setAttribute("width", String(px));
    svg.setAttribute("height", String(px));
    svg.setAttribute("fill", "none");
    svg.setAttribute("stroke", "currentColor");
    svg.setAttribute("stroke-width", "1.85");
    svg.setAttribute("stroke-linecap", "round");
    svg.setAttribute("stroke-linejoin", "round");
    svg.setAttribute("aria-hidden", "true");
    paths.forEach(function (d) {
      const p = document.createElementNS(SVG_NS, "path");
      p.setAttribute("d", d);
      svg.appendChild(p);
    });
    return svg;
  }

  function createFileTypeIcon(filename) {
    const lower = String(filename || "").toLowerCase();
    const dotIdx = lower.lastIndexOf(".");
    const ext = dotIdx !== -1 ? lower.slice(dotIdx) : "";
    let kind = "generic";
    if (ext === ".pdf") {
      kind = "pdf";
    } else if (ext === ".zip" || ext === ".rar" || ext === ".7z") {
      kind = "zip";
    } else if (ext === ".url" || ext === ".html" || ext === ".htm") {
      kind = "url";
    } else if (ext === ".png" || ext === ".jpg" || ext === ".jpeg" || ext === ".gif" || ext === ".webp") {
      kind = "img";
    }

    if (!ICON_TEMPLATES[kind]) {
      const specs = {
        pdf: {
          cls: "file-type-icon file-type-pdf",
          paths: [
            "M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z",
            "M14 2v6h6",
            "M8 13h8",
            "M8 17h5",
          ],
        },
        zip: {
          cls: "file-type-icon file-type-zip",
          paths: ["M21 8v13H3V8", "M1 3h22v5H1z", "M10 12h4"],
        },
        url: {
          cls: "file-type-icon file-type-url",
          paths: [
            "M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71",
            "M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71",
          ],
        },
        img: {
          cls: "file-type-icon file-type-img",
          paths: [
            "M3 5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5z",
            "m21 15-5-5L5 21",
          ],
        },
        generic: {
          cls: "file-type-icon",
          paths: [
            "M14.5 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7.5L14.5 2z",
            "M14 2v6h6",
          ],
        },
      };
      const spec = specs[kind];
      ICON_TEMPLATES[kind] = el("span", { className: spec.cls }, [buildSvgIcon(spec.paths, 15)]);
    }
    return ICON_TEMPLATES[kind].cloneNode(true);
  }

  function categoryClass(category) {
    const key = String(category || "others").toLowerCase();
    const map = {
      lecture: "cat-tag cat-lecture",
      tutorial: "cat-tag cat-tutorial",
      practical: "cat-tag cat-practical",
      assignment: "cat-tag cat-assignment",
      test: "cat-tag cat-test",
    };
    return map[key] || "cat-tag cat-others";
  }

  function applyTheme(theme) {
    const resolved = theme === "dark" ? "dark" : "light";
    if (resolved === "dark") {
      document.documentElement.setAttribute("data-theme", "dark");
    } else {
      document.documentElement.removeAttribute("data-theme");
    }
    const btn = byId("btn-toggle-theme");
    if (btn) {
      const moon = btn.querySelector(".icon-moon");
      const sun = btn.querySelector(".icon-sun");
      if (moon) {
        moon.classList.toggle("hidden", resolved === "dark");
      }
      if (sun) {
        sun.classList.toggle("hidden", resolved !== "dark");
      }
      btn.setAttribute(
        "aria-label",
        resolved === "dark" ? "Switch to light theme" : "Switch to dark theme"
      );
    }
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, resolved);
    } catch (_ignored) {
      // localStorage may be unavailable under strict WebView policies
    }
  }

  function initTheme() {
    let saved = null;
    try {
      saved = window.localStorage.getItem(THEME_STORAGE_KEY);
    } catch (_ignored) {
      saved = null;
    }
    if (saved === "dark" || saved === "light") {
      applyTheme(saved);
    } else if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      applyTheme("dark");
    } else {
      applyTheme("light");
    }
  }

  function api() {
    if (!window.pywebview || !window.pywebview.api) {
      throw new Error("Desktop bridge is still starting up.");
    }
    return window.pywebview.api;
  }

  function showToast(message, tone) {
    const container = byId("toast-container");
    const resolvedTone = tone || "info";
    const toast = el(
      "div",
      {
        className: "toast toast-" + resolvedTone,
        attrs: { role: resolvedTone === "danger" ? "alert" : "status" },
      },
      [
        el("span", { text: message }),
        el("button", {
          className: "btn btn-ghost btn-xs",
          text: "Dismiss",
          attrs: { type: "button" },
          onClick: function () {
            toast.remove();
          },
        }),
      ]
    );
    container.appendChild(toast);
    setTimeout(function () {
      if (toast.parentNode) {
        toast.remove();
      }
    }, 6500);
  }

  function setButtonLoading(btn, isLoading, loadingLabel, idleLabel) {
    if (!btn) {
      return;
    }
    btn.disabled = isLoading;
    btn.classList.toggle("is-loading", isLoading);
    btn.setAttribute("aria-busy", isLoading ? "true" : "false");
    const labelSpan = btn.querySelector(".btn-label");
    if (labelSpan) {
      labelSpan.textContent = isLoading ? loadingLabel : idleLabel;
    } else {
      btn.textContent = isLoading ? loadingLabel : idleLabel;
    }
  }

  function formatError(err) {
    if (!err) {
      return "Unexpected error";
    }
    return err.message ? String(err.message) : String(err);
  }

  function formatBytes(bytes) {
    const num = Number(bytes) || 0;
    if (num < 1024) {
      return num + " B";
    }
    if (num < 1024 * 1024) {
      return (num / 1024).toFixed(1) + " KB";
    }
    return (num / (1024 * 1024)).toFixed(1) + " MB";
  }

  function formatTimestamp(iso) {
    if (!iso) {
      return "Never";
    }
    const parsed = new Date(iso);
    if (Number.isNaN(parsed.getTime())) {
      return String(iso);
    }
    return parsed.toLocaleString();
  }

  function getOpenModal() {
    const moveModal = byId("move-modal");
    if (moveModal && !moveModal.classList.contains("hidden")) {
      return moveModal;
    }
    const confirmModal = byId("confirm-modal");
    if (confirmModal && !confirmModal.classList.contains("hidden")) {
      return confirmModal;
    }
    return null;
  }

  function setBackgroundInert(isInert) {
    const shell = document.querySelector(".app-shell");
    if (shell) {
      shell.inert = isInert;
    }
  }

  function markAllViewsDirty() {
    state.dirty.courses = true;
    state.dirty.files = true;
    state.dirty.pastpapers = true;
    state.dirty.sync = true;
    state.dirty.conflicts = true;
  }

  function switchView(viewName, focusTitle) {
    state.activeView = viewName;
    document.querySelectorAll(".nav-item").forEach(function (btn) {
      const active = btn.getAttribute("data-view") === viewName;
      btn.classList.toggle("active", active);
      if (active) {
        btn.setAttribute("aria-current", "page");
      } else {
        btn.removeAttribute("aria-current");
      }
    });
    document.querySelectorAll(".view").forEach(function (sec) {
      sec.classList.toggle("active", sec.id === "view-" + viewName);
    });
    const meta = VIEW_META[viewName] || VIEW_META.courses;
    const titleEl = byId("view-title");
    titleEl.textContent = meta.title;
    byId("view-subtitle").textContent = meta.subtitle;

    if (viewName === "courses" && state.dirty.courses) {
      renderCoursesView();
    } else if (viewName === "files") {
      if (state.dirty.files) {
        if (state.appState && state.appState.configured) {
          loadFilesView();
        } else {
          renderFilesMeta();
          renderFilesTable();
          state.dirty.files = false;
        }
      }
    } else if (viewName === "pastpapers" && state.dirty.pastpapers) {
      renderPastPapersView();
    } else if (viewName === "sync") {
      if (state.dirty.sync) {
        if (state.appState && state.appState.configured) {
          loadHistoryView();
        } else {
          renderSyncView();
        }
      }
    } else if (viewName === "conflicts" && state.dirty.conflicts) {
      renderConflictsView();
    }

    if (focusTitle) {
      titleEl.focus();
    }
  }

  function syncSettingsInputsFromConfig() {
    const app = state.appState;
    if (!app) {
      return;
    }
    const cfg = app.config;
    if (app.configured && cfg) {
      byId("input-library-root").value = cfg.library_root || "";
      byId("input-device-name").value = cfg.device_name || "";
      byId("input-remote-url").value = cfg.remote_url || "";
      byId("input-branch").value = cfg.branch || "main";
    } else if (!byId("input-device-name").value) {
      byId("input-device-name").value = app.default_device_name || "Laptop";
    }
  }

  function renderSidebarAndHeader() {
    const app = state.appState;
    if (!app) {
      return;
    }

    const configured = Boolean(app.configured);
    const cfg = app.config;
    const sync = app.sync_status || {};
    const conflictsCount = Number(app.active_conflicts_count || 0);

    byId("sidebar-device").textContent = configured && cfg ? cfg.device_name : (app.default_device_name || "Not set");
    const pathEl = byId("sidebar-library-path");
    pathEl.textContent = configured && cfg ? cfg.library_root : "Not configured";
    pathEl.title = configured && cfg ? cfg.library_root : "";

    const badge = byId("conflicts-badge");
    badge.textContent = String(conflictsCount);
    badge.classList.toggle("hidden", conflictsCount === 0);
    const navConflicts = byId("nav-conflicts");
    if (navConflicts) {
      navConflicts.setAttribute(
        "aria-label",
        conflictsCount > 0 ? "Conflicts (" + conflictsCount + " active)" : "Conflicts"
      );
    }

    const sessionPill = byId("pill-wble-session");
    sessionPill.textContent = sync.session_active ? "WBLE: Connected" : "WBLE: Sign in on sync";
    sessionPill.className = "pill " + (sync.session_active ? "pill-info" : "pill-muted");

    const portalPill = byId("pill-portal-session");
    if (portalPill) {
      portalPill.textContent = sync.portal_session_active ? "Portal: Connected" : "Portal: Sign in on search";
      portalPill.className = "pill " + (sync.portal_session_active ? "pill-info" : "pill-muted");
    }

    const aheadPill = byId("pill-sync-ahead");
    if (!configured) {
      aheadPill.textContent = "Setup needed";
      aheadPill.className = "pill pill-muted";
    } else if (conflictsCount > 0) {
      aheadPill.textContent = conflictsCount + (conflictsCount === 1 ? " conflict" : " conflicts");
      aheadPill.className = "pill badge-danger";
    } else if (!sync.has_remote) {
      aheadPill.textContent = "Local-only";
      aheadPill.className = "pill pill-muted";
    } else if (sync.local_changes > 0 || sync.ahead > 0 || sync.behind > 0) {
      aheadPill.textContent = "Unsynced (" + sync.local_changes + " local)";
      aheadPill.className = "pill badge-warning";
    } else {
      aheadPill.textContent = "Up to date";
      aheadPill.className = "pill badge-success";
    }

    const showSettings = !configured || state.settingsOpen;
    byId("onboarding-panel").classList.toggle("hidden", !showSettings);
    byId("btn-close-settings").classList.toggle("hidden", !configured);
    byId("btn-toggle-settings").setAttribute("aria-expanded", showSettings ? "true" : "false");

    if (!state.settingsOpen) {
      syncSettingsInputsFromConfig();
    }

    if (!state.syncBusy) {
      byId("btn-sync-wble").disabled = !configured;
      byId("btn-sync-now").disabled = !configured;
      if (byId("btn-pyp-search")) {
        byId("btn-pyp-search").disabled = !configured;
      }
      if (byId("btn-pyp-download-all")) {
        byId("btn-pyp-download-all").disabled = !configured;
      }
    }
  }

  function updateEnabledCourseCount() {
    const courses = (state.appState && state.appState.courses) || [];
    const enabledCount = courses.filter(function (c) {
      return c.enabled;
    }).length;
    byId("enabled-courses-count").textContent = enabledCount + " / " + courses.length;
  }

  function renderCoursesView() {
    const app = state.appState;
    if (!app) {
      return;
    }

    const courses = app.courses || [];
    const sync = app.sync_status || {};
    byId("last-wble-sync").textContent = formatTimestamp(sync.last_wble_sync_at);
    updateEnabledCourseCount();

    const listEl = byId("courses-list");
    const frag = document.createDocumentFragment();
    byId("courses-empty").classList.toggle("hidden", courses.length > 0);

    courses.forEach(function (course) {
      const checkbox = el("input", {
        attrs: { type: "checkbox", "aria-label": "Include " + course.raw_title },
      });
      checkbox.checked = Boolean(course.enabled);

      const folderInput = el("input", {
        attrs: {
          type: "text",
          value: course.folder_name,
          "aria-label": "Folder name for " + course.raw_title,
        },
      });
      folderInput.value = course.folder_name;

      const saveBtn = el("button", {
        className: "btn btn-secondary btn-sm",
        text: "Rename",
        attrs: { type: "button", "aria-label": "Rename folder for " + course.raw_title },
        onClick: function () {
          handleRenameCourse(course.course_id, folderInput.value, saveBtn);
        },
      });

      const row = el(
        "div",
        {
          className: "course-row" + (course.enabled ? "" : " course-disabled"),
          attrs: { "data-course-id": course.course_id },
        },
        [
          el("label", { className: "course-toggle" }, [checkbox]),
          el("div", { className: "course-info" }, [
            el("div", { className: "course-title", text: course.raw_title }),
            el("div", { className: "course-id-meta", text: "WBLE ID " + course.course_id }),
          ]),
          el("div", { className: "course-folder-editor" }, [folderInput, saveBtn]),
        ]
      );
      checkbox.addEventListener("change", function () {
        handleToggleCourse(course.course_id, checkbox.checked, checkbox, row);
      });
      frag.appendChild(row);
    });

    listEl.replaceChildren(frag);
    renderExtractSummary();
    state.dirty.courses = false;
  }

  function renderExtractSummary() {
    const res = state.lastExtractResult;
    const card = byId("extract-summary-card");
    if (!res || !res.ok) {
      card.classList.add("hidden");
      return;
    }
    card.classList.remove("hidden");

    const stats = byId("extract-summary-stats");
    const statsFrag = document.createDocumentFragment();
    [
      { label: "Downloaded", value: res.downloaded },
      { label: "Updated", value: res.updated_replaced },
      { label: "Kept Separate", value: res.updated_conflicts },
      { label: "Already Current", value: res.skipped },
    ].forEach(function (item) {
      statsFrag.appendChild(
        el("div", { className: "summary-stat" }, [
          el("span", { text: item.label }),
          el("strong", { text: String(item.value || 0) }),
        ])
      );
    });
    stats.replaceChildren(statsFrag);

    const newFiles = res.new_files || [];
    const filesWrap = byId("extract-summary-files-wrap");
    const filesList = byId("extract-summary-files");
    const filesFrag = document.createDocumentFragment();
    filesWrap.classList.toggle("hidden", newFiles.length === 0);
    newFiles.forEach(function (relPath) {
      filesFrag.appendChild(
        el("li", null, [
          el("span", { className: "mono-path", text: relPath }),
          el("button", {
            className: "btn btn-secondary btn-xs",
            text: "Open in Edge",
            attrs: { type: "button", "aria-label": "Open " + relPath + " in Edge" },
            onClick: function () {
              handleOpenInEdge(relPath);
            },
          }),
        ])
      );
    });
    filesList.replaceChildren(filesFrag);

    const warnings = res.warnings || [];
    const warnWrap = byId("extract-summary-warnings-wrap");
    const warnList = byId("extract-summary-warnings");
    const warnFrag = document.createDocumentFragment();
    warnWrap.classList.toggle("hidden", warnings.length === 0);
    warnings.forEach(function (warn) {
      warnFrag.appendChild(el("li", { text: warn }));
    });
    warnList.replaceChildren(warnFrag);
  }

  function renderFilesMeta() {
    const payload = state.filesPayload || { files: [], ignored_items: [], course_folders: [], categories: [] };

    const courseSelect = byId("filter-course");
    const prevCourse = courseSelect.value;
    const courseFrag = document.createDocumentFragment();
    courseFrag.appendChild(el("option", { text: "All Courses", attrs: { value: "" } }));
    (payload.course_folders || []).forEach(function (folder) {
      courseFrag.appendChild(el("option", { text: folder, attrs: { value: folder } }));
    });
    courseSelect.replaceChildren(courseFrag);
    courseSelect.value = prevCourse;

    const catSelect = byId("filter-category");
    const prevCat = catSelect.value;
    const catFrag = document.createDocumentFragment();
    catFrag.appendChild(el("option", { text: "All Categories", attrs: { value: "" } }));
    (payload.categories || []).forEach(function (cat) {
      catFrag.appendChild(el("option", { text: cat, attrs: { value: cat } }));
    });
    catSelect.replaceChildren(catFrag);
    catSelect.value = prevCat;

    const ignored = payload.ignored_items || [];
    byId("ignored-count").textContent = String(ignored.length);
    const ignoredList = byId("ignored-list");
    const ignoredFrag = document.createDocumentFragment();
    byId("ignored-empty").classList.toggle("hidden", ignored.length > 0);

    ignored.forEach(function (item) {
      const label = item.title || item.relative_path;
      ignoredFrag.appendChild(
        el("div", { className: "ignored-row" }, [
          el("div", null, [
            el("div", { className: "file-primary", text: label }),
            el("div", {
              className: "file-subpath",
              text: (item.course_folder || "") + " · " + item.category + " · Ignored " + formatTimestamp(item.deleted_at),
            }),
          ]),
          el("button", {
            className: "btn btn-secondary btn-sm",
            text: "Restore",
            attrs: { type: "button", "aria-label": "Restore " + label },
            onClick: function () {
              handleRestoreIgnoredItem(item.manifest_key);
            },
          }),
        ])
      );
    });
    ignoredList.replaceChildren(ignoredFrag);
  }

  function renderFilesTable() {
    const payload = state.filesPayload || { files: [] };
    const allFiles = payload.files || [];
    const search = (byId("filter-search").value || "").trim().toLowerCase();
    const chip = state.statusChip;

    const visibleFiles = allFiles.filter(function (f) {
      if (chip === "attention" && !(f.confidence === "low" || f.updated_badge)) {
        return false;
      }
      if (chip === "wble" && !f.is_wble) {
        return false;
      }
      if (chip === "personal" && f.is_wble) {
        return false;
      }
      if (search && (f._lowerPath || f.relative_path.toLowerCase()).indexOf(search) === -1) {
        return false;
      }
      return true;
    });
    state.visibleFiles = visibleFiles;

    const courseVal = byId("filter-course").value;
    const catVal = byId("filter-category").value;
    const hasActiveFilters = Boolean(courseVal || catVal || search || chip !== "all");
    const countLabel = byId("files-count-label");
    if (countLabel) {
      countLabel.textContent =
        visibleFiles.length === allFiles.length
          ? allFiles.length + (allFiles.length === 1 ? " file" : " files")
          : "Showing " + visibleFiles.length + " of " + allFiles.length;
    }
    const resetBtn = byId("btn-reset-filters");
    if (resetBtn) {
      resetBtn.classList.toggle("hidden", !hasActiveFilters);
    }

    const tbody = byId("files-tbody");
    const frag = document.createDocumentFragment();
    byId("files-empty").classList.toggle("hidden", visibleFiles.length > 0);

    visibleFiles.forEach(function (file, idx) {
      const isAttention = file.confidence === "low" || file.updated_badge;
      const prefix = file.course_folder + "/" + file.category + "/";
      const subRel = file.relative_path.indexOf(prefix) === 0
        ? file.relative_path.slice(prefix.length)
        : file.relative_path;
      const hasSubfolder = subRel.indexOf("/") !== -1;

      const badges = [
        file.is_wble
          ? el("span", { className: "badge badge-info", text: "WBLE" })
          : el("span", { className: "badge badge-muted", text: "Personal" }),
      ];
      if (file.confidence === "low") {
        badges.push(el("span", { className: "badge badge-warning", text: "Check Folder" }));
      }
      if (file.updated_badge) {
        badges.push(el("span", { className: "badge badge-accent", text: "Updated" }));
      }

      const nameStack = [el("div", { className: "file-primary", text: file.filename })];
      if (hasSubfolder || !file.course_folder) {
        nameStack.push(el("div", { className: "file-subpath", text: file.relative_path }));
      }

      const tr = el("tr", { className: isAttention ? "row-attention" : "" }, [
        el("td", null, [
          el("div", { className: "file-cell-row" }, [
            createFileTypeIcon(file.filename),
            el("div", null, nameStack),
          ]),
        ]),
        el("td", null, [
          el("div", { className: "file-course-name", text: file.course_folder || "Root" }),
          el("span", { className: categoryClass(file.category), text: file.category || "Others" }),
        ]),
        el("td", null, [el("div", { className: "badge-stack" }, badges)]),
        el("td", { className: "tabular-num", text: formatBytes(file.size_bytes) }),
        el("td", { className: "col-actions" }, [
          el("div", { className: "row-actions" }, [
            el("button", {
              className: "btn btn-secondary btn-xs",
              text: "Open",
              attrs: {
                type: "button",
                "data-action": "open",
                "data-idx": String(idx),
                title: "Open in Microsoft Edge",
                "aria-label": "Open " + file.filename + " in Edge",
              },
            }),
            el("button", {
              className: "btn btn-secondary btn-xs",
              text: "Folder",
              attrs: {
                type: "button",
                "data-action": "folder",
                "data-idx": String(idx),
                title: "Show in File Explorer",
                "aria-label": "Show " + file.filename + " in Folder",
              },
            }),
            el("button", {
              className: "btn btn-secondary btn-xs",
              text: "Move",
              attrs: {
                type: "button",
                "data-action": "move",
                "data-idx": String(idx),
                "aria-label": "Move " + file.filename,
              },
            }),
            el("button", {
              className: "btn btn-danger-outline btn-xs",
              text: "Delete",
              attrs: {
                type: "button",
                "data-action": "delete",
                "data-idx": String(idx),
                "aria-label": "Delete " + file.filename,
              },
            }),
          ]),
        ]),
      ]);
      frag.appendChild(tr);
    });

    tbody.replaceChildren(frag);
  }

  function buildHistoryFilesDom(commit) {
    const filesBox = el("div", { className: "history-files" });
    const frag = document.createDocumentFragment();
    commit.files.forEach(function (relPath) {
      const isInternal = relPath.indexOf(".wble-organizer/") === 0 || relPath === ".gitignore";
      const actions = isInternal
        ? [el("span", { className: "badge badge-muted", text: "Metadata" })]
        : [
            el("button", {
              className: "btn btn-secondary btn-xs",
              text: "Preview",
              attrs: {
                type: "button",
                "aria-label": "Preview " + relPath + " from " + commit.sha.slice(0, 7),
              },
              onClick: function () {
                handlePreviewHistoryFile(commit.sha, relPath);
              },
            }),
            el("button", {
              className: "btn btn-secondary btn-xs",
              text: "Restore",
              attrs: {
                type: "button",
                "aria-label": "Restore " + relPath + " from " + commit.sha.slice(0, 7),
              },
              onClick: function (ev) {
                openConfirmModal(
                  "Restore earlier version",
                  "Restore '" + relPath + "' from snapshot " + commit.sha.slice(0, 7) + "? This saves a new snapshot so you can always switch back.",
                  function () {
                    handleRestoreHistoryFile(commit.sha, relPath);
                  },
                  ev.currentTarget
                );
              },
            }),
          ];
      frag.appendChild(
        el("div", { className: "history-file-row" }, [
          el("span", { className: "mono-path", text: relPath }),
          el("div", { className: "row-actions" }, actions),
        ])
      );
    });
    filesBox.appendChild(frag);
    return filesBox;
  }

  function renderSyncView() {
    const app = state.appState;
    if (!app) {
      return;
    }
    const cfg = app.config;
    const sync = app.sync_status || {};
    byId("sync-device-badge").textContent = cfg ? cfg.device_name : "Not set";
    byId("sync-local-changes").textContent = String(sync.local_changes || 0);
    byId("sync-ahead-behind").textContent = (sync.ahead || 0) + " / " + (sync.behind || 0);

    const res = state.lastSyncResult;
    const lockedBanner = byId("locked-file-banner");
    const oversizedBanner = byId("oversized-banner");
    const resultBanner = byId("sync-result-banner");

    if (res && res.locked_file) {
      byId("locked-file-message").textContent =
        res.message || ("Close this PDF in Edge, then click Retry Sync: " + res.locked_file);
      lockedBanner.classList.remove("hidden");
    } else {
      lockedBanner.classList.add("hidden");
    }

    const oversized = (res && res.oversized_warnings) || [];
    const oversizedList = byId("oversized-warnings-list");
    const oversizedFrag = document.createDocumentFragment();
    oversizedBanner.classList.toggle("hidden", oversized.length === 0);
    oversized.forEach(function (msg) {
      oversizedFrag.appendChild(el("li", { text: msg }));
    });
    oversizedList.replaceChildren(oversizedFrag);

    if (res && res.message && !res.locked_file) {
      let extra = "";
      if (res.auto_merged_pdfs && res.auto_merged_pdfs.length > 0) {
        extra = " Auto-merged highlights in: " + res.auto_merged_pdfs.join(", ") + ".";
      }
      byId("sync-result-message").textContent = res.message + extra;
      resultBanner.className = "alert " + (res.offline ? "alert-warning" : "alert-info");
      resultBanner.classList.remove("hidden");
    } else {
      resultBanner.classList.add("hidden");
    }

    const historyList = byId("history-list");
    const frag = document.createDocumentFragment();
    byId("history-empty").classList.toggle("hidden", state.history.length > 0);

    state.history.forEach(function (commit, index) {
      const details = el("details", { className: "history-card" });
      const summary = el("summary", { className: "history-summary" }, [
        el("span", { className: "history-title", text: commit.message }),
        el("span", { className: "history-meta" }, [
          el("span", { className: "badge badge-muted", text: commit.sha.slice(0, 7) }),
          el("span", { text: formatTimestamp(commit.timestamp) }),
          el("span", { text: commit.files.length + (commit.files.length === 1 ? " file" : " files") }),
        ]),
      ]);
      details.appendChild(summary);

      let populated = false;
      if (index === 0) {
        details.open = true;
        details.appendChild(buildHistoryFilesDom(commit));
        populated = true;
      } else {
        details.addEventListener("toggle", function () {
          if (details.open && !populated) {
            details.appendChild(buildHistoryFilesDom(commit));
            populated = true;
          }
        });
      }
      frag.appendChild(details);
    });

    historyList.replaceChildren(frag);
    state.dirty.sync = false;
  }

  function getResolutionsForConflict(conflict) {
    const saved = state.conflictResolutions[conflict.path] || {};
    const out = {};
    const list = (conflict.pdf_result && conflict.pdf_result.conflicts) || [];
    list.forEach(function (item) {
      out[item.conflict_id] = saved[item.conflict_id] || item.default_choice || "local";
    });
    return out;
  }

  function setConflictAnnotationChoice(conflictPath, conflictId, choice) {
    if (!state.conflictResolutions[conflictPath]) {
      state.conflictResolutions[conflictPath] = {};
    }
    state.conflictResolutions[conflictPath][conflictId] = choice;
  }

  function renderConflictsView() {
    const app = state.appState;
    if (!app) {
      return;
    }

    const conflicts = app.conflicts || [];
    const mergeInProgress = Boolean(app.sync_status && app.sync_status.merge_in_progress);
    const completeBar = byId("complete-merge-bar");
    completeBar.classList.toggle("hidden", !(mergeInProgress && conflicts.length === 0));

    byId("conflicts-empty").classList.toggle("hidden", conflicts.length > 0 || mergeInProgress);

    const listEl = byId("conflicts-list");
    const frag = document.createDocumentFragment();

    conflicts.forEach(function (conflict) {
      const kindLabels = {
        pdf_annotation: "PDF Annotation Conflict",
        pdf_base_diverged: "PDF Content Changed",
        delete_edit: "Deleted vs Edited",
        binary: "File Conflict",
      };

      const card = el("div", { className: "card conflict-card" }, [
        el("div", { className: "card-header" }, [
          el("div", null, [
            el("h3", { className: "mono-path", text: conflict.path }),
            el("p", { className: "muted-text", text: conflict.message }),
          ]),
          el("span", {
            className: "badge badge-warning",
            text: kindLabels[conflict.kind] || conflict.kind,
          }),
        ]),
      ]);

      const pdfRes = conflict.pdf_result;
      if (conflict.kind === "pdf_annotation" && pdfRes && pdfRes.conflicts && pdfRes.conflicts.length > 0) {
        if (pdfRes.auto_merged_count > 0) {
          card.appendChild(
            el("p", {
              className: "muted-text",
              text: pdfRes.auto_merged_count + " non-overlapping highlight(s)/note(s) will be kept automatically.",
            })
          );
        }

        const currentChoices = getResolutionsForConflict(conflict);
        const byPage = {};
        pdfRes.conflicts.forEach(function (ac) {
          const pKey = String(ac.page_index);
          if (!byPage[pKey]) {
            byPage[pKey] = [];
          }
          byPage[pKey].push(ac);
        });

        Object.keys(byPage)
          .sort(function (a, b) {
            return Number(a) - Number(b);
          })
          .forEach(function (pageKey) {
            const pageNum = Number(pageKey) + 1;
            const pageBox = el("div", { className: "page-group" }, [
              el("h4", { className: "page-group-title", text: "Page " + pageNum }),
            ]);

            byPage[pageKey].forEach(function (ac) {
              const selected = currentChoices[ac.conflict_id] || ac.default_choice || "local";
              const groupName = "choice-" + conflict.path + "-" + ac.conflict_id;

              const choicesRow = el("div", {
                className: "choice-group",
                attrs: {
                  role: "radiogroup",
                  "aria-label": "Merge choice for " + ac.subtype + " on page " + pageNum + " of " + conflict.path,
                },
              });
              [
                { value: "local", label: "Keep This PC" },
                { value: "remote", label: "Keep Other PC" },
                { value: "both", label: "Keep Both" },
              ].forEach(function (opt) {
                const radio = el("input", {
                  attrs: { type: "radio", name: groupName, value: opt.value },
                  onChange: function () {
                    setConflictAnnotationChoice(conflict.path, ac.conflict_id, opt.value);
                  },
                });
                radio.checked = selected === opt.value;
                choicesRow.appendChild(
                  el("label", { className: "choice-pill" }, [radio, el("span", { text: opt.label })])
                );
              });

              pageBox.appendChild(
                el("div", { className: "annot-conflict-box" }, [
                  el("div", { className: "badge-stack" }, [
                    el("span", { className: "badge badge-accent", text: ac.subtype }),
                    el("span", { className: "badge badge-muted", text: ac.kind }),
                  ]),
                  el("div", { className: "annot-compare-grid" }, [
                    el("div", { className: "compare-side" }, [
                      el("span", { className: "compare-label", text: "This PC (Local)" }),
                      el("div", { text: ac.local_summary }),
                    ]),
                    el("div", { className: "compare-side" }, [
                      el("span", { className: "compare-label", text: "Other PC (Remote)" }),
                      el("div", { text: ac.remote_summary }),
                    ]),
                  ]),
                  choicesRow,
                ])
              );
            });

            card.appendChild(pageBox);
          });

        card.appendChild(
          el("div", { className: "conflict-footer" }, [
            el("div", { className: "conflict-footer-group" }, [
              el("button", {
                className: "btn btn-secondary btn-sm",
                text: "Preview Merged PDF",
                attrs: { type: "button", "aria-label": "Preview merged PDF for " + conflict.path },
                onClick: function () {
                  handlePreviewMergedPdf(conflict);
                },
              }),
              el("button", {
                className: "btn btn-primary btn-sm",
                text: "Apply Merge",
                attrs: { type: "button", "aria-label": "Apply annotation merge for " + conflict.path },
                onClick: function () {
                  handleResolveConflict(conflict.path, "merge", getResolutionsForConflict(conflict));
                },
              }),
            ]),
            el("div", { className: "conflict-footer-group" }, [
              el("button", {
                className: "btn btn-ghost btn-xs",
                text: "Keep Whole Local",
                attrs: { type: "button", "aria-label": "Keep whole local copy of " + conflict.path },
                onClick: function () {
                  handleResolveConflict(conflict.path, "local", null);
                },
              }),
              el("button", {
                className: "btn btn-ghost btn-xs",
                text: "Keep Whole Remote",
                attrs: { type: "button", "aria-label": "Keep whole remote copy of " + conflict.path },
                onClick: function () {
                  handleResolveConflict(conflict.path, "remote", null);
                },
              }),
              el("button", {
                className: "btn btn-ghost btn-xs",
                text: "Keep Both Files",
                attrs: { type: "button", "aria-label": "Keep both copies of " + conflict.path },
                onClick: function () {
                  handleResolveConflict(conflict.path, "both", null);
                },
              }),
            ]),
          ])
        );
      } else {
        const bothLabel = conflict.kind === "delete_edit" ? "Keep Surviving File" : "Keep Both Files";
        card.appendChild(
          el("div", { className: "conflict-footer" }, [
            el("div", { className: "conflict-footer-group" }, [
              el("button", {
                className: "btn btn-secondary btn-sm",
                text: "Keep This PC",
                attrs: { type: "button", "aria-label": "Keep This PC version of " + conflict.path },
                onClick: function () {
                  handleResolveConflict(conflict.path, "local", null);
                },
              }),
              el("button", {
                className: "btn btn-secondary btn-sm",
                text: "Keep Other PC",
                attrs: { type: "button", "aria-label": "Keep Other PC version of " + conflict.path },
                onClick: function () {
                  handleResolveConflict(conflict.path, "remote", null);
                },
              }),
              el("button", {
                className: "btn btn-primary btn-sm",
                text: bothLabel,
                attrs: { type: "button", "aria-label": bothLabel + " for " + conflict.path },
                onClick: function () {
                  handleResolveConflict(conflict.path, "both", null);
                },
              }),
            ]),
          ])
        );
      }

      frag.appendChild(card);
    });

    listEl.replaceChildren(frag);
    state.dirty.conflicts = false;
  }

  async function refreshState() {
    state.appState = await api().get_state();
    markAllViewsDirty();
    renderSidebarAndHeader();

    if (state.activeView === "courses") {
      renderCoursesView();
    } else if (state.activeView === "files") {
      if (state.appState.configured) {
        await loadFilesView();
      } else {
        renderFilesMeta();
        renderFilesTable();
        state.dirty.files = false;
      }
    } else if (state.activeView === "pastpapers") {
      renderPastPapersView();
    } else if (state.activeView === "sync") {
      if (state.appState.configured) {
        await loadHistoryView();
      } else {
        renderSyncView();
      }
    } else if (state.activeView === "conflicts") {
      renderConflictsView();
    }
  }

  async function loadFilesView() {
    try {
      const courseFolder = byId("filter-course").value || null;
      const category = byId("filter-category").value || null;
      const payload = await api().list_files(courseFolder, category);
      (payload.files || []).forEach(function (f) {
        f._lowerPath = (f.relative_path || "").toLowerCase();
      });
      state.filesPayload = payload;
      renderFilesMeta();
      renderFilesTable();
      state.dirty.files = false;
    } catch (err) {
      showToast("Couldn't load files: " + formatError(err), "danger");
    }
  }

  async function loadHistoryView() {
    try {
      state.history = await api().get_history();
      renderSyncView();
    } catch (err) {
      showToast("Couldn't load version history: " + formatError(err), "danger");
    }
  }

  async function handleBrowseFolder() {
    try {
      const res = await api().pick_library_folder();
      if (res && res.selected && res.path) {
        byId("input-library-root").value = res.path;
      }
    } catch (err) {
      showToast("Folder picker failed: " + formatError(err), "danger");
    }
  }

  async function handleSaveConfig() {
    const libraryRoot = byId("input-library-root").value.trim();
    const deviceName = byId("input-device-name").value.trim();
    const remoteUrl = byId("input-remote-url").value.trim();
    const branch = byId("input-branch").value.trim() || "main";
    const btn = byId("btn-save-config");
    const prevRoot = state.appState && state.appState.config ? state.appState.config.library_root : "";

    btn.disabled = true;
    try {
      state.appState = await api().configure_library(libraryRoot, deviceName, remoteUrl, branch);
      state.settingsOpen = false;
      if (prevRoot && prevRoot !== libraryRoot) {
        state.lastExtractResult = null;
        state.lastSyncResult = null;
      }
      markAllViewsDirty();
      renderSidebarAndHeader();
      renderCoursesView();
      showToast("Study library is ready.", "success");
    } catch (err) {
      showToast(formatError(err), "danger");
    } finally {
      btn.disabled = false;
    }
  }

  async function handleToggleCourse(courseId, enabled, checkbox, rowEl) {
    checkbox.disabled = true;
    try {
      const updatedCourses = await api().set_course_enabled(courseId, enabled);
      state.appState.courses = updatedCourses;
      if (rowEl) {
        rowEl.classList.toggle("course-disabled", !enabled);
      }
      updateEnabledCourseCount();
      state.dirty.files = true;
    } catch (err) {
      checkbox.checked = !enabled;
      showToast("Couldn't update course: " + formatError(err), "danger");
    } finally {
      checkbox.disabled = false;
    }
  }

  async function handleRenameCourse(courseId, newName, btn) {
    btn.disabled = true;
    try {
      const updatedCourses = await api().rename_course_folder(courseId, newName);
      state.appState.courses = updatedCourses;
      state.dirty.files = true;
      renderCoursesView();
      const refreshedRow = document.querySelector('.course-row[data-course-id="' + courseId + '"] button');
      if (refreshedRow) {
        refreshedRow.focus();
      }
      showToast("Course folder renamed.", "success");
    } catch (err) {
      showToast("Rename failed: " + formatError(err), "danger");
    } finally {
      btn.disabled = false;
    }
  }

  function renderProgressLog(messages, running, reset) {
    const card = byId("extract-progress-card");
    const logEl = byId("extract-progress-log");
    const stateBadge = byId("extract-progress-state");
    card.classList.remove("hidden");
    stateBadge.textContent = running ? "Running" : "Done";
    stateBadge.className = "badge " + (running ? "badge-info" : "badge-success");

    const list = messages || [];
    if (reset || list.length < state.renderedLogCount) {
      logEl.replaceChildren();
      state.renderedLogCount = 0;
    }
    if (list.length > state.renderedLogCount) {
      const frag = document.createDocumentFragment();
      for (let i = state.renderedLogCount; i < list.length; i += 1) {
        frag.appendChild(el("li", { text: list[i] }));
      }
      logEl.appendChild(frag);
      state.renderedLogCount = list.length;
      logEl.scrollTop = logEl.scrollHeight;
    }
  }

  async function handleSyncWble() {
    const btn = byId("btn-sync-wble");
    const syncBtn = byId("btn-sync-now");
    state.syncBusy = true;
    setButtonLoading(btn, true, "Pulling from WBLE...", "Sync from WBLE");
    if (syncBtn) {
      syncBtn.disabled = true;
    }
    renderProgressLog(["Checking WBLE session..."], true, true);

    let pollActive = true;
    let pollTimer = null;

    async function pollOnce() {
      if (!pollActive) {
        return;
      }
      try {
        const prog = await api().get_extract_progress();
        if (pollActive && prog && prog.messages) {
          renderProgressLog(prog.messages, prog.running, false);
        }
      } catch (_ignored) {
        // Ignore transient polling read errors while sync completes
      } finally {
        if (pollActive) {
          pollTimer = setTimeout(pollOnce, 400);
        }
      }
    }
    pollTimer = setTimeout(pollOnce, 400);

    try {
      const res = await api().start_wble_sync();
      pollActive = false;
      if (pollTimer) {
        clearTimeout(pollTimer);
      }
      if (res.progress) {
        renderProgressLog(res.progress, false, false);
      }
      const progBadge = byId("extract-progress-state");
      if (res.cancelled) {
        progBadge.textContent = "Cancelled";
        progBadge.className = "badge badge-warning";
        showToast(res.message || "WBLE sign-in was cancelled.", "warning");
      } else {
        progBadge.textContent = "Done";
        progBadge.className = "badge badge-success";
        state.lastExtractResult = res;
        showToast(
          "WBLE pull done: " + (res.downloaded || 0) + " new, " + (res.updated_replaced || 0) + " updated.",
          "success"
        );
      }
    } catch (err) {
      pollActive = false;
      if (pollTimer) {
        clearTimeout(pollTimer);
      }
      byId("extract-progress-state").textContent = "Failed";
      byId("extract-progress-state").className = "badge badge-danger";
      showToast("WBLE pull failed: " + formatError(err), "danger");
    } finally {
      state.syncBusy = false;
      setButtonLoading(btn, false, "Pulling from WBLE...", "Sync from WBLE");
      await refreshState();
    }
  }

  async function handleOpenInEdge(relPath) {
    try {
      await api().open_in_edge(relPath);
    } catch (err) {
      showToast("Couldn't open in Edge: " + formatError(err), "danger");
    }
  }

  async function handleOpenFolder(relPath) {
    try {
      await api().open_folder(relPath);
    } catch (err) {
      showToast("Couldn't open folder: " + formatError(err), "danger");
    }
  }

  function restorePostActionFocus(fallbackEl) {
    if (fallbackEl && fallbackEl.isConnected && typeof fallbackEl.focus === "function") {
      fallbackEl.focus();
      return;
    }
    const titleEl = byId("view-title");
    if (titleEl) {
      titleEl.focus();
    }
  }

  function openMoveModal(file, triggerEl) {
    state.lastModalTrigger = triggerEl || document.activeElement;
    state.movingPath = file.relative_path;
    byId("move-modal-file").textContent = file.relative_path;
    const catSelect = byId("move-category-select");
    const catFrag = document.createDocumentFragment();
    const categories = (state.appState && state.appState.categories) || [
      "Lecture",
      "Tutorial",
      "Practical",
      "Assignment",
      "Test",
      "Others",
    ];
    categories.forEach(function (cat) {
      catFrag.appendChild(el("option", { text: cat, attrs: { value: cat } }));
    });
    catSelect.replaceChildren(catFrag);
    catSelect.value = categories.indexOf(file.category) !== -1 ? file.category : "Others";
    byId("move-subfolder-input").value = "";
    setBackgroundInert(true);
    byId("move-modal").classList.remove("hidden");
    catSelect.focus();
  }

  function closeMoveModal(skipFocusRestore) {
    const trigger = state.lastModalTrigger;
    state.movingPath = "";
    state.lastModalTrigger = null;
    byId("move-modal").classList.add("hidden");
    setBackgroundInert(false);
    if (!skipFocusRestore) {
      restorePostActionFocus(trigger);
    }
  }

  async function handleConfirmMove() {
    if (!state.movingPath) {
      return;
    }
    const newCategory = byId("move-category-select").value;
    const subfolder = byId("move-subfolder-input").value.trim();
    const btn = byId("btn-move-confirm");
    btn.disabled = true;
    try {
      const res = await api().move_file(state.movingPath, newCategory, subfolder);
      closeMoveModal(true);
      showToast("Moved to " + res.new_path, "success");
      await refreshState();
      restorePostActionFocus(byId("filter-search"));
    } catch (err) {
      showToast("Move failed: " + formatError(err), "danger");
    } finally {
      btn.disabled = false;
    }
  }

  function openConfirmModal(title, message, onConfirm, triggerEl) {
    state.lastModalTrigger = triggerEl || document.activeElement;
    byId("confirm-modal-title").textContent = title;
    byId("confirm-modal-message").textContent = message;
    state.confirmAction = onConfirm;
    setBackgroundInert(true);
    byId("confirm-modal").classList.remove("hidden");
    byId("btn-confirm-cancel").focus();
  }

  function closeConfirmModal(skipFocusRestore) {
    const trigger = state.lastModalTrigger;
    state.confirmAction = null;
    state.lastModalTrigger = null;
    byId("confirm-modal").classList.add("hidden");
    setBackgroundInert(false);
    if (!skipFocusRestore) {
      restorePostActionFocus(trigger);
    }
  }

  async function handleDeleteFile(relPath) {
    try {
      const res = await api().delete_file(relPath);
      showToast(
        res.wble_tracked ? "Deleted and added to Ignored WBLE Items." : "File deleted.",
        "info"
      );
      await refreshState();
      restorePostActionFocus(byId("filter-search"));
    } catch (err) {
      showToast("Delete failed: " + formatError(err), "danger");
    }
  }

  async function handleRestoreIgnoredItem(manifestKey) {
    try {
      const res = await api().restore_ignored_item(manifestKey);
      showToast(res.message || "Item restored. Pull from WBLE to re-download it.", "success");
      await refreshState();
    } catch (err) {
      showToast("Restore failed: " + formatError(err), "danger");
    }
  }

  async function handleSyncNow() {
    const btn = byId("btn-sync-now");
    const wbleBtn = byId("btn-sync-wble");
    state.syncBusy = true;
    setButtonLoading(btn, true, "Syncing...", "Sync Now");
    if (wbleBtn) {
      wbleBtn.disabled = true;
    }
    try {
      const res = await api().sync_now();
      state.lastSyncResult = res;
      state.syncBusy = false;
      setButtonLoading(btn, false, "Syncing...", "Sync Now");
      await refreshState();

      if (res.locked_file) {
        showToast("Sync paused: close the open PDF in Edge and retry.", "danger");
      } else if (res.conflicts && res.conflicts.length > 0) {
        showToast(res.conflicts.length + " conflict(s) need your review.", "warning");
        switchView("conflicts", true);
      } else if (res.offline) {
        showToast(res.message || "Saved locally (offline).", "warning");
      } else {
        showToast(res.message || "Library is synced.", "success");
      }
    } catch (err) {
      state.syncBusy = false;
      setButtonLoading(btn, false, "Syncing...", "Sync Now");
      renderSidebarAndHeader();
      showToast("Sync failed: " + formatError(err), "danger");
    }
  }

  async function handlePreviewHistoryFile(sha, relPath) {
    try {
      const res = await api().preview_history_file(sha, relPath);
      if (!res.ok) {
        showToast(res.message || "Preview failed.", "danger");
      }
    } catch (err) {
      showToast("Preview failed: " + formatError(err), "danger");
    }
  }

  async function handleRestoreHistoryFile(sha, relPath) {
    try {
      const res = await api().restore_history_file(sha, relPath);
      if (!res.ok) {
        showToast(res.message || "Restore failed.", "danger");
        return;
      }
      showToast("Restored '" + relPath + "' as snapshot " + res.commit_sha.slice(0, 7) + ".", "success");
      await refreshState();
      restorePostActionFocus(byId("btn-refresh-history"));
    } catch (err) {
      showToast("Restore failed: " + formatError(err), "danger");
    }
  }

  async function handlePreviewMergedPdf(conflict) {
    try {
      const resolutions = getResolutionsForConflict(conflict);
      const res = await api().preview_merged_pdf(conflict.path, resolutions);
      if (!res.ok) {
        showToast(res.message || "Preview failed.", "danger");
      }
    } catch (err) {
      showToast("Preview failed: " + formatError(err), "danger");
    }
  }

  async function handleResolveConflict(conflictPath, choice, resolutions) {
    try {
      const res = await api().resolve_conflict(conflictPath, choice, resolutions);
      if (!res.ok) {
        showToast(res.message || "Conflict resolution failed.", "danger");
        return;
      }
      delete state.conflictResolutions[conflictPath];
      showToast("Resolved '" + conflictPath + "'.", "success");
      await refreshState();
    } catch (err) {
      showToast("Resolution failed: " + formatError(err), "danger");
    }
  }

  async function handleCompleteMerge() {
    const btn = byId("btn-complete-merge");
    btn.disabled = true;
    try {
      const res = await api().complete_merge();
      state.lastSyncResult = res;
      await refreshState();
      if (res.offline) {
        showToast(res.message || "Merge saved locally (offline).", "warning");
      } else if (res.conflicts && res.conflicts.length > 0) {
        showToast(res.message || "Remaining conflicts need resolution.", "warning");
      } else {
        showToast(res.message || "Merge complete and pushed.", "success");
        switchView("sync", true);
      }
    } catch (err) {
      showToast("Complete merge failed: " + formatError(err), "danger");
    } finally {
      btn.disabled = false;
    }
  }

  function resetFilesFilters() {
    byId("filter-course").value = "";
    byId("filter-category").value = "";
    byId("filter-search").value = "";
    state.statusChip = "all";
    document.querySelectorAll(".chip").forEach(function (c) {
      const active = c.getAttribute("data-chip") === "all";
      c.classList.toggle("active", active);
      c.setAttribute("aria-pressed", active ? "true" : "false");
    });
    if (state.appState && state.appState.configured) {
      loadFilesView();
    } else {
      renderFilesTable();
    }
  }

  function trapModalTab(modal, ev) {
    const focusables = Array.prototype.slice.call(modal.querySelectorAll(FOCUSABLE_SELECTOR));
    if (focusables.length === 0) {
      return;
    }
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (ev.shiftKey && document.activeElement === first) {
      ev.preventDefault();
      last.focus();
    } else if (!ev.shiftKey && document.activeElement === last) {
      ev.preventDefault();
      first.focus();
    }
  }

  function renderPastPapersView() {
    const app = state.appState;
    const codes = (app && app.suggested_course_codes) || [];
    const wrap = byId("pyp-quick-codes-wrap");
    const chipBox = byId("pyp-quick-codes");
    if (wrap && chipBox) {
      wrap.classList.toggle("hidden", codes.length === 0);
      const frag = document.createDocumentFragment();
      codes.forEach(function (code) {
        frag.appendChild(
          el("button", {
            className: "chip",
            text: code,
            attrs: { type: "button", "data-pyp-code": code },
          })
        );
      });
      chipBox.replaceChildren(frag);
    }

    const res = state.pypSearchResult;
    const card = byId("pyp-results-card");
    if (!res || !res.ok) {
      card.classList.add("hidden");
      state.dirty.pastpapers = false;
      return;
    }

    card.classList.remove("hidden");
    const papers = res.papers || [];
    byId("pyp-results-title").textContent =
      res.course_code + (res.course_title ? " — " + res.course_title : "");
    byId("pyp-results-meta").textContent =
      papers.length + (papers.length === 1 ? " paper found" : " papers found") +
      " · Saves to " + (res.target_folder || res.course_code + "/Past Year Papers");

    const tbody = byId("pyp-results-tbody");
    const emptyEl = byId("pyp-results-empty");
    emptyEl.classList.toggle("hidden", papers.length > 0);
    const frag = document.createDocumentFragment();
    papers.forEach(function (paper, idx) {
      const statusBadge = paper.ignored
        ? el("span", { className: "badge badge-muted", text: "Ignored" })
        : paper.already_downloaded
          ? el("span", { className: "badge badge-success", text: "Downloaded" })
          : el("span", { className: "badge badge-info", text: "Ready" });

      const cb = el("input", {
        attrs: {
          type: "checkbox",
          class: "pyp-select-cb",
          "data-file-id": paper.file_id,
          "aria-label": "Select " + (paper.exam_session || paper.fname || paper.file_id),
        },
      });
      cb.checked = !paper.already_downloaded && !paper.ignored;
      cb.disabled = Boolean(paper.ignored);

      frag.appendChild(
        el("tr", { className: paper.already_downloaded ? "" : (paper.ignored ? "course-disabled" : "") }, [
          el("td", null, [cb]),
          el("td", null, [
            el("div", { className: "file-primary", text: paper.exam_session || paper.fname || ("Paper " + (idx + 1)) }),
            el("div", { className: "file-subpath", text: paper.fname || paper.file_id }),
          ]),
          el("td", { text: paper.mode || "—" }),
          el("td", { className: "tabular-num", text: paper.size_label || "—" }),
          el("td", null, [statusBadge]),
        ])
      );
    });
    tbody.replaceChildren(frag);
    state.dirty.pastpapers = false;
  }

  function renderPypProgressLog(messages, running, reset) {
    const card = byId("pyp-progress-card");
    const logEl = byId("pyp-progress-log");
    const badge = byId("pyp-progress-state");
    card.classList.remove("hidden");
    badge.textContent = running ? "Running" : "Done";
    badge.className = "badge " + (running ? "badge-info" : "badge-success");
    const list = messages || [];
    if (reset || list.length < state.renderedPypLogCount) {
      logEl.replaceChildren();
      state.renderedPypLogCount = 0;
    }
    if (list.length > state.renderedPypLogCount) {
      const frag = document.createDocumentFragment();
      for (let i = state.renderedPypLogCount; i < list.length; i += 1) {
        frag.appendChild(el("li", { text: list[i] }));
      }
      logEl.appendChild(frag);
      state.renderedPypLogCount = list.length;
      logEl.scrollTop = logEl.scrollHeight;
    }
  }

  async function handlePypSearch() {
    const codeInput = byId("input-pyp-code");
    const code = (codeInput.value || "").trim().toUpperCase();
    const level = byId("select-pyp-level").value || "";
    if (!code) {
      showToast("Enter a course code first (for example: UECM1723).", "warning");
      codeInput.focus();
      return;
    }
    codeInput.value = code;
    const btn = byId("btn-pyp-search");
    setButtonLoading(btn, true, "Searching...", "Search Papers");
    try {
      const res = await api().search_past_papers(code, level);
      if (res.cancelled) {
        showToast(res.message || "Portal sign-in was cancelled.", "warning");
      } else {
        state.pypSearchResult = res;
        renderPastPapersView();
        showToast(
          "Found " + ((res.papers || []).length) + " past year paper(s) for " + res.course_code + ".",
          "success"
        );
      }
      await refreshState();
    } catch (err) {
      showToast("Past paper search failed: " + formatError(err), "danger");
    } finally {
      setButtonLoading(btn, false, "Searching...", "Search Papers");
    }
  }

  async function handlePypDownload(fileIds) {
    const codeInput = byId("input-pyp-code");
    const code = (codeInput.value || "").trim().toUpperCase();
    const level = byId("select-pyp-level").value || "";
    if (!code) {
      showToast("Enter a course code first (for example: UECM1723).", "warning");
      codeInput.focus();
      return;
    }
    codeInput.value = code;
    const btnAll = byId("btn-pyp-download-all");
    const btnSel = byId("btn-pyp-download-selected");
    state.syncBusy = true;
    setButtonLoading(btnAll, true, "Downloading...", "Download All");
    if (btnSel) {
      btnSel.disabled = true;
    }
    renderPypProgressLog(["Starting download for " + code + "..."], true, true);

    let pollActive = true;
    let pollTimer = null;
    async function pollOnce() {
      if (!pollActive) {
        return;
      }
      try {
        const prog = await api().get_extract_progress();
        if (pollActive && prog && prog.messages) {
          renderPypProgressLog(prog.messages, prog.running, false);
        }
      } catch (_ignored) {
        // Ignore transient polling read errors while downloading
      } finally {
        if (pollActive) {
          pollTimer = setTimeout(pollOnce, 400);
        }
      }
    }
    pollTimer = setTimeout(pollOnce, 400);

    try {
      const res = await api().download_past_papers(code, level, fileIds);
      pollActive = false;
      if (pollTimer) {
        clearTimeout(pollTimer);
      }
      if (res.progress) {
        renderPypProgressLog(res.progress, false, false);
      }
      const badge = byId("pyp-progress-state");
      if (res.cancelled) {
        badge.textContent = "Cancelled";
        badge.className = "badge badge-warning";
        showToast(res.message || "Portal sign-in was cancelled.", "warning");
      } else {
        badge.textContent = "Done";
        badge.className = "badge badge-success";
        showToast(
          "Saved " + (res.downloaded || 0) + " paper(s) into " + res.target_folder + " (" + (res.skipped || 0) + " skipped).",
          res.warnings && res.warnings.length > 0 ? "warning" : "success"
        );
        if (
          state.pypSearchResult &&
          state.pypSearchResult.course_code === code &&
          (!res.warnings || res.warnings.length === 0)
        ) {
          state.pypSearchResult.papers.forEach(function (p) {
            if (!p.ignored && (fileIds === null || fileIds.indexOf(p.file_id) !== -1)) {
              p.already_downloaded = true;
            }
          });
        }
      }
    } catch (err) {
      pollActive = false;
      if (pollTimer) {
        clearTimeout(pollTimer);
      }
      byId("pyp-progress-state").textContent = "Failed";
      byId("pyp-progress-state").className = "badge badge-danger";
      showToast("Download failed: " + formatError(err), "danger");
    } finally {
      state.syncBusy = false;
      setButtonLoading(btnAll, false, "Downloading...", "Download All");
      if (btnSel) {
        btnSel.disabled = false;
      }
      await refreshState();
    }
  }

  function wireEvents() {
    document.querySelectorAll(".nav-item").forEach(function (btn) {
      btn.addEventListener("click", function () {
        switchView(btn.getAttribute("data-view"), false);
      });
    });

    const themeBtn = byId("btn-toggle-theme");
    if (themeBtn) {
      themeBtn.addEventListener("click", function () {
        const isDark = document.documentElement.getAttribute("data-theme") === "dark";
        applyTheme(isDark ? "light" : "dark");
      });
    }

    byId("btn-toggle-settings").addEventListener("click", function () {
      state.settingsOpen = !state.settingsOpen;
      if (state.settingsOpen) {
        syncSettingsInputsFromConfig();
      }
      switchView("courses", false);
      renderSidebarAndHeader();
    });

    byId("btn-close-settings").addEventListener("click", function () {
      state.settingsOpen = false;
      renderSidebarAndHeader();
      byId("btn-toggle-settings").focus();
    });

    byId("btn-browse-folder").addEventListener("click", handleBrowseFolder);
    byId("btn-save-config").addEventListener("click", handleSaveConfig);
    byId("btn-sync-wble").addEventListener("click", handleSyncWble);
    byId("btn-goto-files").addEventListener("click", function () {
      switchView("files", true);
    });

    byId("filter-course").addEventListener("change", loadFilesView);
    byId("filter-category").addEventListener("change", loadFilesView);
    byId("filter-search").addEventListener("input", function () {
      if (state.searchTimer) {
        clearTimeout(state.searchTimer);
      }
      state.searchTimer = setTimeout(function () {
        state.searchTimer = null;
        renderFilesTable();
      }, 220);
    });

    // Single delegated click handler for all file-table action buttons
    byId("files-tbody").addEventListener("click", function (ev) {
      const btn = ev.target && ev.target.closest ? ev.target.closest("button[data-action]") : null;
      if (!btn) {
        return;
      }
      const idx = Number(btn.getAttribute("data-idx"));
      const file = state.visibleFiles[idx];
      if (!file) {
        return;
      }
      const action = btn.getAttribute("data-action");
      if (action === "open") {
        handleOpenInEdge(file.relative_path);
      } else if (action === "folder") {
        handleOpenFolder(file.relative_path);
      } else if (action === "move") {
        openMoveModal(file, btn);
      } else if (action === "delete") {
        openConfirmModal(
          "Delete file",
          "Remove '" + file.relative_path + "' from this PC? If it came from WBLE, it will stay ignored on future pulls until you restore it.",
          function () {
            handleDeleteFile(file.relative_path);
          },
          btn
        );
      }
    });

    const resetBtn = byId("btn-reset-filters");
    if (resetBtn) {
      resetBtn.addEventListener("click", resetFilesFilters);
    }

    byId("btn-refresh-files").addEventListener("click", loadFilesView);
    byId("btn-open-library-folder").addEventListener("click", function () {
      handleOpenFolder("");
    });

    document.querySelectorAll(".chip").forEach(function (chipBtn) {
      chipBtn.addEventListener("click", function () {
        document.querySelectorAll(".chip").forEach(function (c) {
          c.classList.remove("active");
          c.setAttribute("aria-pressed", "false");
        });
        chipBtn.classList.add("active");
        chipBtn.setAttribute("aria-pressed", "true");
        state.statusChip = chipBtn.getAttribute("data-chip") || "all";
        renderFilesTable();
      });
    });

    byId("btn-sync-now").addEventListener("click", handleSyncNow);
    byId("btn-retry-sync").addEventListener("click", handleSyncNow);
    byId("btn-refresh-history").addEventListener("click", loadHistoryView);
    byId("btn-complete-merge").addEventListener("click", handleCompleteMerge);

    byId("btn-pyp-search").addEventListener("click", handlePypSearch);
    byId("btn-pyp-download-all").addEventListener("click", function () {
      handlePypDownload(null);
    });
    byId("btn-pyp-download-selected").addEventListener("click", function () {
      const ids = Array.prototype.slice
        .call(document.querySelectorAll(".pyp-select-cb:checked"))
        .map(function (cb) {
          return cb.getAttribute("data-file-id");
        })
        .filter(Boolean);
      if (ids.length === 0) {
        showToast("Select at least one paper to download.", "warning");
        return;
      }
      handlePypDownload(ids);
    });
    byId("btn-pyp-select-missing").addEventListener("click", function () {
      const papers = (state.pypSearchResult && state.pypSearchResult.papers) || [];
      const missingIds = {};
      papers.forEach(function (p) {
        if (!p.already_downloaded && !p.ignored) {
          missingIds[p.file_id] = true;
        }
      });
      document.querySelectorAll(".pyp-select-cb").forEach(function (cb) {
        cb.checked = Boolean(missingIds[cb.getAttribute("data-file-id")]);
      });
    });
    byId("pyp-quick-codes").addEventListener("click", function (ev) {
      const chip = ev.target && ev.target.closest ? ev.target.closest("button[data-pyp-code]") : null;
      if (chip) {
        byId("input-pyp-code").value = chip.getAttribute("data-pyp-code") || "";
        byId("input-pyp-code").focus();
      }
    });
    byId("input-pyp-code").addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        handlePypSearch();
      }
    });

    byId("btn-move-cancel").addEventListener("click", function () {
      closeMoveModal(false);
    });
    const moveCancelSecondary = byId("btn-move-cancel-secondary");
    if (moveCancelSecondary) {
      moveCancelSecondary.addEventListener("click", function () {
        closeMoveModal(false);
      });
    }
    byId("btn-move-confirm").addEventListener("click", handleConfirmMove);
    byId("move-modal").addEventListener("click", function (ev) {
      if (ev.target === byId("move-modal")) {
        closeMoveModal(false);
      }
    });

    byId("btn-confirm-cancel").addEventListener("click", function () {
      closeConfirmModal(false);
    });
    byId("btn-confirm-ok").addEventListener("click", function () {
      const action = state.confirmAction;
      closeConfirmModal(true);
      if (action) {
        action();
      }
    });
    byId("confirm-modal").addEventListener("click", function (ev) {
      if (ev.target === byId("confirm-modal")) {
        closeConfirmModal(false);
      }
    });

    // Global keyboard navigation + modal Tab focus trap
    document.addEventListener("keydown", function (ev) {
      const openModal = getOpenModal();
      if (openModal) {
        if (ev.key === "Escape") {
          ev.preventDefault();
          if (openModal.id === "move-modal") {
            closeMoveModal(false);
          } else {
            closeConfirmModal(false);
          }
        } else if (ev.key === "Tab") {
          trapModalTab(openModal, ev);
        }
        return;
      }

      if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "k") {
        ev.preventDefault();
        switchView("files", false);
        const searchEl = byId("filter-search");
        if (searchEl) {
          searchEl.focus();
          searchEl.select();
        }
        return;
      }
      if (ev.altKey && !ev.ctrlKey && !ev.metaKey) {
        const viewByKey = {
          "1": "courses",
          "2": "files",
          "3": "pastpapers",
          "4": "sync",
          "5": "conflicts",
        };
        if (viewByKey[ev.key]) {
          ev.preventDefault();
          switchView(viewByKey[ev.key], true);
        }
      }
    });
  }

  async function initApp() {
    initTheme();
    wireEvents();
    try {
      await refreshState();
      if (state.appState && state.appState.active_conflicts_count > 0) {
        switchView("conflicts", false);
      }
    } catch (err) {
      showToast("Couldn't initialize dashboard: " + formatError(err), "danger");
    }
  }

  window.addEventListener("dragover", function (e) {
    e.preventDefault();
  });
  window.addEventListener("drop", function (e) {
    e.preventDefault();
  });

  if (window.pywebview && window.pywebview.api) {
    initApp();
  } else {
    window.addEventListener("pywebviewready", initApp, { once: true });
  }
})();
