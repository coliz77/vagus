// Exercise the real UI against fixed data only. No native bridge or hardware.
(async () => {
  const $ = id => document.getElementById(id);
  const errors = [];
  const check = (ok, message) => { if (!ok) errors.push(message); };
  const settle = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };
  const change = async lang => {
    document.querySelector('#lang-seg [data-lang="' + lang + '"]').click();
    await settle();
  };
  const expectEnglish = () => {
    const checkText = (value, tag) => check(!/[\u4e00-\u9fff]/.test(value), tag + ' ' + value);
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
      const parent = node.parentElement;
      if (!parent.closest('script,style,[translate="no"]')) checkText(node.data, parent.id);
    }
    for (const el of document.querySelectorAll('[title],[aria-label],[placeholder],[data-tip]')) {
      if (el.closest('[translate="no"]')) continue;
      for (const attr of ['title', 'aria-label', 'placeholder', 'data-tip']) {
        checkText(el.getAttribute(attr) || '', attr);
      }
    }
  };

  try {
    const data = {
      get_initial_state: { prefs: {language: 'auto'}, sys_lang: 'en' },
      get_displays: { displays: [{device: 'A', kind: '内屏', name: 'OLED', rates: [60, 240]},
                                {device: 'B', kind: '外屏', name: 'Display B', rates: [60]}] },
      get_runtime_status: {gpu_modes: {title: '当前：标准 → 独显直连（待重启）'}},
      get_gpu_status: { phase: 'on', action: 'disable', runtime_allowed: true, gpio_state: {gpio9: 1, gpio40: 1},
        record: {facts: {internal_on_igpu: true}, reasons: {disable: ['独显占用读取失败，请重新检查。']}} },
      get_razer_services_status: { run_count: 3, disabled_count: 2, fan_owner_managed: true,
        services: [{name: 'Razer', label: 'Razer 游戏管理', state_label: '已停止', start_label: '手动'}] },
      get_cooling_snapshot: {
        blade: {features: {fans: {control_owner: {managed: true}},
          levels: {reason: '请先将原厂性能模式切换到“自定义”，再调整 CPU/GPU 档位。'}}},
        pad: {available: true, features: {fan: {available: true, auto_reason: '按 CPU/GPU 较高温度调速'}}}
      },
      get_cpu_snapshot: { record: {} },
      get_curve_snapshot: { record: { ready: true, reason: '可发送曲线请求；实际支持需以本机处理器返回码为准。' } },
      scan_processes: { scan_id: 1, processes: [{pid: 23, name: '测试.exe', category: '启动器/常驻', note: '推荐 · 无窗口'}] },
      gpu_prepare_off: {ok: true, action: 'disable', token: 'mock', items: [
        {kind: 'app', name: 'wechat.exe', host_pid: 13, can_force: true, reason: '无可见窗口，可能无法正常退出。关闭可能仅缩到托盘；强制结束会断开代理。如需强制退出，请先保存工作并勾选“允许强制结束”。'},
        {kind: 'gpu_child', name: 'chrome.exe', reason: '重启 GPU 子进程并迁到核显，不关闭应用。'}
      ]},
    };
    const saved = [];
    window.pywebview = {api: new Proxy({}, {get: (_, key) => async (args) => {
      if (key === 'save_prefs') saved.push(args.language);
      return data[key] || {ok: true};
    }})};
    window.dispatchEvent(new Event('pywebviewready'));
    await settle();
    check(document.documentElement.lang === 'en', 'Automatic English');
    check($('btn-settings-close').getAttribute('aria-label') === 'Close settings', 'Close button');
    check(window.VagusI18n.setLanguage('auto', 'fr-FR') === 'en', 'Other languages use English');
    check(window.VagusI18n.setLanguage('auto', 'zh-TW') === 'zh', 'Chinese system');
    check(window.VagusI18n.setLanguage('auto', 'en-US') === 'en', 'English system');
    $('monitor-detail').classList.remove('hidden');
    window.onTelemetry({health_percent: 97.5, cycle_count: 91, max_capacity_mwh: 93000,
      monitor: {cpu: {error: 'CPU 传感器：需要已签名 PawnIO 驱动。'}}});
    for (const page of ['cooling', 'cpu', 'cleanup', 'overview']) {
      document.querySelector('[data-page="' + page + '"]').click();
      await settle();
    }
    await $('btn-gpu-refresh').onclick();
    $('btn-co-read').click();
    $('btn-gpu-off').click();
    const help = document.querySelector('[data-tip]');
    help.dispatchEvent(new MouseEvent('mouseover', {bubbles: true}));
    await settle();
    check($('diag-mode').textContent.includes('Standard'), 'Runtime mode');
    check($('monitor-detail').textContent.includes('PawnIO'), 'Sensor details');
    check($('battery-health').textContent.includes('91 cycles'), 'Battery readings');
    check($('razer-suite-note').textContent.includes('3'), 'Service summary');
    check($('blade-fan-note').textContent.includes('Override'), 'Fan status');
    check($('co-status').textContent.includes('CPU'), 'Curve status');
    check($('confirm-content').textContent.includes('WeChat'), 'App name');
    check($('confirm-content').textContent.includes('proxy'), 'App-specific warning');
    check($('confirm-content').textContent.includes('Unsaved'), 'Keep data-loss warning');
    check(document.querySelector('td[translate="no"]')?.textContent === '测试.exe', 'Preserve app names');
    check($('tooltip').textContent === help.dataset.tip, 'Tooltip');
    expectEnglish();

    const samples = [
      ['已恢复 3 个雷蛇服务并核对原启动类型；已恢复 2 条注册表自启项。', '3'],
      ['已全部停止 · 禁用自启 4 项', '4'],
      ['上次请求 CO -15（记录）', '-15'],
      ['当前：标准', 'Standard'],
      ['NVIDIA 服务已恢复。 FrameView SDK 未安装（已跳过）。', 'FrameView'],
      ['独显操作未完成：未安装 InpOutx64 驱动。本次只停用 Windows 独显驱动，不保证降低功耗。', 'InpOutx64'],
      ['上限已是 90%。', '90%'],
      ['临时充满：最晚 18:00 恢复至 80%，期间不能改长期上限。', '18:00'],
      ['已发送全核 CO -10。', '-10'],
      ['将结束以下后台进程：\n\n• app.exe\n…等共 20 个\n\n确认继续？', 'app.exe'],
      ['标准整理完成：可用内存变化 300 MB · 整理了 2 个候选后台进程 · 当前可用 7.2 GB（51% 已用）', '7.2 GB'],
      ['插电 · 游戏 / 性能：Windows 电源模式 最佳性能；节能偏好 15；配置已读回核对。', '15'],
      ['风扇未应用：性能模式被覆盖；请先接管原厂控制，再重试。（草稿已保留，可重试）', 'Draft'],
      ['[清理占用进程] 仍有应用或新增进程占用独显，未暂停服务。 占用应用：微信、Steam 请使用“恢复独显”。', 'Steam'],
      ['已导出 report.json（主板 SO6100 · skipped · 37 ms）（已在资源管理器中定位文件，可直接附到 GitHub Issue）', 'report.json'],
    ];
    for (const [source, value] of samples) {
      window.onTrayEvent({type: 'toast', text: source});
      await settle();
      const text = $('toast-text').textContent;
      check(text.includes(value) && !/[\u4e00-\u9fff]/.test(text), text);
    }
    const changing = document.createElement('span');
    changing.textContent = changing.title = '静音';
    document.body.append(changing);
    await settle();
    check(changing.textContent === 'Quiet' && changing.title === 'Quiet', 'Added node');
    changing.firstChild.data = '72°C';
    changing.title = '';
    window.onTelemetry({health_percent: 98.1, cycle_count: 92});
    await settle();
    await change('zh');
    check($('battery-health').textContent === '健康度 98.1% · 循环 92', 'Restore latest Chinese');
    check($('tooltip').textContent === help.dataset.tip && /[\u4e00-\u9fff]/.test(help.dataset.tip), 'Chinese help');
    check($('confirm-content').textContent.includes('未保存的数据可能丢失'), 'Chinese warning');
    check($('btn-settings-close').getAttribute('aria-label') === '关闭设置', 'Chinese attribute');
    check(changing.textContent === '72°C' && changing.title === '', 'Keep newer values');
    await change('en');
    await change('auto');
    check(saved.join() === 'zh,en,auto', 'Persist language only');
    check($('battery-health').textContent.includes('92 cycles'), 'New readings');
    expectEnglish();
  } catch (err) { errors.push(String(err), err.stack); }
  document.body.textContent = JSON.stringify(errors);
})();
