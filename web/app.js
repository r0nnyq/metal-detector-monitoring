'use strict';
const view = document.getElementById('view');
const STATUS = {critical: 'Критично', offline: 'Нет связи', warning: 'Внимание', ok: 'Норма', no_data: 'Нет данных'};
const ORDER = Object.keys(STATUS);
const REFRESH_MS = 5000;
let params = [], byKey = {}, filter = null, incidentFilter = true, hours = 168;
let charts = {}, timer = null, visit = 0, me = null;
const RANK = {operator: 1, engineer: 2, admin: 3};
const can = role => me && RANK[me.role] >= RANK[role];
const VERDICT = {confirmed: 'Подтвердилось', false_alarm: 'Ложная тревога'};
const SENS = {low: 'пониженная', normal: 'обычная', high: 'повышенная'};

// --- вспомогательное ---------------------------------------------------
// Текст всегда попадает на страницу через textContent, а не как HTML.
function el(tag, props = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null) continue;
    if (k === 'class') e.className = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v);
  }
  e.append(...kids.flat().filter(k => k != null));
  return e;
}
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const fmt = (v, d) => v == null ? '—' : v.toLocaleString('ru-RU', {minimumFractionDigits: d, maximumFractionDigits: d});
const when = ts => ts ? new Date(ts * 1000).toLocaleString('ru-RU', {day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit'}) : '—';
function span(sec) {
  const h = Math.max(sec, 0) / 3600;
  if (h < 1) return `${Math.round(h * 60)} мин`;
  return h < 48 ? `${Math.round(h)} ч` : `${Math.round(h / 24)} дн.`;
}
function icon(status) {
  const paths = {
    ok: ['--good', 'M4 8.5l3 3 5.5-6.5'], warning: ['--warning', 'M8 4v5M8 11.6v.2'],
    critical: ['--critical', 'M5 5l6 6M11 5l-6 6'], offline: ['--off', 'M4.5 8h7'], no_data: ['--off', 'M8 8v.1']};
  const [color, d] = paths[status];
  const ns = 'http://www.w3.org/2000/svg', s = document.createElementNS(ns, 'svg');
  s.setAttribute('width', 18); s.setAttribute('height', 18); s.setAttribute('viewBox', '0 0 16 16'); s.setAttribute('aria-hidden', 'true');
  const shape = document.createElementNS(ns, status === 'warning' ? 'path' : 'circle');
  if (status === 'warning') shape.setAttribute('d', 'M8 .8 15.6 14.6H.4z');
  else { shape.setAttribute('cx', 8); shape.setAttribute('cy', 8); shape.setAttribute('r', 7.5); }
  shape.style.fill = `var(${color})`;
  const mark = document.createElementNS(ns, 'path');
  mark.setAttribute('d', status === 'warning' ? 'M8 5.6v4M8 12v.2' : d);
  mark.style.cssText = `fill:none;stroke:${status === 'warning' ? '#191d20' : '#fff'};stroke-width:1.8;stroke-linecap:round;stroke-linejoin:round`;
  s.append(shape, mark);
  return s;
}
const badge = (status, text) => el('span', {class: 'st'}, icon(status), text ?? STATUS[status]);
const levelStatus = l => l === 2 ? 'critical' : 'warning';

async function request(path, options = {}) {
  const r = await fetch('api/v1/' + path, options);
  if (r.status === 401 && path !== 'login') { await login(); return request(path, options); }
  if (!r.ok) {
    const detail = (await r.json().catch(() => ({}))).detail;
    throw new Error(typeof detail === 'string' ? detail : detail ? 'Проверьте заполненные поля' : `Ошибка сервера ${r.status}`);
  }
  return r;
}
const get = async path => (await request(path)).json();
const send = async (method, path, body) => (await request(path, {method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body ?? {})})).json();
let loginWait = null;
function login() {
  return loginWait ??= new Promise(done => {
    dropCharts(); view.replaceChildren(); me = null; showUser();
    openDialog('Вход', [field('Имя', el('input', {name: 'login', autocomplete: 'username', required: ''})),
      field('Пароль', el('input', {name: 'password', type: 'password', autocomplete: 'current-password', required: ''}))],
    'Войти', async f => { await send('POST', 'login', {login: f.login.value, password: f.password.value}); await loadMe(); loginWait = null; done(); }, false);
  });
}
async function loadMe() { me = await get('me'); showUser(); }
function showUser() {
  document.getElementById('nav-settings').hidden = !can('admin');
  const box = document.getElementById('who');
  if (!me) return box.replaceChildren();
  if (me.demo) {
    const select = el('select', {'aria-label': 'Роль в демонстрации', onchange: async e => {
      document.cookie = `demo_role=${e.target.value};path=/;SameSite=Strict`;
      await loadMe();
      if (location.hash.startsWith('#/settings') && !can('admin')) location.hash = '#/'; else refresh();
    }}, Object.entries(me.roles).map(([k, v]) => el('option', {value: k, selected: k === me.role ? '' : null}, v)));
    box.replaceChildren(el('label', {}, 'Роль: ', select));
  } else {
    box.replaceChildren(el('span', {}, `${me.name}, ${me.role_name.toLowerCase()}`),
      el('button', {class: 'btn', onclick: async () => { await send('POST', 'logout'); location.hash = '#/'; refresh(); }}, 'Выйти'));
  }
}

// --- окна и формы ------------------------------------------------------
const field = (label, input, hint) => el('label', {class: 'field'}, el('span', {}, label), input, hint ? el('small', {class: 'muted'}, hint) : null);
const check = (name, label, checked) => el('label', {class: 'check'}, el('input', {type: 'checkbox', name, checked: checked ? '' : null}), el('span', {}, label));
const options = (map, value) => Object.entries(map).map(([k, v]) => el('option', {value: k, selected: k === String(value) ? '' : null}, v));
function openDialog(title, body, action, submit, closable = true) {
  const d = document.getElementById('dialog'), error = el('p', {class: 'form-error', role: 'alert'});
  const ok = el('button', {class: 'btn main'}, action);
  d.replaceChildren(el('form', {onsubmit: async e => {
    e.preventDefault(); ok.disabled = true; error.textContent = '';
    try { await submit(e.target.elements); d.close(); if (closable) refresh(); }
    catch (err) { error.textContent = err instanceof TypeError ? 'Нет связи с сервером' : err.message; }
    ok.disabled = false;
  }}, el('h2', {id: 'dialog-title'}, title), body, error,
  el('div', {class: 'btns'}, ok, closable ? el('button', {class: 'btn', type: 'button', onclick: () => d.close()}, 'Отмена') : null)));
  d.oncancel = closable ? null : e => e.preventDefault();
  if (!d.open) d.showModal();
}
function repairDialog(d) {
  openDialog(`Ремонт ${d.id}`, [field('Что сделано', el('input', {name: 'note', maxlength: 400, placeholder: 'Например, заменён вентилятор'})),
    check('relearn', 'Показания после ремонта могли измениться'),
    el('p', {class: 'muted'}, 'Отметьте, если заменён узел или проведена калибровка. Система за 2 дня изучит новую норму, а до этого будет проверять только допустимые пределы.')],
  'Отметить ремонт', f => send('POST', `devices/${d.id}/maintenance`, {note: f.note.value, relearn: f.relearn.checked}));
}
function breakDialog(d) {
  openDialog(`Сломать ${d.id}`, [field('Неисправность', el('select', {name: 'code'}, me.faults.map(f => el('option', {value: f.code}, f.title)))),
    el('p', {class: 'muted'}, 'Неисправность начнёт развиваться со следующего измерения. Система о ней не предупреждена и должна найти её сама.')],
  'Сломать', f => send('POST', `devices/${d.id}/break`, {code: f.code.value}));
}
function verdictDialog(inc) {
  const causes = Object.fromEntries([...me.faults.map(f => [f.code, f.title]), ['OTHER', 'Другая причина']]);
  const cause = field('Что оказалось на самом деле', el('select', {name: 'cause'}, options(causes, inc.cause.code in causes ? inc.cause.code : 'OTHER')));
  const kind = v => el('label', {class: 'check'}, el('input', {type: 'radio', name: 'verdict', value: v, required: '',
    onchange: () => { cause.hidden = v !== 'confirmed'; }}), el('span', {}, VERDICT[v]));
  cause.hidden = true;
  openDialog('Результат проверки', [el('p', {class: 'muted'}, `${inc.device_id}: ${inc.title}`), kind('confirmed'), kind('false_alarm'), cause,
    field('Комментарий', el('input', {name: 'note', maxlength: 400}))],
  'Сохранить', f => send('POST', `incidents/${inc.id}/verdict`, {verdict: f.verdict.value, note: f.note.value,
    cause: f.verdict.value === 'confirmed' ? f.cause.value : null}));
}
function showError(e) {
  const box = document.getElementById('error');
  box.hidden = !e;
  if (e) box.textContent = e instanceof TypeError ? 'Нет связи с сервером. Повторяю попытку…' : e.message;
}
const zone = () => `utc_offset=${-new Date().getTimezoneOffset()}`;
async function openReport(path, filename) {
  const tab = filename ? null : window.open('', '_blank');
  try {
    const url = URL.createObjectURL(await (await request(path)).blob());
    if (tab) tab.location = url;
    else el('a', {href: url, download: filename}).click();
  } catch (e) { tab?.close(); showError(e); }
}

// --- список устройств --------------------------------------------------
async function fleet() {
  const {now, devices} = await get('devices');
  return () => {
    setClock(now);
    const count = s => devices.filter(d => d.status === s).length;
    const chip = (key, label, n) => el('button', {class: 'chip', 'aria-pressed': String(filter === key), onclick: () => { filter = key; refresh(); }},
      key ? icon(key) : null, label, el('b', {}, String(n)));
    const rows = devices.filter(d => !filter || d.status === filter)
      .sort((a, b) => ORDER.indexOf(a.status) - ORDER.indexOf(b.status) || (a.health ?? 0) - (b.health ?? 0) || a.id.localeCompare(b.id));
    view.replaceChildren(
      el('div', {class: 'head'}, el('h1', {}, 'Устройства'),
        el('div', {class: 'btns'}, el('button', {class: 'btn', onclick: () => openReport('report?' + zone())}, 'Сводный отчёт'))),
      el('div', {class: 'counts', role: 'group', 'aria-label': 'Фильтр по состоянию'}, chip(null, 'Все', devices.length),
        ORDER.filter(s => s !== 'no_data' || count(s)).map(s => chip(s, STATUS[s], count(s)))),
      el('div', {class: 'panel scroll'}, rows.length ? el('table', {},
        el('thead', {}, el('tr', {}, ['Устройство', 'Состояние', 'Индекс состояния', 'Вывод системы', 'Последние данные'].map(t => el('th', {}, t)))),
        el('tbody', {}, rows.map(d => el('tr', {class: 'link', onclick: () => { location.hash = `#/device/${d.id}`; }},
          el('td', {}, el('a', {class: 'dev', href: `#/device/${d.id}`}, d.id), el('span', {class: 'sub'}, [d.name, d.location].filter(Boolean).join(', '))),
          el('td', {}, badge(d.status)),
          el('td', {}, d.health == null ? '—' : el('div', {class: 'health'}, el('span', {}, String(d.health)), bar(d.health))),
          el('td', {}, d.summary),
          el('td', {class: 'num muted'}, d.last_ts ? (now - d.last_ts < 600 ? 'сейчас' : `${span(now - d.last_ts)} назад`) : '—')))))
        : el('div', {class: 'empty'}, devices.length ? 'Нет устройств в этом состоянии.' : 'Устройств пока нет. Зарегистрируйте их через API: POST /api/v1/devices.')));
  };
}
function bar(value) {
  const i = el('i'); i.style.width = `${value}%`;
  return el('div', {class: 'bar'}, i);
}

// --- отклонения --------------------------------------------------------
async function incidentsPage() {
  const [list, {now}] = await Promise.all([get('incidents' + (incidentFilter ? '?active=true' : '')), get('devices')]);
  return () => {
    setClock(now);
    const chip = (v, label) => el('button', {class: 'chip', 'aria-pressed': String(incidentFilter === v), onclick: () => { incidentFilter = v; refresh(); }}, label);
    view.replaceChildren(
      el('div', {class: 'head'}, el('h1', {}, 'Отклонения'),
        el('div', {class: 'btns'}, el('button', {class: 'btn', onclick: () => openReport('report?format=csv&' + zone(), 'otkloneniya.csv')}, 'Скачать CSV'))),
      el('div', {class: 'counts', role: 'group', 'aria-label': 'Фильтр'}, chip(true, 'Открытые'), chip(false, 'Все')),
      el('div', {class: 'panel scroll'}, list.length ? el('table', {},
        el('thead', {}, el('tr', {}, ['Отклонение', 'Уровень', 'Обнаружено', 'Длительность', 'Обработка'].map(t => el('th', {}, t)))),
        el('tbody', {}, list.map(i => el('tr', {},
          el('td', {}, el('a', {class: 'dev', href: `#/device/${i.device_id}`}, i.device_id), el('span', {class: 'sub'}, i.title)),
          el('td', {}, i.verdict === 'false_alarm' ? badge('no_data', 'Снято') : badge(levelStatus(i.level))),
          el('td', {class: 'num'}, when(i.detected_at)),
          el('td', {class: 'num'}, span((i.active ? now : i.last_seen) - i.started_at)),
          el('td', {}, el('div', {class: 'btns'}, i.verdict ? VERDICT[i.verdict] : !i.active ? 'Завершено' : i.acknowledged ? `В работе: ${i.ack_by ?? ''}`
            : el('button', {class: 'btn', onclick: async e => {
              e.target.disabled = true;
              try { await send('POST', `incidents/${i.id}/ack`); refresh(); } catch (err) { e.target.disabled = false; showError(err); }
            }}, 'Взять в работу'),
          can('engineer') ? el('button', {class: 'btn', onclick: () => verdictDialog(i)}, i.verdict ? 'Изменить' : 'Результат проверки') : null))))))
        : el('div', {class: 'empty'}, incidentFilter ? 'Открытых отклонений нет.' : 'Отклонений ещё не было.')));
  };
}

// --- устройство --------------------------------------------------------
async function devicePage(id) {
  const [d, t] = await Promise.all([get(`devices/${id}`), get(`devices/${id}/telemetry?hours=${hours}`)]);
  return () => {
    setClock(d.now);
    let page = view.querySelector('[data-device]');
    if (page?.dataset.device !== id) {
      dropCharts();
      page = el('div', {'data-device': id}, el('div', {'data-part': 'head'}), chartArea(id), el('div', {'data-part': 'foot'}));
      view.replaceChildren(page);
    }
    page.querySelector('[data-part=head]').replaceChildren(...deviceHead(d));
    const foot = page.querySelector('[data-part=foot]');
    if (document.activeElement?.tagName !== 'SELECT' || !foot.contains(document.activeElement)) foot.replaceChildren(...deviceFoot(d));
    page.querySelectorAll('.seg button').forEach(b => b.setAttribute('aria-pressed', String(+b.dataset.hours === hours)));
    drawCharts(d, t);
  };
}
function deviceHead(d) {
  const inc = d.incidents.find(i => i.active);
  return [
    el('a', {class: 'back', href: '#/'}, '← Все устройства'),
    el('div', {class: 'head'},
      el('div', {}, el('h1', {}, `${d.id} · ${d.name}`),
        el('div', {class: 'facts'}, badge(d.status), el('span', {class: 'num'}, `Индекс состояния ${d.health ?? '—'} из 100`),
          el('span', {class: 'muted'}, [d.location, d.model, d.firmware && `ПО ${d.firmware}`].filter(Boolean).join(' · ')))),
      el('div', {class: 'btns'},
        can('engineer') && d.can_break ? el('button', {class: 'btn', onclick: () => breakDialog(d)}, 'Сломать прибор') : null,
        can('engineer') ? el('button', {class: 'btn', onclick: () => repairDialog(d)}, 'Отметить ремонт') : null,
        el('button', {class: 'btn', onclick: () => openReport(`devices/${d.id}/report?${zone()}`)}, 'Отчёт об отклонениях'))),
    d.norm_doubts.length ? el('div', {class: 'panel doubt', role: 'note'}, el('b', {}, 'Норма этого прибора вызывает сомнения'),
      el('ul', {}, d.norm_doubts.map(t => el('li', {}, t))),
      el('p', {}, 'Возможно, прибор был неисправен, когда система изучала его норму. Проверьте его, затем нажмите «Отметить ремонт» и выберите изучение нормы заново.')) : null,
    inc ? diagnosis(d, inc) : el('div', {class: 'panel empty', style: 'margin-top:20px'},
      !d.values.length ? `${d.summary}.` : d.learning_until ? `Система изучает норму этого устройства, осталось примерно ${span(d.learning_until - d.now)}. До этого проверяются только допустимые пределы.`
        : !d.learned ? 'Норма устройства ещё не изучена. Проверяются только допустимые пределы.' : d.norm_doubts.length ? 'Отклонений от изученной нормы нет.' : 'Отклонений нет, параметры в пределах нормы этого устройства.'),
  ].filter(Boolean);
}
function diagnosis(d, inc) {
  const c = inc.cause;
  const by = {ml: 'Модель аномалий', statistics: 'Отклонение от нормы устройства', threshold: 'Выход за допустимый предел'};
  const first = Object.keys(by).map(m => inc.findings.filter(f => f.method === m).sort((a, b) => a.detected_at - b.detected_at)[0]).filter(Boolean)
    .sort((a, b) => a.detected_at - b.detected_at);
  return el('section', {class: 'panel diag', 'aria-label': 'Диагноз'},
    el('div', {}, el('p', {class: 'muted'}, 'Вероятная причина'), el('h2', {}, c.title), el('p', {}, c.impact),
      el('h3', {}, 'Что сделать'), el('p', {}, c.recommendation),
      inc.alternatives.length ? [el('h3', {}, 'Также возможно'), el('p', {}, inc.alternatives.map(a => a.title).join('; '))] : null,
      inc.verdict ? [el('h3', {}, 'Результат проверки'), el('p', {}, [VERDICT[inc.verdict], inc.verdict_note].filter(Boolean).join('. '))] : null,
      can('engineer') ? el('button', {class: 'btn', style: 'margin-top:16px', onclick: () => verdictDialog(inc)}, inc.verdict ? 'Изменить результат' : 'Результат проверки') : null),
    el('div', {}, el('h3', {}, 'Признаки'),
      el('ul', {}, inc.changes.slice(0, 5).map(ch => el('li', {}, el('span', {}, ch.name),
        el('span', {}, `${ch.z > 0 ? 'рост' : 'снижение'} до ${fmt(ch.peak, byKey[ch.param].digits)} ${ch.unit}`)))),
      el('h3', {}, 'Как обнаружено'),
      el('ol', {}, first.map(f => el('li', {}, el('span', {}, by[f.method]), el('span', {}, when(f.detected_at))))),
      d.forecast.length ? [el('h3', {}, 'Прогноз при текущем тренде'), el('ul', {}, d.forecast.map(f => el('li', {}, el('span', {}, byKey[f.param].name),
        el('span', {}, `${fmt(f.limit, byKey[f.param].digits)} ${byKey[f.param].unit} через ${span(f.eta_hours * 3600)}`))))] : null));
}
function chartArea() {
  const seg = [[24, '1 день'], [72, '3 дня'], [168, '7 дней'], [720, '30 дней']].map(([h, label]) =>
    el('button', {'data-hours': h, onclick: () => { hours = h; view.querySelector('.charts').classList.add('busy'); refresh(); }}, label));
  return el('section', {}, el('div', {class: 'ranges'}, el('h2', {}, 'Параметры'), el('div', {class: 'seg', role: 'group', 'aria-label': 'Период'}, seg)),
    el('div', {class: 'charts'}));
}
function limitText(p) {
  const [lo, hi] = p.warn, f = v => fmt(v, p.digits);
  return 'Допустимо ' + (lo != null && hi != null ? `${f(lo)} – ${f(hi)}` : hi != null ? `не более ${f(hi)}` : `не менее ${f(lo)}`) + ` ${p.unit}`;
}
function deviceFoot(d) {
  const row = v => { const p = byKey[v.param]; return el('tr', {}, el('td', {}, p.name), el('td', {class: 'num'}, `${fmt(v.value, p.digits)} ${p.unit}`),
    el('td', {class: 'num muted'}, limitText(p).replace('Допустимо ', '')), el('td', {}, v.level ? badge(levelStatus(v.level)) : badge('ok', 'В пределах'))); };
  const level = {info: null, warning: 'warning', error: 'critical'};
  const sens = el('select', {'aria-label': 'Чувствительность', onchange: async e => {
    try { await send('PUT', `devices/${d.id}/sensitivity`, {value: e.target.value}); refresh(); } catch (err) { showError(err); }
  }}, options(SENS, d.sensitivity));
  return [
    el('p', {class: 'sens'}, 'Чувствительность к отклонениям: ', can('engineer') ? sens : SENS[d.sensitivity]),
    el('h2', {}, 'Текущие значения'),
    el('div', {class: 'panel scroll'}, el('table', {class: 'ev'}, el('thead', {}, el('tr', {}, ['Параметр', 'Значение', 'Допустимо', 'Предел'].map(t => el('th', {}, t)))),
      el('tbody', {}, d.values.map(row)))),
    el('h2', {}, 'События'),
    el('div', {class: 'panel scroll'}, d.events.length ? el('table', {class: 'ev log'}, el('tbody', {}, d.events.slice(0, 12).map(e =>
      el('tr', {}, el('td', {class: 'num muted', style: 'width:150px;white-space:nowrap'}, when(e.ts)), el('td', {}, level[e.level] ? badge(level[e.level], e.message) : e.message)))))
      : el('div', {class: 'empty'}, 'Событий нет.')),
  ];
}

// --- точность ----------------------------------------------------------
async function qualityPage() {
  const q = await get('quality');
  return () => {
    const tile = (label, value) => el('div', {class: 'panel tile'}, el('b', {}, value), el('span', {class: 'muted'}, label));
    const row = r => el('tr', {}, el('td', {}, r.title), [r.reviewed, r.confirmed, r.false_alarms, r.cause_correct].map(n => el('td', {class: 'num'}, String(n))));
    view.replaceChildren(el('h1', {}, 'Точность'),
      el('p', {class: 'muted lead'}, 'Считается только по отклонениям, которые проверил инженер. Чем больше проверок, тем надёжнее цифры.'),
      el('div', {class: 'tiles'}, tile('проверено отклонений', `${q.reviewed} из ${q.total}`), tile('подтвердилось', q.reviewed ? `${q.confirmed} из ${q.reviewed}` : '—'),
        tile('причина названа верно', q.confirmed ? `${q.cause_correct} из ${q.confirmed}` : '—')),
      q.reviewed ? el('div', {class: 'panel scroll'}, el('table', {},
        el('thead', {}, el('tr', {}, ['Причина по версии системы', 'Проверено', 'Подтвердилось', 'Ложных тревог', 'Причина верна'].map(t => el('th', {}, t)))),
        el('tbody', {}, q.by_cause.map(row)))) : el('div', {class: 'panel empty'}, 'Проверок пока нет. Откройте «Отклонения» и нажмите «Результат проверки».'),
      ...(q.noisy_devices.length ? [el('h2', {}, 'Приборы с повторными ложными тревогами'), el('p', {class: 'muted lead'}, 'Понизьте чувствительность на странице прибора или отметьте ремонт с изучением новой нормы.'),
        el('div', {class: 'panel scroll'}, el('table', {}, el('tbody', {}, q.noisy_devices.map(d => el('tr', {}, el('td', {}, el('a', {class: 'dev', href: `#/device/${d.device_id}`}, d.device_id)),
          el('td', {class: 'num'}, `ложных тревог: ${d.false_alarms}`))))))] : []));
  };
}

// --- настройки ---------------------------------------------------------
async function settingsPage() {
  if (view.querySelector('[data-page=settings]')) return () => {};  // не стираем форму, которую заполняют
  const [n, users, log] = await Promise.all([get('notifications'), get('users'), get('audit?limit=50')]);
  return () => view.replaceChildren(el('div', {'data-page': 'settings'}, el('h1', {}, 'Настройки'), notifyForm(n),
    el('div', {class: 'ranges'}, el('h2', {}, 'Пользователи'), el('button', {class: 'btn', onclick: () => userDialog()}, 'Добавить')),
    el('div', {class: 'panel scroll'}, users.length ? el('table', {class: 'ev'}, el('tbody', {}, users.map(u => el('tr', {}, el('td', {}, el('b', {}, u.name), el('span', {class: 'sub'}, u.login)),
      el('td', {}, me.roles[u.role]), el('td', {class: 'muted'}, u.disabled ? 'Отключён' : ''), el('td', {}, el('button', {class: 'btn', onclick: () => userDialog(u)}, 'Изменить')))))) :
      el('div', {class: 'empty'}, me.demo ? 'В демонстрации вход не нужен: роль выбирается вверху страницы.' : 'Пользователей нет.')),
    el('h2', {}, 'Журнал действий'),
    el('div', {class: 'panel scroll'}, log.length ? el('table', {class: 'ev log'}, el('tbody', {}, log.map(a => el('tr', {}, el('td', {class: 'num muted', style: 'width:150px'}, when(a.ts)),
      el('td', {}, a.who), el('td', {}, a.action))))) : el('div', {class: 'empty'}, 'Действий ещё не было.'))));
}
function userDialog(u) {
  openDialog(u ? `Пользователь ${u.login}` : 'Новый пользователь', [
    u ? null : field('Имя для входа', el('input', {name: 'login', required: '', pattern: '[A-Za-z0-9._@\\-]{2,64}', autocomplete: 'off'}), 'Латинские буквы, цифры, точка, дефис'),
    field('Имя', el('input', {name: 'person', required: '', maxlength: 100, value: u?.name})),
    field('Роль', el('select', {name: 'role'}, options(me.roles, u?.role)), 'Оператор смотрит и берёт в работу. Инженер отмечает ремонт и проверки. Администратор управляет доступом.'),
    field(u ? 'Новый пароль' : 'Пароль', el('input', {name: 'password', type: 'password', minlength: 10, autocomplete: 'new-password', required: u ? null : ''}), u ? 'Оставьте пустым, чтобы не менять' : 'Не короче 10 символов'),
    u ? check('disabled', 'Отключить доступ', u.disabled) : null].filter(Boolean),
  'Сохранить', async f => { await send('PUT', 'users', {login: u?.login ?? f.login.value, name: f.person.value, role: f.role.value,
    password: f.password.value || null, disabled: f.disabled?.checked ?? false}); view.replaceChildren(); });
}
function notifyForm(n) {
  const t = n.telegram, m = n.email, note = el('p', {class: 'form-error', role: 'status'});
  const input = (name, value, props = {}) => el('input', {name, value: value ?? '', ...props});
  const kept = set => set ? 'Сохранён. Оставьте пустым, чтобы не менять' : null;
  const save = async f => send('PUT', 'notifications', {min_level: +f.min_level.value, offline: f.offline.checked,
    telegram: {enabled: f.t_on.checked, token: f.token.value.trim(), chat_id: f.chat_id.value.trim()},
    email: {enabled: f.m_on.checked, host: f.host.value.trim(), port: +f.port.value, security: f.security.value, user: f.user.value,
      password: f.password.value, sender: f.sender.value.trim(), recipients: f.recipients.value}});
  const names = {telegram: 'Telegram', email: 'Почта'};
  const run = async (form, test) => {
    note.textContent = test ? 'Отправляю…' : '';
    try {
      await save(form.elements);
      note.textContent = 'Сохранено.';
      if (test) note.textContent = Object.entries(await send('POST', 'notifications/test')).map(([k, e]) => `${names[k]}: ${e ?? 'отправлено'}`).join('. ');
    } catch (e) { note.textContent = e.message; }
  };
  const failed = Object.entries(n.last).filter(([, e]) => e).map(([k, e]) => `${names[k]}: ${e}`);
  return el('form', {class: 'panel notify', onsubmit: e => { e.preventDefault(); run(e.target, false); }},
    el('h2', {}, 'Уведомления'),
    failed.length ? el('p', {}, badge('warning', `Последняя отправка не удалась. ${failed.join('. ')}`)) : null,
    el('div', {class: 'cols'},
      el('fieldset', {}, el('legend', {}, 'Telegram'), check('t_on', 'Отправлять в Telegram', t.enabled),
        field('Ключ бота', input('token', '', {type: 'password', autocomplete: 'off'}), kept(t.token_set) ?? 'Выдаёт @BotFather при создании бота'),
        field('Номер чата', input('chat_id', t.chat_id), 'Сначала напишите боту любое сообщение. Свой номер подскажет @userinfobot')),
      el('fieldset', {}, el('legend', {}, 'Почта'), check('m_on', 'Отправлять на почту', m.enabled),
        el('div', {class: 'pair'}, field('Сервер SMTP', input('host', m.host, {placeholder: 'smtp.example.com'})), field('Порт', input('port', m.port, {type: 'number', min: 1, max: 65535}))),
        field('Шифрование', el('select', {name: 'security'}, options({starttls: 'STARTTLS', ssl: 'SSL', none: 'Без шифрования'}, m.security))),
        field('Имя пользователя', input('user', m.user, {autocomplete: 'off'})), field('Пароль', input('password', '', {type: 'password', autocomplete: 'new-password'}), kept(m.password_set)),
        field('Адрес отправителя', input('sender', m.sender)), field('Получатели', input('recipients', m.recipients), 'Через запятую'))),
    field('О чём сообщать', el('select', {name: 'min_level'}, options({1: 'Обо всех отклонениях', 2: 'Только о критичных'}, n.min_level))),
    check('offline', 'Сообщать о потере и восстановлении связи', n.offline), note,
    el('div', {class: 'btns'}, el('button', {class: 'btn main'}, 'Сохранить'), el('button', {class: 'btn', type: 'button', onclick: e => run(e.target.form, true)}, 'Сохранить и проверить')));
}

// --- графики -----------------------------------------------------------
const overlay = {
  id: 'overlay',
  beforeDatasetsDraw(c) {
    const {ctx, chartArea: a, scales: {x, y}} = c, o = c.$extra ?? {spans: [], limits: []};
    ctx.save();
    ctx.beginPath(); ctx.rect(a.left, a.top, a.width, a.height); ctx.clip();
    ctx.fillStyle = css('--shade');
    for (const [s, e] of o.spans) ctx.fillRect(x.getPixelForValue(s), a.top, Math.max(x.getPixelForValue(e) - x.getPixelForValue(s), 2), a.height);
    ctx.setLineDash([5, 4]);
    for (const l of o.limits) {
      const py = Math.round(y.getPixelForValue(l.value)) + .5;
      if (py < a.top - 1 || py > a.bottom + 1) continue;
      ctx.strokeStyle = css(l.color); ctx.lineWidth = 1.5;
      ctx.beginPath(); ctx.moveTo(a.left, py); ctx.lineTo(a.right, py); ctx.stroke();
    }
    ctx.restore();
  },
  afterDatasetsDraw(c) {
    const p = c.tooltip?.getActiveElements?.()[0];
    if (!p) return;
    const {ctx, chartArea: a} = c;
    ctx.save(); ctx.strokeStyle = css('--muted'); ctx.beginPath(); ctx.moveTo(p.element.x, a.top); ctx.lineTo(p.element.x, a.bottom); ctx.stroke(); ctx.restore();
  },
};
function timeTicks(min, max) {
  const day = 86400, out = [], range = max - min;
  const step = range <= 2 * day ? 6 * 3600 : range <= 4 * day ? day : range <= 10 * day ? 2 * day : 7 * day;
  const d = new Date(min * 1000); d.setHours(0, 0, 0, 0);
  for (let t = d.getTime() / 1000; t <= max; t += step) if (t >= min) out.push({value: t});
  return out;
}
function makeChart(canvas, unit, digits) {
  const ink = css('--muted'), grid = css('--line-soft');
  return new Chart(canvas, {
    type: 'line', plugins: [overlay],
    data: {datasets: [{data: [], borderColor: css('--series'), borderWidth: 2, pointRadius: 0, pointHoverRadius: 4,
      pointHoverBackgroundColor: css('--series'), pointHoverBorderColor: css('--surface'), pointHoverBorderWidth: 2, spanGaps: false}]},
    options: {
      animation: false, maintainAspectRatio: false, parsing: false, normalized: true, interaction: {mode: 'index', intersect: false},
      plugins: {legend: {display: false}, tooltip: {displayColors: false, callbacks: {
        title: i => fmt(i[0].parsed.y, digits) + (unit ? ' ' + unit : ''), label: i => when(i.parsed.x)}}},
      scales: {
        x: {type: 'linear', afterBuildTicks: s => { s.ticks = timeTicks(s.min, s.max); }, border: {color: css('--line')}, grid: {display: false},
          ticks: {color: ink, font: {family: 'Plex', size: 12}, maxRotation: 0, autoSkip: false, callback(v) {
            const o = this.max - this.min <= 2 * 86400 ? {hour: '2-digit', minute: '2-digit'} : {day: 'numeric', month: 'short'};
            return new Date(v * 1000).toLocaleString('ru-RU', o); }}},
        y: {border: {display: false}, grid: {color: grid}, afterFit: s => { s.width = 52; },
          ticks: {color: ink, font: {family: 'Plex', size: 12}, maxTicksLimit: 5, includeBounds: false, callback: v => v.toLocaleString('ru-RU')}}},
    },
  });
}
function drawCharts(d, t) {
  const box = view.querySelector('.charts');
  box.classList.remove('busy');
  const defs = [{key: '_score', name: 'Оценка аномальности', unit: '', digits: 2, warn: [null, 1], crit: [null, null]}, ...params];
  if (!charts._score) {
    // Отклонившиеся параметры идут первыми; порядок фиксируется при открытии страницы.
    const seen = d.incidents.find(i => i.active)?.changes.map(c => c.param) ?? [];
    const rank = k => k === '_score' ? -1 : seen.includes(k) ? seen.indexOf(k) : 99;
    for (const p of [...defs].sort((a, b) => rank(a.key) - rank(b.key))) {
      const canvas = el('canvas', {role: 'img', 'aria-label': `График: ${p.name}`}), now = el('span', {class: 'now'}), note = el('div', {class: 'note'});
      box.append(el('article', {class: 'panel chart' + (p.key === '_score' ? ' wide' : '')},
        el('header', {}, el('h3', {}, p.name), now), note, el('div', {class: 'plot'}, canvas)));
      charts[p.key] = {chart: makeChart(canvas, p.unit, p.digits), now, note};
    }
  }
  const spans = d.incidents.map(i => [i.started_at, i.active ? t.end : i.last_seen]);
  for (const p of defs) {
    const {chart, now, note} = charts[p.key], ys = p.key === '_score' ? t.score : t.values[p.key];
    const nums = ys.filter(v => v != null);
    const last = p.key === '_score' ? d.ml_score : d.values.find(v => v.param === p.key)?.value;
    now.textContent = last == null ? '—' : `${fmt(last, p.digits)} ${p.unit}`.trim();
    note.textContent = p.key === '_score' ? 'Модель сравнивает сочетание всех параметров с обычным. Выше 1 — нетипичный режим. Фоном отмечены отклонения.' : limitText(p);
    const limits = [...p.warn.map(value => ({value, color: '--warning'})), ...p.crit.map(value => ({value, color: '--critical'}))].filter(l => l.value != null);
    let lo = Math.min(...nums), hi = Math.max(...nums);
    if (!nums.length) { lo = 0; hi = 1; }
    if (p.key === '_score') { lo = 0; hi = Math.max(hi, 1.5); }
    else {
      // Предел показывается, когда значение проходит к нему больше половины пути от номинала.
      for (const l of limits) {
        const reach = v => (v - p.nominal) / (l.value - p.nominal);
        if (nums.length && Math.max(reach(lo), reach(hi)) > .5) { lo = Math.min(lo, l.value); hi = Math.max(hi, l.value); }
      }
      const pad = Math.max((hi - lo) * .12, 10 ** -p.digits * 3); lo -= pad; hi += pad;
      if (p.warn[0] == null && lo < 0 && Math.min(...nums, 0) >= 0) lo = 0;
    }
    chart.$extra = {spans, limits};
    chart.options.scales.x.min = t.start; chart.options.scales.x.max = t.end;
    chart.options.scales.y.min = lo; chart.options.scales.y.max = hi;
    chart.data.datasets[0].data = t.ts.map((x, i) => ({x, y: ys[i]}));
    chart.update('none');
  }
}
function dropCharts() { Object.values(charts).forEach(c => c.chart.destroy()); charts = {}; }

// --- навигация и обновление --------------------------------------------
function setClock(ts) { document.getElementById('clock').textContent = `Данные на ${when(ts)}`; }
async function refresh() {
  clearTimeout(timer);
  const mine = ++visit, [, page, id] = location.hash.split('/');
  try {
    if (!me) await loadMe();
    if (!params.length) { params = await get('parameters'); byKey = Object.fromEntries(params.map(p => [p.key, p])); }
    const render = await (page === 'device' && id ? devicePage(decodeURIComponent(id)) : page === 'incidents' ? incidentsPage() : page === 'quality' ? qualityPage()
      : page === 'settings' && can('admin') ? settingsPage() : fleet());
    if (mine !== visit) return; // пользователь уже ушёл на другую страницу
    if (page !== 'device') dropCharts();
    const focus = document.activeElement?.closest?.('.counts, [data-part]') && document.activeElement.textContent;
    render();
    if (focus) [...view.querySelectorAll('button, a')].find(b => b.textContent === focus)?.focus({preventScroll: true});
    for (const a of document.querySelectorAll('[data-nav]')) a.toggleAttribute('aria-current', a.dataset.nav === (['incidents', 'quality', 'settings'].includes(page) ? page : 'fleet'));
    showError(null);
  } catch (e) { if (mine === visit) showError(e); }
  if (mine === visit) timer = setTimeout(refresh, REFRESH_MS);
}
addEventListener('hashchange', () => { scrollTo(0, 0); refresh(); });
matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => { dropCharts(); view.replaceChildren(); refresh(); });
Promise.allSettled(['0', 'д'].map(c => document.fonts.load('12px Plex', c))).then(refresh);
