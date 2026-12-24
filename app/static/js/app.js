/* NutriSync Interactive UI Helpers & Optimistic Async Sync */
document.addEventListener("DOMContentLoaded", () => {
  // 1. All-Age Comfort Mode (Large Text Toggle)
  const comfortBtn = document.getElementById("comfort-mode-btn");
  const applyComfortMode = (enabled) => {
    document.documentElement.classList.toggle("comfort-mode", enabled);
    if (comfortBtn) {
      comfortBtn.classList.toggle("active", enabled);
      comfortBtn.setAttribute("aria-pressed", enabled ? "true" : "false");
    }
  };
  try {
    applyComfortMode(localStorage.getItem("nutrisync_newui_comfort_mode") === "1");
  } catch (_) {
    applyComfortMode(false);
  }
  if (comfortBtn) {
    comfortBtn.addEventListener("click", () => {
      const next = !document.documentElement.classList.contains("comfort-mode");
      try {
        localStorage.setItem("nutrisync_newui_comfort_mode", next ? "1" : "0");
      } catch (_) {}
      applyComfortMode(next);
    });
  }

  // --------------------------------------------------------------------------
  // Shared Helpers (Idempotency, Fetch JSON, Async Error Feedback)
  // --------------------------------------------------------------------------
  const makeIdempotencyKey = () => {
    if (window.crypto && typeof window.crypto.randomUUID === "function") {
      return window.crypto.randomUUID();
    }
    return `ns-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  };

  const errorToast = document.getElementById("async-error-toast");
  const errorToastMsg = document.getElementById("async-error-message");
  const dismissErrorBtn = document.getElementById("dismiss-async-error-btn");
  let errorTimer = null;

  const showAsyncError = (message) => {
    if (!errorToast || !errorToastMsg) return;
    errorToastMsg.textContent = message || "Database save failed. Previous state restored.";
    errorToast.classList.remove("hidden");
    if (errorTimer) window.clearTimeout(errorTimer);
    errorTimer = window.setTimeout(() => {
      errorToast.classList.add("hidden");
    }, 5000);
  };

  if (dismissErrorBtn && errorToast) {
    dismissErrorBtn.addEventListener("click", () => errorToast.classList.add("hidden"));
  }

const postJson = async (url, payload, idempotencyKey) => {
    const key = idempotencyKey || makeIdempotencyKey();
    const resp = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/json",
        Accept: "application/json",
        "X-Requested-With": "fetch",
        "X-Idempotency-Key": key,
      },
      body: JSON.stringify({ ...payload, idempotency_key: key }),
    });
    let data = {};
    try {
      data = await resp.json();
    } catch (_) {
      data = {};
    }
    if (!resp.ok || data.ok === false) {
      const err = new Error(data.error || `Request failed (${resp.status})`);
      err.status = resp.status;
      err.data = data;
      throw err;
    }
    return data;
  };

  // --------------------------------------------------------------------------
  // Daily Date Rollover (Asia/Kuala_Lumpur) & BFCache Sync
  // --------------------------------------------------------------------------
  const KL_TIMEZONE = "Asia/Kuala_Lumpur";

  const getKlTodayIso = (now = new Date()) => {
    try {
      const parts = new Intl.DateTimeFormat("en-US", {
        timeZone: KL_TIMEZONE,
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
      }).formatToParts(now);
      const map = {};
      parts.forEach((p) => {
        if (p.type !== "literal") map[p.type] = p.value;
      });
      if (map.year && map.month && map.day) {
        return `${map.year}-${map.month}-${map.day}`;
      }
    } catch (_) {}
    const klMs = now.getTime() + 8 * 60 * 60 * 1000;
    return new Date(klMs).toISOString().slice(0, 10);
  };

  const formatKlDate = (value) => {
    if (!value) return "";
    const raw = String(value).trim();
    if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) return raw;
    const parsed = new Date(raw);
    if (Number.isNaN(parsed.getTime())) return raw.slice(0, 10);
    return new Date(parsed.getTime() + 8 * 3600000).toISOString().slice(0, 16).replace("T", " ") + " MYT";
  };

  const getMsUntilNextKlMidnight = (now = new Date()) => {
    const klToday = getKlTodayIso(now);
    const nextMidnightUtcMs = Date.parse(`${klToday}T00:00:00+08:00`) + 24 * 60 * 60 * 1000;
    // Small buffer so the Flask server clock in Asia/Kuala_Lumpur is also past midnight.
    const delay = nextMidnightUtcMs - now.getTime() + 1500;
    return Math.max(1500, Math.min(delay, 24 * 60 * 60 * 1000 + 5000));
  };

  const initialKlDate = getKlTodayIso();
  const hasDailyWorkspace = Boolean(
    document.querySelector(
      "[data-water-widget], [data-steps-widget], [data-async-meal-toggle], [data-meal-card]"
    )
  );
  let activePendingWrites = 0;
  let rolloverInProgress = false;
  let rolloverTimer = null;

  const getPageSelectedDate = () => {
    const stepsEl = document.querySelector("[data-steps-widget]");
    if (stepsEl) {
      const val = stepsEl.getAttribute("data-selected-date");
      if (val) return val.trim().slice(0, 10);
    }
    const listEl = document.getElementById("meal-checklist-list");
    if (listEl) {
      const val = listEl.getAttribute("data-active-plan-date");
      if (val) return val.trim().slice(0, 10);
    }
    return null;
  };

  const isTodayBoundDate = (targetDate) => {
    if (!targetDate) return true;
    return String(targetDate).trim().slice(0, 10) === initialKlDate;
  };

  const rolloverToCurrentKlDay = () => {
    if (rolloverInProgress) return;
    rolloverInProgress = true;
    if (rolloverTimer) {
      window.clearTimeout(rolloverTimer);
      rolloverTimer = null;
    }

    const url = new URL(window.location.href);
    const dateParam = url.searchParams.get("date");
    if (dateParam && dateParam.trim().slice(0, 10) === initialKlDate) {
      url.searchParams.delete("date");
      window.location.replace(url.toString());
      return;
    }
    window.location.reload();
  };

  const checkAndHandleDateRollover = ({ selectedDate = null, allowDeferred = false } = {}) => {
    if (!hasDailyWorkspace || rolloverInProgress) return false;
    if (getKlTodayIso() === initialKlDate) return false;
    if (!isTodayBoundDate(selectedDate)) return false;
    if (allowDeferred && activePendingWrites > 0) return false;
    rolloverToCurrentKlDay();
    return true;
  };

  const scheduleKlMidnightRollover = () => {
    if (!hasDailyWorkspace || rolloverInProgress) return;
    if (rolloverTimer) window.clearTimeout(rolloverTimer);
    rolloverTimer = window.setTimeout(() => {
      if (checkAndHandleDateRollover({ selectedDate: getPageSelectedDate(), allowDeferred: true })) {
        return;
      }
      scheduleKlMidnightRollover();
    }, getMsUntilNextKlMidnight());
  };

  if (hasDailyWorkspace) {
    scheduleKlMidnightRollover();

    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") {
        checkAndHandleDateRollover({ selectedDate: getPageSelectedDate(), allowDeferred: true });
      }
    });

    window.addEventListener("pageshow", (event) => {
      if (event.persisted) {
        window.location.reload();
        return;
      }
      checkAndHandleDateRollover({ selectedDate: getPageSelectedDate(), allowDeferred: true });
    });
  }

  // --------------------------------------------------------------------------
  // Unified Sidebar Toggle (Push Layout for Both Full-Screen & Half-Screen)
  // --------------------------------------------------------------------------
  const appShell = document.querySelector(".app-shell");
  const openMenuBtn = document.getElementById("mobile-menu-open");

  // Auto-tutup sidebar semasa mula buka di skrin kecil/separuh supaya luas
  if (appShell && window.innerWidth <= 1080) {
    appShell.classList.add("sidebar-collapsed");
  }

  if (openMenuBtn && appShell) {
    openMenuBtn.addEventListener("click", () => {
      appShell.classList.toggle("sidebar-collapsed");
    });
  }

  // --------------------------------------------------------------------------
  // Header Account Profile Dropdown Menu
  // --------------------------------------------------------------------------
  const profileMenuWrap = document.getElementById("profile-menu-wrap");
  const profileMenuBtn = document.getElementById("profile-menu-btn");
  const profileDropdown = document.getElementById("profile-dropdown");

  if (profileMenuWrap && profileMenuBtn && profileDropdown) {
    let closeDropdownTimer = null;

    const openProfileMenu = () => {
      if (closeDropdownTimer) {
        window.clearTimeout(closeDropdownTimer);
        closeDropdownTimer = null;
      }
      profileDropdown.hidden = false;
      profileMenuBtn.setAttribute("aria-expanded", "true");
      window.requestAnimationFrame(() => {
        profileDropdown.classList.add("is-open");
      });
    };

    const closeProfileMenu = (restoreFocus = false) => {
      if (profileDropdown.hidden) return;
      profileDropdown.classList.remove("is-open");
      profileMenuBtn.setAttribute("aria-expanded", "false");
      if (closeDropdownTimer) window.clearTimeout(closeDropdownTimer);
      closeDropdownTimer = window.setTimeout(() => {
        profileDropdown.hidden = true;
      }, 160);
      if (restoreFocus) profileMenuBtn.focus();
    };

    profileMenuBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      const isOpen = profileMenuBtn.getAttribute("aria-expanded") === "true";
      if (isOpen) {
        closeProfileMenu(false);
      } else {
        openProfileMenu();
      }
    });

    document.addEventListener("click", (e) => {
      if (!profileMenuWrap.contains(e.target)) {
        closeProfileMenu(false);
      }
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && profileMenuBtn.getAttribute("aria-expanded") === "true") {
        closeProfileMenu(true);
      }
    });
  }

  // --------------------------------------------------------------------------
  // Dashboard: Daily Water Intake (+250ml / +500ml / Reset) — Confirmed Sync
  // --------------------------------------------------------------------------
  const waterWidget = document.querySelector("[data-water-widget]");
  if (waterWidget) {
    const initialWaterRaw = Number(waterWidget.getAttribute("data-water-ml") || 0);
    let waterMl = Number.isFinite(initialWaterRaw) ? Math.max(0, Math.round(initialWaterRaw)) : 0;
    const waterTargetMl = Math.max(1, Number(waterWidget.getAttribute("data-water-target-ml") || 2500));
    const activityLevel = waterWidget.getAttribute("data-activity-level") || "Moderately Active";

    const waterFill = document.getElementById("water-fill");
    const vesselPct = document.getElementById("water-vessel-pct");
    const vesselMl = document.getElementById("water-vessel-ml");
    const loggedMlEl = document.getElementById("water-logged-ml");
    const remainingEl = document.getElementById("water-remaining-text");
    const statusPill = document.getElementById("water-status-pill");
    const resetTrigger = document.getElementById("water-reset-trigger");
    const resetPopover = document.getElementById("water-reset-popover");
    const resetCancel = document.getElementById("water-reset-cancel");
    const resetForm = document.querySelector("[data-async-water-reset]");

    const renderWater = (ml) => {
      const safeMl = Math.max(0, Math.round(ml));
      const pct = Math.min(100, Math.round((safeMl / waterTargetMl) * 100));
      const remaining = Math.max(0, waterTargetMl - safeMl);
      const formatted = safeMl.toLocaleString("en-US");

      waterWidget.setAttribute("data-water-ml", String(safeMl));
      if (waterFill) waterFill.style.height = `${Math.max(4, pct)}%`;
      if (vesselPct) vesselPct.textContent = `${pct}%`;
      if (vesselMl) vesselMl.textContent = `${formatted} mL`;
      if (loggedMlEl) loggedMlEl.textContent = formatted;
      if (remainingEl) {
        remainingEl.textContent = `${remaining} mL remaining for ${activityLevel} hydration target.`;
      }
      if (statusPill) {
        if (safeMl >= waterTargetMl) {
          statusPill.className = "pill pill-emerald";
          statusPill.textContent = "Target Reached!";
        } else {
          statusPill.className = "pill pill-sky font-mono tabular-nums";
          statusPill.textContent = `${pct}% Complete`;
        }
      }
      if (safeMl <= 0 && resetPopover && resetTrigger) {
        resetPopover.classList.add("hidden");
        resetTrigger.setAttribute("aria-expanded", "false");
      }
    };

    const addButtons = Array.from(
      document.querySelectorAll('[data-async-water-add] button[type="submit"]')
    );
    let waterQueue = Promise.resolve();
    let pendingWaterAdds = 0;
    let resetInFlight = false;

    document.querySelectorAll("[data-async-water-add]").forEach((form) => {
      form.addEventListener("submit", (e) => {
        e.preventDefault();
        if (checkAndHandleDateRollover({ selectedDate: null })) return;

        const volInput = form.querySelector('input[name="volume_ml"]');
        const volumeMl = Number(volInput ? volInput.value : 250);
        if (!Number.isInteger(volumeMl) || volumeMl <= 0 || volumeMl > 5000) {
          showAsyncError("Water volume must be between 1 and 5,000 mL.");
          return;
        }

        const btn = form.querySelector('button[type="submit"]');
        const idemKey = makeIdempotencyKey();
        pendingWaterAdds += 1;
        activePendingWrites += 1;
        if (btn) btn.setAttribute("aria-busy", "true");

        waterQueue = waterQueue.then(async () => {
          try {
            const data = await postJson(form.action, { volume_ml: volumeMl }, idemKey);
            const confirmedAdded = Number(data.volume_ml);
            if (data.ok !== true || !Number.isFinite(confirmedAdded) || confirmedAdded <= 0) {
              throw new Error("Unable to confirm water intake saved. Refresh to check the database.");
            }
            if (data.water_ml !== undefined && Number.isFinite(Number(data.water_ml))) {
              waterMl = Math.max(0, Math.round(Number(data.water_ml)));
            } else {
              waterMl += Math.round(confirmedAdded);
            }
            renderWater(waterMl);
          } catch (err) {
            showAsyncError(err.message);
          } finally {
            pendingWaterAdds = Math.max(0, pendingWaterAdds - 1);
            activePendingWrites = Math.max(0, activePendingWrites - 1);
            if (pendingWaterAdds === 0) {
              addButtons.forEach((b) => b.removeAttribute("aria-busy"));
            }
            if (activePendingWrites === 0) {
              checkAndHandleDateRollover({ selectedDate: getPageSelectedDate(), allowDeferred: true });
            }
          }
        });
      });
    });

    const closeResetPopover = () => {
      if (!resetPopover || !resetTrigger) return;
      resetPopover.classList.add("hidden");
      resetTrigger.setAttribute("aria-expanded", "false");
    };

    if (resetTrigger && resetPopover) {
      resetTrigger.addEventListener("click", (e) => {
        e.stopPropagation();
        if (checkAndHandleDateRollover({ selectedDate: null })) return;
        if (waterMl <= 0 && pendingWaterAdds === 0) return;
        const isHidden = resetPopover.classList.contains("hidden");
        resetPopover.classList.toggle("hidden", !isHidden);
        resetTrigger.setAttribute("aria-expanded", String(isHidden));
      });

      resetPopover.addEventListener("click", (e) => e.stopPropagation());

      document.addEventListener("click", () => closeResetPopover());
      document.addEventListener("keydown", (e) => {
        if (e.key === "Escape") closeResetPopover();
      });
    }

    if (resetCancel) {
      resetCancel.addEventListener("click", () => closeResetPopover());
    }

    if (resetForm) {
      resetForm.addEventListener("submit", (e) => {
        e.preventDefault();
        closeResetPopover();
        if (checkAndHandleDateRollover({ selectedDate: null })) return;
        if (resetInFlight || (waterMl <= 0 && pendingWaterAdds === 0)) return;

        resetInFlight = true;
        activePendingWrites += 1;
        const resetBtn = resetForm.querySelector('button[type="submit"]');
        if (resetBtn) resetBtn.disabled = true;

        const idemKey = makeIdempotencyKey();
        waterQueue = waterQueue.then(async () => {
          try {
            const data = await postJson(resetForm.action, {}, idemKey);
            const confirmedTotal = Number(data.water_ml);
            if (data.ok !== true || !Number.isFinite(confirmedTotal) || confirmedTotal < 0) {
              throw new Error("Unable to confirm water reset. Refresh to check the database.");
            }
            waterMl = Math.round(confirmedTotal);
            renderWater(waterMl);
          } catch (err) {
            showAsyncError(err.message);
          } finally {
            resetInFlight = false;
            activePendingWrites = Math.max(0, activePendingWrites - 1);
            if (resetBtn) resetBtn.disabled = false;
            if (activePendingWrites === 0) {
              checkAndHandleDateRollover({ selectedDate: getPageSelectedDate(), allowDeferred: true });
            }
          }
        });
      });
    }
  }

  // --------------------------------------------------------------------------
  // Calendar: Optimistic Weight Trajectory & Modal Sync
  // --------------------------------------------------------------------------
  const weightWidget = document.querySelector("[data-weight-widget]");
  const weightForm = document.querySelector("[data-async-weight-log]");
  if (weightWidget && weightForm) {
    const startWeight = Number(weightWidget.getAttribute("data-starting-weight") || 0);
    let currentWeight = Number(weightWidget.getAttribute("data-current-weight") || 0);
    const weightInput = document.getElementById("log-weight-input");
    const weightDisplay = document.getElementById("weight-current-display");
    const kpiWeightValue = document.getElementById("kpi-weight-value");
    const deltaPill = document.getElementById("weight-delta-pill");
    const logsContainer = document.getElementById("weight-logs-container");
    const weightModal = document.getElementById("weight-log-modal");
    let weightInFlight = false;

    const renderWeight = (w) => {
      const rounded = Math.round(w * 10) / 10;
      const delta = Math.round((rounded - startWeight) * 10) / 10;
      weightWidget.setAttribute("data-current-weight", rounded.toFixed(1));
      if (weightDisplay) weightDisplay.textContent = `${rounded.toFixed(1)} kg`;
      if (kpiWeightValue) kpiWeightValue.textContent = rounded.toFixed(1);
      if (deltaPill) {
        deltaPill.className = `pill ${delta <= 0 ? "pill-emerald" : "pill-sky"}`;
        deltaPill.textContent = `${delta >= 0 ? "+" : ""}${delta.toFixed(1)} kg`;
      }
    };

    weightForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (weightInFlight) return;
      const nextWeight = Number(weightInput ? weightInput.value : 0);
      if (!Number.isFinite(nextWeight) || nextWeight < 30 || nextWeight > 300) {
        showAsyncError("Weight must be between 30.0 and 300.0 kg.");
        return;
      }

      weightInFlight = true;
      const submitBtn = weightForm.querySelector('button[type="submit"]');
      const prevBtnText = submitBtn ? submitBtn.textContent : "Save Weight";
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.textContent = "Saving...";
      }

      const prevWeight = currentWeight;
      const prevHtml = logsContainer ? logsContainer.innerHTML : "";
      currentWeight = nextWeight;
      renderWeight(nextWeight);

      try {
        const saved = await postJson(weightForm.action, { weight_kg: nextWeight }, makeIdempotencyKey());
        if (saved.ok !== true) throw new Error("Unable to confirm weight saved.");
        if (weightModal) weightModal.classList.add("hidden");

        try {
          const response = await fetch(window.location.href, { credentials: "same-origin", cache: "no-store" });
          if (response.ok && logsContainer) {
            const page = new DOMParser().parseFromString(await response.text(), "text/html");
            const updated = page.getElementById("weight-logs-container");
            if (updated) logsContainer.replaceChildren(...updated.childNodes);
          }
        } catch (_) {}
      } catch (err) {
        currentWeight = prevWeight;
        renderWeight(prevWeight);
        if (logsContainer) logsContainer.innerHTML = prevHtml;
        showAsyncError(err.message);
      } finally {
        weightInFlight = false;
        if (submitBtn) {
          submitBtn.disabled = false;
          submitBtn.textContent = prevBtnText;
        }
      }
    });
  }

  // --------------------------------------------------------------------------
  // Calendar: Daily Step Count (Circular Gauge, Drawer & 7-Day Bars) — Confirmed Sync
  // --------------------------------------------------------------------------
  const stepsWidget = document.querySelector("[data-steps-widget]");
  if (stepsWidget) {
    const initialStepsRaw = Number(stepsWidget.getAttribute("data-step-count") || 0);
    let curSteps = Number.isFinite(initialStepsRaw) ? Math.max(0, Math.round(initialStepsRaw)) : 0;
    const initialGoalRaw = Number(stepsWidget.getAttribute("data-step-goal") || 8000);
    let stepGoal = Number.isFinite(initialGoalRaw) && initialGoalRaw > 0 ? Math.round(initialGoalRaw) : 8000;
    const selectedDate = (stepsWidget.getAttribute("data-selected-date") || "").trim() || getKlTodayIso();

    const stepsDisplay = document.getElementById("steps-current-display");
    const stepsGoalDisplay = document.getElementById("steps-goal-display");
    const stepsPctDisplay = document.getElementById("steps-pct-display");
    const stepsGaugeArc = document.getElementById("steps-gauge-arc");
    const stepsRecordBadge = document.getElementById("steps-record-badge");
    const kpiStepsValue = document.getElementById("kpi-steps-value");
    const kpiStepsMeta = document.getElementById("kpi-steps-meta");
    const stepsInput = document.getElementById("daily-steps-input");
    const stepsHiddenInput = document.getElementById("steps-add-current-input");
    const toggleDrawerBtn = document.getElementById("toggle-steps-drawer-btn");
    const manualDrawer = document.getElementById("steps-manual-drawer");

    if (toggleDrawerBtn && manualDrawer) {
      toggleDrawerBtn.addEventListener("click", () => {
        const willOpen = manualDrawer.classList.contains("hidden");
        manualDrawer.classList.toggle("hidden", !willOpen);
        toggleDrawerBtn.setAttribute("aria-expanded", String(willOpen));
        if (willOpen && stepsInput) {
          stepsInput.focus();
          stepsInput.select();
        }
      });
    }

    const renderSteps = (count, isRecorded = true, opts = {}) => {
      const targetGoal =
        Number.isFinite(Number(opts.goal)) && Number(opts.goal) > 0
          ? Math.round(Number(opts.goal))
          : stepGoal;
      const targetDate = typeof opts.date === "string" && opts.date ? opts.date : selectedDate;
      const safe = Math.max(0, Math.round(count));
      const pct =
        opts.pct !== undefined && Number.isFinite(Number(opts.pct))
          ? Math.max(0, Math.min(100, Math.round(Number(opts.pct))))
          : Math.min(100, Math.round((safe / targetGoal) * 100));
      const formatted = safe.toLocaleString("en-US");
      const gaugeCirc = 376.99;
      const gaugeOffset = gaugeCirc - (pct / 100) * gaugeCirc;

      stepsWidget.setAttribute("data-step-count", String(safe));
      stepsWidget.setAttribute("data-step-goal", String(targetGoal));
      if (stepsDisplay) stepsDisplay.textContent = formatted;
      if (stepsGoalDisplay) stepsGoalDisplay.textContent = `of ${targetGoal.toLocaleString("en-US")} steps`;
      if (stepsPctDisplay) stepsPctDisplay.textContent = `${pct}% Complete`;
      if (stepsGaugeArc) stepsGaugeArc.setAttribute("stroke-dashoffset", gaugeOffset.toFixed(2));
      if (kpiStepsValue) kpiStepsValue.textContent = formatted;
      if (kpiStepsMeta) {
        kpiStepsMeta.textContent = isRecorded ? `${pct}% of daily goal` : "No steps logged for this date";
      }
      if (stepsRecordBadge && isRecorded) {
        stepsRecordBadge.className = "pill pill-sky";
        stepsRecordBadge.textContent = "Recorded";
      }
      if (stepsInput) stepsInput.value = String(safe);
      if (stepsHiddenInput) stepsHiddenInput.value = String(safe);

      // Update Consistency Calendar card for confirmed date
      const calCard = document.querySelector(`[data-cal-day="${targetDate}"]`);
      if (calCard) {
        calCard.classList.remove("is-missing");
        const calStepsEl = calCard.querySelector("[data-cal-steps]");
        if (calStepsEl) calStepsEl.textContent = formatted;
      }

      // Update 7-Day Step History bar & value label for confirmed date
      const barCol = document.querySelector(`[data-step-bar-date="${targetDate}"]`);
      if (barCol) {
        const barValEl = barCol.querySelector(".pa-bar-val");
        if (barValEl) {
          barValEl.textContent = safe < 1000 ? formatted : `${(safe / 1000).toFixed(1)}k`;
        }
        const barRect = barCol.querySelector(".step-bar-rect");
        if (barRect) {
          barRect.classList.remove("is-missing");
          barRect.classList.toggle("is-zero", safe === 0);
          const barPct = safe > 0 ? Math.min(100, Math.max(8, Math.round((safe / targetGoal) * 100))) : 4;
          barRect.style.height = `${barPct}%`;
        }
        const barTrack = barCol.querySelector(".pa-bar-track");
        if (barTrack) barTrack.setAttribute("title", `${targetDate}: ${formatted} steps`);
      }
    };

    const stepsLogForm = document.querySelector("[data-async-steps-log]");
    const stepsAddForm = document.querySelector("[data-async-steps-add]");
    const stepButtons = [stepsLogForm, stepsAddForm]
      .filter(Boolean)
      .map((form) => form.querySelector('button[type="submit"]'))
      .filter(Boolean);
    let stepInFlight = false;

    const saveStepRequest = async (form, payload) => {
      if (stepInFlight) return;
      if (checkAndHandleDateRollover({ selectedDate })) return;

      stepInFlight = true;
      activePendingWrites += 1;
      stepButtons.forEach((button) => {
        button.disabled = true;
        button.setAttribute("aria-busy", "true");
      });

      try {
        const result = await postJson(
          form.action,
          { ...payload, log_date: selectedDate },
          makeIdempotencyKey()
        );
        if (
          result.ok !== true ||
          !Number.isInteger(result.step_count) ||
          result.step_count < 0
        ) {
          throw new Error("Unable to confirm step count saved. Refresh to check the database.");
        }

        const confirmedGoal =
          Number.isInteger(result.step_goal) && result.step_goal > 0
            ? result.step_goal
            : stepGoal;
        const confirmedPct = Number.isFinite(Number(result.step_pct))
          ? Math.max(0, Math.min(100, Math.round(Number(result.step_pct))))
          : Math.min(100, Math.round((result.step_count / confirmedGoal) * 100));
        const confirmedDate =
          typeof result.log_date === "string" && result.log_date
            ? result.log_date
            : selectedDate;

        curSteps = result.step_count;
        stepGoal = confirmedGoal;
        renderSteps(curSteps, true, {
          goal: confirmedGoal,
          pct: confirmedPct,
          date: confirmedDate,
        });

        if (manualDrawer && form === stepsLogForm) {
          manualDrawer.classList.add("hidden");
          if (toggleDrawerBtn) toggleDrawerBtn.setAttribute("aria-expanded", "false");
        }
      } catch (err) {
        showAsyncError(err.message);
      } finally {
        stepInFlight = false;
        activePendingWrites = Math.max(0, activePendingWrites - 1);
        stepButtons.forEach((button) => {
          button.disabled = false;
          button.removeAttribute("aria-busy");
        });
        if (activePendingWrites === 0) {
          checkAndHandleDateRollover({ selectedDate: getPageSelectedDate(), allowDeferred: true });
        }
      }
    };

    if (stepsLogForm) {
      stepsLogForm.addEventListener("submit", (e) => {
        e.preventDefault();
        if (stepInFlight) return;
        const rawVal = stepsInput ? stepsInput.value.trim() : "";
        const nextVal = Number(rawVal);
        if (!rawVal || !Number.isInteger(nextVal) || nextVal < 0 || nextVal > 50000) {
          showAsyncError("Please enter a whole number of steps between 0 and 50,000.");
          return;
        }
        saveStepRequest(stepsLogForm, { step_count: nextVal });
      });
    }

    if (stepsAddForm) {
      stepsAddForm.addEventListener("submit", (e) => {
        e.preventDefault();
        if (stepInFlight) return;
        const deltaInput = stepsAddForm.querySelector('input[name="steps_to_add"]');
        const rawDelta = deltaInput ? deltaInput.value.trim() : "";
        const stepsToAdd = rawDelta ? Number(rawDelta) : 1000;
        if (!Number.isInteger(stepsToAdd) || stepsToAdd <= 0) {
          showAsyncError("Please enter a positive whole number of steps to add.");
          return;
        }
        saveStepRequest(stepsAddForm, { steps_to_add: stepsToAdd });
      });
    }
  }


  // --------------------------------------------------------------------------
  // Calendar & Dashboard: Meal Completion Toggle + Progress Sync — Confirmed Sync
  // --------------------------------------------------------------------------
  const updateActivePlanAdherence = (serverSummary = null) => {
    const list = document.getElementById("meal-checklist-list");
    const dashPill = document.getElementById("dashboard-completed-pill");
    const forms = Array.from(document.querySelectorAll("[data-async-meal-toggle]"));

    const hasServerCounts =
      serverSummary &&
      Number.isInteger(serverSummary.done) &&
      Number.isInteger(serverSummary.total) &&
      serverSummary.total >= 0;

    const done = hasServerCounts
      ? serverSummary.done
      : forms.filter((f) => f.querySelector('input[name="is_completed"]')?.value === "true").length;
    const total = hasServerCounts ? serverSummary.total : forms.length;
    const pct =
      serverSummary && Number.isFinite(Number(serverSummary.pct))
        ? Math.max(0, Math.min(100, Math.round(Number(serverSummary.pct))))
        : total > 0
          ? Math.round((done / total) * 100)
          : 0;

    if (dashPill) {
      dashPill.textContent = `${done}/${total} Completed`;
    }

    // Update Progress & Activity KPI + Meal Checklist Progress Bar
    const kpiMealsVal = document.getElementById("kpi-meals-value");
    const kpiMealsMeta = document.getElementById("kpi-meals-meta");
    const mealProgSummary = document.getElementById("meal-progress-summary");
    const mealProgPct = document.getElementById("meal-progress-pct");
    const mealProgFill = document.getElementById("meal-progress-fill");

    if (kpiMealsVal) kpiMealsVal.textContent = `${done}/${total}`;
    if (mealProgSummary) mealProgSummary.textContent = `${done} of ${total} meals completed`;
    if (mealProgPct) mealProgPct.textContent = `${pct}%`;
    if (mealProgFill) mealProgFill.style.width = `${pct}%`;

    if (!list) return;
    const planDate =
      serverSummary && typeof serverSummary.planDate === "string" && serverSummary.planDate
        ? serverSummary.planDate.trim().slice(0, 10)
        : list.getAttribute("data-active-plan-date");
    if (!planDate || total === 0) return;

    if (kpiMealsMeta) {
      kpiMealsMeta.textContent = `Completed on ${planDate.slice(5)} (${pct}%)`;
    }

    const calDayCard = document.querySelector(`[data-cal-day="${planDate}"]`);
    if (calDayCard) {
      const calPctEl = calDayCard.querySelector("[data-cal-plan-pct]");
      if (calPctEl) calPctEl.textContent = `${pct}%`;

      const ringFill = calDayCard.querySelector(".pa-cal-ring-fill");
      const ringSvg = calDayCard.querySelector(".pa-cal-ring-svg");
      const ringCirc = 100.53;
      const ringOffset = ringCirc - (pct / 100) * ringCirc;

      if (ringFill) {
        ringFill.setAttribute("stroke-dashoffset", ringOffset.toFixed(2));
        ringFill.style.display = pct > 0 ? "" : "none";
      } else if (ringSvg && pct > 0) {
        const circle = document.createElementNS("http://www.w3.org/2000/svg", "circle");
        circle.setAttribute("class", "pa-cal-ring-fill");
        circle.setAttribute("cx", "20");
        circle.setAttribute("cy", "20");
        circle.setAttribute("r", "16");
        circle.setAttribute("stroke-dasharray", ringCirc.toFixed(2));
        circle.setAttribute("stroke-dashoffset", ringOffset.toFixed(2));
        ringSvg.appendChild(circle);
      }
    }
  };

  const mealToggleInFlight = new Set();
  function setDishLock(id, locked, pending = false) {
    const card = document.querySelector('[data-meal-card="' + id + '"]');
    if (!card) return;
    const modal = document.getElementById('sub-modal-' + id);
    const controls = [...card.querySelectorAll('[data-async-meal-cycle] button, [data-meal-swap-trigger] button'),
      ...(modal ? modal.querySelectorAll('[data-async-meal-swap] button') : [])];
    controls.forEach(button => {
      button.dataset.mealChange = '';
      button.disabled = locked || pending;
    });
    const note = card.querySelector('[data-lock-note]');
    if (note) note.hidden = !locked;
  }
  function dishLocked(id) {
    return mealToggleInFlight.has(id) ||
      document.querySelector('[data-meal-card="' + id + '"] [name="is_completed"]')?.value === "true";
  }

  document.querySelectorAll("[data-async-meal-toggle]").forEach((form) => {
    const mealItemId = form.getAttribute("data-meal-item-id");
    const lockKey = mealItemId || form.action;
    const hiddenInput = form.querySelector('input[name="is_completed"]');
    const btn = form.querySelector('button[type="submit"]');
    const row = form.closest("[data-meal-row]");
    const loggedSpan = row ? row.querySelector("[data-meal-logged-date]") : null;
    const isCheckboxStyle = btn ? btn.classList.contains("pa-meal-check-btn") : false;

    const applyMealState = (completed, completedAt, serverSummary = null) => {
      if (hiddenInput) hiddenInput.value = completed ? "true" : "false";
      if (row) row.classList.toggle("is-completed", completed);
      if (btn) {
        btn.setAttribute("aria-pressed", completed ? "true" : "false");
        if (isCheckboxStyle) {
          btn.classList.toggle("is-checked", completed);
        } else {
          btn.className = `btn btn-sm ${completed ? "btn-primary" : "btn-secondary"}`;
          btn.innerHTML = completed ? "&#10003; Completed" : "Mark Done";
        }
      }
      if (loggedSpan) {
        if (completed && completedAt) {
          loggedSpan.textContent = ` · Logged ${formatKlDate(completedAt)}`;
        } else {
          loggedSpan.textContent = "";
        }
      }
      updateActivePlanAdherence(serverSummary);
    };

    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (mealToggleInFlight.has(lockKey) || mealInFlight.has(mealItemId)) return;

      const listEl = document.getElementById("meal-checklist-list");
      const checklistPlanDate = listEl ? listEl.getAttribute("data-active-plan-date") : null;
      if (checkAndHandleDateRollover({ selectedDate: checklistPlanDate })) return;

      const currentCompleted = hiddenInput ? hiddenInput.value === "true" : false;
      const targetCompleted = !currentCompleted;

      mealToggleInFlight.add(lockKey);
      setDishLock(mealItemId, currentCompleted, true);
      activePendingWrites += 1;
      if (btn) {
        btn.disabled = true;
        btn.setAttribute("aria-busy", "true");
      }

      try {
        const data = await postJson(
          form.action,
          { target_completed: targetCompleted },
          makeIdempotencyKey()
        );
        if (
          data.ok !== true ||
          typeof data.is_completed !== "boolean" ||
          (mealItemId &&
            data.meal_item_id !== undefined &&
            String(data.meal_item_id) !== String(mealItemId))
        ) {
          throw new Error("Unable to confirm meal completion status. Refresh to check the database.");
        }

        applyMealState(data.is_completed, data.completed_at, {
          done: data.done_items,
          total: data.total_items,
          pct: data.adherence_pct,
          planDate: data.plan_date,
        });
      } catch (err) {
        showAsyncError(err.message);
        if (err.status === 409) {
          window.setTimeout(() => {
            window.location.reload();
          }, 1200);
        }
      } finally {
        mealToggleInFlight.delete(lockKey);
        setDishLock(mealItemId, hiddenInput?.value === "true");
        activePendingWrites = Math.max(0, activePendingWrites - 1);
        if (btn) {
          btn.disabled = false;
          btn.removeAttribute("aria-busy");
        }
        if (activePendingWrites === 0) {
          checkAndHandleDateRollover({ selectedDate: getPageSelectedDate(), allowDeferred: true });
        }
      }
    });
  });

  // --------------------------------------------------------------------------
  // Meal Plan: Async Swap Alternative & Cycle Dish (No Full Page Reload)
  // --------------------------------------------------------------------------
  const mealInFlight = new Set();

  const updateMacroSummary = (totals) => {
    const summary = document.getElementById("meal-macro-summary");
    if (!summary || !totals) return;

    const targets = {
      carbs: Number(summary.getAttribute("data-carbs-target") || 1),
      protein: Number(summary.getAttribute("data-protein-target") || 1),
      fat: Number(summary.getAttribute("data-fat-target") || 1),
      calories: Number(summary.getAttribute("data-calories-target") || 1),
    };

    const setMetric = (valId, barId, val, target, decimals) => {
      const valEl = document.getElementById(valId);
      const barEl = document.getElementById(barId);
      if (valEl) valEl.textContent = decimals === 0 ? String(Math.round(val)) : String(val);
      if (barEl) {
        const pct = Math.min(100, Math.round((val / Math.max(1, target)) * 100));
        barEl.style.width = `${pct}%`;
      }
    };

    const maintenanceEl = document.getElementById("maintenance-gap");
    if (maintenanceEl) {
      const delta = Math.round(totals.calories - Number(summary.dataset.maintenance));
      maintenanceEl.textContent = delta === 0 ? "At maintenance"
        : `${Math.abs(delta)} kcal ${delta > 0 ? "above" : "below"} maintenance`;
    }
    const gapEl = document.getElementById("meal-target-gap");
    if (gapEl) {
      const gap = Math.round(totals.calories) - Math.round(targets.calories);
      gapEl.textContent = gap === 0 ? "Planned meals match the calorie target."
        : `Planned meals are ${Math.abs(gap)} kcal ${gap > 0 ? "above" : "below"} target.`;
    }
    setMetric("macro-carbs-val", "macro-carbs-bar", totals.carbs_g, targets.carbs, 1);
    setMetric("macro-protein-val", "macro-protein-bar", totals.protein_g, targets.protein, 1);
    setMetric("macro-fat-val", "macro-fat-bar", totals.fat_g, targets.fat, 1);
    setMetric("macro-calories-val", "macro-calories-bar", totals.calories, targets.calories, 0);
  };

  const escapeHtml = (str) =>
    String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;");

  const bindSwapModalForms = (container, mealItemId) => {
    container.querySelectorAll("[data-async-meal-swap]").forEach((form) => {
      form.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (dishLocked(mealItemId) || mealInFlight.has(mealItemId)) return;
        mealInFlight.add(mealItemId);
        const btn = form.querySelector('button[type="submit"]');
        const prevText = btn ? btn.textContent : "";
        if (btn) {
          btn.disabled = true;
          btn.textContent = "Swapping...";
        }

        const altInput = form.querySelector('input[name="alternative_food_id"]');
        const altFoodId = Number(altInput ? altInput.value : 0);
        try {
          const data = await postJson(
            form.action,
            { alternative_food_id: altFoodId },
            makeIdempotencyKey()
          );
          renderUpdatedMealSlot(data);
          const modal = form.closest(".modal-backdrop");
          if (modal) modal.classList.add("hidden");
        } catch (err) {
          showAsyncError(err.message);
        } finally {
          mealInFlight.delete(mealItemId);
          if (btn) {
            btn.disabled = false;
            btn.textContent = prevText;
          }
        }
      });
    });
  };

  const renderUpdatedMealSlot = (data) => {
    if (!data || !data.slot || !data.slot.food) return;
    const slot = data.slot;
    const food = slot.food;
    const mealItemId = String(data.meal_item_id);
    const card = document.querySelector(`[data-meal-card="${mealItemId}"]`);
    if (!card) return;

    const img = card.querySelector("[data-meal-img]");
    if (img) {
      img.src = food.resolved_image_url || img.src;
      img.alt = food.food_name || "";
    }
    const halal = card.querySelector("[data-meal-halal]");
    if (halal) halal.textContent = food.halal_status || "Halal-Certified";
    const method = card.querySelector("[data-meal-method]");
    if (method) method.textContent = food.cooking_method || "Prepared";
    const prep = card.querySelector("[data-meal-prep]");
    if (prep) prep.textContent = `${food.preparation_minutes || 15} min`;
    const nameEl = card.querySelector("[data-meal-name]");
    if (nameEl) nameEl.textContent = food.food_name || "";
    const portionEl = card.querySelector("[data-portion-label]");
    if (portionEl) portionEl.textContent = food.portion_label || "";
    const kcalEl = card.querySelector("[data-meal-kcal]");
    if (kcalEl) kcalEl.textContent = `${Math.round(food.calories_kcal || 0)} kcal`;
    const descEl = card.querySelector("[data-meal-desc]");
    if (descEl) descEl.textContent = food.description || "";

    const cautionEl = card.querySelector("[data-meal-caution]");
    if (cautionEl) {
      if (slot.cautions && slot.cautions.length > 0) {
        cautionEl.textContent = slot.cautions[0];
        cautionEl.classList.remove("hidden");
      } else {
        cautionEl.textContent = "";
        cautionEl.classList.add("hidden");
      }
    }

    const chipsEl = card.querySelector("[data-meal-chips]");
    if (chipsEl) {
      chipsEl.innerHTML = `
        <div class="macro-chip" style="background:#EEF2FF;color:#4F46E5;">Carbs ${food.carbohydrates_g}g</div>
        <div class="macro-chip" style="background:#ECFDF5;color:#064E3B;">Protein ${food.protein_g}g</div>
        <div class="macro-chip" style="background:#FFF1F2;color:#F43F5E;">Fat ${food.fat_g}g</div>
        <div class="macro-chip" style="background:#F1F5F9;color:#334155;">Na ${food.nutrients_unverified || (food.missing_nutrients || []).includes("sodium_mg") || food.sodium_mg == null ? "N/A" : Math.round(food.sodium_mg) + "mg"}</div>
        <div class="macro-chip" style="background:#F1F5F9;color:#334155;">K ${food.nutrients_unverified || (food.missing_nutrients || []).includes("potassium_mg") || food.potassium_mg == null ? "N/A" : Math.round(food.potassium_mg) + "mg"}</div>
        <div class="macro-chip" style="background:#F1F5F9;color:#334155;">Fibre ${food.nutrients_unverified || (food.missing_nutrients || []).includes("fibre_g") || food.fibre_g == null ? "N/A" : Number(food.fibre_g).toFixed(1) + "g"}</div>
      `;
    }

    const ingEl = card.querySelector("[data-meal-ingredients]");
    if (ingEl) {
      ingEl.textContent = Array.isArray(food.ingredients) ? food.ingredients.join(" · ") : "";
    }

    const curFoodInput = card.querySelector("[data-current-food-input]");
    if (curFoodInput) curFoodInput.value = String(food.food_id || "");

    const subs = Array.isArray(slot.substitutes) ? slot.substitutes : [];
    const swapTriggerWrap = card.querySelector("[data-meal-swap-trigger]");
    if (swapTriggerWrap) {
      if (subs.length > 0) {
        swapTriggerWrap.innerHTML = `<button type="button" data-open-modal="sub-modal-${mealItemId}" class="btn btn-primary btn-sm" style="width:100%;">Swap Alternative (${subs.length})</button>`;
        const openBtn = swapTriggerWrap.querySelector("[data-open-modal]");
        if (openBtn) {
          openBtn.addEventListener("click", () => {
            const modal = document.getElementById(`sub-modal-${mealItemId}`);
            if (modal) modal.classList.remove("hidden");
          });
        }
      } else {
        swapTriggerWrap.innerHTML = `<span class="btn btn-secondary btn-sm" style="width:100%;opacity:0.6;cursor:default;">No Direct Swap</span>`;
      }
    }

    const modal = document.getElementById(`sub-modal-${mealItemId}`);
    const modalList = modal ? modal.querySelector("[data-modal-sub-list]") : null;
    if (modalList) {
      modalList.innerHTML = subs
        .map((sub) => {
          const diff = Math.round(Number(sub.calorie_difference || 0));
          const diffStr = `${diff >= 0 ? "+" : ""}${diff} kcal`;
          return `
            <div style="padding:14px;border-radius:12px;background:#F8FAFC;border:1px solid #E2E8F0;">
              <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:8px;">
                <div>
                  <div style="font-size:12px;color:#64748B;">Original: <strong>${escapeHtml(sub.original_food_name)}</strong></div>
                  <div style="font-size:14px;font-weight:700;color:#064E3B;">&rarr; ${escapeHtml(sub.alternative_name)}</div>
                </div>
                <span class="pill pill-emerald font-mono">${diffStr}</span>
              </div>
              <p style="margin:8px 0;font-size:12px;color:#475569;">${escapeHtml(sub.description)}</p>
              <form action="/meal-items/${mealItemId}/swap" method="post" data-async-meal-swap data-meal-item-id="${mealItemId}">
                <input type="hidden" name="alternative_food_id" value="${escapeHtml(sub.alternative_food_id)}">
                <button type="submit" class="btn btn-primary btn-sm">Apply Healthier Swap</button>
              </form>
            </div>
          `;
        })
        .join("");
      bindSwapModalForms(modalList, mealItemId);
    }

    setDishLock(mealItemId, !!slot.is_completed);
    const rangeStatus = document.getElementById("range-status");
    if (rangeStatus && data.planned_totals?.range_status) {
      rangeStatus.textContent = data.planned_totals.range_status;
    }
    updateMacroSummary(data.planned_totals);
  };

  document.querySelectorAll("[data-async-meal-cycle]").forEach((form) => {
    const mealItemId = form.getAttribute("data-meal-item-id");
    form.addEventListener("submit", async (e) => {
      e.preventDefault();
      if (dishLocked(mealItemId) || mealInFlight.has(mealItemId)) return;
      mealInFlight.add(mealItemId);

      const btn = form.querySelector('button[type="submit"]');
      const prevHtml = btn ? btn.innerHTML : "";
      if (btn) {
        btn.disabled = true;
        btn.textContent = "Cycling...";
      }

      const slotInput = form.querySelector('input[name="slot_key"]');
      const foodInput = form.querySelector('input[name="current_food_id"]');
      try {
        const data = await postJson(
          form.action,
          {
            slot_key: slotInput ? slotInput.value : "breakfast",
            current_food_id: Number(foodInput ? foodInput.value : 0),
          },
          makeIdempotencyKey()
        );
        renderUpdatedMealSlot(data);
      } catch (err) {
        showAsyncError(err.message);
      } finally {
        mealInFlight.delete(mealItemId);
        if (btn) {
          btn.disabled = false;
          btn.innerHTML = prevHtml;
        }
      }
    });
  });

  document.querySelectorAll("[data-modal-sub-list]").forEach((listEl) => {
    const modal = listEl.closest(".modal-backdrop");
    const mealItemId = modal ? modal.id.replace("sub-modal-", "") : "";
    bindSwapModalForms(listEl, mealItemId);
  });

  // --------------------------------------------------------------------------
  // Auth screen tabs, real-time validation & 3-step onboarding wizard
  // --------------------------------------------------------------------------
  const tabLogin = document.getElementById("tab-login");
  const tabSignup = document.getElementById("tab-signup");
  const loginForm = document.getElementById("login-form");
  const signupForm = document.getElementById("signup-form");
  const resetForm = document.getElementById("reset-password-form");
  const toggleResetBtn = document.getElementById("toggle-reset-panel");
  const closeResetBtn = document.getElementById("close-reset-panel");

  if (tabLogin && tabSignup && loginForm && signupForm) {
    tabLogin.addEventListener("click", () => {
      tabLogin.classList.add("active");
      tabSignup.classList.remove("active");
      loginForm.classList.remove("hidden");
      signupForm.classList.add("hidden");
    });
    tabSignup.addEventListener("click", () => {
      tabSignup.classList.add("active");
      tabLogin.classList.remove("active");
      signupForm.classList.remove("hidden");
      loginForm.classList.add("hidden");
      if (resetForm) resetForm.classList.add("hidden");
    });
  }

  if (toggleResetBtn && resetForm) {
    toggleResetBtn.addEventListener("click", () => {
      resetForm.classList.toggle("hidden");
    });
  }
  if (closeResetBtn && resetForm) {
    closeResetBtn.addEventListener("click", () => {
      resetForm.classList.add("hidden");
    });
  }

  // Show / Hide password toggles (eye icons)
  document.querySelectorAll("[data-toggle-password]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const targetId = btn.getAttribute("data-toggle-password");
      const input = targetId ? document.getElementById(targetId) : null;
      if (!input) return;
      const reveal = input.type === "password";
      input.type = reveal ? "text" : "password";
      btn.setAttribute("aria-pressed", reveal ? "true" : "false");
      btn.setAttribute("aria-label", reveal ? "Hide password" : "Show password");
      const eyeOpen = btn.querySelector(".eye-open");
      const eyeClosed = btn.querySelector(".eye-closed");
      if (eyeOpen) eyeOpen.classList.toggle("hidden", reveal);
      if (eyeClosed) eyeClosed.classList.toggle("hidden", !reveal);
    });
  });

  // Email validation helper
  const EMAIL_PATTERN =
    /^[A-Za-z0-9](?:[A-Za-z0-9._%+-]{0,62}[A-Za-z0-9])?@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$/;

  const setFieldFeedback = (inputEl, feedbackEl, state, message) => {
    if (inputEl) {
      inputEl.classList.toggle("is-invalid", state === "error");
      inputEl.classList.toggle("is-valid", state === "success");
    }
    if (feedbackEl) {
      feedbackEl.textContent = message || "";
      feedbackEl.classList.toggle("is-error", state === "error");
      feedbackEl.classList.toggle("is-success", state === "success");
    }
  };

  const validateEmailFormat = (rawValue) => {
    if (!rawValue) {
      return { valid: false, message: "Email address is required." };
    }
    if (/\s/.test(rawValue)) {
      return { valid: false, message: "Email address must not contain spaces." };
    }
    const lower = rawValue.toLowerCase();
    if (lower.includes("..") || !EMAIL_PATTERN.test(lower)) {
      return {
        valid: false,
        message: "Please enter a valid email address (e.g. user@gmail.com or user@uitm.edu.my).",
      };
    }
    return { valid: true, message: "" };
  };

  // Sign In live email & password validation
  const loginEmailInput = document.getElementById("login-email");
  const loginEmailError = document.getElementById("login-email-error");
  const loginPasswordInput = document.getElementById("login-password");
  const loginPasswordError = document.getElementById("login-password-error");

  const checkLoginEmail = () => {
    if (!loginEmailInput) return true;
    const res = validateEmailFormat(loginEmailInput.value);
    setFieldFeedback(
      loginEmailInput,
      loginEmailError,
      res.valid ? "success" : "error",
      res.message
    );
    return res.valid;
  };

  if (loginEmailInput) {
    loginEmailInput.addEventListener("input", checkLoginEmail);
    loginEmailInput.addEventListener("blur", checkLoginEmail);
  }
  if (loginPasswordInput) {
    loginPasswordInput.addEventListener("input", () => {
      if (loginPasswordInput.value.length > 0) {
        setFieldFeedback(loginPasswordInput, loginPasswordError, "", "");
      }
    });
  }
  if (loginForm) {
    loginForm.addEventListener("submit", (e) => {
      const emailValid = checkLoginEmail();
      const pwValid = Boolean(loginPasswordInput && loginPasswordInput.value.length > 0);
      if (!pwValid) {
        setFieldFeedback(loginPasswordInput, loginPasswordError, "error", "Password is required.");
      }
      if (!emailValid || !pwValid) {
        e.preventDefault();
        (!emailValid ? loginEmailInput : loginPasswordInput)?.focus();
      }
    });
  }

  // Create Account: Email format + live duplicate check
  const signupNameInput = document.getElementById("signup-name");
  const signupNameError = document.getElementById("signup-name-error");
  const signupEmailInput = document.getElementById("signup-email");
  const signupEmailError = document.getElementById("signup-email-error");
  let signupEmailDuplicate = false;
  let signupEmailCheckToken = 0;
  let signupEmailTimer = null;

  const verifySignupEmailAvailability = async (emailVal) => {
    const token = ++signupEmailCheckToken;
    try {
      const resp = await fetch("/auth/check-email", {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json",
          "X-Requested-With": "fetch",
        },
        body: JSON.stringify({ email: emailVal }),
      });
      if (!resp.ok || token !== signupEmailCheckToken) return;
      const data = await resp.json();
      if (token !== signupEmailCheckToken) return;
      if (data.available === false) {
        signupEmailDuplicate = true;
        setFieldFeedback(
          signupEmailInput,
          signupEmailError,
          "error",
          data.message || "This email is already registered. Please sign in instead."
        );
      } else {
        signupEmailDuplicate = false;
        setFieldFeedback(signupEmailInput, signupEmailError, "success", "Email address is available.");
      }
    } catch (_) {}
  };

  const checkSignupEmail = (triggerRemote = true) => {
    if (!signupEmailInput) return true;
    const raw = signupEmailInput.value;
    const res = validateEmailFormat(raw);
    if (!res.valid) {
      signupEmailDuplicate = false;
      signupEmailCheckToken++;
      if (signupEmailTimer) window.clearTimeout(signupEmailTimer);
      setFieldFeedback(signupEmailInput, signupEmailError, "error", res.message);
      return false;
    }
    if (signupEmailDuplicate) {
      setFieldFeedback(
        signupEmailInput,
        signupEmailError,
        "error",
        "This email is already registered. Please sign in instead."
      );
      return false;
    }
    setFieldFeedback(signupEmailInput, signupEmailError, "success", "");
    if (triggerRemote) {
      if (signupEmailTimer) window.clearTimeout(signupEmailTimer);
      signupEmailTimer = window.setTimeout(() => {
        verifySignupEmailAvailability(raw.toLowerCase());
      }, 300);
    }
    return true;
  };

  if (signupEmailInput) {
    signupEmailInput.addEventListener("input", () => {
      signupEmailDuplicate = false;
      checkSignupEmail(true);
    });
    signupEmailInput.addEventListener("blur", () => {
      const res = validateEmailFormat(signupEmailInput.value);
      if (res.valid) {
        if (signupEmailTimer) window.clearTimeout(signupEmailTimer);
        verifySignupEmailAvailability(signupEmailInput.value.toLowerCase());
      } else {
        setFieldFeedback(signupEmailInput, signupEmailError, "error", res.message);
      }
    });
  }

  const evaluatePasswordStrength = (pw) => {
    const hasNoSpaces = !/\s/.test(pw);
    const lengthOk = pw.length >= 8 && hasNoSpaces;
    const upperOk = /[A-Z]/.test(pw);
    const lowerOk = /[a-z]/.test(pw);
    const numberOk = /[0-9]/.test(pw);
    const specialOk = /[^A-Za-z0-9\s]/.test(pw);

    const rules = {
      length: lengthOk,
      upper: upperOk,
      lower: lowerOk,
      number: numberOk,
      special: specialOk,
    };

    const metCount = Object.values(rules).filter(Boolean).length;
    const allMet = metCount === 5;

    let level = "empty";
    let label = "Enter password";
    if (pw.length > 0) {
      if (allMet) {
        level = "strong";
        label = "Strong";
      } else if (metCount >= 3 && pw.length >= 6 && hasNoSpaces) {
        level = "medium";
        label = "Medium";
      } else {
        level = "weak";
        label = "Weak";
      }
    }

    return { rules, allMet, level, label, hasNoSpaces };
  };

  const signupPasswordInput = document.getElementById("signup-password");
  const signupPasswordError = document.getElementById("signup-password-error");
  const signupConfirmInput = document.getElementById("signup-confirm-password");
  const signupConfirmError = document.getElementById("signup-confirm-error");
  const strengthLabelEl = document.getElementById("pw-strength-label");
  const strengthBars = [1, 2, 3].map((n) => document.getElementById(`pw-bar-${n}`));
  const reqListEl = document.getElementById("pw-requirements-list");

  const updatePasswordChecklistUI = () => {
    if (!signupPasswordInput) return { allMet: false, hasNoSpaces: true };
    const pw = signupPasswordInput.value;
    const res = evaluatePasswordStrength(
      pw,
      signupEmailInput ? signupEmailInput.value : "",
      signupNameInput ? signupNameInput.value : ""
    );

    if (strengthLabelEl) {
      strengthLabelEl.textContent = res.label;
      strengthLabelEl.className = `pw-strength-badge${res.level !== "empty" ? ` is-${res.level}` : ""}`;
    }

    strengthBars.forEach((bar, idx) => {
      if (!bar) return;
      bar.className = "pw-strength-bar";
      if (res.level === "weak" && idx === 0) bar.classList.add("is-weak");
      if (res.level === "medium" && idx <= 1) bar.classList.add("is-medium");
      if (res.level === "strong") bar.classList.add("is-strong");
    });

    if (reqListEl) {
      reqListEl.querySelectorAll("[data-pw-rule]").forEach((item) => {
        const key = item.getAttribute("data-pw-rule");
        const met = Boolean(key && res.rules[key]);
        item.classList.toggle("met", met);
        const icon = item.querySelector(".pw-req-icon");
        if (icon) icon.innerHTML = met ? "&#10003;" : "&#9675;";
      });
    }

    if (!res.hasNoSpaces && pw.length > 0) {
      setFieldFeedback(
        signupPasswordInput,
        signupPasswordError,
        "error",
        "Password must not contain spaces."
      );
    } else if (res.allMet) {
      setFieldFeedback(signupPasswordInput, signupPasswordError, "success", "");
    } else if (pw.length > 0) {
      signupPasswordInput.classList.remove("is-valid");
      if (signupPasswordError) signupPasswordError.textContent = "";
    } else {
      setFieldFeedback(signupPasswordInput, signupPasswordError, "", "");
    }

    return res;
  };

  const checkConfirmPasswordMatch = () => {
    if (!signupPasswordInput || !signupConfirmInput) return true;
    const pw = signupPasswordInput.value;
    const confirm = signupConfirmInput.value;
    if (!confirm) {
      setFieldFeedback(signupConfirmInput, signupConfirmError, "", "");
      return false;
    }
    if (pw !== confirm) {
      setFieldFeedback(signupConfirmInput, signupConfirmError, "error", "Passwords do not match.");
      return false;
    }
    setFieldFeedback(signupConfirmInput, signupConfirmError, "success", "Passwords match.");
    return true;
  };

  if (signupPasswordInput) {
    signupPasswordInput.addEventListener("input", () => {
      updatePasswordChecklistUI();
      if (signupConfirmInput && signupConfirmInput.value.length > 0) {
        checkConfirmPasswordMatch();
      }
    });
  }
  if (signupConfirmInput) {
    signupConfirmInput.addEventListener("input", checkConfirmPasswordMatch);
    signupConfirmInput.addEventListener("blur", checkConfirmPasswordMatch);
  }
  if (signupNameInput) {
    signupNameInput.addEventListener("input", () => {
      if (signupNameInput.value.trim()) {
        setFieldFeedback(signupNameInput, signupNameError, "success", "");
      }
      if (signupPasswordInput && signupPasswordInput.value.length > 0) {
        updatePasswordChecklistUI();
      }
    });
  }

  let currentStep = 1;
  const stepPanels = [1, 2, 3].map((n) => document.getElementById(`wizard-step-${n}`));
  const stepBars = [1, 2, 3].map((n) => document.getElementById(`wizard-bar-${n}`));
  const stepCounter = document.getElementById("wizard-step-counter");
  const ageInput = document.getElementById("signup-age");
  const underageAlert = document.getElementById("underage-alert");

  const showStep = (step) => {
    currentStep = step;
    stepPanels.forEach((el, idx) => {
      if (el) el.classList.toggle("hidden", idx + 1 !== step);
    });
    stepBars.forEach((el, idx) => {
      if (el) el.style.backgroundColor = idx + 1 <= step ? "#0D9488" : "#E2E8F0";
    });
    if (stepCounter) stepCounter.textContent = `Step ${step} of 3`;
  };

  if (ageInput && underageAlert) {
    ageInput.addEventListener("input", () => {
      const val = Number(ageInput.value);
      underageAlert.classList.toggle("hidden", !(ageInput.value !== "" && val < 18));
    });
  }

  const validateStep1 = () => {
    if (signupNameInput && !signupNameInput.value.trim()) {
      setFieldFeedback(signupNameInput, signupNameError, "error", "Full name is required.");
      signupNameInput.focus();
      return false;
    }
    if (!checkSignupEmail(false) || signupEmailDuplicate) {
      signupEmailInput?.focus();
      return false;
    }
    const pwRes = updatePasswordChecklistUI();
    if (!pwRes.allMet) {
      setFieldFeedback(
        signupPasswordInput,
        signupPasswordError,
        "error",
        "Please fulfill all password requirements before continuing."
      );
      signupPasswordInput?.focus();
      return false;
    }
    if (!signupConfirmInput || !signupConfirmInput.value) {
      setFieldFeedback(signupConfirmInput, signupConfirmError, "error", "Please confirm your password.");
      signupConfirmInput?.focus();
      return false;
    }
    if (!checkConfirmPasswordMatch()) {
      signupConfirmInput.focus();
      return false;
    }
    if (ageInput) {
      const ageVal = Number(ageInput.value);
      if (!ageInput.value || Number.isNaN(ageVal) || ageVal < 1) {
        ageInput.reportValidity();
        return false;
      }
      if (ageVal < 18) {
        underageAlert?.classList.remove("hidden");
        ageInput.focus();
        return false;
      }
    }
    return true;
  };

  const next1 = document.getElementById("wizard-next-1");
  const next2 = document.getElementById("wizard-next-2");
  const prev2 = document.getElementById("wizard-prev-2");
  const prev3 = document.getElementById("wizard-prev-3");
  if (next1) {
    next1.addEventListener("click", () => {
      if (!validateStep1()) return;
      showStep(2);
    });
  }
  if (next2) {
    next2.addEventListener("click", () => {
      const inputs = stepPanels[1]?.querySelectorAll("input, select") || [];
      for (const input of inputs) if (!input.reportValidity()) return;
      showStep(3);
    });
  }
  if (prev2) prev2.addEventListener("click", () => showStep(1));
  if (prev3) prev3.addEventListener("click", () => showStep(2));

  if (signupForm) {
    signupForm.addEventListener("submit", (e) => {
      if (!validateStep1()) {
        e.preventDefault();
        showStep(1);
      }
    });
  }

  if (resetForm) {
    const resetEmailInput = document.getElementById("reset-email");
    const resetEmailError = document.getElementById("reset-email-error");
    const resetPwInput = document.getElementById("reset-new-password");
    const resetPwError = document.getElementById("reset-password-error");
    const resetConfirmInput = document.getElementById("reset-confirm-password");
    const resetConfirmError = document.getElementById("reset-confirm-error");

    resetForm.addEventListener("submit", (e) => {
      const emailCheck = validateEmailFormat(resetEmailInput ? resetEmailInput.value : "");
      if (!emailCheck.valid) {
        e.preventDefault();
        setFieldFeedback(resetEmailInput, resetEmailError, "error", emailCheck.message);
        resetEmailInput?.focus();
        return;
      }
      setFieldFeedback(resetEmailInput, resetEmailError, "success", "");

      const pwCheck = evaluatePasswordStrength(
        resetPwInput ? resetPwInput.value : "",
        resetEmailInput ? resetEmailInput.value : ""
      );
      if (!pwCheck.allMet) {
        e.preventDefault();
        setFieldFeedback(
          resetPwInput,
          resetPwError,
          "error",
          "Password must be at least 8 characters with uppercase, lowercase, number, and special character."
        );
        resetPwInput?.focus();
        return;
      }
      setFieldFeedback(resetPwInput, resetPwError, "success", "");

      if (!resetConfirmInput || resetPwInput.value !== resetConfirmInput.value) {
        e.preventDefault();
        setFieldFeedback(resetConfirmInput, resetConfirmError, "error", "Passwords do not match.");
        resetConfirmInput?.focus();
      }
    });
  }

  const hInput = document.getElementById("signup-height");
  const wInput = document.getElementById("signup-weight");
  const bmiPreview = document.getElementById("signup-bmi-preview");
  const updateBmiPreview = () => {
    if (!hInput || !wInput || !bmiPreview) return;
    const h = Number(hInput.value) / 100;
    const w = Number(wInput.value);
    if (h > 0 && w > 0) {
      const bmi = Math.round((w / (h * h)) * 10) / 10;
      const cat =
        bmi < 18.5 ? "Underweight" : bmi <= 22.9 ? "Normal" : bmi <= 27.4 ? "Overweight" : "Obesity";
      bmiPreview.textContent = `${bmi.toFixed(1)} (${cat})`;
    }
  };
  if (hInput && wInput) {
    hInput.addEventListener("input", updateBmiPreview);
    wInput.addEventListener("input", updateBmiPreview);
    updateBmiPreview();
  }

  // Rule Explanation Page filtering
  const layerSelect = document.getElementById("rule-layer-filter");
  const ruleSearch = document.getElementById("rule-search-input");
  const statusButtons = document.querySelectorAll("[data-rule-status-filter]");
  let activeStatus = "all";

  const applyRuleFilters = () => {
    const selectedLayer = layerSelect ? layerSelect.value : "all";
    document.querySelectorAll(".rule-layer-group").forEach((group) => {
      const layer = group.getAttribute("data-layer");
      let visibleInGroup = 0;
      group.querySelectorAll(".rule-card").forEach((card) => {
        const fired = card.getAttribute("data-fired");
        const layerMatch = selectedLayer === "all" || layer === selectedLayer;
        const statusMatch =
          activeStatus === "all" ||
          (activeStatus === "fired" && fired === "true") ||
          (activeStatus === "inactive" && fired === "false");
        const query = (ruleSearch ? ruleSearch.value : "").trim().toLowerCase();
        const show = layerMatch && statusMatch && (!query || card.textContent.toLowerCase().includes(query));
        card.classList.toggle("hidden", !show);
        if (show) visibleInGroup++;
      });
      group.classList.toggle("hidden", visibleInGroup === 0);
    });
  };

  if (layerSelect) layerSelect.addEventListener("change", applyRuleFilters);
  if (ruleSearch) ruleSearch.addEventListener("input", applyRuleFilters);
  statusButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      statusButtons.forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      activeStatus = btn.getAttribute("data-rule-status-filter") || "all";
      applyRuleFilters();
    });
  });

  // Meal Plan substitute modal open/close
  document.querySelectorAll("[data-open-modal]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const modalId = btn.getAttribute("data-open-modal");
      const modal = modalId ? document.getElementById(modalId) : null;
      if (modal) modal.classList.remove("hidden");
    });
  });
  document.querySelectorAll("[data-close-modal]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const modal = btn.closest(".modal-backdrop");
      if (modal) modal.classList.add("hidden");
    });
  });

  // Landing page mobile navbar toggle
  const nsMenuBtn = document.getElementById("ns-menu-toggle");
  const nsMobileMenu = document.getElementById("ns-mobile-menu");
  if (nsMenuBtn && nsMobileMenu) {
    nsMenuBtn.addEventListener("click", () => {
      nsMobileMenu.classList.toggle("active");
    });
  }

  // Auto-switch tab & pre-select diet when arriving from landing.html or server error
  const params = new URLSearchParams(window.location.search);
  const signupFormEl = document.getElementById("signup-form");
  const initialMode = signupFormEl ? signupFormEl.getAttribute("data-initial-mode") : null;
  const mode = params.get("mode") || initialMode;
  const diet = params.get("diet");

  if (mode === "signup") {
    const signupTab = document.getElementById("tab-signup");
    if (signupTab) signupTab.click();
  }

  if (diet) {
    const dietSelect = document.getElementById("signup-diet");
    if (dietSelect) dietSelect.value = diet;
  }

  // Sync selected state on health condition & allergy chips
  document.querySelectorAll(".chip-toggle input[type='checkbox']").forEach((checkbox) => {
    const syncChipState = () => {
      checkbox.closest(".chip-toggle")?.classList.toggle("is-checked", checkbox.checked);
    };
    syncChipState();
    checkbox.addEventListener("change", syncChipState);
  });
});

// Replace broken food images with the neutral placeholder automatically
document.addEventListener(
  "error",
  (event) => {
    const img = event.target;
    if (!(img instanceof HTMLImageElement)) return;
    if (!img.matches("[data-fallback-src]")) return;
    if (img.dataset.fallbackApplied === "1") return;

    img.dataset.fallbackApplied = "1";
    img.src = img.dataset.fallbackSrc || "/static/images/meal_placeholder.svg";
    img.dataset.illustrative = "true";

    const card = img.closest("[data-meal-card]");
    const badge = card ? card.querySelector("[data-illustrative-badge]") : null;
    if (badge) badge.hidden = false;
  },
  true
);