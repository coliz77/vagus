/* Vagus Frontend (vanilla JS, zero deps, per-domain locking) */
(() => {
  'use strict';

  const CPU_FIELDS = [
    {
      key: 'boost', label: '处理器睿频增强', kind: 'enum',
      options: [
        [2, '积极增强（游戏）'],
        [5, '达标后增强（日常）'],
        [1, '启用增强'],
        [4, '偏节能增强'],
        [3, '偏节能'],
        [6, '达标后偏节能'],
        [0, '关闭增强'],
      ],
      tip: '关闭会降低单核性能。',
    },
    {
      key: 'epp', label: '能效偏好 EPP', kind: 'range', min: 0, max: 100, step: 5,
      tip: '0–15 性能，45 日常，80+ 省电。',
    },
    {
      key: 'scheduling_long', label: '长线程调度', kind: 'enum',
      options: [
        [2, '优先高性能核'],
        [5, '自动'],
        [4, '优先高效核'],
        [0, '所有处理器'],
        [1, '仅高性能核'],
        [3, '仅高效核'],
      ],
      tip: '“仅高性能核”可能造成多线程掉帧。',
    },
    {
      key: 'scheduling_short', label: '短线程调度', kind: 'enum',
      options: [
        [5, '自动'],
        [2, '优先高性能核'],
        [4, '优先高效核'],
        [0, '所有处理器'],
        [1, '仅高性能核'],
        [3, '仅高效核'],
      ],
      tip: '后台与短任务线程分配。',
    },
    {
      key: 'frequency1', label: 'Zen 5 最高频率', kind: 'num',
      options: [[0, '不限频 (0)'], [5000, '5000 MHz'], [4500, '4500 MHz'], [4000, '4000 MHz'], [3500, '3500 MHz'], [3000, '3000 MHz']],
      tip: '0 = 不限频；限频降温降帧。',
    },
    {
      key: 'frequency0', label: 'Zen 5c 最高频率', kind: 'num',
      options: [[0, '不限频 (0)'], [3300, '3300 MHz'], [3000, '3000 MHz'], [2500, '2500 MHz'], [2000, '2000 MHz']],
      tip: '0 = 不限频。',
    },
    {
      key: 'max', label: '最高处理器状态', kind: 'num',
      options: [[100, '100%'], [99, '99%'], [90, '90%'], [80, '80%'], [60, '60%']],
      tip: '99% 可能关闭睿频。',
    },
    {
      key: 'min', label: '最低处理器状态', kind: 'num',
      options: [[5, '5%'], [0, '0%'], [30, '30%'], [50, '50%'], [80, '80%']],
      tip: '拉高增加待机发热。',
    },
    {
      key: 'parking', label: '核心不停车比例', kind: 'num',
      options: [[100, '100%（不停车）'], [50, '50%'], [0, '0%（允许停车）']],
      tip: '100% 防唤醒卡顿，0% 更省电。',
    },
    {
      key: 'pcie_aspm', label: 'PCIe 链路节能', kind: 'enum',
      options: [[0, '关闭'], [1, '中等'], [2, '最大节能']],
      tip: '影响 PCIe 唤醒延迟。',
    },
  ];

  const MODE_LABELS = { 0: '平衡', 2: '性能', 3: '电池省电', 4: '自定义', 5: '静音', 6: '电池平衡', 7: 'HyperBoost' };
  const PAD_EFFECTS = { 0: '关闭', 1: '常亮', 2: '呼吸', 3: '光谱循环', 4: '波浪' };
  const DEFAULT_CURVE = [[30, 500], [40, 800], [50, 1300], [60, 1800], [70, 2400], [80, 2900], [90, 3200]];

  const state = {
    page: 'overview',
    busy: new Set(),
    prefs: { appearance: 'dark', language: 'auto', close_to_tray: true, auto_reassert_gpio: false, lighting_linked: false, poll_interval_s: 1.0 },
    sysDark: true,
    sysLang: navigator.language || 'zh',
    autostart: false,
    hudVisible: false,
    hudPrefs: { style: 'bar', alpha: 0.88 },
    razerSuite: null,
    runtime: { secure_boot_active: null, gpu_modes: {} },
    blade: { mode: null, hyperboost_available: false, charge_percent: null, fans: {}, levels: {}, kb_bright: null, kb_effect: {}, logo_lighting: {}, logo_bright: null, logo_bright_avail: false, can_restore: false, restore_features: [] },
    powerModeGuid: undefined,
    gpu: { record: {}, gpio_state: {}, phase: 'unknown', runtime_allowed: false, gate_reason: '' },
    gpuPreview: null,
    gpuPreviewExpiredToken: null,
    gpuPrefsEntries: [],
    gpuPrefsSelected: new Set(),
    displays: { displays: [], primary: null, note: '' },
    selectedDisplay: '',
    displayToken: null,
    displayDeadline: 0,
    displayTimer: null,
    displayExpired: false,
    displayBusy: false,
    brightness: { available: false, percent: 50, instance: null, levels: [] },
    chargeToken: null,
    chargeRevision: -1,
    chargeConflict: false,
    chargeError: '',
    pad: { available: false, features: {}, curve_points: DEFAULT_CURVE.map(p => [...p]), can_restore: false },
    padCurveDraft: DEFAULT_CURVE.map(p => [...p]),
    padCurveDirty: false,
    padRpmDirty: false,
    padDragIdx: -1,
    fanDirty: false,
    fanDraftMode: null,
    cpu: { record: null, scope: 'ac', live_scope: 'ac' },
    curve: { record: null },
    boostMode: 'standard',
    procs: [],
    scanId: null,
    selectedPids: new Set(),
    coolingLoaded: false,
    cpuLoaded: false,
    cleanupLoaded: false,
    curveLoaded: false,
    toastTimer: null,
    confirmResolve: null,
  };

  const $ = (id) => document.getElementById(id);
  const api = () => window.pywebview && window.pywebview.api;

  async function callApi(name, ...args) {
    const a = api();
    if (!a || typeof a[name] !== 'function') throw new Error('后端桥接未就绪');
    return await a[name](...args);
  }

  function esc(str) {
    return String(str ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function setSliderPct(el) {
    if (!el) return;
    const min = Number(el.min || 0);
    const max = Number(el.max || 100);
    const val = Number(el.value || 0);
    const pct = max > min ? Math.max(0, Math.min(100, ((val - min) / (max - min)) * 100)) : 0;
    el.style.setProperty('--pct', pct + '%');
  }

  function toast(text, kind = 'ok', ms = 3800) {
    const el = $('toast');
    if (!el) return;
    $('toast-text').textContent = text || '';
    el.className = 'toast' + (kind === 'err' ? ' err' : kind === 'warn' ? ' warn' : '');
    if (state.toastTimer) clearTimeout(state.toastTimer);
    if (ms > 0) {
      state.toastTimer = setTimeout(() => el.classList.add('hidden'), ms);
    }
  }

  async function savePrefs(patch) {
    try {
      const res = await callApi('save_prefs', patch);
      if (res?.ok === false) throw new Error(res?.error || '保存失败');
      return true;
    } catch (e) {
      toast('偏好未保存：' + e.message, 'err');
      return false;
    }
  }

  function confirmModal(title, bodyText, okLabel = '确认继续', danger = false) {
    return new Promise((resolve) => {
      state.confirmResolve = resolve;
      $('confirm-title').textContent = title;
      $('confirm-content').textContent = bodyText;
      const okBtn = $('btn-confirm-ok');
      okBtn.textContent = okLabel;
      okBtn.className = 'btn btn-sm ' + (danger ? 'btn-danger-quiet' : 'btn-primary');
      $('confirm-modal').classList.remove('hidden');
    });
  }

  function closeConfirm(accepted) {
    $('confirm-modal').classList.add('hidden');
    const gpuHandler = window.__gpuPreviewClose;
    window.__gpuPreviewClose = null;
    const fn = state.confirmResolve;
    state.confirmResolve = null;
    if (gpuHandler) { gpuHandler(Boolean(accepted)); return; }
    if (fn) fn(Boolean(accepted));
  }

  function applyTheme(mode) {
    let resolved = mode || 'dark';
    if (resolved === 'system') resolved = state.sysDark ? 'dark' : 'light';
    document.documentElement.setAttribute('data-theme', resolved);
    document.querySelectorAll('#theme-seg .seg-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.theme === (mode || 'dark'));
    });
  }

  function applyLanguage(pref, sysLang) {
    const mode = ['auto', 'zh', 'en'].includes(pref) ? pref : 'auto';
    if (sysLang) state.sysLang = sysLang;
    document.querySelectorAll('#lang-seg .seg-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.lang === mode);
    });
    if (window.VagusI18n && typeof window.VagusI18n.setLanguage === 'function') {
      window.VagusI18n.setLanguage(mode, state.sysLang || 'zh');
    }
  }

  function tempColor(t) {
    if (typeof t !== 'number' || !isFinite(t)) return 'var(--dim)';
    if (t >= 85) return 'var(--danger)';
    if (t >= 70) return 'var(--warn)';
    return 'var(--accent)';
  }

  function dotClassForTemp(t) {
    if (typeof t !== 'number' || !isFinite(t)) return 'dot-muted';
    if (t >= 85) return 'dot-danger';
    if (t >= 70) return 'dot-warn';
    return 'dot-accent';
  }

  // Tiny DOM diff helpers avoid dirtying layout/paint on unchanged telemetry ticks.
  function setText(id, val) {
    const el = $(id);
    const s = String(val);
    if (el && el.textContent !== s) el.textContent = s;
  }
  function setCls(id, val) {
    const el = $(id);
    if (el && el.className !== val) el.className = val;
  }
  function setBar(id, widthPct, color) {
    const el = $(id);
    if (!el) return;
    if (widthPct !== undefined && el.style.width !== widthPct) el.style.width = widthPct;
    if (color !== undefined && el.style.background !== color) el.style.background = color;
  }

  // ---- Telemetry push handler (called from Python) ----
  window.onTelemetry = function (rec) {
    if (!rec) return;
    const mon = rec.monitor || {};
    const cpu = mon.cpu || {};
    const gpu = mon.gpu || {};
    const ram = mon.ram || {};
    const sys = mon.system || {};

    // Header power pill
    let pwr = '—';
    if (rec.charging) pwr = '充电中';
    else if (rec.ac_online) pwr = 'AC';
    else if (typeof rec.whole_system_discharge_mw === 'number' && rec.whole_system_discharge_mw >= 0) {
      pwr = (rec.whole_system_discharge_mw / 1000).toFixed(1) + ' W';
    }
    setText('header-power', pwr);
    const rem = rec.remaining_capacity_mwh;
    const full = rec.max_capacity_mwh;
    setText('header-pct', (typeof rem === 'number' && typeof full === 'number' && full > 0)
      ? Math.max(0, Math.min(100, Math.round(rem * 100 / full))) + '%' : '—');

    // Battery health
    const hParts = [];
    if (typeof rec.health_percent === 'number') hParts.push(`健康度 ${rec.health_percent.toFixed(1)}%`);
    if (rec.cycle_count != null) hParts.push(`循环 ${rec.cycle_count}`);
    if (typeof full === 'number' && full > 0) hParts.push(`${(full / 1000).toFixed(1)} Wh`);
    if (hParts.length) setText('battery-health', hParts.join(' · '));

    // CPU micro-card
    if (cpu.state === 'active') {
      const t = cpu.temperature_c;
      const w = cpu.power_w;
      setText('cpu-temp', typeof t === 'number' ? Math.round(t) + '°C' : '—');
      setText('cpu-watts', typeof w === 'number' ? (w >= 10 ? Math.round(w) : w.toFixed(1)) + ' W' : '—');
      setCls('cpu-dot', 'dot ' + dotClassForTemp(t));
      setBar('cpu-bar', typeof t === 'number' ? Math.max(4, Math.min(100, Math.round((t / 105) * 100))) + '%' : '0%', tempColor(t));
    } else {
      setText('cpu-temp', '—');
      setText('cpu-watts', '—');
      setCls('cpu-dot', 'dot dot-muted');
      setBar('cpu-bar', '0%');
    }

    // GPU micro-card
    const gpuMap = { sleeping: '休眠', disabled: '已停用', missing: '未枚举', unavailable: '—' };
    if (gpu.state === 'active') {
      const t = gpu.temperature_c;
      const w = gpu.power_w;
      setText('gpu-temp', typeof t === 'number' ? Math.round(t) + '°C' : '运行中');
      setText('gpu-watts', typeof w === 'number' ? (w >= 10 ? Math.round(w) : w.toFixed(1)) + ' W' : '—');
      setCls('gpu-mon-dot', 'dot ' + dotClassForTemp(t));
      setBar('gpu-bar', typeof t === 'number' ? Math.max(4, Math.min(100, Math.round((t / 100) * 100))) + '%' : '18%', tempColor(t));
    } else {
      setText('gpu-temp', gpu.paused ? '暂停采样' : (gpuMap[gpu.state] || '—'));
      setText('gpu-watts', (gpu.state === 'disabled' || gpu.state === 'missing') ? 'OFF' : '—');
      setCls('gpu-mon-dot', 'dot ' + ((gpu.state === 'disabled' || gpu.state === 'missing') ? 'dot-accent' : 'dot-muted'));
      setBar('gpu-bar', '0%');
    }

    // RAM micro-card + Cleanup page sync
    if (typeof ram.percent === 'number') {
      setText('ram-pct', ram.percent + '%');
      setText('ram-gb', (typeof ram.used_gb === 'number' && typeof ram.total_gb === 'number')
        ? `${ram.used_gb.toFixed(1)}/${ram.total_gb.toFixed(0)}G` : '');
      const rColor = ram.percent >= 85 ? 'var(--danger)' : ram.percent >= 70 ? 'var(--warn)' : 'var(--info)';
      setBar('ram-bar', ram.percent + '%', rColor);
      setCls('ram-dot', 'dot ' + (ram.percent >= 85 ? 'dot-danger' : ram.percent >= 70 ? 'dot-warn' : 'dot-info'));
      if (state.page === 'cleanup' && !state.busy.has('cleanup')) {
        setText('clean-ram-title', `已用 ${ram.percent}% · ${ram.used_gb.toFixed(1)} / ${ram.total_gb.toFixed(1)} GB`);
        setText('clean-ram-sub', `可用 ${Math.max(0, ram.total_gb - ram.used_gb).toFixed(1)} GB`);
        setBar('clean-ram-bar', ram.percent + '%', ram.percent >= 85 ? 'var(--danger)' : ram.percent >= 70 ? 'var(--warn)' : 'var(--accent)');
      }
    }

    // Monitor detail strip (skip DOM update while collapsed)
    const detail = $('monitor-detail');
    if (detail && !detail.classList.contains('hidden')) {
      const rng = (r) => {
        const a = typeof r?.min_power_w === 'number' ? r.min_power_w.toFixed(1) + 'W' : '—';
        const b = typeof r?.max_power_w === 'number' ? r.max_power_w.toFixed(1) + 'W' : '—';
        return `${a} / ${b}`;
      };
      const errs = [mon.error, cpu.error, gpu.error].filter(Boolean);
      setText('monitor-detail',
        `CPU 功耗范围 ${rng(cpu)} · GPU ${rng(gpu)} · 整机 ${rng(sys)}` + (errs.length ? ' ｜ ' + errs.join('；') : ''));
    }
  };

  window.onTrayEvent = function (evt) {
    if (!evt) return;
    if (evt.type === 'toast') toast(evt.text, evt.kind || 'ok');
    if (evt.type === 'hud' || evt.type === 'hud_state') {
      if (evt.visible !== undefined) state.hudVisible = Boolean(evt.visible);
      if (evt.prefs && typeof evt.prefs === 'object') Object.assign(state.hudPrefs, evt.prefs);
      syncHudUi();
    }
    if (evt.type === 'autostart') {
      state.autostart = Boolean(evt.enabled);
      $('set-autostart').checked = state.autostart;
      const errEl = $('autostart-err-note');
      if (errEl) {
        errEl.textContent = evt.error || '';
        errEl.classList.toggle('hidden', !evt.error);
      }
    }
    if (evt.type === 'charge_state') {
      applyChargeState(evt.data || {});
    }
    if (evt.type === 'display_result') {
      if (state.displayToken && evt.token === state.displayToken) handleDisplayResult(evt);
    }
    if (evt.type === 'gpu_job_result' && evt.result?.op_id === state.gpuPreview?.op_id) {
      showGpuResult(evt.result);
    }
    if (evt.type === 'gpu_plan_expired' && state.gpuPreview && evt.token === state.gpuPreview.token) {
      const expiredToken = state.gpuPreview.token;
      state.gpuPreview = null;
      state.gpuPreviewExpiredToken = expiredToken;
      if (state.confirmResolve) closeConfirm(false);
      toast('关闭独显确认已超时，计划已释放，请重新预览。', 'warn');
    }
    if (evt.type === 'refresh_overview') {
      loadOverview();
    }
  };

  function syncHudUi() {
    $('btn-hud').classList.toggle('active', state.hudVisible);
    $('set-hud').checked = state.hudVisible;
    const style = state.hudPrefs.style === 'card' ? 'card' : 'bar';
    document.querySelectorAll('#hud-style-seg .seg-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.hudStyle === style);
    });
    const rawAlpha = Number(state.hudPrefs.alpha);
    const pct = Math.max(40, Math.min(100, Math.round((isFinite(rawAlpha) ? rawAlpha : 0.88) * 100)));
    const slider = $('hud-alpha-slider');
    if (slider) {
      slider.value = String(pct);
      setSliderPct(slider);
    }
    const valEl = $('hud-alpha-val');
    if (valEl) valEl.textContent = pct + '%';
  }

  // ---- Navigation ----
  function switchPage(page) {
    if (!['overview', 'cooling', 'cpu', 'cleanup'].includes(page)) return;
    state.page = page;
    document.querySelectorAll('.nav-pill').forEach((b) => {
      const active = b.dataset.page === page;
      b.classList.toggle('active', active);
      b.setAttribute('aria-selected', String(active));
    });
    document.querySelectorAll('.page').forEach((s) => {
      s.classList.toggle('active', s.id === 'page-' + page);
    });
    $('pages').scrollTop = 0;

    if (page === 'cooling' && !state.coolingLoaded) {
      state.coolingLoaded = true;
      loadCooling();
    } else if (page === 'cpu' && !state.cpuLoaded) {
      state.cpuLoaded = true;
      loadCpu();
    } else if (page === 'cleanup' && !state.cleanupLoaded) {
      state.cleanupLoaded = true;
      loadCleanup();
    }
  }

  // ---- Domain locking helper ----
  function setBusy(domain, flag) {
    if (flag) state.busy.add(domain);
    else state.busy.delete(domain);
    syncControls();
  }

  function syncControls() {
    const perfBusy = state.busy.has('perf') || state.busy.has('blade');
    const winBusy = state.busy.has('win_power');
    const gpuBusy = state.busy.has('gpu');
    const chargeBusy = state.busy.has('charge');
    const boostBusy = state.busy.has('boost');
    const padBusy = state.busy.has('pad');
    const cpuBusy = state.busy.has('cpu');
    const curveBusy = state.busy.has('curve');
    const cleanBusy = state.busy.has('cleanup');

    // Performance mode
    const curMode = state.blade.mode;
    const hbOk = Boolean(state.blade.hyperboost_available || curMode === 7);
    document.querySelectorAll('#perf-seg .seg-btn').forEach((b) => {
      const m = Number(b.dataset.mode);
      b.classList.toggle('active', m === curMode);
      b.disabled = perfBusy || (m === 7 && !hbOk);
    });
    $('perf-extra').disabled = perfBusy;
    const badge = $('perf-status-badge');
    if (curMode != null && ![0, 2, 5, 7].includes(curMode)) {
      badge.textContent = MODE_LABELS[curMode] || '其他';
      badge.classList.remove('hidden');
    } else {
      badge.classList.add('hidden');
    }

    // Windows power mode
    document.querySelectorAll('#win-mode-seg .seg-btn').forEach((b) => {
      const g = b.dataset.guid || null;
      b.classList.toggle('active', g === (state.powerModeGuid ?? undefined));
      b.disabled = winBusy;
    });

    // GPU controls
    const phase = state.gpu.phase || 'unknown';
    const action = state.gpu.action || 'blocked';
    const cutSupported = state.gpu.cut_supported === true;
    const offCapable = ['release', 'disable'].includes(action) || (cutSupported && action === 'cut');
    const ready = state.gpu.runtime_allowed && !gpuBusy;
    const onBtn = $('btn-gpu-on');
    const offBtn = $('btn-gpu-off');
    offBtn.textContent = action === 'cut' && cutSupported ? '关闭独显'
      : action === 'disable' ? '停用独显'
      : action === 'release' ? '释放占用'
      : (cutSupported ? '关闭独显' : '停用独显');
    onBtn.textContent = state.gpu.record?.facts?.recovery_pending ? '恢复独显' : '开启独显';
    onBtn.classList.toggle('active', phase === 'on');
    offBtn.classList.toggle('active', phase === 'off_low' || phase === 'off_disabled');
    const canRestore = state.gpu.can_restore != null
      ? Boolean(state.gpu.can_restore)
      : (ready && phase !== 'on');
    onBtn.disabled = gpuBusy || !canRestore || (phase === 'on' && !state.gpu.record?.facts?.recovery_pending);
    offBtn.disabled = gpuBusy || !offCapable || phase === 'off_low' || phase === 'off_disabled';
    $('btn-gpu-gpio').classList.toggle('hidden', !cutSupported);
    $('btn-gpu-gpio').disabled = !ready || !cutSupported || phase !== 'off_high'
      || !state.gpu.gpio_state?.can_reassert || state.gpu.record?.active_op?.status !== 'completed'
      || state.gpu.record?.active_op?.action !== 'cut';
    for (const id of ['auto-reassert-toggle', 'set-auto-reassert']) {
      const input = $(id);
      input.disabled = !cutSupported || gpuBusy;
      input.closest(id === 'set-auto-reassert' ? '.setting-row' : '.switch-label')
        ?.classList.toggle('hidden', !cutSupported);
    }
    $('btn-gpu-svc').disabled = !ready;
    $('btn-gpu-refresh').disabled = gpuBusy;
    $('btn-gpu-prefs-read').disabled = gpuBusy;
    $('btn-gpu-prefs-restore').disabled = gpuBusy || state.gpuPrefsSelected.size === 0;

    // Display preview locks selectors while a server countdown is pending
    const dispPending = Boolean(state.displayToken);
    $('display-select').disabled = dispPending;
    $('rate-select').disabled = dispPending || state.displayBusy;
    document.querySelectorAll('#rate-seg .seg-btn').forEach((b) => { b.disabled = dispPending || state.displayBusy; });
    $('btn-disp-keep').disabled = dispPending ? (state.displayExpired || state.displayBusy) : false;
    $('btn-disp-revert').disabled = state.displayBusy;
    $('btn-disp-keep').textContent = '保留';
    $('btn-disp-revert').textContent = state.displayExpired ? '重试恢复' : '恢复';

    // Charge controls
    const cap = state.blade.charge_percent;
    const tokActive = state.chargeToken && ['pending', 'active', 'restoring'].includes(state.chargeToken.status);
    document.querySelectorAll('#charge-seg .seg-btn').forEach((b) => {
      b.classList.toggle('active', Number(b.dataset.pct) === cap);
      b.disabled = chargeBusy || Boolean(tokActive);
    });
    $('charge-more').disabled = chargeBusy || Boolean(tokActive);
    $('btn-temp-full').textContent = tokActive ? '结束临时充满' : '临时充满 (12h)';
    $('btn-temp-full').classList.toggle('btn-primary', Boolean(tokActive));
    $('btn-temp-full').disabled = chargeBusy;

    // Boost buttons
    $('btn-strip-boost').disabled = boostBusy || cleanBusy;
    $('btn-ram-boost').disabled = boostBusy || cleanBusy;

    // Cooling page
    const bladeFanBusy = perfBusy || state.busy.has('blade_fan');
    const fanMode = state.fanDraftMode != null ? state.fanDraftMode : state.blade.fans?.mode;
    document.querySelectorAll('#fan-mode-seg .seg-btn').forEach((b) => {
      b.classList.toggle('active', Number(b.dataset.fanmode) === fanMode);
      b.disabled = bladeFanBusy || !state.blade.fans?.available;
    });
    $('btn-quiet-fan').disabled = bladeFanBusy;
    $('fan-owner-toggle').disabled = bladeFanBusy;
    $('cpu-fan-slider').disabled = bladeFanBusy || !state.blade.fans?.available;
    $('gpu-fan-slider').disabled = bladeFanBusy || !state.blade.fans?.available;
    $('btn-blade-read').disabled = bladeFanBusy;
    const rf = state.blade.restore_features || [];
    $('btn-blade-restore').disabled = bladeFanBusy || !rf.some(f => ['levels', 'fans', 'performance'].includes(f));
    $('btn-light-restore').disabled = bladeFanBusy || !rf.some(f => ['keyboard_brightness', 'keyboard_effect', 'logo_lighting', 'logo_brightness'].includes(f));
    document.querySelectorAll('#logo-light-seg .seg-btn').forEach((b) => {
      b.classList.toggle('active', Boolean(state.blade.logo_lighting?.available) && b.dataset.logo === state.blade.logo_lighting?.mode);
      b.disabled = bladeFanBusy || !state.blade.logo_lighting?.available;
    });
    $('logo-bright-slider').disabled = bladeFanBusy || !state.blade.logo_bright_avail;

    // Cooling pad
    $('btn-pad-refresh').disabled = padBusy;
    $('btn-pad-restore').disabled = padBusy || !state.pad.can_restore;
    $('pad-mode-select').disabled = padBusy || !state.pad.available;
    $('pad-rpm-slider').disabled = padBusy || $('pad-mode-select').value !== 'manual';
    $('btn-curve-save').disabled = padBusy || !state.pad.available;
    $('btn-curve-apply').disabled = padBusy || !state.pad.available;

    // CPU page
    document.querySelectorAll('#cpu-scope-seg .seg-btn').forEach((b) => {
      b.classList.toggle('active', b.dataset.scope === state.cpu.scope);
      b.disabled = cpuBusy;
    });
    document.querySelectorAll('#cpu-presets .btn').forEach((b) => { b.disabled = cpuBusy; });
    $('btn-cpu-read').disabled = cpuBusy;
    $('btn-cpu-restore').disabled = cpuBusy || !(state.cpu.record?.restore_available?.[state.cpu.scope]);
    document.querySelectorAll('#cpu-fields select, #cpu-fields input').forEach((el) => {
      el.disabled = cpuBusy || el.dataset.supported === 'false';
    });

    // Curve Optimizer
    const coReady = Boolean(state.curve.record?.ready);
    $('co-slider').disabled = curveBusy || !coReady;
    $('co-input').disabled = curveBusy || !coReady;
    $('btn-co-reset').disabled = curveBusy || !coReady;
    $('btn-co-read').disabled = curveBusy;
    $('btn-co-install').disabled = curveBusy || !state.curve.record?.installer_path;
    $('btn-co-uninstall').disabled = curveBusy || !state.curve.record?.installer_path;

    // Cleanup page
    $('btn-ram-refresh').disabled = cleanBusy;
    $('btn-proc-scan').disabled = cleanBusy;
    $('btn-proc-rec').disabled = cleanBusy;
    $('btn-proc-sel').disabled = cleanBusy;
  }

  // ---- Overview Renderers ----
  function renderGpu() {
    const { phase, record, gpio_state, runtime_allowed, gate_reason } = state.gpu;
    const action = state.gpu.action || 'blocked';
    const actionReason = state.gpu.action_reason || '';
    const cutSupported = state.gpu.cut_supported === true;
    const dot = $('gpu-status-dot');
    const title = $('gpu-status-title');
    const sub = $('gpu-status-sub');
    const alert = $('gpu-alert');
    const alertText = $('gpu-alert-text');
    const alertActions = $('gpu-alert-actions');
    alertActions.innerHTML = '';

    const onSub = action === 'cut' && cutSupported
      ? '可清理占用并关电'
      : action === 'disable'
        ? '可停用驱动（仅软件停用）'
        : action === 'release'
          ? (actionReason || '仅可释放占用')
          : (actionReason || gate_reason || '当前不可操作');

    const directPanel = record?.display?.paths?.some(p =>
      p.active && p.available && p.internal && /VEN_10DE&/i.test(p.adapter_device_path || ''));
    const outputTitle = record?.facts?.internal_on_igpu ? '独显已启用 · 核显输出'
      : directPanel ? '独显已启用 · 独显直连' : '独显已启用';
    const pendingTitle = record?.facts?.recovery_pending && ({
      driver: '独显驱动待复查',
      services: 'NVIDIA 服务待恢复',
      display: '显示路径待复查',
    })[record?.active_op?.restore_stage];
    const meta = {
      on: pendingTitle ? ['dot-warn', pendingTitle, outputTitle] : ['dot-info', outputTitle, onSub],
      off_low: ['dot-accent', '独显 GPIO 已拉低', 'GPIO40/9 为低，未测量供电轨电压'],
      off_disabled: ['dot-accent', '独显已停用', '驱动已停用（未物理断电）'],
      off_high: ['dot-warn', '独显已停用 · GPIO 为高', '请检查关电记录或恢复独显'],
      off_unknown: ['dot-warn', '独显已停用', 'GPIO 状态未读取'],
      recovery_blocked: ['dot-warn', '独显待恢复', '未修改当前设备状态'],
      missing: ['dot-muted', '独显未检测到', '总线中未找到设备'],
      error: ['dot-danger', '独显异常', '可尝试恢复 NV 服务'],
      unknown: ['dot-muted', '独显状态待确认', actionReason || '正在读取设备状态…'],
    };
    const [dCls, tTxt, sTxt] = meta[phase] || meta.unknown;
    dot.className = 'status-pulse ' + dCls;
    title.textContent = tTxt;
    sub.textContent = (phase === 'on' ? sTxt : (!runtime_allowed && (actionReason || gate_reason) ? (actionReason || gate_reason) : sTxt));

    // Contextual alert only when recovery or blocking notice is relevant
    if (record?.facts?.recovery_pending && (actionReason || record.facts.recovery_reason)) {
      alert.className = 'contextual-alert warn';
      alertText.textContent = record.facts.recovery_reason || actionReason;
    } else if (state.gpuOffNotice && phase === 'on') {
      alert.className = 'contextual-alert warn';
      alertText.textContent = state.gpuOffNotice;
    } else if (cutSupported && runtime_allowed && phase === 'off_high') {
      alert.className = 'contextual-alert warn';
      alertText.textContent = '唤醒后 GPIO 被拉高，可补拉关电。';
      const btn = document.createElement('button');
      btn.className = 'btn btn-sm btn-primary';
      btn.textContent = '补拉 GPIO';
      btn.onclick = () => runGpioOnly();
      alertActions.appendChild(btn);
    } else if (runtime_allowed && phase === 'error') {
      alert.className = 'contextual-alert warn';
      alertText.textContent = '状态异常，可尝试恢复 NV 服务。';
      const btn = document.createElement('button');
      btn.className = 'btn btn-sm';
      btn.textContent = '恢复 NV 服务';
      btn.onclick = () => runRestoreNvServices();
      alertActions.appendChild(btn);
    } else if (phase === 'on' && !cutSupported && action === 'release') {
      alert.className = 'contextual-alert';
      alertText.textContent = '当前机型暂仅支持释放占用，导出只读诊断 JSON 可协助适配独显断电。';
      const btn = document.createElement('button');
      btn.className = 'btn btn-sm btn-primary';
      btn.textContent = '导出诊断 JSON';
      btn.onclick = () => runExportProbe(btn);
      alertActions.appendChild(btn);
    } else {
      alert.classList.add('hidden');
    }

    // Drawer process table
    const activity = record?.activity || {};
    const procs = activity.processes || [];
    $('gpu-drawer-title').textContent = `占用进程与恢复 (${procs.length})` + (activity.deferred ? ' · 展开后读取' : '');
    const sysDisp = new Set((record?.system_display_processes || []).filter(r => r.identity_confirmed).map(r => r.pid));
    const tbody = $('gpu-proc-tbody');
    if (!procs.length) {
      tbody.innerHTML = `<tr><td colspan="3" class="empty-cell">${esc(activity.reason || (record?.nvidia_state ? '未检测到占用进程' : '展开后读取…'))}</td></tr>`;
    } else {
      tbody.innerHTML = procs.map((row) => {
        const mb = (((row.dedicated_bytes || 0) + (row.shared_bytes || 0)) / 1048576).toFixed(1);
        let name = row.pid === 4 ? 'System（驱动内存）' : (row.name || '未知');
        if (sysDisp.has(row.pid)) name += '（系统显示）';
        return `<tr><td class="mono">${esc(row.pid)}</td><td title="${esc(name)}">${esc(name)}</td><td class="col-num mono">${mb} MiB</td></tr>`;
      }).join('');
    }
    const reasons = (record?.reasons?.disable) || [];
    const gInfo = (gpio_state?.gpio9 != null && gpio_state?.gpio40 != null)
      ? `GPIO9=0x${gpio_state.gpio9.toString(16).toUpperCase()} · GPIO40=0x${gpio_state.gpio40.toString(16).toUpperCase()}` : '';
    const note = record?.cut_driver_reason || [
      gInfo,
      reasons.length ? '暂不可停用：' + reasons[0] : (action === 'cut' && cutSupported ? '预检通过' : ''),
    ].filter(Boolean).join(' · ');
    $('gpu-drawer-note').textContent = note;
    $('gpu-drawer-note').classList.toggle('hidden', !note);
    syncControls();
  }

  function renderDisplays() {
    const list = state.displays.displays || [];
    const sel = $('display-select');
    if (list.length <= 1) {
      sel.classList.add('hidden');
      state.selectedDisplay = list[0]?.device || '';
    } else {
      sel.classList.remove('hidden');
      sel.innerHTML = list.map((d, i) =>
        `<option value="${esc(d.device)}">${i + 1} · ${esc(d.kind ? d.kind + ' · ' : '')}${esc(d.name)}</option>`).join('');
      if (!list.some(d => d.device === state.selectedDisplay)) {
        state.selectedDisplay = state.displays.primary || list[0].device;
      }
      sel.value = state.selectedDisplay;
    }

    const item = list.find(d => d.device === state.selectedDisplay);
    const seg = $('rate-seg');
    const rSel = $('rate-select');
    const note = $('display-note');
    seg.innerHTML = '';
    if (state.displayToken) {
      rSel.disabled = true;
    }
    if (!item || !item.rates?.length) {
      seg.classList.add('hidden');
      rSel.classList.add('hidden');
      note.textContent = item?.unsupported_reason || '当前显示器无可选刷新率。';
      note.classList.remove('hidden');
      syncControls();
      return;
    }
    note.classList.add('hidden');
    const pending = Boolean(state.displayToken);
    if (item.rates.length <= 4) {
      seg.classList.remove('hidden');
      rSel.classList.add('hidden');
      item.rates.forEach((hz) => {
        const b = document.createElement('button');
        b.className = 'seg-btn' + (hz === item.current_hz ? ' active' : '');
        b.textContent = `${hz} Hz`;
        b.disabled = pending;
        b.onclick = () => applyDisplayRate(item.device, hz);
        seg.appendChild(b);
      });
    } else {
      seg.classList.add('hidden');
      rSel.classList.remove('hidden');
      rSel.innerHTML = item.rates.map(hz => `<option value="${hz}">${hz} Hz</option>`).join('');
      rSel.value = String(item.current_hz);
    }
    syncControls();
  }

  function renderBrightness() {
    const b = state.brightness;
    const sl = $('bright-slider');
    if (b?.available) {
      sl.disabled = false;
      sl.value = b.percent;
      setSliderPct(sl);
      $('bright-val').textContent = b.percent + '%';
    } else {
      sl.disabled = true;
      $('bright-val').textContent = '不可用';
    }
  }

  function renderChargeNote() {
    const tok = state.chargeToken;
    const note = $('charge-note');
    const parts = [];
    if (tok && ['pending', 'active', 'restoring'].includes(tok.status)) {
      const dt = new Date(tok.expires_at * 1000);
      const tStr = `${String(dt.getMonth() + 1).padStart(2, '0')}-${String(dt.getDate()).padStart(2, '0')} ${String(dt.getHours()).padStart(2, '0')}:${String(dt.getMinutes()).padStart(2, '0')}`;
      parts.push(`临时充满：最晚 ${tStr} 恢复至 ${tok.original}%，期间不能改长期上限。`);
    } else if (tok && tok.status === 'conflict') {
      parts.push('充电上限被外部修改，已保留当前值，请重新设置。');
    }
    if (state.chargeError) parts.push(state.chargeError);
    if (!parts.length) { note.classList.add('hidden'); return; }
    note.textContent = parts.join(' ');
    note.classList.remove('hidden');
  }

  // ---- Cooling Page Renderers ----
  function renderBlade(rec) {
    if (!rec) return;
    const f = rec.features || {};
    if (f.performance?.available) {
      state.blade.mode = f.performance.mode;
      state.blade.hyperboost_available = Boolean(f.performance.hyperboost_available);
    }
    if (f.charge_limit?.available) {
      state.blade.charge_percent = f.charge_limit.percent;
    }
    if (f.fans) {
      state.blade.fans = f.fans;
      const fm = f.fans;
      $('cpu-fan-live').innerHTML = `${fm.cpu_current_rpm != null ? fm.cpu_current_rpm : '—'} <small>RPM</small>`;
      $('gpu-fan-live').innerHTML = `${fm.gpu_current_rpm != null ? fm.gpu_current_rpm : '—'} <small>RPM</small>`;
      if (!state.fanDirty) {
        state.fanDraftMode = null;
        if (fm.cpu_rpm != null) { $('cpu-fan-slider').value = fm.cpu_rpm; $('cpu-fan-target').textContent = fm.cpu_rpm + ' RPM'; setSliderPct($('cpu-fan-slider')); }
        if (fm.gpu_rpm != null) { $('gpu-fan-slider').value = fm.gpu_rpm; $('gpu-fan-target').textContent = fm.gpu_rpm + ' RPM'; setSliderPct($('gpu-fan-slider')); }
      }
      $('fan-owner-toggle').checked = Boolean(fm.control_owner?.managed);
      const lim = fm.firmware_limits;
      const ownerNote = fm.control_owner?.running
        ? ' · 原厂后台运行中'
        : (fm.control_owner?.managed ? ' · 已接管' : '');
      $('blade-fan-note').textContent = (lim ? `${lim.min_rpm}–${lim.max_rpm} RPM` : '0–5100 RPM') + ' · 松开即应用' + ownerNote;
    }
    if (f.levels) {
      state.blade.levels = f.levels;
      document.querySelectorAll('#lvl-cpu-seg .seg-btn').forEach(b => {
        b.classList.toggle('active', Number(b.dataset.lvl) === f.levels.cpu);
        b.disabled = !f.levels.writable;
      });
      document.querySelectorAll('#lvl-gpu-seg .seg-btn').forEach(b => {
        b.classList.toggle('active', Number(b.dataset.lvl) === f.levels.gpu);
        b.disabled = !f.levels.writable;
      });
      $('levels-note').textContent = f.levels.writable ? '修改即写入并读回。' : (f.levels.reason || '请先切到“自定义”模式。');
      if (state.blade.mode === 4) $('levels-drawer').open = true;
    }
    if (f.keyboard_brightness?.available) {
      state.blade.kb_bright = f.keyboard_brightness.percent;
      $('kb-bright-slider').value = f.keyboard_brightness.percent;
      $('kb-bright-val').textContent = f.keyboard_brightness.percent + '%';
      setSliderPct($('kb-bright-slider'));
    }
    if (f.keyboard_effect) {
      state.blade.kb_effect = f.keyboard_effect;
      if (f.keyboard_effect.mode) $('kb-effect-select').value = f.keyboard_effect.mode;
      syncKbLightVisibility();
    }
    if (f.logo_lighting) {
      state.blade.logo_lighting = f.logo_lighting;
      const logoAvail = Boolean(f.logo_lighting.available);
      document.querySelectorAll('#logo-light-seg .seg-btn').forEach((b) => {
        b.classList.toggle('active', logoAvail && b.dataset.logo === f.logo_lighting.mode);
        b.disabled = !logoAvail;
      });
      $('logo-light-note').textContent = logoAvail
        ? '控制机身 A 面雷蛇 Logo 绿灯；固件持久化保存，写入并读回校验。'
        : (f.logo_lighting.error || '当前设备不支持后盖 Logo 控制。');
    }
    if (f.logo_brightness) {
      const lbAvail = Boolean(f.logo_brightness.available);
      state.blade.logo_bright_avail = lbAvail;
      if (lbAvail) {
        state.blade.logo_bright = f.logo_brightness.percent;
        $('logo-bright-slider').value = f.logo_brightness.percent;
        $('logo-bright-val').textContent = f.logo_brightness.percent + '%';
        setSliderPct($('logo-bright-slider'));
      } else {
        $('logo-bright-val').textContent = '—';
      }
    }
    if (typeof rec.can_restore === 'boolean') state.blade.can_restore = rec.can_restore;
    if (Array.isArray(rec.restore_features)) state.blade.restore_features = rec.restore_features;
    syncLinkedLightingUi();
    syncControls();
  }

  function syncKbLightVisibility() {
    const m = $('kb-effect-select').value;
    $('kb-color1').classList.toggle('hidden', !(m === 'static' || m === 'breathing'));
    $('kb-color2').classList.toggle('hidden', m !== 'breathing');
    $('kb-dir-select').classList.toggle('hidden', m !== 'wave');
  }

  function renderPad(rec) {
    if (!rec) return;
    state.pad = rec;
    const avail = Boolean(rec.available);
    $('pad-dot').className = 'dot ' + (avail ? 'dot-accent' : 'dot-muted');
    $('pad-collapsed-note').classList.toggle('hidden', avail);
    $('pad-body').classList.toggle('hidden', !avail);
    const padLightLinked = Boolean(
      avail && rec.features?.lighting?.available &&
      (state.blade?.kb_bright != null || state.blade?.kb_effect?.available) &&
      state.prefs.lighting_linked
    );
    $('pad-light-section').classList.toggle('hidden', !(avail && !padLightLinked));
    $('pad-rpm-live').classList.toggle('hidden', !avail);
    $('btn-pad-restore').classList.toggle('hidden', !avail);
    if (!avail) {
      $('pad-collapsed-note').textContent = '未检测到散热底座。连接后点击“重新检测”。';
      syncControls();
      return;
    }
    const fan = rec.features?.fan || {};
    const light = rec.features?.lighting || {};
    if (fan.available) {
      $('pad-rpm-live').innerHTML = `${fan.feedback_rpm != null ? fan.feedback_rpm : '—'} <small>RPM</small>`;
      let modeVal = 'manual';
      if (fan.control_mode === 'curve') modeVal = 'curve';
      else if (fan.control_mode === 'auto') modeVal = 'auto';
      else if (fan.mode === 6) modeVal = 'off';
      else if (fan.source === 1 && fan.mode === 0 && fan.units === 32) modeVal = 'low';
      else if (fan.source === 1 && fan.mode === 1 && fan.units === 44) modeVal = 'mid';
      else if (fan.source === 1 && fan.mode === 2 && fan.units === 54) modeVal = 'high';
      $('pad-mode-select').value = modeVal;
      if (fan.rpm != null && !state.padRpmDirty) {
        $('pad-rpm-slider').value = fan.rpm;
        $('pad-rpm-target').textContent = fan.rpm + ' RPM';
        setSliderPct($('pad-rpm-slider'));
      }
      if (!state.padRpmDirty) $('pad-rpm-note').textContent = '松开即应用';
      $('pad-manual-block').classList.toggle('hidden', modeVal !== 'manual');
      $('pad-curve-block').classList.toggle('hidden', modeVal !== 'curve');
      $('pad-status-note').textContent = fan.auto_reason || (fan.rpm != null ? `当前目标 ${fan.rpm} RPM` : '原厂智能档位');
    }
    if (!state.padCurveDirty && Array.isArray(rec.curve_points)) {
      state.padCurveDraft = rec.curve_points.map(p => [Number(p[0]), Number(p[1])]);
    }
    renderPadCurve();

    if (light.available) {
      $('pad-bright-slider').value = light.brightness ?? 100;
      $('pad-bright-val').textContent = (light.brightness ?? 100) + '%';
      setSliderPct($('pad-bright-slider'));
      const effSel = $('pad-effect-select');
      const supported = light.supported_effects || [0, 1, 2, 3, 4];
      effSel.innerHTML = supported.map(id => `<option value="${id}">${PAD_EFFECTS[id] || id}</option>`).join('');
      if (light.effect_id != null) effSel.value = String(light.effect_id);
      if (Array.isArray(light.colors) && light.colors.length >= 3) {
        $('pad-color').value = '#' + light.colors.slice(0, 3).map(v => v.toString(16).padStart(2, '0')).join('');
      }
      if (light.effect?.[3] === 1 || light.effect?.[3] === 2) $('pad-dir-select').value = String(light.effect[3]);
      syncPadLightVisibility();
    }
    syncLinkedLightingUi();
    syncControls();
  }

  function syncLinkedLightingUi() {
    const padAvail = Boolean(state.pad?.available);
    const padLightAvail = Boolean(padAvail && state.pad?.features?.lighting?.available);
    const kbAvail = Boolean(state.blade?.kb_bright != null || state.blade?.kb_effect?.available);
    const canLink = padLightAvail && kbAvail;
    const toggle = $('light-link-toggle');
    if (!toggle) return;
    toggle.disabled = !canLink;
    const active = canLink && Boolean(state.prefs.lighting_linked);
    toggle.checked = active;
    $('light-link-hint').textContent = canLink ? (active ? '已启用' : '可联动') : (padLightAvail ? '需读取键盘状态' : '需连接散热底座');
    $('linked-light-section').classList.toggle('hidden', !active);
    $('separate-light-section').classList.toggle('hidden', active);
    $('pad-light-section').classList.toggle('hidden', !(padAvail && !active));
    if (!active) return;

    const effSel = $('linked-effect-select');
    const padIds = state.pad?.features?.lighting?.supported_effects || [0, 1, 2, 3, 4];
    const idToMode = { 0: 'off', 1: 'static', 2: 'breathing', 3: 'spectrum', 4: 'wave' };
    const modeLabels = { off: '关闭', static: '常亮', breathing: '呼吸', spectrum: '光谱循环', wave: '波浪' };
    const kbModes = state.blade?.kb_effect?.supported_modes || ['off', 'static', 'breathing', 'spectrum', 'wave'];
    const common = padIds.map(id => idToMode[id]).filter(m => m && kbModes.includes(m));
    const list = common.length ? common : ['off', 'static'];
    const prev = effSel.dataset.userSet ? effSel.value : (state.blade?.kb_effect?.mode || idToMode[state.pad?.features?.lighting?.effect_id] || 'static');
    effSel.innerHTML = list.map(m => `<option value="${m}">${modeLabels[m] || m}</option>`).join('');
    effSel.value = list.includes(prev) ? prev : (list.includes('static') ? 'static' : list[0]);
    effSel.dataset.userSet = '1';

    const pct = state.pad?.features?.lighting?.brightness ?? state.blade?.kb_bright ?? 100;
    $('linked-bright-slider').value = pct;
    $('linked-bright-val').textContent = pct + '%';
    setSliderPct($('linked-bright-slider'));
    syncLinkedLightVisibility();
  }

  function syncLinkedLightVisibility() {
    const m = $('linked-effect-select').value;
    $('linked-color1').classList.toggle('hidden', !(m === 'static' || m === 'breathing'));
    $('linked-color2').classList.toggle('hidden', m !== 'breathing');
    $('linked-dir-select').classList.toggle('hidden', m !== 'wave');
  }

  function syncPadLightVisibility() {
    const id = Number($('pad-effect-select').value);
    $('pad-color').classList.toggle('hidden', !(id === 1 || id === 2));
    $('pad-dir-select').classList.toggle('hidden', id !== 4);
  }

  // ---- Interactive SVG Curve Editor ----
  function renderPadCurve() {
    const svg = $('pad-curve-svg');
    if (!svg) return;
    const W = 420, H = 156, L = 40, T = 14, R = W - 14, B = H - 24;
    const xOf = (t) => L + ((t - 20) / 80) * (R - L);
    const yOf = (rpm) => B - ((rpm - 500) / 2700) * (B - T);

    const pts = state.padCurveDraft;
    let grid = '';
    for (const rpm of [500, 1400, 2300, 3200]) {
      const y = yOf(rpm);
      grid += `<line x1="${L}" y1="${y}" x2="${R}" y2="${y}" stroke="var(--border)" stroke-dasharray="3 3" stroke-width="1"/>`;
      grid += `<text x="${L - 6}" y="${y + 3}" text-anchor="end" font-size="9.5" fill="var(--muted)" font-family="Cascadia Mono,monospace">${rpm}</text>`;
    }
    for (const t of [20, 40, 60, 80, 100]) {
      const x = xOf(t);
      grid += `<text x="${x}" y="${B + 15}" text-anchor="middle" font-size="9.5" fill="var(--muted)" font-family="Cascadia Mono,monospace">${t}°</text>`;
    }
    const linePts = pts.map(([t, r]) => `${xOf(t).toFixed(1)},${yOf(r).toFixed(1)}`).join(' ');
    const areaPts = `${xOf(pts[0][0]).toFixed(1)},${B} ${linePts} ${xOf(pts[pts.length - 1][0]).toFixed(1)},${B}`;
    const circles = pts.map(([t, r], i) =>
      `<circle data-idx="${i}" cx="${xOf(t).toFixed(1)}" cy="${yOf(r).toFixed(1)}" r="6" fill="var(--surface)" stroke="var(--accent)" stroke-width="2.5" style="cursor:grab"/>`).join('');

    svg.innerHTML = `${grid}
      <polygon points="${areaPts}" fill="var(--accent-soft)" />
      <polyline points="${linePts}" fill="none" stroke="var(--accent)" stroke-width="2.2" stroke-linejoin="round" stroke-linecap="round"/>
      ${circles}`;

    const nodesWrap = $('pad-curve-nodes');
    nodesWrap.innerHTML = pts.map(([t, r], i) => `
      <div class="curve-chip">
        <input type="number" min="20" max="100" value="${t}" data-nidx="${i}" data-dim="0" title="温度 °C"/>°C
        <input type="number" min="500" max="3200" step="50" value="${r}" data-nidx="${i}" data-dim="1" style="width:46px" title="转速 RPM"/>
        <button class="rm-node" type="button" data-rm="${i}" ${pts.length <= 2 ? 'disabled' : ''} title="删除节点">×</button>
      </div>`).join('');
    $('pad-curve-hint').textContent = (state.padCurveDirty ? '未保存 · ' : '已保存 · ') + `${pts.length} 个节点`;

    svg.querySelectorAll('circle[data-idx]').forEach((c) => {
      c.addEventListener('pointerdown', (e) => {
        state.padDragIdx = Number(c.dataset.idx);
        svg.setPointerCapture(e.pointerId);
      });
    });
    nodesWrap.querySelectorAll('input').forEach((inp) => {
      inp.addEventListener('change', () => {
        const i = Number(inp.dataset.nidx), dim = Number(inp.dataset.dim);
        let v = Math.round(Number(inp.value));
        if (dim === 0) v = Math.max(20, Math.min(100, v));
        else v = Math.max(500, Math.min(3200, Math.round(v / 50) * 50));
        state.padCurveDraft[i][dim] = v;
        clampCurveNode(i);
        state.padCurveDirty = true;
        renderPadCurve();
      });
    });
    nodesWrap.querySelectorAll('.rm-node').forEach((btn) => {
      btn.addEventListener('click', () => {
        if (state.padCurveDraft.length <= 2) return;
        state.padCurveDraft.splice(Number(btn.dataset.rm), 1);
        state.padCurveDirty = true;
        renderPadCurve();
      });
    });
  }

  function clampCurveNode(i) {
    const pts = state.padCurveDraft;
    const minT = i > 0 ? pts[i - 1][0] + 1 : 20;
    const maxT = i < pts.length - 1 ? pts[i + 1][0] - 1 : 100;
    const minR = i > 0 ? pts[i - 1][1] : 500;
    const maxR = i < pts.length - 1 ? pts[i + 1][1] : 3200;
    pts[i][0] = Math.max(minT, Math.min(maxT, pts[i][0]));
    pts[i][1] = Math.max(minR, Math.min(maxR, Math.round(pts[i][1] / 50) * 50));
  }

  function bindCurveSvgDrag() {
    const svg = $('pad-curve-svg');
    const L = 40, T = 14, R = 406, B = 132;
    svg.addEventListener('pointermove', (e) => {
      if (state.padDragIdx < 0) return;
      const rect = svg.getBoundingClientRect();
      const x = ((e.clientX - rect.left) / rect.width) * 420;
      const y = ((e.clientY - rect.top) / rect.height) * 156;
      const temp = Math.round(20 + ((x - L) / (R - L)) * 80);
      const rpm = Math.round((500 + ((B - y) / (B - T)) * 2700) / 50) * 50;
      state.padCurveDraft[state.padDragIdx] = [temp, rpm];
      clampCurveNode(state.padDragIdx);
      state.padCurveDirty = true;
      renderPadCurve();
    });
    const end = () => { state.padDragIdx = -1; };
    svg.addEventListener('pointerup', end);
    svg.addEventListener('pointercancel', end);
  }

  // ---- CPU Page Builder & Renderer ----
  function buildCpuFields() {
    const wrap = $('cpu-fields');
    wrap.innerHTML = CPU_FIELDS.map((f) => {
      let ctrl = '';
      if (f.kind === 'range') {
        ctrl = `<input type="range" class="slider" id="cpu-f-${f.key}" min="${f.min}" max="${f.max}" step="${f.step}" value="0"/>
                <span class="slider-val mono" id="cpu-v-${f.key}" style="min-width:28px;text-align:right">—</span>`;
      } else {
        ctrl = `<select class="select-compact" id="cpu-f-${f.key}">
          ${f.options.map(([v, l]) => `<option value="${v}">${esc(l)}</option>`).join('')}
        </select>`;
      }
      return `<div class="cpu-row">
        <div class="cpu-row-left">
          <span>${esc(f.label)}</span>
          <button class="info-dot" type="button" data-tip="${esc(f.tip)}">i</button>
        </div>
        <div class="cpu-row-ctrl">${ctrl}</div>
      </div>`;
    }).join('');

    CPU_FIELDS.forEach((f) => {
      const el = $('cpu-f-' + f.key);
      if (f.kind === 'range') {
        el.addEventListener('input', () => {
          $('cpu-v-' + f.key).textContent = el.value;
          setSliderPct(el);
        });
        el.addEventListener('change', () => commitCpuField(f.key, Number(el.value)));
      } else {
        el.addEventListener('change', () => commitCpuField(f.key, Number(el.value)));
      }
    });
  }

  function renderCpu() {
    const rec = state.cpu.record;
    if (!rec) return;
    const scope = state.cpu.scope;
    const vals = rec.values?.[scope] || {};
    const caps = rec.capabilities?.[scope] || {};
    $('cpu-topology').textContent = (rec.core_classes || []).map(c =>
      `${c.efficiency_class ? 'Zen 5' : 'Zen 5c'} ${c.physical_cores}C/${c.logical_processors}T`).join(' · ') || 'HX 370';

    CPU_FIELDS.forEach((f) => {
      const el = $('cpu-f-' + f.key);
      const supported = Boolean(caps[f.key]);
      el.dataset.supported = String(supported);
      const v = vals[f.key];
      if (f.kind === 'range') {
        if (typeof v === 'number') { el.value = v; $('cpu-v-' + f.key).textContent = v; setSliderPct(el); }
        else $('cpu-v-' + f.key).textContent = '—';
      } else if (v != null) {
        if (!Array.from(el.options).some(o => Number(o.value) === v)) {
          const opt = document.createElement('option');
          opt.value = String(v);
          opt.textContent = `当前值 ${v}`;
          el.appendChild(opt);
        }
        el.value = String(v);
      }
    });

    // Input lag warning on DC
    const warn = $('cpu-lag-warn');
    if (scope === 'dc') {
      let msg = '';
      if ((vals.frequency0 > 0 && vals.frequency0 < 2500) || (vals.frequency1 > 0 && vals.frequency1 < 2500)) {
        msg = '电池频率上限偏低，可能增加输入延迟。';
      } else if (vals.boost === 0 && (vals.epp || 0) >= 80) {
        msg = '关闭睿频且高省电，输入异常时请切回均衡。';
      } else if (vals.parking === 0) {
        msg = '核心停车可能增加唤醒延迟。';
      }
      warn.textContent = msg;
      warn.classList.toggle('hidden', !msg);
    } else {
      warn.classList.add('hidden');
    }
    syncControls();
  }

  function renderCurve() {
    const rec = state.curve.record;
    if (!rec) return;
    $('co-cpu-name').textContent = rec.cpu_name || '处理器未确认';
    $('co-status').textContent = rec.reason || (rec.ready ? 'PawnIO 就绪。' : '请先安装 PawnIO。');
    if (rec.last_request) {
      $('co-last-text').textContent = `上次请求 CO ${rec.last_request.requested ?? rec.last_request.value ?? '未知'}（记录）`;
    }
    syncControls();
  }

  // ---- Cleanup Page Renderer ----
  function renderProcesses() {
    const showOther = $('proc-show-other').checked;
    const rows = state.procs.filter(r => showOther || r.category !== '其它');
    const tbody = $('proc-tbody');
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="6" class="empty-cell">未发现可清理进程。</td></tr>';
      return;
    }
    tbody.innerHTML = rows.map((r) => {
      const checked = state.selectedPids.has(r.pid);
      const badgeCls = r.recommended ? 'cat-badge cat-rec' : r.category === 'NVIDIA' ? 'cat-badge cat-nv' : 'cat-badge';
      const mb = typeof r.memory_mb === 'number' ? Math.round(r.memory_mb) + ' MB' : '—';
      return `<tr>
        <td class="col-chk"><button type="button" class="chk-btn ${checked ? 'checked' : ''}" data-pid="${r.pid}">${checked ? '✓' : ''}</button></td>
        <td><span class="${badgeCls}">${esc(r.category || '其它')}</span></td>
        <td translate="no" title="${esc(r.name)}">${esc(r.name)}</td>
        <td class="mono">${r.pid}</td>
        <td class="col-num mono">${mb}</td>
        <td style="color:var(--muted)">${esc(r.note || '')}</td>
      </tr>`;
    }).join('');
    tbody.querySelectorAll('.chk-btn').forEach((btn) => {
      btn.onclick = () => {
        const pid = Number(btn.dataset.pid);
        if (state.selectedPids.has(pid)) state.selectedPids.delete(pid);
        else state.selectedPids.add(pid);
        renderProcesses();
      };
    });
  }

  function renderRamSnapshot(ram) {
    if (!ram?.available) return;
    $('clean-ram-title').textContent = `已用 ${ram.percent}% · ${(ram.used_mb / 1024).toFixed(1)} / ${(ram.total_mb / 1024).toFixed(1)} GB`;
    $('clean-ram-sub').textContent = `可用 ${(ram.available_mb / 1024).toFixed(1)} GB`;
    $('clean-ram-bar').style.width = ram.percent + '%';
    $('clean-ram-bar').style.background = ram.percent >= 85 ? 'var(--danger)' : ram.percent >= 70 ? 'var(--warn)' : 'var(--accent)';
  }

  // ---- Data Loaders ----
  async function loadOverview(showRazer = true) {
    if (showRazer && !state.razerSuite) $('razer-suite-summary').textContent = '待加载…';
    const tasks = [
      callApi('get_blade_overview').then((res) => {
        if (res && !res.error) {
          if (res.mode != null) state.blade.mode = res.mode;
          state.blade.hyperboost_available = Boolean(res.hyperboost_available);
          if (typeof res.charge_percent === 'number') {
            state.blade.charge_percent = res.charge_percent;
            $('charge-more').value = [60, 80, 100].includes(res.charge_percent) ? '' : String(res.charge_percent);
          }
          syncControls();
        }
      }),
      callApi('get_overlay_guid').then((res) => {
        if (res && res.overlay_guid !== undefined) { state.powerModeGuid = res.overlay_guid; syncControls(); }
      }),
      callApi('get_brightness', false).then((res) => {
        if (res) { state.brightness = res; renderBrightness(); }
      }),
      callApi('get_displays').then((res) => {
        if (res) { state.displays = res; renderDisplays(); }
      }),
      callApi('get_gpu_status', false).then((res) => {
        if (res) { state.gpu = res; renderGpu(); }
      }),
      callApi('get_charge_state', false).then((res) => {
        applyChargeState(res || {});
      }),
    ];
    const settled = await Promise.allSettled(tasks);
    for (const item of settled) {
      if (item.status === 'rejected') toast('部分状态读取失败：' + (item.reason?.message || item.reason), 'warn');
    }
    if (showRazer) loadRazerSuite();
  }

  async function loadGpuPrefs() {
    try {
      const res = await callApi('gpu_preferences_backup');
      state.gpuPrefsEntries = Array.isArray(res?.entries) ? res.entries : [];
      const keys = new Set(state.gpuPrefsEntries.map(e => e.key));
      state.gpuPrefsSelected = new Set([...state.gpuPrefsSelected].filter(k => keys.has(k)));
      renderGpuPrefs();
      if (res?.ok === false && res?.error) toast(res.error, 'err');
    } catch (e) {
      $('gpu-prefs-list').textContent = '读取失败。';
    }
  }

  function renderGpuPrefs() {
    const wrap = $('gpu-prefs-list');
    const entries = state.gpuPrefsEntries;
    $('gpu-prefs-title').textContent = entries.length ? `历史图形偏好 · ${entries.length} 项` : '历史图形偏好';
    if (!entries.length) {
      wrap.textContent = '暂无记录。';
      syncControls();
      return;
    }
    wrap.innerHTML = entries.map((entry) => {
      const checked = state.gpuPrefsSelected.has(entry.key) ? 'checked' : '';
      const status = entry.status === 'pending' ? '待核对' : '已修改';
      return `<label class="prefs-row"><input type="checkbox" data-pref-key="${esc(entry.key)}" ${checked}/><span class="prefs-name" translate="no">${esc(entry.name || entry.executable)}</span><span class="prefs-state">${esc(status)}</span></label>`;
    }).join('');
    wrap.querySelectorAll('input[data-pref-key]').forEach((el) => {
      el.onchange = () => {
        if (el.checked) state.gpuPrefsSelected.add(el.dataset.prefKey);
        else state.gpuPrefsSelected.delete(el.dataset.prefKey);
        syncControls();
      };
    });
    syncControls();
  }

  function renderRazerSuite() {
    const st = state.razerSuite;
    const dot = $('razer-suite-dot');
    const sumEl = $('razer-suite-summary');
    const stopBtn = $('btn-razer-stop');
    const restoreBtn = $('btn-razer-restore');
    const tbody = $('razer-svc-tbody');
    if (!st) return;

    const busy = state.busy.has('razer_suite');
    const runSvc = Number(st.running_count || 0);
    const runProc = Number(st.proc_count || 0);
    const canRestore = Boolean(st.can_restore);
    const allClean = runSvc === 0 && runProc === 0;

    dot.className = 'dot ' + (st.error ? 'dot-warn' : allClean ? 'dot-accent' : 'dot-warn');
    if (st.error && !(st.services || []).length) {
      sumEl.textContent = '读取失败：' + st.error;
    } else if (allClean) {
      sumEl.textContent = `已全部停止${st.disabled_count ? ` · 禁用自启 ${st.disabled_count} 项` : ''}`;
    } else {
      sumEl.textContent = `运行中：${runSvc} 服务 / ${runProc} 进程`;
    }
    stopBtn.disabled = busy;
    restoreBtn.disabled = busy || !canRestore;
    $('btn-razer-refresh').disabled = busy;

    const svcs = st.services || [];
    $('razer-drawer-title').textContent = `服务与选项（${svcs.length} 服务 / ${runProc} 进程）`;
    if (!svcs.length) {
      tbody.innerHTML = '<tr><td colspan="3" class="empty-cell">未检测到雷蛇服务。</td></tr>';
    } else {
      tbody.innerHTML = svcs.map(r => {
        const badge = r.protected
          ? `<span class="cat-badge">保护</span>`
          : r.state === 4
            ? `<span class="cat-badge cat-nv">运行中</span>`
            : `<span class="cat-badge cat-rec">${esc(r.state_label || '已停止')}</span>`;
        return `<tr><td title="${esc(r.name)}">${esc(r.label || r.name)}</td><td>${badge}</td><td>${esc(r.start_label || '—')}</td></tr>`;
      }).join('');
    }
    const noteParts = ['THX 音频受保护。'];
    if (Number(st.run_count || 0) > 0) noteParts.push(`禁用时将同步移除 ${st.run_count} 项自启。`);
    if (st.fan_owner_managed) noteParts.push('Game Manager 已由散热页接管。');
    if (st.error) noteParts.push(st.error);
    $('razer-suite-note').textContent = noteParts.join(' ');
  }

  async function loadRazerSuite() {
    try {
      const res = await callApi('get_razer_services_status');
      if (res) { state.razerSuite = res; renderRazerSuite(); }
    } catch (e) {
      $('razer-suite-summary').textContent = '读取失败：' + e.message;
    }
  }

  async function loadCooling() {
    setBusy('blade_fan', true);
    setBusy('pad', true);
    try {
      const res = await callApi('get_cooling_snapshot');
      if (res?.blade) renderBlade(res.blade);
      if (res?.pad) renderPad(res.pad);
    } catch (e) {
      toast('读取散热与灯效失败：' + e.message, 'err');
    } finally {
      setBusy('blade_fan', false);
      setBusy('pad', false);
    }
  }

  async function loadCpu() {
    setBusy('cpu', true);
    try {
      const res = await callApi('get_cpu_snapshot');
      if (res?.record) {
        state.cpu.record = res.record;
        if (res.live_scope) {
          state.cpu.live_scope = res.live_scope;
          if (!state.cpuLoaded) state.cpu.scope = res.live_scope;
        }
        renderCpu();
      }
    } catch (e) {
      toast('读取处理器配置失败：' + e.message, 'err');
    } finally {
      setBusy('cpu', false);
    }
  }

  async function loadCleanup() {
    setBusy('cleanup', true);
    try {
      const res = await callApi('scan_processes');
      if (res?.ram) renderRamSnapshot(res.ram);
      if (res?.scan_id !== undefined) state.scanId = res.scan_id;
      if (Array.isArray(res?.processes)) {
        state.procs = res.processes;
        const alive = new Set(state.procs.map(r => r.pid));
        state.selectedPids = new Set([...state.selectedPids].filter(p => alive.has(p)));
        renderProcesses();
        const rec = state.procs.filter(r => r.recommended).length;
        $('proc-note').textContent = `扫描完成：共 ${state.procs.filter(r => r.category !== '其它').length} 个可识别进程（推荐清理 ${rec} 个）。` + (res.error ? ' ' + res.error : '');
      }
    } catch (e) {
      toast('扫描失败：' + e.message, 'err');
    } finally {
      setBusy('cleanup', false);
    }
  }

  // ---- Actions ----
  async function setDeviceMode(mode) {
    setBusy('perf', true);
    toast(`正在切换到${MODE_LABELS[mode] || '所选模式'}…`, 'ok', 0);
    try {
      const res = await callApi('set_device_mode', mode, false);
      if (!res?.ok) throw new Error(res?.error || '切换失败');
      state.blade.mode = mode;
      toast(res.summary || `性能模式：${MODE_LABELS[mode]}`);
      if (state.coolingLoaded) callApi('get_cooling_snapshot').then(r => { if (r?.blade) renderBlade(r.blade); if (r?.pad) renderPad(r.pad); }).catch(() => {});
    } catch (e) {
      toast('性能模式未切换：' + e.message, 'err');
    } finally {
      setBusy('perf', false);
    }
  }

  async function setWinPowerMode(guid) {
    setBusy('win_power', true);
    try {
      const res = await callApi('set_power_mode', guid);
      if (!res?.ok) throw new Error(res?.error || '切换失败');
      state.powerModeGuid = guid;
      toast(res.summary || 'Windows 调度模式已切换');
    } catch (e) {
      toast('调度模式未切换：' + e.message, 'err');
    } finally {
      setBusy('win_power', false);
    }
  }

  const GPU_APP_LABELS = {
    'clash-verge.exe': 'Clash Verge',
    'msedge.exe': 'Microsoft Edge',
    'msedgewebview2.exe': 'WebView2',
    'code.exe': 'Visual Studio Code',
    'chrome.exe': 'Google Chrome',
    'firefox.exe': 'Mozilla Firefox',
    'brave.exe': 'Brave',
    'steam.exe': 'Steam',
    'steamwebhelper.exe': 'Steam',
    'epicgameslauncher.exe': 'Epic Games',
    'discord.exe': 'Discord',
    'obs64.exe': 'OBS Studio',
    'qq.exe': 'QQ',
    'wechat.exe': '微信',
    'weixin.exe': '微信',
    'taskmgr.exe': '任务管理器',
    'perfmon.exe': '性能监视器',
    'resmon.exe': '资源监视器',
    'dxdiag.exe': 'DirectX 诊断工具',
    'nvsphelper64.exe': 'NVIDIA 覆盖层',
    'nvidia overlay.exe': 'NVIDIA 覆盖层',
    'nvidia share.exe': 'NVIDIA 覆盖层',
    'nvidia app.exe': 'NVIDIA App',
    'nvbroadcast.exe': 'NVIDIA Broadcast',
    'nvidia broadcast.exe': 'NVIDIA Broadcast',
    'nvidia broadcast ui.exe': 'NVIDIA Broadcast',
  };

  const GPU_STAGE_LABELS = {
    ui_release: '释放 Vagus 界面占用',
    preview: '检查独显占用',
    preflight: '关闭前预检',
    cleanup: '清理占用进程',
    services: '暂停 NVIDIA 服务',
    recheck: '复核真实占用',
    driver: '停用独显驱动',
    power: '供电域与 GPIO 关电',
  };

  function friendlyGpuAppName(rawName) {
    const raw = String(rawName || '进程').trim();
    const key = raw.toLowerCase();
    if (GPU_APP_LABELS[key]) return GPU_APP_LABELS[key];
    return raw.replace(/\.exe$/i, '') || raw;
  }

  function gpuPreviewModal(prep) {
    return new Promise((resolve) => {
      const action = prep.action || 'cut';
      const titleMap = { release: '释放独显占用', disable: '停用独显', cut: '关闭独显' };
      const btnMap = { release: '确认释放占用', disable: '确认并停用独显', cut: '确认并关闭独显' };
      state.confirmResolve = () => {};
      $('confirm-title').textContent = titleMap[action] || '关闭独显';
      const box = $('confirm-content');
      const items = prep.items || [];
      const rows = items.map(it => {
        const app = it.kind === 'app';
        const label = friendlyGpuAppName(it.service_name || it.name) + (app ? ' · PID ' + it.host_pid : '');
        const normal = app
          ? '<input type="checkbox" data-close-id="' + esc(it.id) + '" checked> 关闭 '
          : esc(({ service: '暂停服务 · ', audio: '刷新音频 · ', self_ui: '暂时关闭 · ', gpu_child: '自动迁核显 · ' })[it.kind] || '保留 · ');
        const force = app && it.can_force === true
          ? '<label style="margin-left:10px"><input type="checkbox" data-force-id="' + esc(it.id) + '"> 允许强制结束</label>'
          : '';
        const reason = it.reason ? '<div class="hint-line">' + esc(it.reason) + '</div>' : '';
        return '<div data-gpu-item style="margin:8px 0"><label>' + normal + esc(label) +
          '</label>' + force + reason + '</div>';
      });
      const hasAuto = items.some(it => it.kind === 'gpu_child');
      const intro = action === 'release'
        ? '仅释放已勾选应用的独显占用，驱动保持启用。'
        : '仅处理已勾选应用；若仍有占用，操作会停止。';
      box.innerHTML = '<div style="white-space:normal">' + intro +
        (items.some(it => it.kind === 'app' && it.can_force)
          ? '<div class="hint-line">请先保存工作。仅对勾选“允许强制结束”且复查仍占用的应用强制退出，未保存的数据可能丢失。</div>' : '') +
        (hasAuto ? 'Chromium/WebView2 应用的 GPU 子进程会自动迁到核显，不关闭应用。' : '') +
        '<div style="max-height:38vh;overflow:auto;text-align:left">' + rows.join('') +
        (prep.warnings || []).map(w => '<div class="hint-line">' + esc(w) + '</div>').join('') +
        '</div></div>';
      box.querySelectorAll('[data-close-id]').forEach(el => {
        el.onchange = () => {
          const force = el.closest('[data-gpu-item]').querySelector('[data-force-id]');
          if (force) {
            force.disabled = !el.checked;
            if (!el.checked) force.checked = false;
          }
        };
      });
      const okBtn = $('btn-confirm-ok');
      okBtn.textContent = btnMap[action] || '确认并关闭独显';
      okBtn.className = action === 'release' ? 'btn btn-sm btn-primary' : 'btn btn-sm btn-danger-quiet';
      window.__gpuPreviewClose = (accepted) => {
        if (state.gpuPreviewTimer) { clearTimeout(state.gpuPreviewTimer); state.gpuPreviewTimer = null; }
        const ids = (key) => Array.from(box.querySelectorAll('input[data-' + key + '-id]:checked:not(:disabled)'))
          .map(el => el.getAttribute('data-' + key + '-id'));
        resolve(accepted ? { close_ids: ids('close'), force_ids: ids('force'), restart_ids: [] } : null);
      };
      if (state.gpuPreviewTimer) clearTimeout(state.gpuPreviewTimer);
      state.gpuPreviewTimer = setTimeout(() => {
        if (state.confirmResolve) closeConfirm(false);
      }, Math.max(5, Number(prep.ttl_s) || 60) * 1000);
      $('confirm-modal').classList.remove('hidden');
    });
  }

  function showGpuResult(result) {
    state.gpuPreview = null;
    setBusy('gpu', false);
    const stage = GPU_STAGE_LABELS[result.failed_stage] || result.failed_stage || '';
    const hosts = [...new Set((result.remaining_processes || []).map(
      r => friendlyGpuAppName(r.host_name || r.name)))];
    const failPrefix = result.action === 'release' ? '释放占用未完成'
      : result.action === 'disable' ? '独显停用未完成' : '独显关闭未完成';
    state.gpuOffNotice = result.ok ? '' :
      (stage ? '[' + stage + '] ' : '') + (result.error || failPrefix) +
      (hosts.length ? ' 占用应用：' + hosts.slice(0, 5).join('、') : '') +
      (result.recovery_needed ? ' 请使用“恢复独显”。' : '');
    if (result.status) state.gpu = result.status;
    if (state.gpu) renderGpu();
    const okFallback = result.action === 'release' ? '已释放所选占用。'
      : result.action === 'disable' ? '独显驱动已停用。' : '独显已关闭。';
    if (!result.ok) toast(state.gpuOffNotice, 'err', 7500);
    else toast(result.summary?.split('\n').pop() || okFallback);
    if (!result.status) loadOverview(false);
  }

  async function handleGpuOff() {
    setBusy('gpu', true);
    state.gpuPreviewExpiredToken = null;
    state.gpuOffNotice = '';
    toast('正在检查独显占用…', 'ok', 0);
    try {
      const prep = await callApi('gpu_prepare_off');
      if (!prep?.ok) throw new Error(prep?.error || '无法执行独显操作');
      const items = prep.items || [];
      const prepAction = prep.action || 'cut';
      state.gpuPreview = { token: prep.token, op_id: prep.op_id };
      let choices = { close_ids: [], force_ids: [], restart_ids: [] };
      if (items.length || prepAction === 'disable' || prepAction !== state.gpu.action) {
        const picked = await gpuPreviewModal(prep);
        if (!picked) {
          state.gpuPreview = null;
          setBusy('gpu', false);
          if (state.gpuPreviewExpiredToken === prep.token) {
            state.gpuPreviewExpiredToken = null;
            return;
          }
          await callApi('gpu_cancel_off', prep.token).catch(() => {});
          toast(prepAction === 'release' ? '已取消释放占用。' : '已取消关闭独显。', 'warn');
          return;
        }
        state.gpuPreviewExpiredToken = null;
        choices = picked;
      }
      const busyToast = prepAction === 'release' ? '正在释放所选应用的独显占用…'
        : prepAction === 'disable' ? '正在释放占用并停用独显驱动…'
        : '正在释放占用并关闭独显…';
      toast(busyToast, 'ok', 0);
      const exec = await callApi('gpu_execute_off', prep.token, choices);
      if (exec?.accepted) return;
      showGpuResult(exec || { ok: false, error: '未收到操作结果。' });
    } catch (e) {
      state.gpuPreview = null;
      setBusy('gpu', false);
      toast('独显操作未完成：' + e.message, 'err', 5500);
    }
  }

  async function handleGpuOn() {
    setBusy('gpu', true);
    toast('正在恢复独显并检查显示路径…', 'ok', 0);
    try {
      const res = await callApi('gpu_restore');
      if (res?.ok) state.gpuOffNotice = '';
      if (res?.status) { state.gpu = res.status; renderGpu(); }
      if (!res?.ok) throw new Error(res?.error || res?.summary || '恢复未完成');
      const lines = (res.summary || '独显已恢复。').split('\n');
      const warnings = Array.isArray(res.warnings) ? res.warnings : [];
      const warn = warnings.length > 0 || lines.some(l => /未恢复|未运行|降级|异常|受限|不足|偏低/.test(l));
      const details = [...new Set([lines[0], ...warnings.filter(Boolean)])];
      toast(details.join(' · '), warn ? 'warn' : 'ok', warn ? 12000 : 5500);
    } catch (e) {
      toast('恢复独显未完成：' + e.message, 'err', 5500);
    } finally {
      setBusy('gpu', false);
    }
  }

  async function runGpioOnly() {
    setBusy('gpu', true);
    toast('正在补拉独显 GPIO40/9…', 'ok', 0);
    try {
      const res = await callApi('gpu_cut_gpio_only');
      if (res?.status) { state.gpu = res.status; renderGpu(); }
      if (!res?.ok) throw new Error(res?.error || 'GPIO 关电失败');
      toast('GPIO 关电完成。');
    } catch (e) {
      toast('GPIO 关电未完成：' + e.message, 'err', 5000);
    } finally {
      setBusy('gpu', false);
    }
  }

  async function runRestoreNvServices() {
    setBusy('gpu', true);
    toast('正在恢复 NVIDIA 服务 / FrameView…', 'ok', 0);
    try {
      const res = await callApi('gpu_restore_services');
      if (res?.status) { state.gpu = res.status; renderGpu(); }
      if (!res?.ok) throw new Error(res?.error || '服务恢复未完成');
      toast(res.summary || 'NVIDIA 服务已恢复。');
    } catch (e) {
      toast('恢复服务未完成：' + e.message, 'err', 5000);
    } finally {
      setBusy('gpu', false);
    }
  }

  let probeExportBusy = false;
  async function runExportProbe(triggerBtn = null) {
    if (probeExportBusy) return;
    probeExportBusy = true;
    const settingsBtn = $('btn-export-probe');
    const noteEl = $('diag-probe-note');
    if (settingsBtn) settingsBtn.disabled = true;
    if (triggerBtn && triggerBtn !== settingsBtn) triggerBtn.disabled = true;
    if (noteEl) noteEl.textContent = '正在采集硬件诊断信息（纯只读）…';
    toast('正在采集硬件诊断信息（纯只读）…', 'ok', 0);
    try {
      const res = await callApi('export_hardware_probe', false);
      if (!res?.ok) throw new Error(res?.error || '硬件诊断导出失败');
      if (noteEl) noteEl.textContent = res.summary + '（已在资源管理器中定位文件，可直接附到 GitHub Issue）';
      toast(res.summary, 'ok', 5000);
    } catch (e) {
      const msg = '导出未完成：' + e.message;
      if (noteEl) noteEl.textContent = msg;
      toast(msg, 'err', 5000);
    } finally {
      probeExportBusy = false;
      if (settingsBtn) settingsBtn.disabled = false;
      if (triggerBtn && triggerBtn !== settingsBtn) triggerBtn.disabled = false;
    }
  }

  function clearDisplayConfirm() {
    if (state.displayTimer) { clearInterval(state.displayTimer); state.displayTimer = null; }
    state.displayToken = null;
    state.displayDeadline = 0;
    state.displayExpired = false;
    state.displayBusy = false;
    $('display-confirm').classList.add('hidden');
    syncControls();
  }

  async function refreshDisplays() {
    const res = await callApi('get_displays').catch(() => null);
    if (res) { state.displays = res; renderDisplays(); }
  }

  function startDisplayCountdown(remainingMs) {
    state.displayExpired = false;
    state.displayDeadline = Date.now() + Math.max(0, Number(remainingMs) || 0);
    $('display-confirm').classList.remove('hidden');
    if (state.displayTimer) clearInterval(state.displayTimer);
    const tick = () => {
      if (!state.displayToken) return;
      const left = Math.max(0, Math.ceil((state.displayDeadline - Date.now()) / 1000));
      if (left <= 0) {
        if (!state.displayExpired) {
          state.displayExpired = true;
          $('display-countdown').textContent = '确认超时，等待核心恢复原刷新率…';
          syncControls();
        }
        return;
      }
      $('display-countdown').textContent = `${left}s 后恢复原刷新率`;
    };
    tick();
    state.displayTimer = setInterval(tick, 500);
  }

  function handleDisplayResult(evt) {
    if (!evt) return;
    if (state.displayToken && evt.token && evt.token !== state.displayToken) return;
    if (evt.ok) {
      clearDisplayConfirm();
      refreshDisplays();
      toast('刷新率确认超时，已恢复原刷新率。', 'warn');
      return;
    }
    if (state.displayTimer) { clearInterval(state.displayTimer); state.displayTimer = null; }
    state.displayBusy = false;
    state.displayExpired = true;
    state.displayToken = evt.token || state.displayToken;
    state.displayDeadline = 0;
    $('display-confirm').classList.remove('hidden');
    $('display-countdown').textContent = evt.error || '恢复原刷新率未完成，请重试。';
    syncControls();
  }

  async function applyDisplayRate(device, hz) {
    if (state.displayToken || state.displayBusy) return;
    state.displayBusy = true;
    syncControls();
    try {
      const res = await callApi('apply_display_rate', device, hz);
      if (!res?.ok) throw new Error(res?.error || '刷新率切换失败');
      if (res.skipped) {
        toast(res.summary || `当前已是 ${hz} Hz。`);
        refreshDisplays();
        return;
      }
      state.displayToken = res.token;
      startDisplayCountdown(res.remaining_ms);
      refreshDisplays();
    } catch (e) {
      toast('刷新率未切换：' + e.message, 'err');
    } finally {
      state.displayBusy = false;
      syncControls();
    }
  }

  async function keepDisplayRate() {
    if (!state.displayToken || state.displayExpired || state.displayBusy) return;
    const tok = state.displayToken;
    state.displayBusy = true;
    syncControls();
    try {
      const res = await callApi('keep_display_rate', tok);
      if (res?.ok) {
        clearDisplayConfirm();
        refreshDisplays();
        toast('刷新率已保存。');
        return;
      }
      if (res?.expired) {
        clearDisplayConfirm();
        refreshDisplays();
        toast(res.error || '刷新率确认已结束。', 'warn');
        return;
      }
      if (typeof res?.remaining_ms === 'number' && res.remaining_ms > 0) {
        state.displayDeadline = Date.now() + res.remaining_ms;
      }
      toast(res?.error || '保存未完成，可重试。', 'err');
    } catch (e) {
      toast('保存未完成：' + e.message, 'err');
    } finally {
      state.displayBusy = false;
      syncControls();
    }
  }

  async function revertDisplayRate() {
    if (!state.displayToken || state.displayBusy) return;
    const tok = state.displayToken;
    state.displayBusy = true;
    syncControls();
    try {
      const res = await callApi('revert_display_rate', tok);
      if (res?.ok || res?.expired) {
        clearDisplayConfirm();
        refreshDisplays();
        toast(res?.ok ? '已恢复原刷新率。' : (res?.error || '刷新率确认已结束。'), 'warn');
        return;
      }
      state.displayExpired = true;
      $('display-countdown').textContent = res?.error || '恢复原刷新率未完成，请重试。';
      toast(state.displayDeadline && Date.now() < state.displayDeadline ? '恢复未完成，可再次点击。' : '恢复原刷新率未完成，请重试。', 'err');
    } catch (e) {
      toast('恢复原刷新率未完成：' + e.message, 'err');
    } finally {
      state.displayBusy = false;
      syncControls();
    }
  }

  function applyChargeState(st) {
    if (!st) return;
    const rev = Number(st.revision);
    if (Number.isFinite(rev) && rev < state.chargeRevision) return;
    if (Number.isFinite(rev)) state.chargeRevision = rev;
    if ('token' in st) state.chargeToken = st.token || null;
    if (typeof st.percent === 'number') {
      state.blade.charge_percent = st.percent;
      $('charge-more').value = [60, 80, 100].includes(st.percent) ? '' : String(st.percent);
    }
    state.chargeConflict = Boolean(st.conflict);
    state.chargeError = st.error || '';
    renderChargeNote();
    syncControls();
  }

  async function applyTempCharge(action, expectedId) {
    setBusy('charge', true);
    try {
      const res = await callApi('set_temp_charge', action, expectedId || null);
      if (res && ('token' in res || 'revision' in res)) applyChargeState(res);
      if (res?.ok) {
        if (res.conflict) toast(res.summary || '检测到外部修改，已保留当前上限。', 'warn');
        else if (res.stale) toast(res.summary || '任务状态已刷新。', 'warn');
        else toast(res.summary || '临时充满状态已更新。');
      } else if (res?.stale) {
        toast(res.summary || '任务状态已刷新。', 'warn');
      } else {
        state.chargeError = res?.error || res?.summary || '';
        renderChargeNote();
        toast(res?.error || res?.summary || '临时充满未完成。', 'err');
      }
    } catch (e) { toast('临时充满未完成：' + e.message, 'err'); }
    finally { setBusy('charge', false); }
  }

  async function applyChargeLimit(pct) {
    setBusy('charge', true);
    try {
      const res = await callApi('set_charge_limit', pct);
      if (!res?.ok) {
        if (res?.charge) applyChargeState(res.charge);
        throw new Error(res?.error || '设置失败');
      }
      state.blade.charge_percent = pct;
      $('charge-more').value = [60, 80, 100].includes(pct) ? '' : String(pct);
      toast(`充电上限已设为 ${pct}%`);
    } catch (e) {
      toast('充电上限未修改：' + e.message, 'err');
    } finally {
      setBusy('charge', false);
    }
  }

  async function runBoost(mode = 'standard') {
    setBusy('boost', true);
    toast('正在释放内存…', 'ok', 0);
    try {
      const res = await callApi('release_memory', mode);
      if (!res?.ok) throw new Error(res?.error || '释放失败');
      if (res.after) renderRamSnapshot(res.after);
      $('clean-boost-note').textContent = res.summary || '内存释放完成。';
      toast(res.summary || '内存释放完成。');
    } catch (e) {
      toast('内存释放未完成：' + e.message, 'err');
    } finally {
      setBusy('boost', false);
    }
  }

  async function commitCpuField(key, value) {
    if (!state.cpu.record) return;
    setBusy('cpu', true);
    try {
      const res = await callApi('apply_cpu_field', state.cpu.scope, { [key]: value },
        state.cpu.record.plan_guid, state.cpu.record.overlay_guid);
      if (res?.record) { state.cpu.record = res.record; renderCpu(); }
      if (!res?.ok) throw new Error(res?.error || '写入失败');
      toast(res.summary || '已写入并读回。');
    } catch (e) {
      toast('未完成：' + e.message, 'err');
      if (state.cpu.record) renderCpu();
    } finally {
      setBusy('cpu', false);
    }
  }

  async function commitBladeFans() {
    const mode = state.fanDraftMode != null ? state.fanDraftMode : (Number(state.blade.fans?.mode) === 1 ? 1 : 0);
    const cpuRpm = Number($('cpu-fan-slider').value);
    const gpuRpm = Number($('gpu-fan-slider').value);
    setBusy('blade_fan', true);
    try {
      const res = await callApi('set_blade_fans', mode, mode === 1 ? cpuRpm : null, mode === 1 ? gpuRpm : null);
      if (!res?.ok) throw new Error(res?.error || '风扇设置失败');
      state.fanDirty = false;
      state.fanDraftMode = null;
      if (res.blade) renderBlade(res.blade);
      toast(res.summary || '风扇设置已应用。');
    } catch (e) {
      toast('风扇未应用：' + e.message + '（草稿已保留，可重试）', 'err');
    } finally {
      setBusy('blade_fan', false);
      syncControls();
    }
  }

  // ---- Wire Events ----
  function wireEvents() {
    // Nav pills + Ctrl+1..4
    document.querySelectorAll('.nav-pill').forEach((b) => {
      b.onclick = () => switchPage(b.dataset.page);
    });
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape') {
        $('settings-modal').classList.add('hidden');
        if (state.confirmResolve) closeConfirm(false);
      } else if (e.ctrlKey && ['1', '2', '3', '4'].includes(e.key)) {
        e.preventDefault();
        switchPage(['overview', 'cooling', 'cpu', 'cleanup'][Number(e.key) - 1]);
      } else if (e.ctrlKey && (e.key === 'm' || e.key === 'M')) {
        e.preventDefault();
        $('btn-hud').click();
      }
    });

    // Header actions
    $('btn-refresh').onclick = async () => {
      $('btn-refresh').classList.add('spinning');
      try {
        await loadOverview();
        const br = await callApi('get_brightness', true).catch(() => null);
        if (br) { state.brightness = br; renderBrightness(); }
        if (state.page === 'cooling') await loadCooling();
        else if (state.page === 'cpu') await loadCpu();
        else if (state.page === 'cleanup') await loadCleanup();
        toast('状态已刷新。');
      } finally {
        setTimeout(() => $('btn-refresh').classList.remove('spinning'), 350);
      }
    };
    $('btn-hud').onclick = async () => {
      try {
        const res = await callApi('toggle_hud');
        state.hudVisible = Boolean(res?.visible);
        if (res?.prefs) Object.assign(state.hudPrefs, res.prefs);
        syncHudUi();
      } catch (e) { toast('浮窗切换失败：' + e.message, 'err'); }
    };
    $('btn-settings').onclick = () => $('settings-modal').classList.remove('hidden');
    $('btn-settings-close').onclick = () => $('settings-modal').classList.add('hidden');
    $('settings-modal').addEventListener('click', (e) => { if (e.target.id === 'settings-modal') $('settings-modal').classList.add('hidden'); });
    $('btn-confirm-cancel').onclick = () => closeConfirm(false);
    $('btn-confirm-ok').onclick = () => closeConfirm(true);

    // Monitor strip details + quick boost
    document.querySelectorAll('[data-toggle-detail]').forEach((el) => {
      el.onclick = () => $('monitor-detail').classList.toggle('hidden');
    });
    $('btn-strip-boost').onclick = () => runBoost('standard');

    // Tooltips
    const tipEl = $('tooltip');
    document.addEventListener('mouseover', (e) => {
      const target = e.target.closest('[data-tip]');
      if (!target) return;
      // Use the source so an open tooltip can switch back to Chinese.
      tipEl.textContent = window.VagusI18n?.sourceAttr(target, 'data-tip') ?? target.dataset.tip;
      tipEl.classList.remove('hidden');
      const r = target.getBoundingClientRect();
      const tw = tipEl.offsetWidth || 220;
      const th = tipEl.offsetHeight || 40;
      const left = Math.max(8, Math.min(window.innerWidth - tw - 8, r.left + r.width / 2 - tw / 2));
      const top = r.bottom + th + 12 > window.innerHeight ? Math.max(8, r.top - th - 6) : r.bottom + 6;
      tipEl.style.left = left + 'px';
      tipEl.style.top = top + 'px';
    });
    document.addEventListener('mouseout', (e) => {
      if (e.target.closest('[data-tip]')) tipEl.classList.add('hidden');
    });

    // Overview: Perf & Win power
    document.querySelectorAll('#perf-seg .seg-btn').forEach((b) => {
      b.onclick = () => setDeviceMode(Number(b.dataset.mode));
    });
    $('perf-extra').onchange = (e) => {
      const v = e.target.value;
      e.target.value = '';
      if (v) setDeviceMode(Number(v));
    };
    document.querySelectorAll('#win-mode-seg .seg-btn').forEach((b) => {
      b.onclick = () => setWinPowerMode(b.dataset.guid || null);
    });

    // Overview: GPU
    $('btn-gpu-on').onclick = handleGpuOn;
    $('btn-gpu-off').onclick = handleGpuOff;
    $('btn-gpu-gpio').onclick = runGpioOnly;
    $('btn-gpu-svc').onclick = runRestoreNvServices;
    $('btn-gpu-refresh').onclick = async () => {
      setBusy('gpu', true);
      try {
        state.gpu = await callApi('get_gpu_status', true);
        renderGpu();
        const rt = await callApi('get_runtime_status').catch(() => null);
        if (rt) {
          state.runtime = rt;
          $('diag-sb').textContent = rt.secure_boot_active === true ? '已开启' : rt.secure_boot_active === false ? '未开启' : '未知';
          $('diag-mode').textContent = rt.gpu_modes?.title || '标准模式';
        }
      } finally { setBusy('gpu', false); }
    };
    $('gpu-drawer').addEventListener('toggle', () => {
      if ($('gpu-drawer').open) $('btn-gpu-refresh').click();
    });
    $('gpu-prefs-drawer').addEventListener('toggle', () => {
      if ($('gpu-prefs-drawer').open) loadGpuPrefs();
    });
    $('btn-gpu-prefs-read').onclick = loadGpuPrefs;
    $('btn-gpu-prefs-restore').onclick = async () => {
      const keys = Array.from(state.gpuPrefsSelected);
      if (!keys.length) { toast('请先勾选要恢复的项目。', 'warn'); return; }
      setBusy('gpu', true);
      try {
        const res = await callApi('restore_gpu_preferences', keys);
        toast(res?.ok ? '图形偏好已恢复。' : (res?.error || '部分偏好未恢复。'),
          res?.ok ? 'ok' : 'warn', 4000);
        await loadGpuPrefs();
      } catch (e) { toast('恢复未完成：' + e.message, 'err'); }
      finally { setBusy('gpu', false); }
    };

    // Auto-reassert sync across drawer and settings
    const syncAutoReassert = async (val) => {
      const prev = state.prefs.auto_reassert_gpio;
      state.prefs.auto_reassert_gpio = val;
      $('auto-reassert-toggle').checked = val;
      $('set-auto-reassert').checked = val;
      if (!(await savePrefs({ auto_reassert_gpio: val }))) {
        state.prefs.auto_reassert_gpio = prev;
        $('auto-reassert-toggle').checked = prev;
        $('set-auto-reassert').checked = prev;
      }
    };
    $('auto-reassert-toggle').onchange = (e) => syncAutoReassert(e.target.checked);
    $('set-auto-reassert').onchange = (e) => syncAutoReassert(e.target.checked);

    // Overview: Display & brightness
    $('display-select').onchange = (e) => { state.selectedDisplay = e.target.value; renderDisplays(); };
    $('rate-select').onchange = (e) => applyDisplayRate(state.selectedDisplay, Number(e.target.value));
    $('btn-disp-keep').onclick = keepDisplayRate;
    $('btn-disp-revert').onclick = revertDisplayRate;
    const bSl = $('bright-slider');
    bSl.addEventListener('input', () => { $('bright-val').textContent = bSl.value + '%'; setSliderPct(bSl); });
    bSl.addEventListener('change', async () => {
      try {
        const res = await callApi('set_brightness', Number(bSl.value), state.brightness.instance);
        if (res?.state) { state.brightness = res.state; renderBrightness(); }
        if (!res?.ok) throw new Error(res?.error || '亮度调整失败');
      } catch (e) { toast('亮度未调整：' + e.message, 'err'); }
    });

    // Overview: Battery
    document.querySelectorAll('#charge-seg .seg-btn').forEach((b) => {
      b.onclick = () => applyChargeLimit(Number(b.dataset.pct));
    });
    $('charge-more').onchange = (e) => {
      const val = e.target.value;
      if (!val) return;
      applyChargeLimit(Number(val));
      if ([60, 80, 100].includes(Number(val))) e.target.value = '';
    };
    $('btn-temp-full').onclick = async () => {
      const tok = state.chargeToken;
      const active = tok && ['pending', 'active', 'restoring'].includes(tok.status);
      if (active) await applyTempCharge('finish', tok.id);
      else await applyTempCharge('begin', null);
    };

    // Cooling: Blade fans (mode click or slider release applies immediately)
    document.querySelectorAll('#fan-mode-seg .seg-btn').forEach((b) => {
      b.onclick = () => {
        if (state.busy.has('blade_fan')) return;
        state.fanDraftMode = Number(b.dataset.fanmode);
        state.fanDirty = true;
        commitBladeFans();
      };
    });
    ['cpu-fan-slider', 'gpu-fan-slider'].forEach((id) => {
      const el = $(id);
      const tId = id.replace('slider', 'target');
      el.addEventListener('input', () => {
        $(tId).textContent = el.value + ' RPM';
        setSliderPct(el);
        state.fanDirty = true;
      });
      el.addEventListener('change', () => {
        if (state.busy.has('blade_fan')) return;
        state.fanDraftMode = 1;
        state.fanDirty = true;
        commitBladeFans();
      });
    });
    $('btn-quiet-fan').onclick = async () => {
      setBusy('blade_fan', true);
      try {
        const res = await callApi('set_blade_quiet');
        if (!res?.ok) throw new Error(res?.error || '切换失败');
        state.fanDirty = false;
        state.fanDraftMode = null;
        if (res.blade) renderBlade(res.blade);
        toast(res.summary || '已切换静音自动温控。');
      } catch (e) { toast('静音切换失败：' + e.message, 'err'); }
      finally { setBusy('blade_fan', false); }
    };
    $('fan-owner-toggle').onchange = async (e) => {
      setBusy('blade_fan', true);
      try {
        const res = await callApi('set_fan_owner', e.target.checked);
        if (res?.blade) renderBlade(res.blade);
        if (!res?.ok) throw new Error(res?.error || '切换失败');
        toast(res.summary || '接管状态已更新。');
      } catch (err) {
        e.target.checked = !e.target.checked;
        toast('接管失败：' + err.message, 'err');
      } finally { setBusy('blade_fan', false); }
    };
    $('btn-blade-read').onclick = loadCooling;
    $('btn-blade-restore').onclick = async () => {
      setBusy('blade_fan', true);
      try {
        const res = await callApi('blade_restore', ['levels', 'fans', 'performance']);
        if (res?.blade) renderBlade(res.blade);
        if (!res?.ok) throw new Error(res?.error || res?.summary || '恢复失败');
        state.fanDirty = false;
        state.fanDraftMode = null;
        toast(res.summary || '散热与性能设置已恢复。');
      } catch (e) { toast('恢复未完成：' + e.message, 'err'); }
      finally { setBusy('blade_fan', false); }
    };
    $('btn-light-restore').onclick = async () => {
      setBusy('blade_fan', true);
      try {
        const res = await callApi('blade_restore', ['keyboard_brightness', 'keyboard_effect', 'logo_lighting', 'logo_brightness']);
        if (res?.blade) renderBlade(res.blade);
        if (!res?.ok) throw new Error(res?.error || res?.summary || '恢复失败');
        toast(res.summary || '灯光设置已恢复。');
      } catch (e) { toast('恢复灯光未完成：' + e.message, 'err'); }
      finally { setBusy('blade_fan', false); }
    };

    // Cooling: Levels
    ['cpu', 'gpu'].forEach((part) => {
      document.querySelectorAll(`#lvl-${part}-seg .seg-btn`).forEach((b) => {
        b.onclick = async () => {
          const cpu = part === 'cpu' ? Number(b.dataset.lvl) : Number(state.blade.levels?.cpu ?? 1);
          const gpu = part === 'gpu' ? Number(b.dataset.lvl) : Number(state.blade.levels?.gpu ?? 1);
          setBusy('blade_fan', true);
          try {
            const res = await callApi('set_blade_levels', cpu, gpu);
            if (res?.blade) renderBlade(res.blade);
            if (!res?.ok) throw new Error(res?.error || '档位写入失败');
            toast(res.summary || 'CPU/GPU 档位已应用。');
          } catch (e) { toast(e.message, 'err'); }
          finally { setBusy('blade_fan', false); }
        };
      });
    });

    // Cooling: Keyboard Lighting
    const kbSl = $('kb-bright-slider');
    kbSl.addEventListener('input', () => { $('kb-bright-val').textContent = kbSl.value + '%'; setSliderPct(kbSl); });
    kbSl.addEventListener('change', async () => {
      try {
        const res = await callApi('set_kb_brightness', Number(kbSl.value));
        if (!res?.ok) throw new Error(res?.error || '失败');
        toast(`键盘亮度已设为 ${kbSl.value}%`);
      } catch (e) { toast('键盘亮度未修改：' + e.message, 'err'); }
    });
    const sendKbEffect = async () => {
      syncKbLightVisibility();
      const mode = $('kb-effect-select').value;
      const hexToRgb = (h) => [parseInt(h.slice(1, 3), 16), parseInt(h.slice(3, 5), 16), parseInt(h.slice(5, 7), 16)];
      const c1 = (mode === 'static' || mode === 'breathing') ? hexToRgb($('kb-color1').value) : null;
      const c2 = mode === 'breathing' ? hexToRgb($('kb-color2').value) : null;
      const dir = mode === 'wave' ? Number($('kb-dir-select').value) : null;
      try {
        const res = await callApi('set_kb_effect', mode, c1, c2, dir);
        if (!res?.ok) throw new Error(res?.error || '失败');
        toast('键盘灯效已应用。');
      } catch (e) { toast('键盘灯效未修改：' + e.message, 'err'); }
    };
    ['kb-effect-select', 'kb-color1', 'kb-color2', 'kb-dir-select'].forEach(id => $(id).addEventListener('change', sendKbEffect));

    // Cooling: Rear Lid Logo Lighting
    document.querySelectorAll('#logo-light-seg .seg-btn').forEach((b) => {
      b.onclick = async () => {
        const mode = b.dataset.logo;
        setBusy('blade_fan', true);
        try {
          const res = await callApi('set_logo_lighting', mode);
          if (res?.blade) renderBlade(res.blade);
          if (!res?.ok) throw new Error(res?.error || '写入失败');
          toast(res.summary || '后盖 Logo 灯光已应用。');
        } catch (e) { toast('后盖 Logo 灯光未修改：' + e.message, 'err'); }
        finally { setBusy('blade_fan', false); }
      };
    });
    const logoSl = $('logo-bright-slider');
    logoSl.addEventListener('input', () => { $('logo-bright-val').textContent = logoSl.value + '%'; setSliderPct(logoSl); });
    logoSl.addEventListener('change', async () => {
      try {
        const res = await callApi('set_logo_brightness', Number(logoSl.value));
        if (res?.blade) renderBlade(res.blade);
        if (!res?.ok) throw new Error(res?.error || '失败');
        toast(res.summary || `后盖 Logo 亮度已设为 ${logoSl.value}%`);
      } catch (e) { toast('后盖 Logo 亮度未修改：' + e.message, 'err'); }
    });

    // Cooling: HyperBoost Pad
    bindCurveSvgDrag();
    $('btn-pad-refresh').onclick = async () => {
      setBusy('pad', true);
      try { renderPad(await callApi('get_pad_snapshot')); }
      finally { setBusy('pad', false); }
    };
    $('btn-pad-restore').onclick = async () => {
      setBusy('pad', true);
      try {
        const res = await callApi('pad_restore');
        if (!res?.ok) throw new Error(res?.error || '失败');
        state.padRpmDirty = false;
        state.padCurveDirty = false;
        if (res.pad) renderPad(res.pad);
        toast(res.summary || '底座已恢复原设置。');
      } catch (e) { toast('底座恢复失败：' + e.message, 'err'); }
      finally { setBusy('pad', false); }
    };
    $('pad-mode-select').onchange = async (e) => {
      const m = e.target.value;
      $('pad-manual-block').classList.toggle('hidden', m !== 'manual');
      $('pad-curve-block').classList.toggle('hidden', m !== 'curve');
      setBusy('pad', true);
      try {
        const res = await callApi('set_pad_fan', m, m === 'manual' ? Number($('pad-rpm-slider').value) : null);
        if (!res?.ok) throw new Error(res?.error || '失败');
        state.padRpmDirty = false;
        if (res.pad) renderPad(res.pad);
        toast(res.summary || '底座风扇已更新。');
      } catch (err) { toast('底座风扇未应用：' + err.message, 'err'); }
      finally { setBusy('pad', false); }
    };
    const pSl = $('pad-rpm-slider');
    const applyPadManualRpm = async () => {
      if ($('pad-mode-select').value !== 'manual' || state.busy.has('pad')) return;
      setBusy('pad', true);
      try {
        const res = await callApi('set_pad_fan', 'manual', Number(pSl.value));
        if (!res?.ok) throw new Error(res?.error || '失败');
        state.padRpmDirty = false;
        if (res.pad) renderPad(res.pad);
        toast(res.summary || '底座手动转速已应用。');
      } catch (err) { toast('底座风速未应用：' + err.message, 'err'); }
      finally { setBusy('pad', false); }
    };
    pSl.addEventListener('input', () => {
      $('pad-rpm-target').textContent = pSl.value + ' RPM';
      setSliderPct(pSl);
      state.padRpmDirty = true;
    });
    pSl.addEventListener('change', () => {
      if ($('pad-mode-select').value !== 'manual' || state.busy.has('pad')) return;
      state.padRpmDirty = true;
      applyPadManualRpm();
    });
    $('btn-curve-add').onclick = () => {
      const pts = state.padCurveDraft;
      if (pts.length >= 12) return;
      let best = 0, gap = 0;
      for (let i = 0; i < pts.length - 1; i++) {
        if (pts[i + 1][0] - pts[i][0] > gap) { gap = pts[i + 1][0] - pts[i][0]; best = i; }
      }
      if (gap < 2) return;
      const t = Math.round((pts[best][0] + pts[best + 1][0]) / 2);
      const r = Math.round((pts[best][1] + pts[best + 1][1]) / 100) * 50;
      pts.splice(best + 1, 0, [t, r]);
      state.padCurveDirty = true;
      renderPadCurve();
    };
    $('btn-curve-default').onclick = () => {
      state.padCurveDraft = DEFAULT_CURVE.map(p => [...p]);
      state.padCurveDirty = true;
      renderPadCurve();
    };
    $('btn-curve-save').onclick = async () => {
      setBusy('pad', true);
      try {
        const res = await callApi('set_pad_curve', state.padCurveDraft, false);
        if (!res?.ok) throw new Error(res?.error || '保存失败');
        state.padCurveDirty = false;
        if (res.pad) renderPad(res.pad);
        toast(res.summary || '底座温度曲线已保存。');
      } catch (err) { toast('曲线未保存：' + err.message, 'err'); }
      finally { setBusy('pad', false); }
    };
    $('btn-curve-apply').onclick = async () => {
      setBusy('pad', true);
      try {
        const res = await callApi('set_pad_curve', state.padCurveDraft, true);
        if (res?.saved) state.padCurveDirty = false;
        if (res?.pad) renderPad(res.pad);
        if (!res?.ok) throw new Error(res?.error || res?.summary || '应用失败');
        toast(res.summary || '自定义曲线已保存并应用。');
      } catch (err) { toast('曲线应用未完成：' + err.message, 'err'); }
      finally { setBusy('pad', false); }
    };
    const pbSl = $('pad-bright-slider');
    pbSl.addEventListener('input', () => { $('pad-bright-val').textContent = pbSl.value + '%'; setSliderPct(pbSl); });
    pbSl.addEventListener('change', async () => {
      try {
        const res = await callApi('set_pad_brightness', Number(pbSl.value));
        if (res?.pad) renderPad(res.pad);
      } catch (err) { toast('底座亮度失败：' + err.message, 'err'); }
    });
    const sendPadLight = async () => {
      syncPadLightVisibility();
      const hex = $('pad-color').value;
      const rgb = [parseInt(hex.slice(1, 3), 16), parseInt(hex.slice(3, 5), 16), parseInt(hex.slice(5, 7), 16)];
      try {
        const res = await callApi('set_pad_lighting', Number(pbSl.value), Number($('pad-effect-select').value), rgb, Number($('pad-dir-select').value));
        if (!res?.ok) throw new Error(res?.error || '失败');
        if (res.pad) renderPad(res.pad);
        toast('底座灯效已应用。');
      } catch (err) { toast('底座灯效未修改：' + err.message, 'err'); }
    };
    ['pad-effect-select', 'pad-color', 'pad-dir-select'].forEach(id => $(id).addEventListener('change', sendPadLight));

    // Cooling: Stage 1 Linked Lighting (concurrent firmware writes, 0% idle CPU)
    const hexToRgbArr = (h) => [parseInt(h.slice(1, 3), 16), parseInt(h.slice(3, 5), 16), parseInt(h.slice(5, 7), 16)];
    $('light-link-toggle').onchange = async (e) => {
      const on = Boolean(e.target.checked);
      const prev = Boolean(state.prefs.lighting_linked);
      state.prefs.lighting_linked = on;
      syncLinkedLightingUi();
      if (!(await savePrefs({ lighting_linked: on }))) {
        state.prefs.lighting_linked = prev;
        syncLinkedLightingUi();
        return;
      }
      toast(on ? '灯光联动已开启。' : '已切回独立灯光。');
    };
    const lkSl = $('linked-bright-slider');
    lkSl.addEventListener('input', () => { $('linked-bright-val').textContent = lkSl.value + '%'; setSliderPct(lkSl); });
    lkSl.addEventListener('change', async () => {
      const pct = Number(lkSl.value);
      try {
        const res = await callApi('set_linked_brightness', pct);
        if (res?.pad) renderPad(res.pad);
        state.blade.kb_bright = pct;
        toast(res?.summary || `亮度已同步为 ${pct}%`, res?.ok ? 'ok' : 'warn');
      } catch (err) { toast('联动亮度失败：' + err.message, 'err'); }
    });
    const sendLinkedLight = async () => {
      syncLinkedLightVisibility();
      const mode = $('linked-effect-select').value;
      const c1 = (mode === 'static' || mode === 'breathing') ? hexToRgbArr($('linked-color1').value) : null;
      const c2 = mode === 'breathing' ? hexToRgbArr($('linked-color2').value) : null;
      const dir = mode === 'wave' ? Number($('linked-dir-select').value) : 2;
      try {
        const res = await callApi('set_linked_lighting', mode, Number(lkSl.value), c1, c2, dir);
        if (res?.pad) renderPad(res.pad);
        toast(res?.summary || '灯效已同步下发。', res?.ok ? 'ok' : 'warn');
      } catch (err) { toast('联动灯效未完成：' + err.message, 'err'); }
    };
    ['linked-effect-select', 'linked-color1', 'linked-color2', 'linked-dir-select'].forEach(id => $(id).addEventListener('change', sendLinkedLight));

    // Overview: Razer Native Suite (G-Helper style stop/restore)
    $('btn-razer-refresh').onclick = async () => {
      setBusy('razer_suite', true);
      renderRazerSuite();
      try { await loadRazerSuite(); toast('雷蛇服务状态已刷新。'); }
      finally { setBusy('razer_suite', false); renderRazerSuite(); }
    };
    $('btn-razer-apps').onclick = () => callApi('open_installed_apps').catch(() => {});
    $('btn-razer-stop').onclick = async () => {
      const disable = $('razer-disable-autostart').checked;
      const msg = disable
        ? '备份并停止非音频雷蛇服务、禁用自启，并退出雷云 / Cortex / Chroma 进程？'
        : '备份并临时停止非音频雷蛇服务，退出雷云 / Cortex / Chroma 进程？';
      const ok = await confirmModal('停止雷蛇原生服务', msg, '一键停止', true);
      if (!ok) return;
      setBusy('razer_suite', true);
      renderRazerSuite();
      toast('正在停止雷蛇服务与伴生进程…', 'ok', 0);
      try {
        const res = await callApi('stop_razer_suite', disable);
        if (res?.status) state.razerSuite = res.status;
        toast(res?.summary || '已完成。', res?.ok === false ? 'warn' : 'ok');
      } catch (err) {
        toast('停止未完成：' + err.message, 'err');
      } finally {
        setBusy('razer_suite', false);
        renderRazerSuite();
      }
    };
    $('btn-razer-restore').onclick = async () => {
      setBusy('razer_suite', true);
      renderRazerSuite();
      toast('正在恢复雷蛇服务…', 'ok', 0);
      try {
        const res = await callApi('restore_razer_suite');
        if (res?.status) state.razerSuite = res.status;
        toast(res?.summary || '已恢复。', res?.ok === false ? 'warn' : 'ok');
      } catch (err) {
        toast('恢复未完成：' + err.message, 'err');
      } finally {
        setBusy('razer_suite', false);
        renderRazerSuite();
      }
    };

    // CPU Page
    buildCpuFields();
    document.querySelectorAll('#cpu-scope-seg .seg-btn').forEach((b) => {
      b.onclick = () => { state.cpu.scope = b.dataset.scope; renderCpu(); };
    });
    document.querySelectorAll('#cpu-presets .btn').forEach((b) => {
      b.onclick = async () => {
        setBusy('cpu', true);
        try {
          const res = await callApi('apply_cpu_preset', b.dataset.preset, state.cpu.scope);
          if (res?.record) { state.cpu.record = res.record; renderCpu(); }
          if (!res?.ok) throw new Error(res?.error || '应用失败');
          toast(res.summary || '方案已应用。');
        } catch (err) { toast('方案未应用：' + err.message, 'err'); }
        finally { setBusy('cpu', false); }
      };
    });
    $('btn-cpu-read').onclick = loadCpu;
    $('btn-cpu-restore').onclick = async () => {
      if (!state.cpu.record) return;
      setBusy('cpu', true);
      try {
        const res = await callApi('restore_cpu', state.cpu.scope, state.cpu.record.plan_guid, state.cpu.record.overlay_guid);
        if (res?.record) { state.cpu.record = res.record; renderCpu(); }
        if (!res?.ok) throw new Error(res?.error || '恢复失败');
        toast(res.summary || '已恢复首次原值。');
      } catch (err) { toast('恢复未完成：' + err.message, 'err'); }
      finally { setBusy('cpu', false); }
    };

    // Curve Optimizer
    $('curve-drawer').addEventListener('toggle', async () => {
      if (!$('curve-drawer').open || state.curveLoaded) return;
      state.curveLoaded = true;
      setBusy('curve', true);
      try {
        const res = await callApi('get_curve_snapshot');
        if (res?.record) { state.curve.record = res.record; renderCurve(); }
      } finally { setBusy('curve', false); }
    });
    const coSl = $('co-slider'), coIn = $('co-input');
    const applyCurveOffset = async () => {
      if (state.busy.has('curve') || !state.curve.record?.ready) return;
      setBusy('curve', true);
      try {
        const res = await callApi('apply_curve', Number(coIn.value));
        if (res?.record) { state.curve.record = res.record; renderCurve(); }
        if (!res?.ok) throw new Error(res?.error || '失败');
        toast(res.summary || '曲线偏移已发送。');
      } catch (e) { toast(e.message, 'err'); }
      finally { setBusy('curve', false); }
    };
    coSl.addEventListener('input', () => { coIn.value = coSl.value; $('co-val-text').textContent = coSl.value; setSliderPct(coSl); });
    coSl.addEventListener('change', () => {
      coIn.value = coSl.value;
      applyCurveOffset();
    });
    coIn.addEventListener('change', () => {
      const v = Math.max(-30, Math.min(0, Math.round(Number(coIn.value) || 0)));
      coIn.value = coSl.value = String(v);
      $('co-val-text').textContent = String(v);
      setSliderPct(coSl);
      applyCurveOffset();
    });
    $('btn-co-read').onclick = async () => {
      setBusy('curve', true);
      try { const res = await callApi('get_curve_snapshot'); if (res?.record) { state.curve.record = res.record; renderCurve(); } }
      finally { setBusy('curve', false); }
    };
    $('btn-co-install').onclick = async () => {
      try {
        const res = await callApi('launch_pawnio_installer');
        toast(res?.ok ? '已启动 PawnIO 官方安装器。' : (res?.error || '启动失败'), res?.ok ? 'ok' : 'err');
      } catch (e) { toast(e.message, 'err'); }
    };
    $('btn-co-uninstall').onclick = async () => {
      const ok = await confirmModal('卸载 PawnIO', '将调用官方安装器执行卸载，CPU 曲线及其他依赖 PawnIO 的软件将不可用。\n继续？', '确认卸载', true);
      if (!ok) return;
      setBusy('curve', true);
      try {
        const res = await callApi('uninstall_pawnio');
        if (res?.record) { state.curve.record = res.record; renderCurve(); }
        toast(res?.ok ? (res.summary || '卸载已完成。') : (res?.error || '卸载失败'), res?.ok ? 'ok' : 'err');
      } finally { setBusy('curve', false); }
    };
    $('btn-co-reset').onclick = async () => {
      setBusy('curve', true);
      try {
        const res = await callApi('reset_curve');
        if (res?.record) { state.curve.record = res.record; renderCurve(); }
        if (!res?.ok) throw new Error(res?.error || '失败');
        coIn.value = coSl.value = '0'; $('co-val-text').textContent = '0'; setSliderPct(coSl);
        toast(res.summary || '已恢复默认曲线 0。');
      } catch (e) { toast(e.message, 'err'); }
      finally { setBusy('curve', false); }
    };

    // Cleanup Page
    document.querySelectorAll('#boost-mode-seg .seg-btn').forEach((b) => {
      b.onclick = () => {
        state.boostMode = b.dataset.boost;
        document.querySelectorAll('#boost-mode-seg .seg-btn').forEach(x => x.classList.toggle('active', x === b));
      };
    });
    $('btn-ram-refresh').onclick = async () => {
      const ram = await callApi('get_ram_status').catch(() => null);
      if (ram) renderRamSnapshot(ram);
    };
    $('btn-ram-boost').onclick = () => runBoost(state.boostMode);
    $('btn-proc-scan').onclick = loadCleanup;
    $('proc-show-other').onchange = renderProcesses;
    const stopProcs = async (recommended) => {
      const rows = recommended ? state.procs.filter(r => r.recommended) : state.procs.filter(r => state.selectedPids.has(r.pid));
      if (!rows.length) { toast('没有选中的可清理进程。', 'warn'); return; }
      const preview = rows.slice(0, 12).map(r => `• ${r.name} (PID ${r.pid}, ${Math.round(r.memory_mb || 0)} MB)`).join('\n')
        + (rows.length > 12 ? `\n…等共 ${rows.length} 个` : '');
      const ok = await confirmModal('清理后台进程', '将结束以下后台进程：\n\n' + preview + '\n\n确认继续？', '确认结束', true);
      if (!ok) return;
      setBusy('cleanup', true);
      try {
        if (state.scanId == null) { toast('扫描结果已过期，请重新扫描。', 'warn'); return; }
        const res = await callApi('stop_processes', state.scanId, rows.map(r => r.pid));
        if (res?.scan_id !== undefined) state.scanId = res.scan_id;
        if (res?.ram) renderRamSnapshot(res.ram);
        if (Array.isArray(res?.processes)) {
          state.procs = res.processes;
          const alive = new Set(state.procs.map(r => r.pid));
          state.selectedPids = new Set([...state.selectedPids].filter(p => alive.has(p)));
          renderProcesses();
        }
        toast(res?.summary || '清理完成。', res?.ok === false ? 'err' : 'ok', 5000);
      } finally { setBusy('cleanup', false); }
    };
    $('btn-proc-rec').onclick = () => stopProcs(true);
    $('btn-proc-sel').onclick = () => stopProcs(false);

    // Settings Modal
    document.querySelectorAll('#lang-seg .seg-btn').forEach((b) => {
      b.onclick = async () => {
        const lang = b.dataset.lang || 'auto';
        const prev = state.prefs.language || 'auto';
        state.prefs.language = lang;
        applyLanguage(lang, state.sysLang);
        if (!(await savePrefs({ language: lang }))) {
          state.prefs.language = prev;
          applyLanguage(prev, state.sysLang);
          return;
        }
        toast(lang === 'auto'
          ? '界面语言已设为自动跟随系统。'
          : (window.VagusI18n?.getLang() === 'en' ? 'Language set to English.' : '界面语言已切换为简体中文。'));
      };
    });
    document.querySelectorAll('#theme-seg .seg-btn').forEach((b) => {
      b.onclick = async () => {
        const mode = b.dataset.theme;
        const prev = state.prefs.appearance;
        state.prefs.appearance = mode;
        applyTheme(mode);
        if (!(await savePrefs({ appearance: mode }))) {
          state.prefs.appearance = prev;
          applyTheme(prev || 'dark');
        }
      };
    });
    $('set-close-tray').onchange = async (e) => {
      const v = e.target.checked;
      state.prefs.close_to_tray = v;
      if (!(await savePrefs({ close_to_tray: v }))) {
        state.prefs.close_to_tray = !v;
        e.target.checked = !v;
      }
    };
    $('set-autostart').onchange = async (e) => {
      const want = e.target.checked;
      const errEl = $('autostart-err-note');
      e.target.disabled = true;
      try {
        const res = await callApi('set_autostart', want);
        if (!res?.ok) {
          e.target.checked = !want;
          if (errEl) { errEl.textContent = res?.error || '开机启动未完成'; errEl.classList.remove('hidden'); }
          toast(res?.error || '开机启动未完成', 'err');
        } else {
          state.autostart = Boolean(res.enabled);
          if (errEl) { errEl.textContent = ''; errEl.classList.add('hidden'); }
          toast(state.autostart ? '已启用开机自启（登录 15 秒后仅启动轻量托盘）。' : '已关闭开机自启。');
        }
      } finally { e.target.disabled = false; }
    };
    $('set-hud').onchange = async (e) => {
      const res = await callApi('toggle_hud', e.target.checked).catch(() => null);
      if (res) {
        state.hudVisible = Boolean(res.visible);
        if (res.prefs) Object.assign(state.hudPrefs, res.prefs);
        syncHudUi();
      }
    };
    document.querySelectorAll('#hud-style-seg .seg-btn').forEach((b) => {
      b.onclick = async () => {
        const style = b.dataset.hudStyle;
        state.hudPrefs.style = style;
        syncHudUi();
        const res = await callApi('set_hud_pref', 'style', style, true).catch(() => null);
        if (res?.prefs) { Object.assign(state.hudPrefs, res.prefs); syncHudUi(); }
      };
    });
    let hudAlphaTimer = null;
    $('hud-alpha-slider').oninput = (e) => {
      const pct = Math.max(40, Math.min(100, Math.round(Number(e.target.value) || 88)));
      state.hudPrefs.alpha = pct / 100;
      $('hud-alpha-val').textContent = pct + '%';
      setSliderPct(e.target);
      if (hudAlphaTimer) clearTimeout(hudAlphaTimer);
      hudAlphaTimer = setTimeout(() => {
        hudAlphaTimer = null;
        callApi('set_hud_pref', 'alpha', pct / 100, false).catch(() => {});
      }, 35);
    };
    $('hud-alpha-slider').onchange = async (e) => {
      if (hudAlphaTimer) { clearTimeout(hudAlphaTimer); hudAlphaTimer = null; }
      const pct = Math.max(40, Math.min(100, Math.round(Number(e.target.value) || 88)));
      state.hudPrefs.alpha = pct / 100;
      const res = await callApi('set_hud_pref', 'alpha', pct / 100, true).catch(() => null);
      if (res?.prefs) { Object.assign(state.hudPrefs, res.prefs); syncHudUi(); }
    };
    document.querySelectorAll('#poll-interval-seg .seg-btn').forEach((b) => {
      b.onclick = async () => {
        const iv = Number(b.dataset.interval) || 1;
        const prev = state.prefs.poll_interval_s;
        state.prefs.poll_interval_s = iv;
        if (!(await savePrefs({ poll_interval_s: iv }))) {
          state.prefs.poll_interval_s = prev;
          return;
        }
        document.querySelectorAll('#poll-interval-seg .seg-btn').forEach(x => x.classList.toggle('active', Number(x.dataset.interval) === iv));
        toast(`监控采样间隔已设为 ${iv}s。`);
      };
    });
    $('btn-export-probe').onclick = () => runExportProbe($('btn-export-probe'));
    $('btn-open-logs').onclick = () => callApi('open_logs').catch(() => {});
    $('btn-reset-stats').onclick = () => { callApi('reset_monitor').catch(() => {}); toast('功耗统计已重置。'); };
    $('btn-restore-nv-svc').onclick = runRestoreNvServices;
    $('btn-app-restart').onclick = () => callApi('restart_app').catch(() => {});
    $('btn-app-exit').onclick = () => callApi('exit_app').catch(() => {});

    // Initialize slider gradients
    document.querySelectorAll('.slider').forEach(setSliderPct);
  }

  // ---- Boot ----
  async function boot() {
    wireEvents();
    try {
      const init = await callApi('get_initial_state');
      if (init) {
        state.prefs = Object.assign(state.prefs, init.prefs || {});
        state.sysDark = init.sys_dark !== false;
        state.sysLang = init.sys_lang || state.sysLang;
        state.autostart = Boolean(init.autostart);
        state.hudVisible = Boolean(init.hud_visible);
        if (init.hud_prefs && typeof init.hud_prefs === 'object') Object.assign(state.hudPrefs, init.hud_prefs);
        if (init.power_scope) state.cpu.scope = state.cpu.live_scope = init.power_scope;
        applyTheme(state.prefs.appearance || 'dark');
        applyLanguage(state.prefs.language || 'auto', state.sysLang);
        $('set-close-tray').checked = state.prefs.close_to_tray !== false;
        $('set-auto-reassert').checked = state.prefs.auto_reassert_gpio === true;
        $('auto-reassert-toggle').checked = state.prefs.auto_reassert_gpio === true;
        $('set-autostart').checked = state.autostart;
        const iv = [0.5, 1, 2].includes(Number(state.prefs.poll_interval_s)) ? Number(state.prefs.poll_interval_s) : 1;
        document.querySelectorAll('#poll-interval-seg .seg-btn').forEach(x => x.classList.toggle('active', Number(x.dataset.interval) === iv));
        const asErr = $('autostart-err-note');
        if (asErr) {
          asErr.textContent = init.autostart_error || '';
          asErr.classList.toggle('hidden', !init.autostart_error);
        }
        const dp = init.display_pending;
        if (dp && dp.token) {
          state.displayToken = dp.token;
          startDisplayCountdown(dp.remaining_ms);
          if (dp.last_error || Number(dp.remaining_ms) <= 0) {
            state.displayExpired = true;
            $('display-countdown').textContent = dp.last_error || '恢复原刷新率未完成，请重试。';
            syncControls();
          }
        }
        syncHudUi();
        if (init.gpu_job_result) {
          showGpuResult(init.gpu_job_result);
          return;
        }
      }
    } catch (e) {
      applyTheme('dark');
      applyLanguage('auto', state.sysLang);
    }
    syncControls();
    loadOverview();
  }

  if (window.pywebview && window.pywebview.api) boot();
  else window.addEventListener('pywebviewready', boot, { once: true });
})();
