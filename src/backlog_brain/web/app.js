// Kipple's local page. Plain JavaScript, no build step.
// Design: the user's own mockup, final version of 2026-12-08 (D40).
// Everything from the database is added as text (never as HTML), because titles and summaries
// come from web pages that anyone could have written.
'use strict';

(() => {
  const view = document.getElementById('view');
  const toast = document.getElementById('toast');
  const searchInput = document.getElementById('q');

  // kind: how the source is drawn on a coloured topic tile (solid, outline, hatched, faded)
  const SOURCES = {
    youtube: { label: 'Video', one: 'video', many: 'videos', long: 'YouTube videos', from: 'YouTube', icon: 'video', kind: 'video' },
    chrome: { label: 'Bookmark', one: 'bookmark', many: 'bookmarks', long: 'Chrome bookmarks', from: 'Chrome', icon: 'bookmark', kind: 'bookmark' },
    claude: { label: 'Chat', one: 'chat', many: 'chats', long: 'Claude chats', from: 'Claude', icon: 'chat', kind: 'chat' },
    x: { label: 'X post', one: 'X post', many: 'X posts', long: 'X posts', from: 'X', icon: 'link', kind: 'other' },
    manual: { label: 'Link', one: 'link', many: 'links', long: 'links you added', from: 'links you added', icon: 'link', kind: 'other' },
  };
  // A note saved from a Claude chat without a link (D44) is a manual save with no URL.
  const NOTE = { label: 'Note', icon: 'chat', kind: 'other' };
  const HOME_STATUSES = [['open', 'Not done yet'], ['done', 'Done'], ['all', 'Everything']];
  const LIST_TABS = [['all', 'All'], ['open', 'To do'], ['done', 'Done']];
  const READING = {
    queued: 'in the queue',
    title_only: 'no text found: card made from the title',
    not_read: 'not read yet',
  };
  // A video Kipple could not read (captions off, or the video is gone) shows a plain card: no
  // summary guessed from its title (D41). The guess stays in the database.
  const PLAIN_VIDEO_FLAG = 'could not be read';
  const isPlainVideo = (c) => c.source === 'youtube' && c.reading === 'title_only';
  // Picked by topic id, so a topic keeps its colour when others come and go
  const TONES = ['blue', 'orange', 'yellow', 'green', 'purple', 'pink'];
  const TONE_HEX = {
    blue: '#8FA8FF', orange: '#FF9E6B', yellow: '#FFD45C', green: '#7EE0A1', purple: '#C9A8FF', pink: '#FF8FB8',
  };
  const DONE = 'consumed';
  const CLOSED = [DONE, 'archived'];
  const WORKER_COMMAND = 'uv run kipple worker --once --max-jobs 20';
  const BRIEF_COMMAND = 'uv run kipple briefs';
  const MAX_BRICKS = 40; // above this the progress bar is one long bar instead of one brick each

  // ------------------------------------------------------------------ building blocks

  const SVG_NS = 'http://www.w3.org/2000/svg';
  const ICONS = {
    video: [['rect', { x: 3, y: 5, width: 18, height: 14, rx: 3 }], ['path', { d: 'm10 9 5 3-5 3z' }]],
    bookmark: [['path', { d: 'M7 4h10a1 1 0 0 1 1 1v15l-6-4-6 4V5a1 1 0 0 1 1-1z' }]],
    chat: [['path', { d: 'M5 5h14a1 1 0 0 1 1 1v10a1 1 0 0 1-1 1h-9l-5 4V6a1 1 0 0 1 1-1z' }]],
    link: [
      ['path', { d: 'M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1' }],
      ['path', { d: 'M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1' }],
    ],
    clock: [['circle', { cx: 12, cy: 12, r: 9 }], ['path', { d: 'M12 7v5l3 2' }]],
    back: [['path', { d: 'M19 12H5M11 6l-6 6 6 6' }]],
    arrow: [['path', { d: 'M5 12h14M13 6l6 6-6 6' }]],
    open: [['path', { d: 'M7 17 17 7M8 7h9v9' }]],
    check: [['path', { d: 'm5 12 5 5 9-10' }]],
    shield: [['path', { d: 'M12 3 5 6v5c0 4.5 3 8.2 7 10 4-1.8 7-5.5 7-10V6z' }], ['path', { d: 'm9 12 2 2 4-4' }]],
    copy: [['rect', { x: 9, y: 9, width: 11, height: 11, rx: 2 }], ['path', { d: 'M5 15V5a1 1 0 0 1 1-1h10' }]],
  };

  function svg(tag, attrs, ...children) {
    const el = document.createElementNS(SVG_NS, tag);
    for (const [key, value] of Object.entries(attrs)) el.setAttribute(key, value);
    el.append(...children);
    return el;
  }

  function icon(name, size = 18, { cls = '', stroke = 2 } = {}) {
    return svg('svg', {
      width: size, height: size, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor',
      'stroke-width': stroke, 'stroke-linecap': 'round', 'stroke-linejoin': 'round',
      'aria-hidden': 'true', focusable: 'false', class: cls,
    }, ...ICONS[name].map(([tag, shape]) => svg(tag, shape)));
  }

  // h('a', {href: '#/', class: 'x', onclick: fn}, 'text', child, [more]) -> element.
  // Strings become text nodes, so data can never turn into markup.
  function h(tag, props, ...children) {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(props || {})) {
      if (value === null || value === undefined || value === false) continue;
      if (key === 'class') el.className = value;
      else if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
      else el.setAttribute(key, value === true ? '' : String(value));
    }
    for (const child of children.flat(Infinity)) {
      if (child === null || child === undefined || child === false) continue;
      el.append(child instanceof Node ? child : String(child));
    }
    return el;
  }

  // replaceChildren would turn a null into the text "null", so build through h()
  function fill(el, ...children) {
    el.replaceChildren(...h('div', {}, ...children).childNodes);
  }

  // Sizes that come from data. CSSOM styles are allowed by the page's CSP; style="" is not.
  function sized(el, styles) {
    for (const [key, value] of Object.entries(styles)) el.style[key] = String(value);
    return el;
  }

  function safeUrl(url) {
    return /^https?:\/\//i.test(url || '') ? url : null;
  }

  function duration(minutes) {
    if (!minutes) return null;
    const hours = Math.floor(minutes / 60);
    const rest = minutes % 60;
    if (!hours) return `${rest} min`;
    return rest ? `${hours} h ${rest} min` : `${hours} h`;
  }

  function plural(n, one, many) {
    return `${n} ${n === 1 ? one : many}`;
  }

  function pad2(n) {
    return String(n).padStart(2, '0');
  }

  function capital(text) {
    return text ? text[0].toUpperCase() + text.slice(1) : text;
  }

  function sourceOf(name) {
    return SOURCES[name] || SOURCES.manual;
  }

  // "a", "a and b", "a, b and c"
  function andList(words) {
    return words.length > 1 ? `${words.slice(0, -1).join(', ')} and ${words.at(-1)}` : words[0] || '';
  }

  // One card per thing (D49): where its saves came from, when there were several
  function savedFrom(c) {
    const names = c.sources.map((s) => (s === 'manual' ? 'Kipple' : sourceOf(s).from));
    return names.length > 1 ? `Saved from ${andList(names)}` : null;
  }

  function toneOf(id) {
    return TONES[(((id - 1) % TONES.length) + TONES.length) % TONES.length];
  }

  function isOpen(status) {
    return !CLOSED.includes(status);
  }

  function reducedMotion() {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  }

  // Sources sorted by how many there are, largest first
  function bySize(counts) {
    return Object.keys(counts).filter((s) => counts[s]).sort((a, b) => counts[b] - counts[a] || a.localeCompare(b));
  }

  let toastTimer = null;
  function hideToast() {
    clearTimeout(toastTimer);
    toast.replaceChildren();
  }

  function say(message, kind = 'info', action = null) {
    clearTimeout(toastTimer);
    toast.className = kind === 'error' ? 'toast error' : 'toast';
    fill(toast, h('span', {}, message), action
      ? h('button', { type: 'button', onclick: () => { hideToast(); action.run(); } }, action.label)
      : null);
    toastTimer = setTimeout(hideToast, kind === 'error' ? 9000 : 6000);
  }

  // ------------------------------------------------------------------ talking to the API

  async function api(path, options) {
    let response;
    try {
      response = await fetch(path, options);
    } catch {
      throw new Error("Can't reach Kipple. Is `kipple serve` still running?");
    }
    let data = null;
    try {
      data = await response.json();
    } catch {
      // not JSON; the status code says enough
    }
    if (!response.ok) {
      const detail = data && data.detail;
      let message;
      if (Array.isArray(detail)) message = detail.map((d) => d.msg).join('; ');
      else if (typeof detail === 'string') message = detail;
      else if (response.status >= 500) {
        message = 'Something went wrong inside Kipple. If Docker Desktop is closed, start it and reload.';
      } else message = `Something went wrong (${response.status}).`;
      const error = new Error(message);
      error.status = response.status;
      throw error;
    }
    return data;
  }

  function post(path, body) {
    return api(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
  }

  // ------------------------------------------------------------------ routes
  // #/                       home
  // #/list?topic=3           one topic        (also place=loose|waiting, q, source, status)

  function currentRoute() {
    const raw = location.hash.replace(/^#/, '');
    const cut = raw.indexOf('?');
    const path = (cut === -1 ? raw : raw.slice(0, cut)) || '/';
    const params = new URLSearchParams(cut === -1 ? '' : raw.slice(cut + 1));
    return { path, params };
  }

  function listHash(params) {
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
      if (value !== null && value !== undefined && value !== '') query.set(key, value);
    }
    return `#/list?${query}`;
  }

  // A link that scrolls to a section of the home page and moves focus there
  function jumpTo(id) {
    return (event) => {
      event.preventDefault();
      const section = document.getElementById(id);
      section?.scrollIntoView({ behavior: reducedMotion() ? 'auto' : 'smooth' });
      section?.querySelector('h2')?.focus({ preventScroll: true });
    };
  }

  // ------------------------------------------------------------------ home

  const homeFilter = { source: null, status: 'open' }; // kept while the page is open

  async function homeView() {
    const o = await api('/api/overview');
    document.title = 'Kipple';
    const grouped = o.topics.reduce((n, t) => n + t.count, 0);
    let lead = 'Nothing saved yet. Use "Save a link", or run an import.';
    if (o.total) {
      const from = bySize(o.sources).map((s) => sourceOf(s).from);
      const list = from.length > 1 ? `${from.slice(0, -1).join(', ')} and ${from.at(-1)}` : from[0];
      lead = `${plural(o.total, 'thing', 'things')} saved from ${list}. ${o.ready} have been read, `
        + `and ${grouped} of those fit into ${plural(o.topics.length, 'topic', 'topics')}.`;
      if (o.done) lead += ` You've finished ${o.done}.`;
    }
    return h('div', {},
      h('section', { class: 'hero-band' },
        h('div', { class: 'grain', 'aria-hidden': 'true' }),
        h('div', { class: 'wrap hero-in' },
          h('div', { class: 'intro' },
            h('p', { class: 'eyebrow' }, 'Library ', h('span', { class: 'dot', 'aria-hidden': 'true' }, '●'),
              ` ${o.total} saved`),
            h('h1', { class: 'display', tabindex: '-1' }, 'Your read-later pile, ', h('span', { class: 'mark' }, 'sorted')),
            h('p', { class: 'lead' }, lead)),
          o.total ? shelfCard(o, grouped) : null)),
      h('main', { class: 'wrap home-main' },
        topicsSection(o.topics),
        h('div', { class: 'bottom-row' }, loosePanel(o.loose), waitingPanel(o.waiting))));
  }

  // The shelf: one spine per saved thing, in three groups (in a topic, loose, waiting)
  function shelfCard(o, grouped) {
    let k = 0;
    const spine = (cls) => {
      k += 1;
      return sized(h('span', { class: `spine ${cls}` }), { height: `${64 + ((k * 37 + 11) % 53)}px` });
    };
    const keyColours = o.topics.slice(0, 3).map((t) => TONE_HEX[toneOf(t.id)]);
    const topicKey = h('span', { class: 'key', 'aria-hidden': 'true' });
    if (keyColours.length) {
      const stops = keyColours.map((c, i) => `${c} ${Math.round((i * 100) / keyColours.length)}% `
        + `${Math.round(((i + 1) * 100) / keyColours.length)}%`);
      sized(topicKey, { background: `linear-gradient(90deg, ${stops.join(', ')})` });
    }
    const groups = [
      {
        n: grouped, what: `In ${plural(o.topics.length, 'topic', 'topics')}`, target: 'topics',
        aria: `${grouped} in a topic. Go to the topics`, key: topicKey,
        spines: () => o.topics.flatMap((t) => Array.from({ length: t.count }, () => spine(`tone-${toneOf(t.id)}`))),
      },
      {
        n: o.loose.count, what: 'Read, not in a topic yet', target: 'loose',
        aria: `${o.loose.count} read but not in a topic yet. Go to the list`,
        key: h('span', { class: 'key key-loose', 'aria-hidden': 'true' }),
        spines: () => Array.from({ length: o.loose.count }, () => spine('spine-loose')),
      },
      {
        n: o.waiting.count, what: 'Waiting to be read', target: 'waiting',
        aria: `${o.waiting.count} waiting to be read. Go to the queue`,
        key: h('span', { class: 'key key-wait', 'aria-hidden': 'true' }),
        spines: () => Array.from({ length: o.waiting.count }, () => spine('spine-wait')),
      },
    ].filter((g) => g.n);
    return h('section', { class: 'shelf-card', 'aria-labelledby': 'shelf-title' },
      h('div', { class: 'shelf-head' },
        h('h2', { id: 'shelf-title' }, 'The shelf ', h('span', {}, '· one spine per thing you saved')),
        h('p', {}, `${o.ready} read · ${o.waiting.count} to go`)),
      h('div', { class: 'shelf' }, groups.map((g) => sized(
        h('a', { class: 'shelf-group', href: '#/', 'aria-label': g.aria, onclick: jumpTo(g.target) },
          h('div', { class: 'spines', 'aria-hidden': 'true' }, g.spines()),
          h('div', { class: 'shelf-num', 'aria-hidden': 'true' },
            h('span', { class: 'big' }, g.n),
            h('span', { class: 'what' }, g.key, g.what))),
        { flexGrow: g.n }))));
  }

  function partMatches(part, source, status) {
    if (source && part.source !== source) return false;
    if (status === 'open') return isOpen(part.status);
    if (status === 'done') return part.status === DONE;
    return true;
  }

  function topicsSection(topics) {
    const section = h('section', { class: 'topics', id: 'topics', 'aria-labelledby': 'topics-title' });
    const head = h('div', { class: 'topics-head' },
      h('h2', { id: 'topics-title', tabindex: '-1' }, 'Topics',
        h('span', { class: 'n', 'aria-hidden': 'true' }, pad2(topics.length))),
      h('p', {}, 'Grouped by what they are about, not by where you saved them'));
    if (!topics.length) {
      fill(section, head, h('div', { class: 'empty-tiles' }, 'No topics yet. They appear after you run ',
        h('code', {}, 'kipple cluster'), '.'));
      return section;
    }
    const allParts = topics.flatMap((t) => t.parts);
    const totals = {};
    for (const p of allParts) totals[p.source] = (totals[p.source] || 0) + p.count;
    const present = bySize(totals);

    const draw = () => {
      const focusKey = document.activeElement?.dataset?.focusKey;
      const { source, status } = homeFilter;
      const countFor = (s) => allParts.filter((p) => partMatches(p, s, status)).reduce((n, p) => n + p.count, 0);
      const pill = (s, text) => h('button', {
        type: 'button', class: 'pill', 'aria-pressed': String((source || null) === s),
        'data-focus-key': `home-source-${s || 'all'}`,
        onclick: () => { homeFilter.source = s; draw(); },
      }, text, h('span', { class: 'n' }, countFor(s)));
      const tiles = topics
        .map((t) => ({ t, parts: t.parts.filter((p) => partMatches(p, source, status)) }))
        .filter(({ parts }) => parts.length)
        .map(({ t, parts }) => topicTile(t, parts, status));
      fill(section,
        head,
        h('div', { class: 'controls' },
          present.length > 1
            ? h('div', { class: 'pills', role: 'group', 'aria-label': 'Show only' },
              pill(null, 'All'), present.map((s) => pill(s, capital(sourceOf(s).many))))
            : h('span', {}),
          h('div', { class: 'seg-wrap' },
            h('span', { class: 'seg-label', id: 'home-status-label' }, 'Status'),
            h('div', { class: 'seg', role: 'group', 'aria-labelledby': 'home-status-label' },
              HOME_STATUSES.map(([value, text]) => h('button', {
                type: 'button', 'aria-pressed': String(status === value),
                'data-focus-key': `home-status-${value}`,
                onclick: () => { homeFilter.status = value; draw(); },
              }, text))))),
        tiles.length
          ? h('div', { class: 'tiles' }, tiles)
          : h('div', { class: 'empty-tiles' },
            status === 'done' ? 'Nothing ticked yet in any topic.' : 'Nothing matches these filters.'));
      if (focusKey) section.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`)?.focus();
    };
    draw();
    return section;
  }

  function topicTile(t, parts, status) {
    const count = parts.reduce((n, p) => n + p.count, 0);
    const minutes = parts.reduce((n, p) => n + p.minutes, 0);
    const counts = {};
    for (const p of parts) counts[p.source] = (counts[p.source] || 0) + p.count;
    const shown = bySize(counts);
    const time = duration(minutes);
    const href = status === 'open' ? listHash({ topic: t.id }) : listHash({ topic: t.id, status });
    return h('a', { class: `tile tone-${toneOf(t.id)}`, href },
      h('div', { class: 'tile-top' },
        h('span', { class: 'tile-count' },
          h('span', { class: 'idx' }, pad2(t.number)),
          h('span', { class: 'count-line' },
            h('span', { class: 'big' }, count), h('span', { class: 'unit' }, count === 1 ? 'item' : 'items'))),
        h('span', { class: 'arr', 'aria-hidden': 'true' }, icon('arrow', 18, { stroke: 2.4 }))),
      h('div', { class: 'tile-body' },
        h('h3', {}, t.label),
        t.description ? h('p', {}, t.description) : null),
      h('div', { class: 'tile-foot' },
        h('div', { class: 'split', 'aria-hidden': 'true' },
          shown.map((s) => sized(h('span', { class: `kind-${sourceOf(s).kind}` }), { flexGrow: counts[s] }))),
        h('div', { class: 'tile-meta' },
          h('span', { class: 'mix' }, shown.map((s) => h('span', {},
            h('span', { class: `sq kind-${sourceOf(s).kind}`, 'aria-hidden': 'true' }),
            plural(counts[s], sourceOf(s).one, sourceOf(s).many)))),
          time ? h('span', {}, time, h('span', { class: 'sr' }, status === 'open' ? ' left to read' : ' to read')) : null)));
  }

  function loosePanel(loose) {
    return h('section', { class: 'panel', id: 'loose', 'aria-labelledby': 'loose-title' },
      h('div', { class: 'panel-head' },
        h('h2', { id: 'loose-title', tabindex: '-1' }, 'Not in a topic yet',
          h('span', { class: 'n' }, loose.count)),
        loose.count
          ? h('a', { class: 'link-go', href: listHash({ place: 'loose' }) },
            `See all ${loose.count}`, icon('arrow', 16, { cls: 'go-arrow', stroke: 2.2 }))
          : null),
      h('p', {}, 'Too different from everything else to group. They join a topic once similar things arrive.'),
      loose.preview.length
        ? h('ol', { class: 'rows' }, loose.preview.map((c, i) => {
          const url = safeUrl(c.url);
          const inner = [
            h('span', { class: 'no', 'aria-hidden': 'true' }, pad2(i + 1)),
            h('span', { class: 't' }, c.title),
            c.minutes ? h('span', { class: 'm' }, duration(c.minutes)) : null,
          ];
          return h('li', {}, url
            ? h('a', { href: url, target: '_blank', rel: 'noopener noreferrer' }, inner,
              h('span', { class: 'sr' }, ' (opens in a new tab)'))
            : h('a', { href: listHash({ place: 'loose' }) }, inner));
        }))
        : null);
  }

  function waitingText(w) {
    if (!w.count) return ['Nothing is waiting. Everything you saved has been read.'];
    const lines = [];
    const [top] = bySize(w.sources);
    if (top && w.sources[top] * 2 > w.count) lines.push(`Mostly ${sourceOf(top).long}.`);
    if (w.queued) {
      lines.push(`${w.queued} ${w.queued === 1 ? 'is' : 'are'} in the queue. YouTube lets Kipple read about `
        + '20 a day, so they come in a few at a time and then join a topic.');
    }
    if (w.title_only) {
      lines.push(`${plural(w.title_only, 'was', 'were')} tried, but Kipple found no text to read.`);
    }
    if (w.not_read) lines.push(`${plural(w.not_read, 'has', 'have')} not been read and nothing is queued for ${w.not_read === 1 ? 'it' : 'them'}.`);
    if (!w.queued) lines.push('Nothing is in the queue right now.');
    return [lines.join(' ')];
  }

  function waitingPanel(w) {
    return h('section', { class: 'waiting', id: 'waiting', 'aria-labelledby': 'waiting-title' },
      h('div', { class: 'bars', 'aria-hidden': 'true' },
        [56, 72, 48, 64].map((height) => sized(h('span', {}), { height: `${height}px` }))),
      h('h2', { id: 'waiting-title', tabindex: '-1' }, 'Waiting to be read'),
      h('p', { class: 'big' }, w.count),
      waitingText(w).map((text) => h('p', {}, text)),
      w.queued
        ? h('p', { class: 'note-box' }, icon('shield', 18),
          h('span', {}, 'If YouTube says no, Kipple stops by itself. Nothing is lost: run it again the next day.'))
        : null,
      h('div', { class: 'waiting-foot' },
        w.queued ? commandBox() : null,
        w.count
          ? h('a', { class: 'btn btn-outline-dark', href: listHash({ place: 'waiting' }) }, 'See the list',
            icon('arrow', 16, { cls: 'go-arrow', stroke: 2.4 }))
          : null));
  }

  // The page never starts the worker or the brief writer (D33, D40): it shows the command instead.
  function commandBox(command = WORKER_COMMAND, label = 'To read the next 20, run this in a terminal:') {
    const code = h('code', {}, command);
    const copy = h('button', { type: 'button', class: 'copy' }, icon('copy', 16), 'Copy');
    copy.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(command);
        say('Copied. Paste it into a terminal in the project folder.');
      } catch {
        window.getSelection()?.selectAllChildren(code);
        say('Press Ctrl+C to copy it.');
      }
    });
    return h('div', { class: 'command' },
      h('span', { class: 'command-label' }, label),
      h('div', { class: 'command-row' }, code, copy));
  }

  // ------------------------------------------------------------------ lists

  function listCopy(page, ctx) {
    const n = page.statuses.all;
    if (page.topic) {
      const t = page.topic;
      return {
        crumb: `${pad2(t.number)} ${t.label}`,
        eyebrow: `Topic ${pad2(t.number)} · ${plural(n, 'item', 'items')}`,
        title: t.label,
        lead: t.description,
        hero: `tone-${toneOf(t.id)}`,
      };
    }
    if (ctx.place === 'loose') {
      return {
        crumb: 'Not in a topic yet',
        eyebrow: `Not in a topic yet · ${plural(n, 'item', 'items')}`,
        title: 'Not in a topic yet',
        lead: 'Read, but too different from everything else to group. They join a topic once similar things arrive.',
        hero: 'hero-slate',
      };
    }
    if (ctx.place === 'waiting') {
      return {
        crumb: 'Waiting to be read',
        eyebrow: `Waiting · ${plural(n, 'item', 'items')}`,
        title: 'Waiting to be read',
        lead: 'Not read yet, or Kipple could not get their text. YouTube videos are read about 20 a day.',
        hero: 'tone-lime',
      };
    }
    if (ctx.q) {
      return {
        crumb: 'Search',
        eyebrow: `Search · ${plural(n, 'result', 'results')}`,
        title: `“${ctx.q}”`,
        lead: 'Every word must appear in the title, summary, your note, the tags or the link.',
        hero: 'hero-plain',
      };
    }
    const source = ctx.source && SOURCES[ctx.source];
    return {
      crumb: source ? `All ${source.many}` : 'Everything',
      eyebrow: plural(n, 'item', 'items'),
      title: source ? `All ${source.many}` : 'Everything',
      lead: null,
      hero: 'hero-plain',
    };
  }

  async function listView(params) {
    const q = params.get('q') || '';
    const ctx = {
      topic: params.get('topic'),
      place: params.get('place'),
      q,
      source: params.get('source'),
      status: params.get('status') || 'all',
    };
    const query = new URLSearchParams();
    for (const [key, value] of Object.entries(ctx)) if (value) query.set(key, value);
    const page = await api(`/api/items?${query}`);
    const copy = listCopy(page, ctx);
    document.title = `${copy.crumb} · Kipple`;

    // Counts that change when an item is ticked, and the parts of the page that show them.
    const counts = { ...page.statuses, minutes: page.minutes_left };
    const tabCounts = {};
    const progress = progressBar();
    const refresh = () => {
      for (const [key, el] of Object.entries(tabCounts)) el.textContent = counts[key];
      progress.set(counts);
    };
    const onChange = (from, to, minutes) => {
      const open = (s) => (isOpen(s) ? 1 : 0);
      const done = (s) => (s === DONE ? 1 : 0);
      counts.open += open(to) - open(from);
      counts.done += done(to) - done(from);
      counts.minutes += (open(to) - open(from)) * (minutes || 0);
      refresh();
    };

    // A topic's cards keep their place in the topic as their number in every tab, so a brief's
    // "03" is always card 03; other lists just count.
    let shown = 0;
    const cards = (items) => items.map((c) => {
      shown += 1;
      return card(c, ctx, onChange, ctx.topic && c.rank ? c.rank : shown);
    });
    const list = h('ol', { class: 'items' }, cards(page.items));
    const count = h('p', { class: 'list-count' });
    const setCount = () => {
      count.textContent = shown < page.total ? `Showing ${shown} of ${page.total}` : '';
    };
    setCount();

    let more = null;
    if (page.total > shown) {
      more = h('button', { type: 'button', class: 'btn btn-ghost more' }, 'Show more');
      more.addEventListener('click', async () => {
        more.disabled = true;
        try {
          const nextQuery = new URLSearchParams(query);
          nextQuery.set('offset', shown);
          const next = await api(`/api/items?${nextQuery}`);
          list.append(...cards(next.items));
          setCount();
          if (shown >= next.total || !next.items.length) more.remove();
          else more.disabled = false;
        } catch (error) {
          more.disabled = false;
          say(error.message, 'error');
        }
      });
    }

    const tabs = h('div', { class: 'seg', role: 'group', 'aria-label': 'Show' },
      LIST_TABS.map(([value, text]) => {
        tabCounts[value] = h('span', { class: 'n' }, counts[value]);
        return h('button', {
          type: 'button', 'aria-pressed': String(ctx.status === value),
          'data-focus-key': `tab-${value}`,
          onclick: () => { location.hash = listHash({ ...ctx, status: value }); },
        }, text, tabCounts[value]);
      }));
    refresh();

    const sourcesShown = bySize(page.sources);
    if (ctx.source && !sourcesShown.includes(ctx.source)) sourcesShown.push(ctx.source);
    const pills = !page.topic && (sourcesShown.length > 1 || ctx.source)
      ? sourcePills(ctx, page.sources, sourcesShown)
      : null;

    return h('main', { class: 'wrap page-main' },
      h('nav', { class: 'crumbs', 'aria-label': 'Breadcrumb' },
        h('ol', {},
          h('li', {}, h('a', { href: '#/' }, icon('back', 16), page.topic ? 'All topics' : 'Home')),
          h('li', { class: 'sep', 'aria-hidden': 'true' }, '/'),
          h('li', {}, h('span', { 'aria-current': 'page' }, copy.crumb)))),
      h('section', { class: `hero ${copy.hero}`, 'aria-labelledby': 'page-title' },
        h('div', { class: 'deco', 'aria-hidden': 'true' },
          [72, 96, 64, 84].map((height) => sized(h('span', {}), { height: `${height}px` })),
          sized(h('span', { class: 'leaning' }), { height: '78px' })),
        h('p', { class: 'eyebrow' }, copy.eyebrow),
        h('h1', { id: 'page-title', tabindex: '-1' }, copy.title),
        copy.lead ? h('p', { class: 'hero-lead' }, copy.lead) : null,
        page.topic ? topicChips(page.topic) : null,
        progress.el),
      h('div', { class: 'controls' }, tabs, h('p', { class: 'hint' }, 'Tick an item once you have read or watched it')),
      pills,
      h('div', { class: 'columns' },
        h('div', { class: 'list-col' },
          count,
          page.total ? list : emptyBox(page, ctx),
          more),
        page.topic ? briefBox(page, toneOf(page.topic.id)) : null));
  }

  function topicChips(t) {
    const allMinutes = duration(t.parts.reduce((n, p) => n + p.minutes, 0));
    return h('div', { class: 'chips' },
      bySize(t.sources).map((s) => h('span', { class: 'chip' },
        icon(sourceOf(s).icon, 14), plural(t.sources[s], sourceOf(s).one, sourceOf(s).many))),
      allMinutes ? h('span', { class: 'chip' }, icon('clock', 14), `about ${allMinutes} in all`) : null);
  }

  // "3/19 done", how long is left, and one brick per item (one long bar when there are many)
  function progressBar() {
    const doneText = document.createTextNode('');
    const of = h('span', { class: 'of' });
    const left = h('p', { class: 'progress-left' });
    const bricks = h('div', { class: 'bricks', role: 'img' });
    const el = h('div', { class: 'progress' },
      h('div', { class: 'progress-row' },
        h('p', { class: 'progress-n', 'aria-hidden': 'true' },
          h('span', { class: 'big' }, doneText, of), h('span', { class: 'word' }, 'done')),
        left),
      bricks);
    return {
      el,
      set({ done, open, all, minutes }) {
        doneText.data = String(done);
        of.textContent = `/${all}`;
        const time = duration(minutes);
        left.textContent = all && !open ? 'all read' : time ? `about ${time} left` : '';
        bricks.setAttribute('aria-label', `${done} of ${all} done`);
        if (all <= MAX_BRICKS) {
          bricks.className = 'bricks';
          fill(bricks, Array.from({ length: all }, (_, i) => h('span', { class: i < done ? 'on' : null })));
        } else {
          bricks.className = 'bricks many';
          fill(bricks, sized(h('span', {}), { width: `${(100 * done) / all}%` }));
        }
      },
    };
  }

  function sourcePills(ctx, sources, shown) {
    const total = Object.values(sources).reduce((a, b) => a + b, 0);
    const pill = (source, text, n) => h('button', {
      type: 'button', class: 'pill', 'aria-pressed': String((ctx.source || null) === source),
      'data-focus-key': `source-${source || 'all'}`,
      onclick: () => { location.hash = listHash({ ...ctx, source }); },
    }, text, h('span', { class: 'n' }, n));
    return h('div', { class: 'pills', role: 'group', 'aria-label': 'Show only' },
      pill(null, 'All', total),
      shown.map((s) => pill(s, capital(sourceOf(s).many), sources[s] || 0)));
  }

  function emptyBox(page, ctx) {
    let title = 'Nothing here';
    let text = 'Nothing matches these filters.';
    if (ctx.q && ctx.status === 'all' && !ctx.source) {
      title = 'Nothing found';
      text = 'Try fewer words, or different ones.';
    } else if (ctx.status === 'done' && page.statuses.all) {
      title = 'Nothing ticked yet';
      text = 'Tick the box next to an item and it lands here.';
    } else if (ctx.status === 'open' && page.statuses.all) {
      title = page.topic ? `All ${page.statuses.all} done` : 'All done here';
      text = page.topic ? 'Every item in this topic is read.' : 'Everything in this list is done.';
    }
    return h('div', { class: 'empty-box' }, h('p', { class: 'title' }, title), h('p', {}, text));
  }

  // ------------------------------------------------------------------ topic brief (Phase 4)

  function dateText(iso) {
    return new Date(iso).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' });
  }

  function briefBox(page, tone) {
    const t = page.topic;
    const b = page.brief;
    if (!b) {
      return h('aside', { class: `brief tone-${tone}`, 'aria-labelledby': 'brief-title' },
        h('p', { class: 'later' }, 'No brief yet'),
        h('h2', { id: 'brief-title' }, 'Topic brief'),
        h('p', {}, `One short page that sums up all ${plural(t.count, 'item', 'items')}: the main ideas, `
          + 'where they agree or differ, and which ones to read first.'),
        commandBox(BRIEF_COMMAND, 'To write it (free), run this in a terminal:'));
    }

    const refs = new Map(b.refs.map((r) => [r.item_id, r]));
    const cites = (ids) => h('span', { class: 'cites' }, ids.map((id) => citeButton(refs.get(id))));
    const points = (list) => h('ul', { class: 'brief-points' },
      list.map((p) => h('li', {}, h('span', {}, p.text), ' ', cites(p.items))));
    const picks = (list, tag) => h(tag, { class: 'brief-picks' },
      list.map((p) => {
        const ref = refs.get(p.item);
        const url = ref && safeUrl(ref.url);
        return h('li', {},
          h('p', { class: 'pick-title' }, citeButton(ref), ' ',
            url
              ? h('a', { href: url, target: '_blank', rel: 'noopener noreferrer' }, ref.title,
                h('span', { class: 'sr' }, ' (opens in a new tab)'))
              : (ref ? ref.title : 'An item that is gone')),
          h('p', { class: 'pick-why' }, p.reason));
      }));
    const section = (title, body) => h('section', { class: 'brief-sec' }, h('h3', {}, title), body);

    return h('aside', { class: `brief has-brief tone-${tone}`, 'aria-labelledby': 'brief-title' },
      h('p', { class: 'later' }, b.version > 1 ? `Brief · version ${b.version}` : 'Brief'),
      h('h2', { id: 'brief-title' }, 'What this topic says'),
      h('p', { class: 'brief-meta' },
        `${dateText(b.written_at)} · from ${plural(b.count, 'summary', 'summaries')}`),
      b.new_since
        ? h('p', { class: 'brief-new' },
          `${plural(b.new_since, 'item', 'items')} joined since. `,
          h('code', {}, `kipple briefs --topic ${t.id}`), ' rewrites it.')
        : null,
      h('p', { class: 'brief-overview' }, b.overview),
      section('Key ideas', points(b.key_ideas)),
      b.agreements.length ? section('Where they agree', points(b.agreements)) : null,
      b.disagreements.length ? section('Where they differ', points(b.disagreements)) : null,
      b.read_in_full.length ? section('Worth reading in full', picks(b.read_in_full, 'ol')) : null,
      b.skip.length ? section('Fine to skip: the summary is enough', picks(b.skip, 'ul')) : null,
      h('p', { class: 'brief-foot' },
        `Written by ${b.model} from the summaries on the cards, not the full items. `
        + 'A number takes you to its card.'));
  }

  // "07" next to a point: shows card 07 on this page, or opens the item when it isn't shown.
  function citeButton(ref) {
    if (!ref) return null;
    const label = ref.rank ? pad2(ref.rank) : '↗';
    return h('button', {
      type: 'button', class: 'cite', title: ref.title, 'aria-label': `Item ${label}: ${ref.title}`,
      onclick: () => showItem(ref),
    }, label);
  }

  function showItem(ref) {
    const li = document.querySelector(`li[data-item="${Number(ref.item_id)}"]`);
    if (li) {
      li.scrollIntoView({ behavior: reducedMotion() ? 'auto' : 'smooth', block: 'center' });
      li.classList.remove('flash');
      void li.offsetWidth; // restart the highlight if it is still running
      li.classList.add('flash');
      li.querySelector('.check')?.focus({ preventScroll: true });
      return;
    }
    const url = safeUrl(ref.url);
    if (url) window.open(url, '_blank', 'noopener,noreferrer');
  }

  // ------------------------------------------------------------------ item cards

  const KEY_LABEL = /^([A-Z][A-Za-z' -]{1,30}):\s+(.+)$/;

  // The card's summary is 3 lines: what it is, the key point, who it is useful for.
  function summaryParts(text) {
    const lines = (text || '').split('\n').map((s) => s.replace(/^[-*•]\s*/, '').trim()).filter(Boolean);
    if (!lines.length) return null;
    const [lead, second, ...rest] = lines;
    let key = null;
    if (second) {
      const match = second.match(KEY_LABEL);
      key = match && match[1].trim().split(/\s+/).length <= 4
        ? { label: match[1].trim(), text: capital(match[2]) }
        : { label: 'Key point', text: second };
    }
    return { lead, key, rest };
  }

  function card(c, ctx, onChange, number) {
    const li = h('li', { 'data-item': c.id });
    fillCard(li, c, { ctx, previous: null, onChange, number });
    return li;
  }

  function fillCard(li, c, opts) {
    const source = c.url ? sourceOf(c.source) : NOTE;
    const where = c.source === 'youtube' ? ['YouTube', c.author].filter(Boolean).join(' · ') : c.site;
    const url = safeUrl(c.url);
    const done = c.status === DONE;
    const plain = isPlainVideo(c);
    const parts = plain ? null : summaryParts(c.summary);
    const tone = c.topic_id ? ` tone-${toneOf(c.topic_id)}` : '';
    li.className = `item${tone}${done ? ' is-done' : ''}`;
    const meta = [where, c.minutes ? duration(c.minutes) : null].filter(Boolean);
    const from = savedFrom(c);
    fill(li,
      h('div', { class: 'item-side' },
        checkButton(li, c, opts),
        h('span', { class: 'no', 'aria-hidden': 'true' }, pad2(opts.number))),
      h('div', { class: 'item-body' },
        h('div', { class: 'item-meta' },
          h('span', { class: `badge badge-${source.kind}` }, icon(source.icon, 14), source.label),
          meta.flatMap((m, i) => (i ? [h('span', { class: 'sep', 'aria-hidden': 'true' }, '/'), h('span', {}, m)]
            : [h('span', {}, m)])),
          String(c.topic_id) !== opts.ctx.topic && c.topic_id
            ? h('a', { class: 'topic-link', href: listHash({ topic: c.topic_id }) }, c.topic_label || 'Topic')
            : null,
          from ? h('span', { class: 'flag' }, from) : null,
          plain || READING[c.reading]
            ? h('span', { class: 'flag' }, plain ? PLAIN_VIDEO_FLAG : READING[c.reading])
            : null,
          url
            ? h('a', {
              class: 'open', href: url, target: '_blank', rel: 'noopener noreferrer',
              'aria-label': `Open in a new tab: ${c.title}`,
            }, 'Open', icon('open', 14, { stroke: 2.2 }))
            : null),
        h('h2', {}, url
          ? h('a', { href: url, target: '_blank', rel: 'noopener noreferrer' }, c.title,
            h('span', { class: 'sr' }, ' (opens in a new tab)'))
          : c.title),
        parts ? h('p', { class: 'lead-line' }, parts.lead) : null,
        !parts && !plain ? h('p', { class: 'useful' }, 'No summary yet.') : null,
        parts && parts.key
          ? h('div', { class: 'key-box' },
            h('span', { class: 'key-label' }, parts.key.label),
            h('p', { class: 'key-text' }, parts.key.text))
          : null,
        parts ? parts.rest.map((line) => h('p', { class: 'useful' }, line)) : null,
        c.notes.map((note) => h('p', { class: 'your-note' }, h('strong', {}, 'Your note: '), note)),
        c.tags.length && !plain
          ? h('ul', { class: 'tags', 'aria-label': 'Tags' },
            c.tags.map((tag) => h('li', {}, h('a', { href: listHash({ q: tag }) }, `#${tag}`))))
          : null));
  }

  function checkButton(li, c, opts) {
    const done = c.status === DONE;
    const button = h('button', {
      type: 'button',
      class: 'check',
      'aria-pressed': String(done),
      'aria-label': done ? `Done. Mark as not done: ${c.title}` : `Mark as done: ${c.title}`,
      'data-focus-key': `done-${c.id}`,
    }, icon('check', done ? 22 : 20, { stroke: 3 }));
    button.addEventListener('click', async () => {
      button.disabled = true;
      const target = done ? (opts.previous && opts.previous !== DONE ? opts.previous : 'saved') : DONE;
      try {
        const updated = await post(`/api/items/${c.id}/status`, { status: target });
        fillCard(li, updated, { ...opts, previous: c.status });
        opts.onChange(c.status, updated.status, c.minutes);
        if (document.activeElement === document.body || !document.activeElement) li.querySelector('.check')?.focus();
        say(done ? 'Marked as not done.' : 'Marked as done.', 'info',
          { label: 'Undo', run: () => li.querySelector('.check')?.click() });
      } catch (error) {
        button.disabled = false;
        say(error.message, 'error');
      }
    });
    return button;
  }

  function errorView(error) {
    document.title = 'Kipple';
    return h('main', { class: 'wrap' },
      h('section', { class: 'error-box' },
        h('h1', { tabindex: '-1' }, error.status === 404 ? 'Not found' : "Couldn't load this page"),
        h('p', {}, error.message),
        h('a', { href: '#/' }, 'Back to all topics')));
  }

  // ------------------------------------------------------------------ rendering

  let renderCount = 0;
  let lastPage = null;

  async function render() {
    const token = ++renderCount;
    const { path, params } = currentRoute();
    const pageKey = path === '/list'
      ? `list:${params.get('topic')}:${params.get('place')}:${params.get('q')}`
      : 'home';
    const focusKey = document.activeElement?.dataset?.focusKey;
    searchInput.value = path === '/list' ? params.get('q') || '' : '';
    view.setAttribute('aria-busy', 'true');
    let page;
    try {
      page = path === '/list' ? await listView(params) : await homeView();
    } catch (error) {
      page = errorView(error);
    }
    if (token !== renderCount) return; // a newer click won
    view.replaceChildren(page);
    view.removeAttribute('aria-busy');
    const target = focusKey && view.querySelector(`[data-focus-key="${CSS.escape(focusKey)}"]`);
    if (target) {
      target.focus();
    } else if (lastPage !== null && pageKey !== lastPage) {
      window.scrollTo(0, 0);
      view.querySelector('h1')?.focus();
    }
    lastPage = pageKey;
  }

  // ------------------------------------------------------------------ search, shortcut and save

  document.getElementById('search-form').addEventListener('submit', (event) => {
    event.preventDefault();
    const q = searchInput.value.trim();
    location.hash = q ? listHash({ q }) : '#/';
  });

  // "/" jumps to the search box, unless you are typing somewhere.
  document.addEventListener('keydown', (event) => {
    if (event.key !== '/' || event.ctrlKey || event.metaKey || event.altKey) return;
    const el = document.activeElement;
    if (el && (el.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(el.tagName))) return;
    if (document.querySelector('dialog[open]')) return;
    event.preventDefault();
    searchInput.focus();
    searchInput.select();
  });

  const dialog = document.getElementById('save-dialog');
  const saveForm = document.getElementById('save-form');
  const saveUrl = document.getElementById('save-url');
  const saveNote = document.getElementById('save-note');
  const saveMsg = document.getElementById('save-msg');
  const saveSubmit = document.getElementById('save-submit');

  document.getElementById('save-open').addEventListener('click', () => {
    saveForm.reset();
    saveMsg.textContent = '';
    saveMsg.className = 'save-msg';
    dialog.showModal();
    saveUrl.focus();
  });
  document.getElementById('save-close').addEventListener('click', () => dialog.close());

  saveForm.addEventListener('submit', async (event) => {
    event.preventDefault();
    saveSubmit.disabled = true;
    saveMsg.className = 'save-msg';
    saveMsg.textContent = 'Saving…';
    try {
      const note = saveNote.value.trim();
      const saved = await post('/capture', { url: saveUrl.value.trim(), source: 'manual', note: note || null });
      saveMsg.textContent = saved.created
        ? 'Saved. Kipple reads it the next time you run the worker.'
        : 'You had already saved this link.';
      saveForm.reset();
      render();
    } catch (error) {
      saveMsg.className = 'save-msg error';
      saveMsg.textContent = error.message;
    } finally {
      saveSubmit.disabled = false;
    }
  });

  window.addEventListener('hashchange', render);
  render();
})();
