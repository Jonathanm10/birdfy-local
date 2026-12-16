((today) => {
  const $ = (sel, root = document) => root.querySelector(sel);
  const esc = s => String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const pad2 = n => String(n).padStart(2, '0');
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

  const STRINGS = {
    en: {
      locale: 'en-GB',
      today: 'Today', yesterday: 'Yesterday',
      visits: n => `${n} ${n === 1 ? 'visit' : 'visits'}`,
      species: n => `${n} species`,
      birds: n => `${n} birds`,
      position: (i, n) => `${i} of ${n}`,
      play: 'Play clip', still: 'Show photo', close: 'Close', newer: 'Newer capture', older: 'Older capture',
      open: (sp, when) => `Open ${sp}, ${when}`,
      previousDay: 'Previous active day', nextDay: 'Next active day', pickDay: 'Select a day',
      latest: 'Latest visit', featured: 'Featured visit', visitors: 'Visitors', noPhotos: 'No photos',
      empty: 'No visits yet',
    },
    fr: {
      locale: 'fr-FR',
      today: 'Aujourd’hui', yesterday: 'Hier',
      visits: n => `${n} ${n === 1 ? 'visite' : 'visites'}`,
      species: n => `${n} ${n === 1 ? 'espèce' : 'espèces'}`,
      birds: n => `${n} oiseaux`,
      position: (i, n) => `${i} sur ${n}`,
      play: 'Lire la vidéo', still: 'Voir la photo', close: 'Fermer', newer: 'Photo plus récente', older: 'Photo plus ancienne',
      open: (sp, when) => `Ouvrir ${sp}, ${when}`,
      previousDay: 'Jour précédent avec visites', nextDay: 'Jour suivant avec visites', pickDay: 'Choisir une journée',
      latest: 'Dernière visite', featured: 'Visite du jour', visitors: 'Les visiteurs', noPhotos: 'Aucune photo',
      empty: 'Pas encore de visite',
    },
  };
  const T = STRINGS[DATA.lang] || STRINGS.en;

  const DAY_VISITS = new Map();
  DATA.visits.forEach((visit, id) => {
    if (!DAY_VISITS.has(visit.date)) DAY_VISITS.set(visit.date, []);
    DAY_VISITS.get(visit.date).push({ ...visit, id });
  });
  const activeDays = [...DAY_VISITS.keys()].sort().reverse();
  const hasStill = e => !!(e.thumb || e.pic);
  const hasMedia = e => hasStill(e) || !!e.video;

  const isoOf = d => `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
  const dateOf = iso => new Date(+iso.slice(0, 4), +iso.slice(5, 7) - 1, +iso.slice(8, 10));
  const TODAY_ISO = isoOf(today);
  const capital = s => s.charAt(0).toUpperCase() + s.slice(1);
  const longDate = new Intl.DateTimeFormat(T.locale, { weekday: 'long', day: 'numeric', month: 'long' });
  const dayLong = iso => {
    const date = dateOf(iso);
    const year = date.getFullYear() === today.getFullYear() ? '' : ' ' + date.getFullYear();
    return capital(longDate.format(date)) + year;
  };
  const daysAgo = iso => Math.round((dateOf(TODAY_ISO) - dateOf(iso)) / 864e5);
  const dayTitle = iso => (daysAgo(iso) === 0 ? T.today : daysAgo(iso) === 1 ? T.yesterday : dayLong(iso));
  const labelDay = d => daysAgo(d) <= 1 ? dayTitle(d) : capital(dateOf(d).toLocaleDateString(T.locale, { weekday: 'long' }));

  function groupBySpecies(visits) {
    const groups = new Map();
    for (const visit of visits) {
      if (!groups.has(visit.species)) groups.set(visit.species, []);
      groups.get(visit.species).push(visit);
    }
    return [...groups].sort((a, b) => b[1].length - a[1].length);
  }

  // Frames are 16:9 with the bird near an edge, so every crop is computed from its bounding box.
  const FRAME = 16 / 9;
  const boxOf = e => e.box || { x: 0.3, y: 0.3, w: 0.4, h: 0.4 };
  const inFrame = ({box: b}) => b && b.x > 0.02 && b.y > 0.02 && b.x + b.w < 0.98 && b.y + b.h < 0.98;

  function crop(e, aspect, pad) {
    const b = boxOf(e);
    let rw = Math.max(b.w * pad, (b.h * pad * aspect) / FRAME);
    let rh = (rw * FRAME) / aspect;
    const over = Math.max(rw, rh, 1);
    rw /= over;
    rh /= over;
    const rx = clamp(b.x + b.w / 2 - rw / 2, 0, 1 - rw);
    const ry = clamp(b.y + b.h / 2 - rh / 2, 0, 1 - rh);
    const pct = v => `${(v * 100).toFixed(2)}%`;
    return `<span class="crop" style="aspect-ratio:${aspect}"><img src="${esc(e.pic || e.thumb)}" loading="lazy" decoding="async" alt=""
      style="width:${pct(1 / rw)};height:${pct(1 / rh)};left:${pct(-rx / rw)};top:${pct(-ry / rh)}"></span>`;
  }

  function coverForDay(visits, isToday) {
    const photos = visits.filter(hasStill);
    const whole = photos.filter(inFrame);
    if (isToday) return whole[0] || photos[0];
    return whole.find(e => e.box.steady) || whole[0] || photos[0];
  }

  const symbol = (paths, size = 22) => `<svg aria-hidden="true" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round">${paths}</svg>`;
  const arrow = symbol('<path d="m9 5 7 7-7 7"/>', 19);
  const calendar = symbol('<rect x="3" y="5" width="18" height="16" rx="3"/><path d="M3 10h18M8 3v4m8-4v4M8 14h1m3 0h1m3 0h.1M8 17.5h1m3 0h1"/>', 19);
  const playIcon = symbol('<path d="M7 5.6Q7 4 8.6 4.9L20 11.3Q21 12 20 12.7L8.6 19.1Q7 20 7 18.4Z" fill="currentColor" stroke="none"/>', 24);
  const expandIcon = symbol('<path d="M4 9V4h5m6 0h5v5M4 15v5h5m6 0h5v-5"/>');
  const visitLabel = e => esc(T.open(e.species, e.time));
  const videoLabel = e => e.video ? esc(`${T.play}, ${e.species}, ${e.time}`) : visitLabel(e);

  const engraving = `<svg class="engraving" aria-hidden="true" viewBox="0 0 180 136" fill="none">
    <defs>
      <linearGradient id="plumage" x1=".1" x2=".85" y1=".3" y2=".7">
        <stop stop-color="#f4d471"/><stop offset=".6" stop-color="#c3ac58"/><stop offset="1" stop-color="#82785a"/>
      </linearGradient>
      <linearGradient id="wing" x1="0" x2=".95" y1="0" y2="1">
        <stop stop-color="#8d935c"/><stop offset=".45" stop-color="#657570"/><stop offset="1" stop-color="#2d3843"/>
      </linearGradient>
    </defs>
    <g stroke-linecap="round" stroke-linejoin="round">
      <path d="M8 117Q48 100 95 103T182 86M112 103Q143 95 155 53M44 106Q23 104 18 92M24 111l-15-4" stroke="#746957" stroke-width="1.6"/>
      <path d="M182 87Q135 107 80 103Q53 101 24 112M127 99q20 4 31 17M141 84l2-23" stroke="#655844"/>
      <g fill="#7b8564">
        <path d="M26 111Q14 95 0 105Q11 112 26 111M26 100Q14 98 15 80Q27 86 26 100M43 107Q25 111 24 128Q39 122 43 107M148 72q-3-22 17-34q-1 20-17 34M145 78q9-15 29-11q-9 11-29 11M141 81q-15-13-4-34q9 19 4 34M139 102q22-5 36 11q-23 2-36-11"/>
        <path opacity=".68" d="M37 104Q17 94 27 78q10 6 10 26M47 106q-4 15-17 22q2-17 17-22M155 94q10-17 27-14q-8 12-27 14M149 108q14 1 16 22q-14-8-16-22"/>
      </g>
      <g stroke="#5c5749" stroke-width="1.7">
        <path d="m68 83-2 10-9 10-5 2m6-2 8 2m-7-3-6-1m31-14 1 6-6 9-6 2m7-2 6 3m-7-3-4-1"/>
      </g>
      <path d="M91 73l69 37-4 4-54-23 49 26-4 2-61-30" fill="#3c464a"/>
      <path d="m109 87 46 24m-52-21 42 25" stroke="#a2a896" stroke-width="1.1"/>
      <path d="M42 38C34 63 49 87 72 89q19 4 43 7l-9-19L78 41Z" fill="url(#plumage)"/>
      <path d="M63 38q17-7 30 7 9 11 17 27l19 20-26-6-20-16" fill="#8b8e55"/>
      <path d="M73 45q-8 8-3 19 6 16 54 29l-18-24Q90 39 73 45" fill="url(#wing)"/>
      <path d="M73 55q13-4 25 8M77 66q16 1 32 14M78 70q15 4 36 15m-30-9 35 13" stroke="#c4c7b5" stroke-width="1.1"/>
      <path d="M74 60q12-4 27 7" stroke="#f1edde" stroke-width="3"/>
      <path d="M43 44q-6 14 5 21l8 4q2 13 13 19-9-14-7-32Z" fill="#252f31"/>
      <path d="M31 36C33 16 57 12 70 27q5 5 6 11-7 1-8 10L55 62Q36 56 31 36" fill="#202c32"/>
      <path d="M38 41Q47 43 59 32q8-4 9 6 0 12-14 14-10-1-16-11" fill="#f5f3e7"/>
      <path d="m34 33-16 5 17 1 4-2Z" fill="#363836"/>
      <circle cx="43" cy="32" r="3.2" stroke="#64716b" fill="#0d171e"/><circle cx="42" cy="31" r=".95" fill="white"/>
      <path d="M55 70l4 7m6-9 4 8m-6-13 3 5m5 8 5 6m-3-4 7 5M89 83l6 3m-49-58q9-6 16-2" stroke="#f7f5dc" opacity=".36"/>
    </g>
  </svg>`;

  const VIEWER_EXIT_MS = 150;
  const SWIPE_MIN_PX = 48;
  const scopes = new Map();
  const viewer = { list: [], i: 0, video: false, returnFocus: null, clearTimer: 0 };
  const stage = $('#stage');
  const root = $('#carnet');
  const vwEl = $('#viewer');
  const vwMedia = $('#vw-media');
  $('#vw-close').setAttribute('aria-label', T.close);
  $('#vw-newer').setAttribute('aria-label', T.newer);
  $('#vw-older').setAttribute('aria-label', T.older);

  function scope(key, list) {
    scopes.set(key, list);
    return `data-scope="${esc(key)}"`;
  }

  function paintViewer() {
    const e = viewer.list[viewer.i];
    const still = e.pic || e.thumb;
    const playing = !!e.video && (viewer.video || !still);
    vwMedia.innerHTML = playing
      ? `<video controls autoplay playsinline ${still ? `poster="${esc(still)}"` : ''} src="${esc(e.video)}"></video>`
      : `<img src="${esc(still)}" ${e.thumb ? `style="background-image:url('${esc(e.thumb)}')"` : ''} alt="${esc(e.species)}">`;
    $('#vw-name').textContent = e.species;
    $('#vw-when').textContent = [`${dayTitle(e.date)}, ${e.time}`, e.tracks > 1 ? T.birds(e.tracks) : '', T.position(viewer.i + 1, viewer.list.length)].filter(Boolean).join(' · ');
    const mode = $('#vw-mode');
    mode.hidden = !(e.video && still);
    mode.textContent = playing ? T.still : T.play;
    $('#vw-newer').disabled = viewer.i === 0;
    $('#vw-older').disabled = viewer.i === viewer.list.length - 1;
  }

  function openViewer(list, i, video = false) {
    clearTimeout(viewer.clearTimer);
    Object.assign(viewer, { list, i, video, returnFocus: document.activeElement });
    paintViewer();
    vwEl.classList.add('open');
    vwEl.setAttribute('aria-hidden', 'false');
    document.documentElement.classList.add('vw-open');
    stage.inert = true;
    $('#vw-close').focus({ preventScroll: true });
  }

  function closeViewer() {
    if (!vwEl.classList.contains('open')) return;
    vwEl.classList.remove('open');
    stage.inert = false;
    viewer.returnFocus?.focus?.({ preventScroll: true });
    vwEl.setAttribute('aria-hidden', 'true');
    document.documentElement.classList.remove('vw-open');
    $('video', vwMedia)?.pause();
    viewer.clearTimer = setTimeout(() => { vwMedia.innerHTML = ''; }, VIEWER_EXIT_MS);
  }

  function stepViewer(delta) {
    const next = viewer.i + delta;
    if (next < 0 || next >= viewer.list.length) return;
    viewer.i = next;
    viewer.video = false;
    paintViewer();
  }

  vwEl.addEventListener('click', e => {
    const action = e.target.closest('[data-vw]')?.dataset.vw;
    if (action === 'close') closeViewer();
    else if (action === 'newer') stepViewer(-1);
    else if (action === 'older') stepViewer(1);
    else if (action === 'mode') { viewer.video = !viewer.video; paintViewer(); }
  });

  // A swipe across a playing clip scrubs it, so only a photo pages on swipe.
  let swipeStartX = null;
  vwMedia.addEventListener('pointerdown', e => { swipeStartX = e.pointerType === 'touch' && !$('video', vwMedia) ? e.clientX : null; });
  vwMedia.addEventListener('pointerup', e => {
    if (swipeStartX === null) return;
    const dx = e.clientX - swipeStartX;
    swipeStartX = null;
    if (Math.abs(dx) >= SWIPE_MIN_PX) stepViewer(dx < 0 ? 1 : -1);
  });

  document.addEventListener('keydown', e => {
    if (!vwEl.classList.contains('open')) return;
    if (e.key === 'Escape') closeViewer();
    else if (e.key === 'ArrowLeft') stepViewer(-1);
    else if (e.key === 'ArrowRight') stepViewer(1);
    else return;
    e.stopPropagation();
    e.preventDefault();
  }, true);

  stage.addEventListener('click', e => {
    const hit = e.target.closest('[data-open]');
    const list = hit && scopes.get(hit.closest('[data-scope]')?.dataset.scope);
    const i = list ? list.findIndex(x => String(x.id) === hit.dataset.open) : -1;
    if (i >= 0) openViewer(list, i, hit.hasAttribute('data-play') && !!list[i].video);
  });

  function dateBar(d) {
    const i = activeDays.indexOf(d);
    const move = (delta, label) => `<button class="tap change" data-move="${delta}" aria-label="${label}" ${activeDays[i + delta] ? '' : 'disabled'}>${arrow}</button>`;
    return `<header class="date-bar">
      ${move(1, T.previousDay)}
      <label>${calendar}${dayLong(d)}
        <select aria-label="${T.pickDay}">
          ${activeDays.map(day => `<option value="${day}" ${day === d ? 'selected' : ''}>${dayLong(day)} · ${T.visits(DAY_VISITS.get(day).length)}</option>`).join('')}
        </select>
      </label>
      ${move(-1, T.nextDay)}
    </header>`;
  }

  function miniature(e) {
    return hasStill(e)
      ? `<button class="tap" data-open="${e.id}" aria-label="${visitLabel(e)}">${crop(e, 1, 1.35)}${e.time}</button>`
      : `<button class="tap" data-open="${e.id}" aria-label="${videoLabel(e)}"><span class="crop clip" style="aspect-ratio:1">${playIcon}</span>${e.time}</button>`;
  }

  function visitor(species, list) {
    const media = list.filter(hasMedia);
    return `<details ${scope('sp:' + species, media)}>
      <summary><span>${esc(species)}</span><span>${T.visits(list.length)}</span>${arrow}</summary>
      <div class="miniatures">${media.map(miniature).join('') || T.noPhotos}</div>
    </details>`;
  }

  function renderDay(d) {
    const visits = DAY_VISITS.get(d);
    const featured = coverForDay(visits, d === TODAY_ISO);
    const caption = featured === visits[0] ? T.latest : T.featured;
    const known = new Set(visits.filter(e => !e.generic).map(e => e.species)).size;
    return `<div ${scope(d, visits.filter(hasMedia))}>
      ${dateBar(d)}
      <div class="book-title">
        ${engraving}
        <h1>${labelDay(d)}</h1>
        <p>${T.visits(visits.length)}${known ? ` · ${T.species(known)}` : ''}</p>
      </div>
      ${featured ? `<button class="book-cover tap-lg" data-open="${featured.id}" data-play aria-label="${videoLabel(featured)}">
        ${crop(featured, 1.38, 1.36)}
        <span class="legend">
          <span><small>${caption} · ${featured.time}</small>${esc(featured.species)}</span>
          <span class="player">${featured.video ? playIcon : expandIcon}</span>
        </span>
      </button>` : ''}
      <h2>${T.visitors}</h2>
      ${groupBySpecies(visits).map(([species, list]) => visitor(species, list)).join('')}
    </div>`;
  }

  let selectedDay = activeDays[0];
  function show(d, focusSelector) {
    if (!d || d === selectedDay) return;
    selectedDay = d;
    scopes.clear();
    root.innerHTML = renderDay(d);
    window.scrollTo(0, 0);
    const control = $(focusSelector, root);
    (control.disabled ? $('select', root) : control).focus({ preventScroll: true });
  }

  if (!selectedDay) {
    root.innerHTML = `<div class="book-title">${engraving}<h1>${T.empty}</h1></div>`;
    return;
  }
  root.innerHTML = renderDay(selectedDay);
  root.addEventListener('change', e => {
    if (e.target.matches('select')) show(e.target.value, 'select');
  });
  root.addEventListener('click', e => {
    const button = e.target.closest('[data-move]');
    if (button) show(activeDays[activeDays.indexOf(selectedDay) + +button.dataset.move], `[data-move="${button.dataset.move}"]`);
  });
})(new Date());
