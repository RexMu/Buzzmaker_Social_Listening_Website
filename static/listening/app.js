(() => {
  'use strict';
  document.querySelectorAll('[data-password]').forEach(button => button.addEventListener('click', () => {
    const input = document.getElementById(button.dataset.password);
    input.type = input.type === 'password' ? 'text' : 'password';
    button.textContent = input.type === 'password' ? '顯示' : '隱藏';
    button.setAttribute('aria-label', input.type === 'password' ? '顯示密碼' : '隱藏密碼');
  }));
  document.querySelectorAll('form[data-confirm]').forEach(form => form.addEventListener('submit', event => {
    if (!window.confirm(form.dataset.confirm)) event.preventDefault();
  }));
  document.querySelectorAll('form[data-upload-form]').forEach(form => {
    const button = form.querySelector('button[type=submit]');
    const initialLabel = button ? button.textContent : '';
    form.addEventListener('submit', () => {
      if (!button) return;
      button.disabled = true;
      button.setAttribute('aria-busy', 'true');
      button.textContent = '正在檢查 Excel…';
    });
    window.addEventListener('pageshow', () => {
      if (!button) return;
      button.disabled = false;
      button.removeAttribute('aria-busy');
      button.textContent = initialLabel;
    });
  });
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
    const width = Math.max(190, host.clientWidth), height = 205;
    const left = 34, right = 20, top = 12, bottom = 30;
    const iw = width - left - right, ih = height - top - bottom;
    const maximum = Math.max(4, Math.ceil(Math.max(0, ...data.map(d => d.value)) / 4) * 4);
    const x = i => left + (data.length < 2 ? iw / 2 : i / (data.length - 1) * iw);
    const y = n => top + ih - n / maximum * ih;
    const svg = node('svg', {viewBox: `0 0 ${width} ${height}`, role: 'img', 'aria-label': '品牌討論聲量趨勢，依所選期間彙總，單位為篇'});
    for (let i = 0; i <= 4; i++) {
      const value = maximum * i / 4;
      svg.append(node('line', {x1: left, x2: width - right, y1: y(value), y2: y(value), stroke: '#ddd8d0', 'stroke-width': 1}));
      svg.append(node('text', {x: left - 7, y: y(value) + 4, 'text-anchor': 'end'}, value));
    }
    if (data.length) {
      const line = data.map((d, i) => `${i ? 'L' : 'M'}${x(i)},${y(d.value)}`).join(' ');
      const area = `${line} L${x(data.length - 1)},${top + ih} L${x(0)},${top + ih} Z`;
      svg.append(node('path', {d: area, fill: '#c90b18', 'fill-opacity': .06}));
      svg.append(node('path', {d: line, fill: 'none', stroke: '#c90b18', 'stroke-width': 2.5, 'stroke-linejoin': 'round'}));
      const step = Math.max(1, Math.ceil(data.length / Math.max(2, Math.floor(iw / 65))));
      data.forEach((d, i) => {
        const mark = node('circle', {cx: x(i), cy: y(d.value), r: data.length > 60 ? 2 : 3.5, fill: '#c90b18'});
        mark.append(node('title', {}, `${d.date}：${d.value} 篇`));
        svg.append(mark);
        if (i === data.length - 1 || (i % step === 0 && x(data.length - 1) - x(i) > 48)) {
          svg.append(node('text', {x: x(i), y: height - 6, 'text-anchor': 'middle'}, d.label));
        }
      });
    }
    host.append(svg);
  }
  draw();
  new ResizeObserver(draw).observe(host);
  // Exact values remain available to keyboard and touch users without hovering.
  const details = document.createElement('details');
  details.className = 'chart-table';
  const summary = document.createElement('summary'); summary.textContent = '查看逐期數值'; details.append(summary);
  const table = document.createElement('table');
  const header = document.createElement('tr');
  ['期間起日', '聲量（篇）'].forEach(text => { const cell = document.createElement('th'); cell.textContent = text; header.append(cell); });
  const thead = document.createElement('thead'); thead.append(header); table.append(thead);
  const tbody = document.createElement('tbody');
  data.forEach(d => {const row = document.createElement('tr');[d.date, d.value].forEach(v => {const cell = document.createElement('td');cell.textContent = String(v);row.append(cell);});tbody.append(row);});
  table.append(tbody); details.append(table); host.after(details);
})();
