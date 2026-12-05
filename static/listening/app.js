(() => {
  'use strict';

  // 切換密碼顯示與隱藏
  document.querySelectorAll('[data-password]').forEach(button => button.addEventListener('click', () => {
    const input = document.getElementById(button.dataset.password);
    if (!input) return;
    input.type = input.type === 'password' ? 'text' : 'password';
    button.textContent = input.type === 'password' ? '顯示' : '隱藏';
    button.setAttribute('aria-label', input.type === 'password' ? '顯示密碼' : '隱藏密碼');
  }));

  // 重要操作送出前再次確認
  document.querySelectorAll('form[data-confirm]').forEach(form => form.addEventListener('submit', event => {
    if (!window.confirm(form.dataset.confirm)) event.preventDefault();
  }));

  // 上傳表單防止重複送出，並在返回頁面時復原按鈕狀態
  document.querySelectorAll('form[data-upload-form]').forEach(form => {
    const button = form.querySelector('button[type=submit]');
    const initialLabel = button ? button.textContent : '';
    const isAiForm = Boolean(form.querySelector('input[name="mode"][value="analyze"]'));
    form.addEventListener('submit', () => {
      if (!button) return;
      button.disabled = true;
      button.setAttribute('aria-busy', 'true');
      button.textContent = isAiForm ? 'AI 正在分析中，請稍候…' : '正在檢查 Excel…';
    });
    window.addEventListener('pageshow', () => {
      if (!button) return;
      button.disabled = false;
      button.removeAttribute('aria-busy');
      button.textContent = initialLabel;
    });
  });

  // 上傳區塊拖放檔案（放開即自動檢查並跳轉至預覽頁）
  document.querySelectorAll('[data-dropzone]').forEach(zone => {
    const form = zone.closest('form');
    const input = zone.querySelector('input[type="file"]');
    const status = zone.querySelector('[data-drop-status]');
    if (!form || !input) return;

    const showStatus = (msg, isError) => {
      if (!status) return;
      status.textContent = msg;
      status.classList.toggle('is-error', Boolean(isError));
    };

    const prevent = event => {
      event.preventDefault();
      event.stopPropagation();
    };

    ['dragenter', 'dragover'].forEach(ev => zone.addEventListener(ev, event => {
      prevent(event);
      zone.classList.add('is-dragover');
      showStatus('放開滑鼠即可放入並自動檢查 Excel 檔案', false);
    }));

    ['dragleave', 'dragend'].forEach(ev => zone.addEventListener(ev, event => {
      prevent(event);
      if (!zone.contains(event.relatedTarget)) {
        zone.classList.remove('is-dragover');
        showStatus('', false);
      }
    }));

    zone.addEventListener('drop', event => {
      prevent(event);
      zone.classList.remove('is-dragover');
      const files = event.dataTransfer && event.dataTransfer.files;
      if (!files || !files.length) return;
      const file = files[0];
      if (!file.name.toLowerCase().endsWith('.xlsx')) {
        showStatus('僅接受 .xlsx 格式檔案，請重新拖放正確的 Excel 檔。', true);
        return;
      }
      const transfer = new DataTransfer();
      transfer.items.add(file);
      input.files = transfer.files;
      const sizeKb = Math.max(1, Math.round(file.size / 1024));
      showStatus(`已放入：${file.name}（${sizeKb} KB），正在自動檢查…`, false);
      if (typeof form.requestSubmit === 'function') {
        form.requestSubmit();
      } else {
        form.submit();
      }
    });

    input.addEventListener('change', () => {
      const file = input.files && input.files[0];
      if (!file) return;
      if (!file.name.toLowerCase().endsWith('.xlsx')) {
        showStatus('僅接受 .xlsx 格式檔案。', true);
        return;
      }
      const sizeKb = Math.max(1, Math.round(file.size / 1024));
      showStatus(`已選擇：${file.name}（${sizeKb} KB）`, false);
    });
  });

  // 標記 JS 已啟用，改由頂層浮動提示層呈現（避免被其他卡片層級遮擋）
  document.documentElement.classList.add('bm-js');

  // 頂層浮動提示氣泡：掛載於 document.body 最上層（z-index: 9999），確保桌機與手機皆不會被相鄰卡片或圖表遮擋
  const tipButtons = document.querySelectorAll('.bm-tip-btn');
  if (tipButtons.length) {
    const floatingTip = document.createElement('div');
    floatingTip.id = 'bm-floating-tip';
    floatingTip.className = 'bm-floating-tip';
    floatingTip.setAttribute('role', 'tooltip');
    floatingTip.hidden = true;
    document.body.appendChild(floatingTip);

    let activeBtn = null;
    let isPinned = false;

    const positionTip = btn => {
      if (!btn || floatingTip.hidden) return;
      const rect = btn.getBoundingClientRect();
      const vw = window.innerWidth;
      const vh = window.innerHeight;
      const pad = 12;
      const tipW = floatingTip.offsetWidth;
      const tipH = floatingTip.offsetHeight;
      let left = rect.left + rect.width / 2 - tipW / 2;
      left = Math.max(pad, Math.min(left, vw - tipW - pad));
      let top = rect.bottom + 10;
      if (top + tipH > vh - pad && rect.top - tipH - 10 >= pad) {
        top = rect.top - tipH - 10;
      } else {
        top = Math.max(pad, Math.min(top, vh - tipH - pad));
      }
      floatingTip.style.left = `${Math.round(left)}px`;
      floatingTip.style.top = `${Math.round(top)}px`;
    };

    const closeTip = () => {
      if (activeBtn) {
        activeBtn.setAttribute('aria-expanded', 'false');
        const oldWrap = activeBtn.closest('.bm-tip-wrap');
        if (oldWrap) oldWrap.classList.remove('is-open');
      }
      activeBtn = null;
      isPinned = false;
      floatingTip.hidden = true;
    };

    const openTip = (btn, pin) => {
      const wrap = btn.closest('.bm-tip-wrap');
      const source = wrap ? wrap.querySelector('.bm-tip-pop') : null;
      if (!source) return;
      if (activeBtn && activeBtn !== btn) {
        activeBtn.setAttribute('aria-expanded', 'false');
        const prevWrap = activeBtn.closest('.bm-tip-wrap');
        if (prevWrap) prevWrap.classList.remove('is-open');
      }
      activeBtn = btn;
      isPinned = Boolean(pin);
      floatingTip.textContent = source.textContent.trim();
      floatingTip.hidden = false;
      btn.setAttribute('aria-expanded', 'true');
      if (wrap) wrap.classList.add('is-open');
      positionTip(btn);
    };

    tipButtons.forEach(btn => {
      const wrap = btn.closest('.bm-tip-wrap');
      btn.addEventListener('click', event => {
        event.preventDefault();
        event.stopPropagation();
        if (activeBtn === btn && isPinned) {
          closeTip();
        } else {
          openTip(btn, true);
        }
      });
      if (wrap) {
        wrap.addEventListener('mouseenter', () => {
          if (!isPinned) openTip(btn, false);
        });
        wrap.addEventListener('mouseleave', () => {
          if (!isPinned && activeBtn === btn) closeTip();
        });
      }
      btn.addEventListener('focus', () => {
        if (!isPinned) openTip(btn, false);
      });
      btn.addEventListener('blur', () => {
        if (!isPinned && activeBtn === btn) closeTip();
      });
    });

    floatingTip.addEventListener('click', event => {
      event.stopPropagation();
    });
    document.addEventListener('click', () => {
      if (activeBtn) closeTip();
    });
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && activeBtn) closeTip();
    });
    window.addEventListener('resize', () => {
      if (activeBtn) positionTip(activeBtn);
    });
    window.addEventListener('scroll', () => {
      if (!activeBtn) return;
      const rect = activeBtn.getBoundingClientRect();
      if (rect.bottom < 0 || rect.top > window.innerHeight) {
        closeTip();
      } else {
        positionTip(activeBtn);
      }
    }, { passive: true });
  }

  // 信件範本編輯頁：點擊變數按鈕直接插入游標位置
  document.querySelectorAll('[data-insert-var]').forEach(btn => {
    btn.addEventListener('click', () => {
      const target = document.getElementById(btn.dataset.insertTarget);
      if (!target) return;
      const token = btn.dataset.insertVar || '';
      const start = typeof target.selectionStart === 'number' ? target.selectionStart : target.value.length;
      const end = typeof target.selectionEnd === 'number' ? target.selectionEnd : target.value.length;
      target.value = target.value.slice(0, start) + token + target.value.slice(end);
      target.focus();
      const caret = start + token.length;
      if (typeof target.setSelectionRange === 'function') {
        target.setSelectionRange(caret, caret);
      }
    });
  });

  // 前台聲量總覽：AI 輿情摘要「本週／本月／本季」分頁切換
  document.querySelectorAll('[data-ai-tabs-root]').forEach(root => {
    const tabs = Array.from(root.querySelectorAll('[data-ai-tab]'));
    const panels = Array.from(root.querySelectorAll('[data-ai-panel]'));
    tabs.forEach(tab => {
      tab.addEventListener('click', () => {
        const target = tab.dataset.aiTab;
        tabs.forEach(btn => {
          const isActive = btn.dataset.aiTab === target;
          btn.classList.toggle('active', isActive);
          btn.setAttribute('aria-selected', isActive ? 'true' : 'false');
        });
        panels.forEach(panel => {
          panel.hidden = panel.dataset.aiPanel !== target;
        });
      });
    });
  });

  // AI API 設定頁：供應商卡片切換、即時讀取模型清單、依「供應商+模型」自動記憶與帶出單價
  const aiForm = document.querySelector('[data-ai-settings-form]');
  const aiDataEl = document.getElementById('ai-settings-data');
  if (aiForm && aiDataEl) {
    const aiState = JSON.parse(aiDataEl.textContent);
    const modelsUrl = aiForm.dataset.modelsUrl;
    const modelSelect = document.getElementById('ai-model-select');
    const manualWrap = document.getElementById('ai-manual-model-wrap');
    const modelInput = document.getElementById('id_model_name');
    const baseUrlInput = document.getElementById('id_base_url');
    const priceInInput = document.getElementById('id_input_price_per_million');
    const priceOutInput = document.getElementById('id_output_price_per_million');
    const pricesJsonInput = document.getElementById('ai-prices-json');
    const modelStatus = document.getElementById('ai-model-status');
    const sectionTitle = document.getElementById('ai-model-section-title');
    const reloadBtn = document.getElementById('ai-reload-models');
    const MANUAL_VAL = '__manual__';
    const modelCache = {};
    let currentProvider = aiState.provider;

    const getProviderMeta = id => (aiState.providers || []).find(p => p.id === id);

    const stashCurrent = () => {
      const m = (modelInput.value || '').trim();
      aiState.models[currentProvider] = m;
      aiState.base_urls[currentProvider] = (baseUrlInput.value || '').trim();
      if (m && (priceInInput.value !== '' || priceOutInput.value !== '')) {
        aiState.prices[`${currentProvider}:${m}`] = {
          in: priceInInput.value === '' ? null : Number(priceInInput.value),
          out: priceOutInput.value === '' ? null : Number(priceOutInput.value),
        };
      }
      if (pricesJsonInput) pricesJsonInput.value = JSON.stringify(aiState.prices);
    };

    const applyModelPrice = (prov, model) => {
      const p = aiState.prices[`${prov}:${(model || '').trim()}`] || {};
      priceInInput.value = p.in != null ? p.in : '';
      priceOutInput.value = p.out != null ? p.out : '';
    };

    const renderModelOptions = () => {
      const prov = currentProvider;
      const current = (modelInput.value || '').trim();
      const list = modelCache[prov] || [];
      const names = current && !list.includes(current) ? [current, ...list] : [...list];
      modelSelect.replaceChildren();
      names.forEach(m => {
        const opt = document.createElement('option');
        opt.value = m;
        const priced = aiState.prices[`${prov}:${m}`];
        const hasPrice = priced && priced.in != null && priced.out != null;
        const missingMark = list.length && !list.includes(m) ? '（目前設定）' : '';
        opt.textContent = `${m}${hasPrice ? '' : '（未填價格）'}${missingMark}`;
        modelSelect.append(opt);
      });
      const manualOpt = document.createElement('option');
      manualOpt.value = MANUAL_VAL;
      manualOpt.textContent = '手動輸入模型名稱…';
      modelSelect.append(manualOpt);

      if (!current || !names.includes(current)) {
        modelSelect.value = MANUAL_VAL;
        manualWrap.classList.remove('hidden');
      } else {
        modelSelect.value = current;
        manualWrap.classList.add('hidden');
      }
    };

    const fetchModels = async prov => {
      const meta = getProviderMeta(prov);
      if (!meta || !meta.configured) {
        modelStatus.textContent = '此供應商尚未儲存金鑰，無法讀取模型清單；請先輸入金鑰並儲存，或直接選擇「手動輸入模型名稱…」。';
        renderModelOptions();
        return;
      }
      modelStatus.textContent = '正在向供應商讀取可用模型清單…';
      reloadBtn.disabled = true;
      try {
        const resp = await fetch(`${modelsUrl}?provider=${encodeURIComponent(prov)}`, { credentials: 'same-origin' });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.error || '讀取模型清單失敗。');
        modelCache[prov] = data.models || [];
        if (currentProvider === prov) {
          modelStatus.textContent = `已讀取 ${modelCache[prov].length} 個可用模型。`;
          renderModelOptions();
        }
      } catch (err) {
        if (currentProvider === prov) {
          modelStatus.textContent = `${err.message}；你仍可選「手動輸入模型名稱…」。`;
          renderModelOptions();
        }
      } finally {
        reloadBtn.disabled = false;
      }
    };

    const switchProvider = prov => {
      currentProvider = prov;
      document.querySelectorAll('[data-provider-card]').forEach(card => {
        card.classList.toggle('selected', card.dataset.providerCard === prov);
      });
      const meta = getProviderMeta(prov);
      sectionTitle.textContent = `模型、金鑰與價格（${meta ? meta.label : prov}）`;
      const savedModel = aiState.models[prov] || (meta ? meta.default_model : '');
      modelInput.value = savedModel;
      baseUrlInput.value = aiState.base_urls[prov] || '';
      applyModelPrice(prov, savedModel);
      renderModelOptions();
      if (!modelCache[prov]) {
        fetchModels(prov);
      } else {
        modelStatus.textContent = `已快取 ${modelCache[prov].length} 個可用模型。`;
      }
    };

    document.querySelectorAll('input[name="provider"]').forEach(radio => {
      radio.addEventListener('change', () => {
        if (!radio.checked) return;
        stashCurrent();
        switchProvider(radio.value);
      });
    });

    modelSelect.addEventListener('change', () => {
      if (modelSelect.value === MANUAL_VAL) {
        manualWrap.classList.remove('hidden');
        modelInput.focus();
        return;
      }
      stashCurrent();
      manualWrap.classList.add('hidden');
      modelInput.value = modelSelect.value;
      applyModelPrice(currentProvider, modelSelect.value);
    });

    modelInput.addEventListener('change', () => {
      applyModelPrice(currentProvider, modelInput.value);
    });

    reloadBtn.addEventListener('click', () => fetchModels(currentProvider));
    aiForm.addEventListener('submit', stashCurrent);
    switchProvider(currentProvider);
  }

  // 快速日期範圍按鈕（今日、近 30 天、近 90 天、今年度）
  document.querySelectorAll('[data-quick-range]').forEach(button => button.addEventListener('click', () => {
    const form = button.closest('form');
    if (!form) return;
    const startInput = form.querySelector('input[name="start"]');
    const endInput = form.querySelector('input[name="end"]');
    const periodSelect = form.querySelector('select[name="period"]');
    if (!startInput || !endInput) return;
    const fmt = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    const mode = button.dataset.quickRange;
    if (mode === 'today') {
      const today = fmt(new Date());
      startInput.value = today;
      endInput.value = today;
      if (periodSelect) periodSelect.value = 'day';
      form.submit();
      return;
    }
    const base = endInput.value ? new Date(endInput.value + 'T00:00:00') : new Date();
    const target = new Date(base.getTime());
    if (mode === 'ytd') {
      target.setMonth(0, 1);
    } else {
      const days = parseInt(mode, 10) || 30;
      target.setDate(target.getDate() - (days - 1));
    }
    startInput.value = fmt(target);
    endInput.value = fmt(base);
    form.submit();
  }));

  // 系統備份頁：點擊清單中的「選取還原」自動帶入下方還原選單並捲動至表單
  document.querySelectorAll('[data-pick-backup]').forEach(btn => {
    btn.addEventListener('click', () => {
      const select = document.getElementById('id_server_backup_filename');
      const panel = document.getElementById('server-restore-panel');
      if (select) {
        select.value = btn.dataset.pickBackup || '';
      }
      if (panel) {
        panel.scrollIntoView({ behavior: 'smooth', block: 'start' });
      }
    });
  });

  // 單篇細節頁：截圖點開大圖燈箱（純外連 JS，符合嚴格 CSP）
  const lightboxLinks = document.querySelectorAll('[data-lightbox-src]');
  if (lightboxLinks.length) {
    const overlay = document.createElement('div');
    overlay.className = 'bm-lightbox';
    overlay.hidden = true;
    overlay.setAttribute('role', 'dialog');
    overlay.setAttribute('aria-modal', 'true');
    overlay.setAttribute('aria-label', '文章截圖大圖預覽');
    const img = document.createElement('img');
    const bar = document.createElement('div');
    bar.className = 'bm-lightbox-bar';
    const caption = document.createElement('span');
    const openLink = document.createElement('a');
    openLink.className = 'bm-lightbox-close';
    openLink.target = '_blank';
    openLink.rel = 'noopener noreferrer';
    openLink.textContent = '在新分頁開啟原圖';
    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'bm-lightbox-close';
    closeBtn.textContent = '關閉';
    bar.append(caption, openLink, closeBtn);
    overlay.append(img, bar);
    document.body.appendChild(overlay);

    const closeBox = () => {
      overlay.hidden = true;
      img.removeAttribute('src');
    };
    closeBtn.addEventListener('click', closeBox);
    overlay.addEventListener('click', event => {
      if (event.target === overlay) closeBox();
    });
    document.addEventListener('keydown', event => {
      if (event.key === 'Escape' && !overlay.hidden) closeBox();
    });
    lightboxLinks.forEach(link => {
      link.addEventListener('click', event => {
        event.preventDefault();
        const src = link.dataset.lightboxSrc || link.href;
        img.src = src;
        img.alt = link.dataset.lightboxAlt || '文章截圖';
        caption.textContent = link.dataset.lightboxAlt || '文章截圖';
        openLink.href = src;
        overlay.hidden = false;
      });
    });
  }

  // 單篇編輯表單：支援 Ctrl+V 直接貼上剪貼簿截圖並檢核上限（最多 5 張）
  document.querySelectorAll('[data-screenshot-form]').forEach(form => {
    const input = form.querySelector('[data-screenshot-input]');
    const pasteZone = form.querySelector('[data-paste-zone]');
    const status = form.querySelector('[data-screenshot-status]');
    if (!input) return;
    const maxShots = parseInt(form.dataset.maxShots || '5', 10);
    const existingShots = parseInt(form.dataset.existingShots || '0', 10);
    let queuedFiles = [];

    const remainingSlots = () => {
      const removed = form.querySelectorAll('input[name="delete_screenshots"]:checked').length;
      return Math.max(0, maxShots - (existingShots - removed));
    };

    const syncFiles = (note, isError) => {
      const transfer = new DataTransfer();
      queuedFiles.forEach(f => transfer.items.add(f));
      input.files = transfer.files;
      if (!status) return;
      if (note) {
        status.textContent = note;
        status.classList.toggle('is-error', Boolean(isError));
        return;
      }
      if (queuedFiles.length) {
        const names = queuedFiles.map(f => f.name).join('、');
        status.textContent = `待上傳 ${queuedFiles.length} 張截圖：${names}`;
        status.classList.remove('is-error');
      } else {
        status.textContent = '';
        status.classList.remove('is-error');
      }
    };

    const appendFiles = fileList => {
      const allowed = ['image/png', 'image/jpeg', 'image/webp'];
      const slots = remainingSlots();
      let rejected = 0;
      Array.from(fileList || []).forEach(file => {
        if (!allowed.includes(file.type) && !/\.(png|jpe?g|webp)$/i.test(file.name || '')) {
          rejected += 1;
          return;
        }
        if (queuedFiles.length < slots) {
          queuedFiles.push(file);
        } else {
          rejected += 1;
        }
      });
      if (rejected > 0) {
        syncFiles(`已加入 ${queuedFiles.length} 張待上傳截圖；有 ${rejected} 個檔案因格式不符或超過上限（最多 ${maxShots} 張）已略過。`, true);
      } else {
        syncFiles('', false);
      }
    };

    input.addEventListener('change', () => {
      queuedFiles = [];
      appendFiles(input.files);
    });

    const handlePaste = event => {
      const items = event.clipboardData && event.clipboardData.items;
      if (!items) return;
      const pasted = [];
      for (let i = 0; i < items.length; i += 1) {
        if (items[i].type && items[i].type.startsWith('image/')) {
          const blob = items[i].getAsFile();
          if (blob) {
            const ext = blob.type === 'image/jpeg' ? 'jpg' : (blob.type === 'image/webp' ? 'webp' : 'png');
            const named = new File([blob], `pasted-${Date.now()}-${i + 1}.${ext}`, { type: blob.type || 'image/png' });
            pasted.push(named);
          }
        }
      }
      if (pasted.length) {
        event.preventDefault();
        appendFiles(pasted);
      }
    };

    if (pasteZone) {
      pasteZone.addEventListener('paste', handlePaste);
      pasteZone.addEventListener('focus', () => pasteZone.classList.add('is-active'));
      pasteZone.addEventListener('blur', () => pasteZone.classList.remove('is-active'));
    }
    form.addEventListener('paste', handlePaste);
  });

  // 互動式品牌聲量趨勢圖（純 SVG，零外部依賴且符合嚴格 CSP）
  const host = document.getElementById('trend-chart');
  const source = document.getElementById('trend-data');
  if (!host || !source) return;
  const data = JSON.parse(source.textContent);
  const ns = 'http://www.w3.org/2000/svg';

  function node(tag, attrs, text) {
    const el = document.createElementNS(ns, tag);
    Object.entries(attrs || {}).forEach(([key, value]) => el.setAttribute(key, String(value)));
    if (text !== undefined) el.textContent = text;
    return el;
  }

  function draw() {
    host.replaceChildren();
    const width = Math.max(220, host.clientWidth), height = 225;
    const left = 36, right = 18, top = 16, bottom = 30;
    const iw = width - left - right, ih = height - top - bottom;
    const maximum = Math.max(4, Math.ceil(Math.max(0, ...data.map(d => d.value)) / 4) * 4);
    const x = i => left + (data.length < 2 ? iw / 2 : i / (data.length - 1) * iw);
    const y = n => top + ih - n / maximum * ih;

    const svg = node('svg', {viewBox: `0 0 ${width} ${height}`, role: 'img', 'aria-label': '品牌討論聲量趨勢，依所選期間彙總，單位為篇'});
    const defs = node('defs');
    const grad = node('linearGradient', {id: 'bmTrendArea', x1: '0', y1: '0', x2: '0', y2: '1'});
    grad.append(node('stop', {offset: '0%', 'stop-color': '#c90b18', 'stop-opacity': '0.18'}));
    grad.append(node('stop', {offset: '100%', 'stop-color': '#c90b18', 'stop-opacity': '0.0'}));
    defs.append(grad);
    svg.append(defs);

    for (let i = 0; i <= 4; i++) {
      const value = maximum * i / 4;
      const yy = y(value);
      svg.append(node('line', {x1: left, x2: width - right, y1: yy, y2: yy, stroke: '#e8e2d8', 'stroke-width': 1, 'stroke-dasharray': i === 0 ? '' : '3 3'}));
      svg.append(node('text', {x: left - 8, y: yy + 4, 'text-anchor': 'end'}, value));
    }

    if (data.length) {
      const line = data.map((d, i) => `${i ? 'L' : 'M'}${x(i)},${y(d.value)}`).join(' ');
      const area = `${line} L${x(data.length - 1)},${top + ih} L${x(0)},${top + ih} Z`;
      svg.append(node('path', {d: area, fill: 'url(#bmTrendArea)'}));
      svg.append(node('path', {d: line, fill: 'none', stroke: '#c90b18', 'stroke-width': 2.6, 'stroke-linecap': 'round', 'stroke-linejoin': 'round'}));

      const guide = node('line', {x1: 0, x2: 0, y1: top, y2: top + ih, stroke: '#c90b18', 'stroke-opacity': 0.35, 'stroke-dasharray': '3 3', visibility: 'hidden'});
      const activeDot = node('circle', {r: 5, fill: '#c90b18', stroke: '#fffefb', 'stroke-width': 2.5, visibility: 'hidden'});
      const tipGroup = node('g', {class: 'bm-svg-tip', visibility: 'hidden'});
      const tipBox = node('rect', {x: 0, y: 0, width: 118, height: 42, rx: 6, fill: '#292724'});
      const tipDate = node('text', {x: 10, y: 16, class: 'bm-svg-tip-date'});
      const tipVal = node('text', {x: 10, y: 33, class: 'bm-svg-tip-val'});
      tipGroup.append(tipBox, tipDate, tipVal);
      svg.append(guide, activeDot);

      const step = Math.max(1, Math.ceil(data.length / Math.max(2, Math.floor(iw / 68))));
      const hitWidth = data.length > 1 ? Math.max(10, iw / (data.length - 1)) : iw;
      data.forEach((d, i) => {
        const cx = x(i), cy = y(d.value);
        const mark = node('circle', {cx, cy, r: data.length > 60 ? 2 : 3.5, fill: '#fffefb', stroke: '#c90b18', 'stroke-width': 2});
        mark.append(node('title', {}, `${d.date}：${d.value} 篇`));
        svg.append(mark);
        if (i === data.length - 1 || (i % step === 0 && x(data.length - 1) - cx > 48)) {
          svg.append(node('text', {x: cx, y: height - 6, 'text-anchor': 'middle'}, d.label));
        }
        const hit = node('rect', {x: Math.max(left, cx - hitWidth / 2), y: top, width: hitWidth, height: ih, fill: 'transparent', class: 'bm-chart-hit'});
        const showTip = () => {
          guide.setAttribute('x1', cx);
          guide.setAttribute('x2', cx);
          guide.setAttribute('visibility', 'visible');
          activeDot.setAttribute('cx', cx);
          activeDot.setAttribute('cy', cy);
          activeDot.setAttribute('visibility', 'visible');
          tipDate.textContent = d.date;
          tipVal.textContent = `${d.value} 篇討論`;
          const tx = Math.min(Math.max(left, cx - 59), width - right - 118);
          const ty = Math.max(4, cy - 52);
          tipGroup.setAttribute('transform', `translate(${tx},${ty})`);
          tipGroup.setAttribute('visibility', 'visible');
        };
        hit.addEventListener('mouseenter', showTip);
        hit.addEventListener('click', showTip);
        svg.append(hit);
      });
      svg.append(tipGroup);
      svg.addEventListener('mouseleave', () => {
        guide.setAttribute('visibility', 'hidden');
        activeDot.setAttribute('visibility', 'hidden');
        tipGroup.setAttribute('visibility', 'hidden');
      });
    }
    host.append(svg);
  }

  draw();
  new ResizeObserver(draw).observe(host);

  // 讓鍵盤與觸控裝置使用者不需滑鼠懸停也能查看每期精確數值。
  const details = document.createElement('details');
  details.className = 'chart-table';
  const summary = document.createElement('summary');
  summary.textContent = '查看逐期數值';
  details.append(summary);
  const table = document.createElement('table');
  const header = document.createElement('tr');
  ['期間起日', '聲量（篇）'].forEach(text => {
    const cell = document.createElement('th');
    cell.textContent = text;
    header.append(cell);
  });
  const thead = document.createElement('thead');
  thead.append(header);
  table.append(thead);
  const tbody = document.createElement('tbody');
  data.forEach(d => {
    const row = document.createElement('tr');
    [d.date, d.value].forEach(v => {
      const cell = document.createElement('td');
      cell.textContent = String(v);
      row.append(cell);
    });
    tbody.append(row);
  });
  table.append(tbody);
  details.append(table);
  host.after(details);
})();
