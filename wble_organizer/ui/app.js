(function () {
  "use strict";

  const VIEW_META = {
    courses: {
      title: "Courses & Extract",
      subtitle: "Select enrolled WBLE courses and download new materials into sorted folders.",
    },
    files: {
      title: "Files & Organize",
      subtitle: "Browse, open, move, or ignore files across all courses and custom subfolders.",
    },
    sync: {
      title: "Sync & History",
      subtitle: "Sync your local study library with your private Git remote and inspect snapshots.",
    },
    conflicts: {
      title: "Conflicts",
      subtitle: "Compare diverging PDF annotations or file edits before completing the merge.",
    },
  };

  const state = {
    appState: null,
    activeView: "courses",
    settingsOpen: false,
    filesPayload: { files: [], ignored_items: [], course_folders: [], categories: [] },
    history: [],
    statusChip: "all",
    lastExtractResult: null,
    lastSyncResult: null,
    conflictResolutions: {},
    movingPath: "",
    confirmAction: null,
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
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

  function api() {
    if (!window.pywebview || !window.pywebview.api) {
      throw new Error("Desktop bridge is still initializing.");
    }
    return window.pywebview.api;
  }

  function showToast(message, tone) {
    const container = byId("toast-container");
    const toast = el("div", { className: "toast toast-" + (tone || "info") }, [
      el("span", { text: message }),
      el("button", {
        className: "btn btn-ghost btn-xs",
        text: "Dismiss",
        attrs: { type: "button" },
        onClick: function () {
          toast.remove();
        },
      }),
    ]);
    container.appendChild(toast);
    setTimeout(function () {
      if (toast.parentNode) {
        toast.remove();
      }
    }, 6500);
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

  function switchView(viewName) {
    state.activeView = viewName;
    document.querySelectorAll(".nav-item").forEach(function (btn) {
      btn.classList.toggle("active", btn.getAttribute("data-view") === viewName);
    });
    document.querySelectorAll(".view").forEach(function (sec) {
      sec.classList.toggle("active", sec.id === "view-" + viewName);
    });
    const meta = VIEW_META[viewName] || VIEW_META.courses;
    byId("view-title").textContent = meta.title;
    byId("view-subtitle").textContent = meta.subtitle;

    if (viewName === "files") {
      if (state.appState && state.appState.configured) {
        loadFilesView();
      } else {
        renderFilesView();
      }
    } else if (viewName === "sync") {
      if (state.appState && state.appState.configured) {
        loadHistoryView();
      } else {
        renderSyncView();
      }
    } else if (viewName === "conflicts") {
      renderConflictsView();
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
    pathEl.textContent = configured && cfg ? cfg.library_root : "Unconfigured";
    pathEl.title = configured && cfg ? cfg.library_root : "";

    const badge = byId("conflicts-badge");
    badge.textContent = String(conflictsCount);
    badge.classList.toggle("hidden", conflictsCount === 0);

    const sessionPill = byId("pill-wble-session");
    sessionPill.textContent = sync.session_active ? "WBLE: Connected" : "WBLE: Sign in on sync";
    sessionPill.className = "pill " + (sync.session_active ? "pill-info" : "pill-muted");

    const aheadPill = byId("pill-sync-ahead");
    if (!configured) {
      aheadPill.textContent = "Setup needed";
      aheadPill.className = "pill pill-muted";
    } else if (conflictsCount > 0) {
      aheadPill.textContent = conflictsCount + " conflict(s)";
      aheadPill.className = "pill badge-danger";
    } else if (!sync.has_remote) {
      aheadPill.textContent = "Local-only mode";
      aheadPill.className = "pill pill-muted";
    } else if (sync.local_changes > 0 || sync.ahead > 0 || sync.behind > 0) {
      aheadPill.textContent = "Pending sync (" + sync.local_changes + " local)";
      aheadPill.className = "pill badge-warning";
    } else {
      aheadPill.textContent = "Up to date";
      aheadPill.className = "pill badge-success";
    }

    // Onboarding / settings panel visibility
    const showSettings = !configured || state.settingsOpen;
    byId("onboarding-panel").classList.toggle("hidden", !showSettings);
    byId("btn-close-settings").classList.toggle("hidden", !configured);

    if (!state.settingsOpen) {
      syncSettingsInputsFromConfig();
    }

    byId("btn-sync-wble").disabled = !configured;
    byId("btn-sync-now").disabled = !configured;
  }

  function renderCoursesView() {
    const app = state.appState;
    if (!app) {
      return;
    }

    const courses = app.courses || [];
    const sync = app.sync_status || {};
    const enabledCount = courses.filter(function (c) {
      return c.enabled;
    }).length;

    byId("last-wble-sync").textContent = formatTimestamp(sync.last_wble_sync_at);
    byId("enabled-courses-count").textContent = enabledCount + " / " + courses.length;

    const listEl = byId("courses-list");
    clearNode(listEl);
    byId("courses-empty").classList.toggle("hidden", courses.length > 0);

    courses.forEach(function (course) {
      const checkbox = el("input", {
        attrs: { type: "checkbox", "aria-label": "Enable " + course.raw_title },
        onChange: function () {
          handleToggleCourse(course.course_id, checkbox.checked, checkbox);
        },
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
        attrs: { type: "button" },
        onClick: function () {
          handleRenameCourse(course.course_id, folderInput.value, saveBtn);
        },
      });

      const row = el("div", { className: "course-row" }, [
        el("div", { className: "course-toggle" }, [checkbox]),
        el("div", { className: "course-info" }, [
          el("div", { className: "course-title", text: course.raw_title }),
          el("div", { className: "course-id-meta", text: "Course ID: " + course.course_id }),
        ]),
        el("div", { className: "course-folder-editor" }, [folderInput, saveBtn]),
      ]);
      listEl.appendChild(row);
    });

    renderExtractSummary();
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
    clearNode(stats);
    [
      { label: "Downloaded", value: res.downloaded },
      { label: "Replaced", value: res.updated_replaced },
      { label: "Update Conflicts", value: res.updated_conflicts },
      { label: "Skipped", value: res.skipped },
    ].forEach(function (item) {
      stats.appendChild(
        el("div", { className: "summary-stat" }, [
          el("span", { text: item.label }),
          el("strong", { text: String(item.value || 0) }),
        ])
      );
    });

    const newFiles = res.new_files || [];
    const filesWrap = byId("extract-summary-files-wrap");
    const filesList = byId("extract-summary-files");
    clearNode(filesList);
    filesWrap.classList.toggle("hidden", newFiles.length === 0);
    newFiles.forEach(function (relPath) {
      filesList.appendChild(
        el("li", null, [
          el("span", { className: "mono-path", text: relPath }),
          el("button", {
            className: "btn btn-secondary btn-xs",
            text: "Open in Edge",
            attrs: { type: "button" },
            onClick: function () {
              handleOpenInEdge(relPath);
            },
          }),
        ])
      );
    });

    const warnings = res.warnings || [];
    const warnWrap = byId("extract-summary-warnings-wrap");
    const warnList = byId("extract-summary-warnings");
    clearNode(warnList);
    warnWrap.classList.toggle("hidden", warnings.length === 0);
    warnings.forEach(function (warn) {
      warnList.appendChild(el("li", { text: warn }));
    });
  }

  function renderFilesView() {
    const payload = state.filesPayload || { files: [], ignored_items: [], course_folders: [], categories: [] };

    // Sync filter dropdowns while preserving selection
    const courseSelect = byId("filter-course");
    const prevCourse = courseSelect.value;
    clearNode(courseSelect);
    courseSelect.appendChild(el("option", { text: "All Courses", attrs: { value: "" } }));
    (payload.course_folders || []).forEach(function (folder) {
      courseSelect.appendChild(el("option", { text: folder, attrs: { value: folder } }));
    });
    courseSelect.value = prevCourse;

    const catSelect = byId("filter-category");
    const prevCat = catSelect.value;
    clearNode(catSelect);
    catSelect.appendChild(el("option", { text: "All Categories", attrs: { value: "" } }));
    (payload.categories || []).forEach(function (cat) {
      catSelect.appendChild(el("option", { text: cat, attrs: { value: cat } }));
    });
    catSelect.value = prevCat;

    const search = (byId("filter-search").value || "").trim().toLowerCase();
    const chip = state.statusChip;

    const visibleFiles = (payload.files || []).filter(function (f) {
      if (chip === "attention" && !(f.confidence === "low" || f.updated_badge)) {
        return false;
      }
      if (chip === "wble" && !f.is_wble) {
        return false;
      }
      if (chip === "personal" && f.is_wble) {
        return false;
      }
      if (search && f.relative_path.toLowerCase().indexOf(search) === -1) {
        return false;
      }
      return true;
    });

    const tbody = byId("files-tbody");
    clearNode(tbody);
    byId("files-empty").classList.toggle("hidden", visibleFiles.length > 0);

    visibleFiles.forEach(function (file) {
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
        badges.push(el("span", { className: "badge badge-warning", text: "Low Confidence" }));
      }
      if (file.updated_badge) {
        badges.push(el("span", { className: "badge badge-accent", text: "Updated" }));
      }

      const fileCellChildren = [el("div", { className: "file-primary", text: file.filename })];
      if (hasSubfolder || !file.course_folder) {
        fileCellChildren.push(el("div", { className: "file-subpath", text: file.relative_path }));
      }

      const tr = el("tr", { className: isAttention ? "row-attention" : "" }, [
        el("td", null, fileCellChildren),
        el("td", null, [
          el("div", { text: file.course_folder || "Root" }),
          el("div", { className: "file-subpath", text: file.category }),
        ]),
        el("td", null, [el("div", { className: "badge-stack" }, badges)]),
        el("td", { text: formatBytes(file.size_bytes) }),
        el("td", { className: "col-actions" }, [
          el("div", { className: "row-actions" }, [
            el("button", {
              className: "btn btn-secondary btn-xs",
              text: "Open in Edge",
              attrs: { type: "button" },
              onClick: function () {
                handleOpenInEdge(file.relative_path);
              },
            }),
            el("button", {
              className: "btn btn-secondary btn-xs",
              text: "Open Folder",
              attrs: { type: "button" },
              onClick: function () {
                handleOpenFolder(file.relative_path);
              },
            }),
            el("button", {
              className: "btn btn-secondary btn-xs",
              text: "Move",
              attrs: { type: "button" },
              onClick: function () {
                openMoveModal(file);
              },
            }),
            el("button", {
              className: "btn btn-danger-outline btn-xs",
              text: "Delete",
              attrs: { type: "button" },
              onClick: function () {
                openConfirmModal(
                  "Delete File",
                  "Delete '" + file.relative_path + "' from disk? WBLE items will stay ignored on future syncs until restored.",
                  function () {
                    handleDeleteFile(file.relative_path);
                  }
                );
              },
            }),
          ]),
        ]),
      ]);
      tbody.appendChild(tr);
    });

    // Ignored WBLE items drawer
    const ignored = payload.ignored_items || [];
    byId("ignored-count").textContent = String(ignored.length);
    const ignoredList = byId("ignored-list");
    clearNode(ignoredList);
    byId("ignored-empty").classList.toggle("hidden", ignored.length > 0);

    ignored.forEach(function (item) {
      const row = el("div", { className: "ignored-row" }, [
        el("div", null, [
          el("div", { className: "file-primary", text: item.title || item.relative_path }),
          el("div", {
            className: "file-subpath",
            text: (item.course_folder || "") + " · " + item.category + " · Deleted " + formatTimestamp(item.deleted_at),
          }),
        ]),
        el("button", {
          className: "btn btn-secondary btn-sm",
          text: "Restore",
          attrs: { type: "button" },
          onClick: function () {
            handleRestoreIgnoredItem(item.manifest_key);
          },
        }),
      ]);
      ignoredList.appendChild(row);
    });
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
      byId("locked-file-message").textContent = res.message || ("Close this file in Edge and retry: " + res.locked_file);
      lockedBanner.classList.remove("hidden");
    } else {
      lockedBanner.classList.add("hidden");
    }

    const oversized = (res && res.oversized_warnings) || [];
    const oversizedList = byId("oversized-warnings-list");
    clearNode(oversizedList);
    oversizedBanner.classList.toggle("hidden", oversized.length === 0);
    oversized.forEach(function (msg) {
      oversizedList.appendChild(el("li", { text: msg }));
    });

    if (res && res.message && !res.locked_file) {
      let extra = "";
      if (res.auto_merged_pdfs && res.auto_merged_pdfs.length > 0) {
        extra = " Auto-merged PDF(s): " + res.auto_merged_pdfs.join(", ") + ".";
      }
      byId("sync-result-message").textContent = res.message + extra;
      resultBanner.className = "alert " + (res.offline ? "alert-warning" : "alert-info");
      resultBanner.classList.remove("hidden");
    } else {
      resultBanner.classList.add("hidden");
    }

    const historyList = byId("history-list");
    clearNode(historyList);
    byId("history-empty").classList.toggle("hidden", state.history.length > 0);

    state.history.forEach(function (commit, index) {
      const details = el("details", { className: "history-card" });
      if (index === 0) {
        details.open = true;
      }

      const summary = el("summary", { className: "history-summary" }, [
        el("span", { className: "history-title", text: commit.message }),
        el("span", { className: "history-meta" }, [
          el("span", { className: "badge badge-muted", text: commit.sha.slice(0, 7) }),
          el("span", { text: formatTimestamp(commit.timestamp) }),
          el("span", { text: commit.files.length + " file(s)" }),
        ]),
      ]);
      details.appendChild(summary);

      const filesBox = el("div", { className: "history-files" });
      commit.files.forEach(function (relPath) {
        const isInternal = relPath.indexOf(".wble-organizer/") === 0 || relPath === ".gitignore";
        const actions = isInternal
          ? [el("span", { className: "badge badge-muted", text: "Metadata" })]
          : [
              el("button", {
                className: "btn btn-secondary btn-xs",
                text: "Preview",
                attrs: { type: "button" },
                onClick: function () {
                  handlePreviewHistoryFile(commit.sha, relPath);
                },
              }),
              el("button", {
                className: "btn btn-secondary btn-xs",
                text: "Restore",
                attrs: { type: "button" },
                onClick: function () {
                  openConfirmModal(
                    "Restore File Version",
                    "Restore '" + relPath + "' from snapshot " + commit.sha.slice(0, 7) + " as a new commit?",
                    function () {
                      handleRestoreHistoryFile(commit.sha, relPath);
                    }
                  );
                },
              }),
            ];
        filesBox.appendChild(
          el("div", { className: "history-file-row" }, [
            el("span", { className: "mono-path", text: relPath }),
            el("div", { className: "row-actions" }, actions),
          ])
        );
      });

      details.appendChild(filesBox);
      historyList.appendChild(details);
    });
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
    clearNode(listEl);

    conflicts.forEach(function (conflict) {
      const kindLabels = {
        pdf_annotation: "PDF Annotation Conflict",
        pdf_base_diverged: "PDF Content Diverged",
        delete_edit: "Delete vs Edit Conflict",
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
              text: pdfRes.auto_merged_count + " non-conflicting annotation(s) will be preserved automatically.",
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
            const pageBox = el("div", { className: "page-group" }, [
              el("h4", { className: "page-group-title", text: "Page " + (Number(pageKey) + 1) }),
            ]);

            byPage[pageKey].forEach(function (ac) {
              const selected = currentChoices[ac.conflict_id] || ac.default_choice || "local";
              const groupName = "choice-" + conflict.path + "-" + ac.conflict_id;

              const choicesRow = el("div", { className: "choice-group" });
              [
                { value: "local", label: "Keep Laptop / This PC" },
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
                text: "Preview Merged PDF in Edge",
                attrs: { type: "button" },
                onClick: function () {
                  handlePreviewMergedPdf(conflict);
                },
              }),
              el("button", {
                className: "btn btn-primary btn-sm",
                text: "Apply Annotation Merge",
                attrs: { type: "button" },
                onClick: function () {
                  handleResolveConflict(conflict.path, "merge", getResolutionsForConflict(conflict));
                },
              }),
            ]),
            el("div", { className: "conflict-footer-group" }, [
              el("button", {
                className: "btn btn-ghost btn-xs",
                text: "Keep Whole Local",
                attrs: { type: "button" },
                onClick: function () {
                  handleResolveConflict(conflict.path, "local", null);
                },
              }),
              el("button", {
                className: "btn btn-ghost btn-xs",
                text: "Keep Whole Remote",
                attrs: { type: "button" },
                onClick: function () {
                  handleResolveConflict(conflict.path, "remote", null);
                },
              }),
              el("button", {
                className: "btn btn-ghost btn-xs",
                text: "Keep Both Files",
                attrs: { type: "button" },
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
                text: "Keep This PC (Local)",
                attrs: { type: "button" },
                onClick: function () {
                  handleResolveConflict(conflict.path, "local", null);
                },
              }),
              el("button", {
                className: "btn btn-secondary btn-sm",
                text: "Keep Other PC (Remote)",
                attrs: { type: "button" },
                onClick: function () {
                  handleResolveConflict(conflict.path, "remote", null);
                },
              }),
              el("button", {
                className: "btn btn-primary btn-sm",
                text: bothLabel,
                attrs: { type: "button" },
                onClick: function () {
                  handleResolveConflict(conflict.path, "both", null);
                },
              }),
            ]),
          ])
        );
      }

      listEl.appendChild(card);
    });
  }

  async function refreshState() {
    state.appState = await api().get_state();
    renderSidebarAndHeader();
    renderCoursesView();
    if (state.activeView === "files" && state.appState.configured) {
      await loadFilesView();
    } else if (state.activeView === "sync" && state.appState.configured) {
      await loadHistoryView();
    } else if (state.activeView === "conflicts") {
      renderConflictsView();
    }
  }

  async function loadFilesView() {
    try {
      const courseFolder = byId("filter-course").value || null;
      const category = byId("filter-category").value || null;
      state.filesPayload = await api().list_files(courseFolder, category);
      renderFilesView();
    } catch (err) {
      showToast("Failed to load files: " + formatError(err), "danger");
    }
  }

  async function loadHistoryView() {
    try {
      state.history = await api().get_history();
      renderSyncView();
    } catch (err) {
      showToast("Failed to load history: " + formatError(err), "danger");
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

    btn.disabled = true;
    try {
      state.appState = await api().configure_library(libraryRoot, deviceName, remoteUrl, branch);
      state.settingsOpen = false;
      renderSidebarAndHeader();
      renderCoursesView();
      showToast("Study library configured and Git repository initialized.", "success");
    } catch (err) {
      showToast(formatError(err), "danger");
    } finally {
      btn.disabled = false;
    }
  }

  async function handleToggleCourse(courseId, enabled, checkbox) {
    checkbox.disabled = true;
    try {
      const updatedCourses = await api().set_course_enabled(courseId, enabled);
      state.appState.courses = updatedCourses;
      renderCoursesView();
    } catch (err) {
      checkbox.checked = !enabled;
      showToast("Failed to update course: " + formatError(err), "danger");
    } finally {
      checkbox.disabled = false;
    }
  }

  async function handleRenameCourse(courseId, newName, btn) {
    btn.disabled = true;
    try {
      const updatedCourses = await api().rename_course_folder(courseId, newName);
      state.appState.courses = updatedCourses;
      renderCoursesView();
      showToast("Course folder renamed cleanly.", "success");
    } catch (err) {
      showToast("Rename failed: " + formatError(err), "danger");
    } finally {
      btn.disabled = false;
    }
  }

  function renderProgressLog(messages, running) {
    const card = byId("extract-progress-card");
    const logEl = byId("extract-progress-log");
    const stateBadge = byId("extract-progress-state");
    card.classList.remove("hidden");
    stateBadge.textContent = running ? "Running" : "Done";
    stateBadge.className = "badge " + (running ? "badge-info" : "badge-success");
    clearNode(logEl);
    (messages || []).forEach(function (msg) {
      logEl.appendChild(el("li", { text: msg }));
    });
    logEl.scrollTop = logEl.scrollHeight;
  }

  async function handleSyncWble() {
    const btn = byId("btn-sync-wble");
    btn.disabled = true;
    btn.textContent = "Syncing WBLE...";
    renderProgressLog(["Starting WBLE sync..."], true);

    const poller = setInterval(async function () {
      try {
        const prog = await api().get_extract_progress();
        if (prog && prog.messages) {
          renderProgressLog(prog.messages, prog.running);
        }
      } catch (_ignored) {
        // Ignore transient polling read errors while sync completes
      }
    }, 350);

    try {
      const res = await api().start_wble_sync();
      clearInterval(poller);
      if (res.progress) {
        renderProgressLog(res.progress, false);
      } else {
        const progBadge = byId("extract-progress-state");
        progBadge.textContent = res.cancelled ? "Cancelled" : "Done";
        progBadge.className = "badge " + (res.cancelled ? "badge-warning" : "badge-success");
      }

      if (res.cancelled) {
        showToast(res.message || "WBLE login was cancelled.", "warning");
      } else {
        state.lastExtractResult = res;
        showToast(
          "WBLE sync complete: " + (res.downloaded || 0) + " downloaded, " + (res.updated_replaced || 0) + " updated.",
          "success"
        );
      }
      await refreshState();
    } catch (err) {
      clearInterval(poller);
      byId("extract-progress-state").textContent = "Failed";
      byId("extract-progress-state").className = "badge badge-danger";
      showToast("WBLE sync failed: " + formatError(err), "danger");
      await refreshState();
    } finally {
      btn.disabled = false;
      btn.textContent = "Sync from WBLE";
    }
  }

  async function handleOpenInEdge(relPath) {
    try {
      await api().open_in_edge(relPath);
    } catch (err) {
      showToast("Could not open in Edge: " + formatError(err), "danger");
    }
  }

  async function handleOpenFolder(relPath) {
    try {
      await api().open_folder(relPath);
    } catch (err) {
      showToast("Could not open folder: " + formatError(err), "danger");
    }
  }

  function openMoveModal(file) {
    state.movingPath = file.relative_path;
    byId("move-modal-file").textContent = file.relative_path;
    const catSelect = byId("move-category-select");
    clearNode(catSelect);
    const categories = (state.appState && state.appState.categories) || [
      "Lecture",
      "Tutorial",
      "Practical",
      "Assignment",
      "Test",
      "Others",
    ];
    categories.forEach(function (cat) {
      catSelect.appendChild(el("option", { text: cat, attrs: { value: cat } }));
    });
    catSelect.value = categories.indexOf(file.category) !== -1 ? file.category : "Others";
    byId("move-subfolder-input").value = "";
    byId("move-modal").classList.remove("hidden");
  }

  function closeMoveModal() {
    state.movingPath = "";
    byId("move-modal").classList.add("hidden");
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
      closeMoveModal();
      showToast("Moved to " + res.new_path, "success");
      await refreshState();
    } catch (err) {
      showToast("Move failed: " + formatError(err), "danger");
    } finally {
      btn.disabled = false;
    }
  }

  function openConfirmModal(title, message, onConfirm) {
    byId("confirm-modal-title").textContent = title;
    byId("confirm-modal-message").textContent = message;
    state.confirmAction = onConfirm;
    byId("confirm-modal").classList.remove("hidden");
  }

  function closeConfirmModal() {
    state.confirmAction = null;
    byId("confirm-modal").classList.add("hidden");
  }

  async function handleDeleteFile(relPath) {
    try {
      const res = await api().delete_file(relPath);
      showToast(
        res.wble_tracked ? "File deleted and added to Ignored WBLE Items." : "File deleted.",
        "info"
      );
      await refreshState();
    } catch (err) {
      showToast("Delete failed: " + formatError(err), "danger");
    }
  }

  async function handleRestoreIgnoredItem(manifestKey) {
    try {
      const res = await api().restore_ignored_item(manifestKey);
      showToast(res.message || "Restored item.", "success");
      await refreshState();
      await loadFilesView();
    } catch (err) {
      showToast("Restore failed: " + formatError(err), "danger");
    }
  }

  async function handleSyncNow() {
    const btn = byId("btn-sync-now");
    btn.disabled = true;
    btn.textContent = "Syncing...";
    try {
      const res = await api().sync_now();
      state.lastSyncResult = res;
      await refreshState();
      await loadHistoryView();

      if (res.locked_file) {
        showToast("Sync paused: close open file in Edge and retry.", "danger");
      } else if (res.conflicts && res.conflicts.length > 0) {
        showToast(res.conflicts.length + " conflict(s) need your review.", "warning");
        switchView("conflicts");
      } else if (res.offline) {
        showToast(res.message || "Committed locally (offline).", "warning");
      } else {
        showToast(res.message || "Library synced cleanly.", "success");
      }
    } catch (err) {
      showToast("Sync failed: " + formatError(err), "danger");
    } finally {
      btn.disabled = false;
      btn.textContent = "Sync Now";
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
      showToast("Restored '" + relPath + "' in new snapshot " + res.commit_sha.slice(0, 7) + ".", "success");
      await refreshState();
      await loadHistoryView();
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
      renderConflictsView();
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
      renderConflictsView();
      if (res.offline) {
        showToast(res.message || "Merge committed locally (offline).", "warning");
      } else {
        showToast(res.message || "Merge completed and pushed.", "success");
        switchView("sync");
      }
    } catch (err) {
      showToast("Complete merge failed: " + formatError(err), "danger");
    } finally {
      btn.disabled = false;
    }
  }

  function wireEvents() {
    document.querySelectorAll(".nav-item").forEach(function (btn) {
      btn.addEventListener("click", function () {
        switchView(btn.getAttribute("data-view"));
      });
    });

    byId("btn-toggle-settings").addEventListener("click", function () {
      state.settingsOpen = !state.settingsOpen;
      if (state.settingsOpen) {
        syncSettingsInputsFromConfig();
      }
      switchView("courses");
      renderSidebarAndHeader();
    });

    byId("btn-close-settings").addEventListener("click", function () {
      state.settingsOpen = false;
      renderSidebarAndHeader();
    });

    byId("btn-browse-folder").addEventListener("click", handleBrowseFolder);
    byId("btn-save-config").addEventListener("click", handleSaveConfig);
    byId("btn-sync-wble").addEventListener("click", handleSyncWble);
    byId("btn-goto-files").addEventListener("click", function () {
      switchView("files");
    });

    byId("filter-course").addEventListener("change", loadFilesView);
    byId("filter-category").addEventListener("change", loadFilesView);
    byId("filter-search").addEventListener("input", renderFilesView);
    byId("btn-refresh-files").addEventListener("click", loadFilesView);
    byId("btn-open-library-folder").addEventListener("click", function () {
      handleOpenFolder("");
    });

    document.querySelectorAll(".chip").forEach(function (chipBtn) {
      chipBtn.addEventListener("click", function () {
        document.querySelectorAll(".chip").forEach(function (c) {
          c.classList.remove("active");
        });
        chipBtn.classList.add("active");
        state.statusChip = chipBtn.getAttribute("data-chip") || "all";
        renderFilesView();
      });
    });

    byId("btn-sync-now").addEventListener("click", handleSyncNow);
    byId("btn-retry-sync").addEventListener("click", handleSyncNow);
    byId("btn-refresh-history").addEventListener("click", loadHistoryView);
    byId("btn-complete-merge").addEventListener("click", handleCompleteMerge);

    byId("btn-move-cancel").addEventListener("click", closeMoveModal);
    byId("btn-move-confirm").addEventListener("click", handleConfirmMove);
    byId("btn-confirm-cancel").addEventListener("click", closeConfirmModal);
    byId("btn-confirm-ok").addEventListener("click", function () {
      const action = state.confirmAction;
      closeConfirmModal();
      if (action) {
        action();
      }
    });
  }

  async function initApp() {
    wireEvents();
    try {
      await refreshState();
      if (state.appState && state.appState.active_conflicts_count > 0) {
        switchView("conflicts");
      }
    } catch (err) {
      showToast("Failed to initialize dashboard: " + formatError(err), "danger");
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
