// 100% Custom WebKitGTK-Safe UI Components:
// - Custom Dropdowns (.ui-select) + Floating Popover Portal (#ui-popover-portal)
// - Action Menu Popovers (Single Steps ▾)
// - Tactile Pill Toggle Switches (.ui-switch)
// - Numeric Steppers (.ui-stepper)
// - Custom Pointer Range Sliders (.ui-slider)
// - Custom Color Swatch & Studio Palette Popover (.ui-color)

import { $, escapeHtml } from "./api.js?v=20261227";

const selectRegistry = new Map();
const stepperRegistry = new Map();
const sliderRegistry = new Map();
const colorRegistry = new Map();

let activePopoverCleanup = null;

const CHEVRON_SVG = `<svg class="ui-select-chevron" width="14" height="14" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M4 6.2L8 10.2L12 6.2" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>`;
const CHECK_SVG = `<svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M3.5 8.3L6.6 11.4L12.6 4.8" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

const STUDIO_COLOR_PRESETS = [
  "#FFFFFF", "#FFF4D6", "#FFFF00", "#FFB800", "#E56B55", "#FF4D6D",
  "#34D399", "#38BDF8", "#60A5FA", "#C084FC", "#26211C", "#000000",
];

function getPortal() {
  let portal = $("ui-popover-portal");
  if (!portal) {
    portal = document.createElement("div");
    portal.id = "ui-popover-portal";
    portal.className = "ui-popover-portal";
    document.body.appendChild(portal);
  }
  return portal;
}

export function closeActivePopover() {
  if (activePopoverCleanup) {
    const fn = activePopoverCleanup;
    activePopoverCleanup = null;
    fn();
  }
}

function positionPopover(menu, triggerRect, minWidth = 160) {
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const width = Math.max(minWidth, triggerRect.width);
  menu.style.minWidth = `${Math.round(width)}px`;

  const menuRect = menu.getBoundingClientRect();
  const mh = menuRect.height || 220;
  const mw = menuRect.width || width;

  let top = triggerRect.bottom + 6;
  if (top + mh > vh - 12 && triggerRect.top - mh - 6 > 12) {
    top = triggerRect.top - mh - 6;
  }
  let left = triggerRect.left;
  if (left + mw > vw - 12) {
    left = Math.max(12, vw - mw - 12);
  }
  menu.style.top = `${Math.round(top)}px`;
  menu.style.left = `${Math.round(left)}px`;
}

function openPortalMenu(triggerEl, buildFn, minWidth = 160) {
  closeActivePopover();
  const portal = getPortal();
  const menu = document.createElement("div");
  menu.className = "ui-popover-menu";
  menu.setAttribute("role", "listbox");
  buildFn(menu);
  portal.appendChild(menu);

  triggerEl.setAttribute("aria-expanded", "true");
  positionPopover(menu, triggerEl.getBoundingClientRect(), minWidth);

  const onDocPointerDown = (e) => {
    if (!menu.contains(e.target) && !triggerEl.contains(e.target)) {
      closeActivePopover();
    }
  };
  const onKeyDown = (e) => {
    if (e.key === "Escape") {
      e.preventDefault();
      closeActivePopover();
      triggerEl.focus();
    }
  };
  const onReposition = () => closeActivePopover();

  window.setTimeout(() => {
    document.addEventListener("pointerdown", onDocPointerDown);
    document.addEventListener("keydown", onKeyDown);
    window.addEventListener("resize", onReposition);
  }, 0);

  activePopoverCleanup = () => {
    triggerEl.setAttribute("aria-expanded", "false");
    document.removeEventListener("pointerdown", onDocPointerDown);
    document.removeEventListener("keydown", onKeyDown);
    window.removeEventListener("resize", onReposition);
    menu.remove();
  };
}

function emitChange(el, value) {
  el.dispatchEvent(new CustomEvent("change", { bubbles: false, detail: { value } }));
}

// =========================================================================
// 1. Custom Select Dropdown (.ui-select)
// =========================================================================
export function ensureSelect(idOrEl) {
  const host = typeof idOrEl === "string" ? $(idOrEl) : idOrEl;
  if (!host) return null;
  if (selectRegistry.has(host.id)) return selectRegistry.get(host.id);

  host.innerHTML = `
    <button type="button" class="ui-select-trigger" aria-haspopup="listbox" aria-expanded="false">
      <span class="ui-select-label">Select...</span>
      ${CHEVRON_SVG}
    </button>
  `;
  const trigger = host.querySelector(".ui-select-trigger");
  const labelEl = host.querySelector(".ui-select-label");

  const state = {
    host,
    trigger,
    labelEl,
    items: [],
    value: "",
  };

  trigger.addEventListener("click", () => {
    if (trigger.getAttribute("aria-expanded") === "true") {
      closeActivePopover();
      return;
    }
    if (!state.items.length) return;
    openPortalMenu(trigger, (menu) => {
      for (const item of state.items) {
        const opt = document.createElement("button");
        opt.type = "button";
        const isSel = String(item.value) === String(state.value);
        opt.className = `ui-popover-option${isSel ? " is-selected" : ""}`;
        opt.setAttribute("role", "option");
        opt.setAttribute("aria-selected", String(isSel));
        opt.innerHTML = `
          <span>
            <span>${escapeHtml(item.label)}</span>
            ${item.hint ? `<span class="ui-popover-sub">${escapeHtml(item.hint)}</span>` : ""}
          </span>
          ${isSel ? CHECK_SVG : ""}
        `;
        opt.addEventListener("click", () => {
          const changed = String(state.value) !== String(item.value);
          setSelectValue(host.id, item.value, true);
          closeActivePopover();
          if (changed) emitChange(host, state.value);
        });
        menu.appendChild(opt);
      }
    });
  });

  selectRegistry.set(host.id, state);
  return state;
}

export function setSelectOptions(id, rawItems, selectedValue) {
  const st = ensureSelect(id);
  if (!st) return;
  st.items = (rawItems || []).map((item) => {
    if (typeof item === "string") {
      return { value: item, label: item };
    }
    return {
      value: String(item.value ?? item.id ?? ""),
      label: String(item.label ?? item.value ?? item.id ?? ""),
      hint: item.hint || "",
    };
  });
  const target =
    selectedValue !== undefined && selectedValue !== null
      ? String(selectedValue)
      : st.items[0]?.value ?? "";
  setSelectValue(id, target, true);
}

export function setSelectValue(id, val, silent = true) {
  const st = ensureSelect(id);
  if (!st) return;
  const strVal = String(val ?? "");
  const found = st.items.find((i) => i.value === strVal) || st.items[0];
  st.value = found ? found.value : strVal;
  st.labelEl.textContent = found ? found.label : strVal || "None";
  if (!silent) emitChange(st.host, st.value);
}

export function getSelectValue(id) {
  const st = ensureSelect(id);
  return st ? st.value : "";
}

export function hasSelectOption(id, val) {
  const st = ensureSelect(id);
  if (!st) return false;
  const strVal = String(val ?? "");
  return st.items.some((i) => i.value === strVal);
}

// =========================================================================
// 2. Action Popover Menu (e.g., Single Steps ▾)
// =========================================================================
export function bindActionMenu(triggerId, items, onPick) {
  const trigger = $(triggerId);
  if (!trigger) return;
  trigger.setAttribute("aria-haspopup", "menu");
  trigger.setAttribute("aria-expanded", "false");

  trigger.addEventListener("click", () => {
    if (trigger.disabled) return;
    if (trigger.getAttribute("aria-expanded") === "true") {
      closeActivePopover();
      return;
    }
    openPortalMenu(
      trigger,
      (menu) => {
        for (const item of items) {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "ui-popover-option";
          btn.innerHTML = `
            <span>
              <span>${escapeHtml(item.label)}</span>
              ${item.hint ? `<span class="ui-popover-sub">${escapeHtml(item.hint)}</span>` : ""}
            </span>
          `;
          btn.addEventListener("click", () => {
            closeActivePopover();
            onPick(item.value);
          });
          menu.appendChild(btn);
        }
      },
      195
    );
  });
}

// =========================================================================
// 3. Tactile Pill Toggle Switch (.ui-switch)
// =========================================================================
export function initSwitches(root = document) {
  root.querySelectorAll(".ui-switch").forEach((btn) => {
    if (btn.dataset.bound === "1") return;
    btn.dataset.bound = "1";
    if (!btn.querySelector(".ui-switch-thumb")) {
      btn.innerHTML = `<span class="ui-switch-thumb"></span>`;
    }
    if (!btn.hasAttribute("aria-checked")) {
      btn.setAttribute("aria-checked", "false");
    }
    const toggle = () => {
      if (btn.disabled) return;
      const next = btn.getAttribute("aria-checked") !== "true";
      btn.setAttribute("aria-checked", String(next));
      emitChange(btn, next);
    };
    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      toggle();
    });
    const wrapper = btn.closest(".switch-row");
    if (wrapper && wrapper.dataset.bound !== "1") {
      wrapper.dataset.bound = "1";
      wrapper.addEventListener("click", (e) => {
        if (e.target === btn || btn.contains(e.target)) return;
        toggle();
      });
    }
  });
}

export function getSwitch(id) {
  const el = $(id);
  return el ? el.getAttribute("aria-checked") === "true" : false;
}

export function setSwitch(id, checked, silent = true) {
  const el = $(id);
  if (!el) return;
  const val = Boolean(checked);
  el.setAttribute("aria-checked", String(val));
  if (!silent) emitChange(el, val);
}

// =========================================================================
// 4. Clean Numeric Stepper (.ui-stepper)
// =========================================================================
function roundStep(val, step) {
  const decimals = (String(step).split(".")[1] || "").length;
  return Number(val.toFixed(Math.max(decimals, 2)));
}

export function initSteppers(root = document) {
  root.querySelectorAll(".ui-stepper").forEach((host) => {
    if (stepperRegistry.has(host.id)) return;
    const min = host.dataset.min !== undefined ? parseFloat(host.dataset.min) : -Infinity;
    const max = host.dataset.max !== undefined ? parseFloat(host.dataset.max) : Infinity;
    const step = parseFloat(host.dataset.step || "1") || 1;
    const initial = parseFloat(host.dataset.value || "0") || 0;

    host.innerHTML = `
      <button type="button" class="ui-stepper-btn" data-dir="-1" aria-label="Decrease">&minus;</button>
      <input type="text" inputmode="decimal" class="ui-stepper-input" value="${initial}" />
      <button type="button" class="ui-stepper-btn" data-dir="1" aria-label="Increase">+</button>
    `;

    const inp = host.querySelector(".ui-stepper-input");
    const state = { host, inp, min, max, step, value: initial };

    const applyValue = (raw, fire) => {
      let num = parseFloat(raw);
      if (Number.isNaN(num)) num = state.value;
      num = Math.max(state.min, Math.min(state.max, roundStep(num, state.step)));
      const changed = num !== state.value;
      state.value = num;
      inp.value = String(num);
      if (fire && changed) emitChange(host, num);
    };

    host.querySelectorAll(".ui-stepper-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const dir = parseInt(btn.dataset.dir, 10);
        applyValue(state.value + dir * state.step, true);
      });
    });

    inp.addEventListener("change", () => applyValue(inp.value, true));
    inp.addEventListener("keydown", (e) => {
      if (e.key === "ArrowUp") {
        e.preventDefault();
        applyValue(state.value + state.step, true);
      } else if (e.key === "ArrowDown") {
        e.preventDefault();
        applyValue(state.value - state.step, true);
      } else if (e.key === "Enter") {
        applyValue(inp.value, true);
      }
    });

    stepperRegistry.set(host.id, state);
  });
}

export function getStepper(id) {
  const st = stepperRegistry.get(id);
  return st ? st.value : 0;
}

export function setStepper(id, val, silent = true) {
  const st = stepperRegistry.get(id);
  if (!st) return;
  let num = parseFloat(val);
  if (Number.isNaN(num)) num = st.min !== -Infinity ? st.min : 0;
  num = Math.max(st.min, Math.min(st.max, roundStep(num, st.step)));
  st.value = num;
  st.inp.value = String(num);
  if (!silent) emitChange(st.host, num);
}

// =========================================================================
// 5. Custom Styled Range Slider (.ui-slider)
// =========================================================================
export function initSliders(root = document) {
  root.querySelectorAll(".ui-slider").forEach((host) => {
    if (sliderRegistry.has(host.id)) return;
    const min = parseFloat(host.dataset.min || "0");
    const max = parseFloat(host.dataset.max || "10");
    const step = parseFloat(host.dataset.step || "0.5");
    const initial = parseFloat(host.dataset.value || String(min));

    host.setAttribute("role", "slider");
    host.setAttribute("tabindex", "0");
    host.setAttribute("aria-valuemin", String(min));
    host.setAttribute("aria-valuemax", String(max));

    host.innerHTML = `
      <div class="ui-slider-track">
        <div class="ui-slider-fill"></div>
      </div>
      <div class="ui-slider-thumb"></div>
    `;

    const fill = host.querySelector(".ui-slider-fill");
    const thumb = host.querySelector(".ui-slider-thumb");
    const state = { host, fill, thumb, min, max, step, value: initial };

    const render = () => {
      const pct = Math.max(0, Math.min(100, ((state.value - state.min) / (state.max - state.min)) * 100));
      fill.style.width = `${pct}%`;
      thumb.style.left = `${pct}%`;
      host.setAttribute("aria-valuenow", String(state.value));
    };

    const setFromClientX = (clientX, fire) => {
      const rect = host.getBoundingClientRect();
      if (!rect.width) return;
      const frac = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
      const raw = state.min + frac * (state.max - state.min);
      const snapped = Math.round((raw - state.min) / state.step) * state.step + state.min;
      const clamped = Math.max(state.min, Math.min(state.max, roundStep(snapped, state.step)));
      const changed = clamped !== state.value;
      state.value = clamped;
      render();
      if (fire && changed) {
        host.dispatchEvent(new CustomEvent("input", { detail: { value: clamped } }));
        emitChange(host, clamped);
      }
    };

    host.addEventListener("pointerdown", (e) => {
      host.classList.add("is-dragging");
      host.setPointerCapture(e.pointerId);
      setFromClientX(e.clientX, true);
    });
    host.addEventListener("pointermove", (e) => {
      if (!host.classList.contains("is-dragging")) return;
      setFromClientX(e.clientX, true);
    });
    const endDrag = () => host.classList.remove("is-dragging");
    host.addEventListener("pointerup", endDrag);
    host.addEventListener("pointercancel", endDrag);

    host.addEventListener("keydown", (e) => {
      if (e.key === "ArrowRight" || e.key === "ArrowUp") {
        e.preventDefault();
        setSlider(host.id, state.value + state.step, false);
      } else if (e.key === "ArrowLeft" || e.key === "ArrowDown") {
        e.preventDefault();
        setSlider(host.id, state.value - state.step, false);
      }
    });

    sliderRegistry.set(host.id, state);
    render();
  });
}

export function getSlider(id) {
  const st = sliderRegistry.get(id);
  return st ? st.value : 0;
}

export function setSlider(id, val, silent = true) {
  const st = sliderRegistry.get(id);
  if (!st) return;
  const clamped = Math.max(st.min, Math.min(st.max, roundStep(parseFloat(val) || st.min, st.step)));
  st.value = clamped;
  const pct = Math.max(0, Math.min(100, ((st.value - st.min) / (st.max - st.min)) * 100));
  st.fill.style.width = `${pct}%`;
  st.thumb.style.left = `${pct}%`;
  st.host.setAttribute("aria-valuenow", String(st.value));
  if (!silent) {
    st.host.dispatchEvent(new CustomEvent("input", { detail: { value: clamped } }));
    emitChange(st.host, clamped);
  }
}

// =========================================================================
// 6. Custom Color Picker Swatch (.ui-color — zero native GTK color popup)
// =========================================================================
export function initColors(root = document) {
  root.querySelectorAll(".ui-color").forEach((host) => {
    if (colorRegistry.has(host.id)) return;
    const initial = (host.dataset.value || "#ffffff").toUpperCase();
    host.innerHTML = `
      <button type="button" class="ui-color-swatch" aria-label="Pick color"></button>
      <input type="text" class="ui-color-hex" maxlength="7" value="${initial}" />
    `;
    const swatch = host.querySelector(".ui-color-swatch");
    const inp = host.querySelector(".ui-color-hex");
    const state = { host, swatch, inp, value: initial };
    swatch.style.backgroundColor = initial;

    const applyHex = (raw, fire) => {
      let clean = String(raw || "").trim().toUpperCase();
      if (!clean.startsWith("#")) clean = `#${clean}`;
      if (!/^#[0-9A-F]{6}$/.test(clean)) {
        inp.value = state.value;
        return;
      }
      const changed = clean !== state.value;
      state.value = clean;
      inp.value = clean;
      swatch.style.backgroundColor = clean;
      if (fire && changed) emitChange(host, clean);
    };

    inp.addEventListener("change", () => applyHex(inp.value, true));
    swatch.addEventListener("click", () => {
      openPortalMenu(
        swatch,
        (menu) => {
          const grid = document.createElement("div");
          grid.className = "color-palette-grid";
          for (const preset of STUDIO_COLOR_PRESETS) {
            const b = document.createElement("button");
            b.type = "button";
            b.className = "color-preset-btn";
            b.style.backgroundColor = preset;
            b.title = preset;
            b.addEventListener("click", () => {
              applyHex(preset, true);
              closeActivePopover();
            });
            grid.appendChild(b);
          }
          menu.appendChild(grid);
        },
        188
      );
    });

    colorRegistry.set(host.id, state);
  });
}

export function getColor(id) {
  const st = colorRegistry.get(id);
  return st ? st.value : "#FFFFFF";
}

export function setColor(id, hex, silent = true) {
  const st = colorRegistry.get(id);
  if (!st) return;
  let clean = String(hex || "#FFFFFF").trim().toUpperCase();
  if (!clean.startsWith("#")) clean = `#${clean}`;
  if (!/^#[0-9A-F]{6}$/.test(clean)) clean = "#FFFFFF";
  st.value = clean;
  st.inp.value = clean;
  st.swatch.style.backgroundColor = clean;
  if (!silent) emitChange(st.host, clean);
}

// =========================================================================
// 7. Boot All Declarative Custom Controls
// =========================================================================
export function initAllCustomControls(root = document) {
  root.querySelectorAll(".ui-select").forEach((el) => ensureSelect(el));
  initSwitches(root);
  initSteppers(root);
  initSliders(root);
  initColors(root);
}
