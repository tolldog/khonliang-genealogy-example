'use strict';

const $ = (id) => document.getElementById(id);
const sample = new URLSearchParams(location.search).get('sample') === '1';
const neutral = '#53688f';
const layers = {};
const disabledGroups = new Set();
const people = new Map();
let map, data, years, decadeCounts, decadePeak, lastWindow, animation, timer;
let cachedShapes = new WeakMap();
const active = new Map();
const focusSteps = new Map();
let layerRequest, searchRequest, detailRequest;

function element(tag, text, parent) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (parent) parent.append(node);
  return node;
}

function button(text, action, parent) {
  const node = element('button', text, parent);
  node.type = 'button';
  node.addEventListener('click', action);
  return node;
}

async function json(path, params, signal) {
  const url = params ? `/api/spacetime/${path}?${new URLSearchParams(params)}` : path;
  const response = await fetch(url, { signal });
  if (!response.ok) throw new Error(`Request failed (${response.status})`);
  return response.json();
}

const latLng = ([lon, lat]) => [lat, lon];
const point = (feature) => latLng(feature.geometry.coordinates);
const overlaps = (first, last, [start, end]) => first != null && last != null && first <= end && last >= start;
const inWindow = ({ year_from, year_to }, windowYears) => overlaps(year_from, year_to, windowYears);
const person = (p) => data.persons[p.xref];
const admitted = (p) => !disabledGroups.size || !person(p).groups.length || person(p).groups.some((id) => !disabledGroups.has(id));
const colorFor = (p) => data.meta.colors[person(p).groups[0]] ?? neutral;
const interval = (start, end) => start === end ? String(start ?? 'Unknown') : `${start ?? '?'}–${end ?? '?'}`;

function windowYears() {
  if ($('mode').value === 'play') {
    const center = +$('current').value;
    const width = Math.min(+$('width').max, Math.max(0, +$('width').value));
    return [Math.max(years[0], center - width), Math.min(years[1], center + width)];
  }
  return [+$('start').value, +$('end').value];
}

function showTime(debounce = false) {
  const [start, end] = windowYears();
  $('window-label').textContent = $('mode').value === 'play'
    ? `${$('current').value} · ${interval(start, end)}` : interval(start, end);
  const span = years[1] - years[0] || 1;
  const low = (start - years[0]) / span;
  const sliders = $('window-sliders');
  sliders.style.setProperty('--low', `${100 * low}%`);
  sliders.style.setProperty('--high', `${100 * (end - years[0]) / span}%`);
  sliders.style.setProperty('--split', `calc(${100 * low}% + ${8 - 16 * low}px)`);
  sliders.classList.toggle('coincident', start === end);
  drawHistogram();
  if (lastWindow?.[0] !== start || lastWindow[1] !== end) queueRender(debounce);
}

function drawHistogram() {
  if (!data) return;
  const canvas = $('histogram');
  const ratio = devicePixelRatio || 1;
  const width = Math.round(canvas.clientWidth * ratio);
  const height = Math.round(canvas.clientHeight * ratio);
  if (!width || !height) return;
  if (canvas.width !== width || canvas.height !== height) {
    canvas.width = width;
    canvas.height = height;
  }
  const context = canvas.getContext('2d');
  const [start, end] = windowYears();
  const [first, last] = years;
  const scale = width / (last - first + 1);
  context.clearRect(0, 0, width, height);
  context.fillStyle = '#0f3460';
  context.fillRect((start - first) * scale, 0, (end - start + 1) * scale, height);
  for (const [decade, count] of decadeCounts) {
    const left = Math.max(decade, first);
    const right = Math.min(decade + 10, last + 1);
    const bar = (height - 2 * ratio) * count / decadePeak;
    context.fillStyle = overlaps(left, right - 1, [start, end]) ? '#4ecca3' : '#627999';
    context.fillRect((left - first) * scale, height - bar, Math.max(1, (right - left) * scale - ratio), bar);
  }
}

// Monotone chain on [longitude, latitude] points.
function hull(points) {
  points.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const lower = [], upper = [];
  const cross = (o, a, b) => (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0]);
  function push(chain, p) {
    while (chain.length > 1 && cross(chain.at(-2), chain.at(-1), p) <= 0) chain.pop();
    chain.push(p);
  }
  for (let i = 0; i < points.length; i++) {
    const p = points[i];
    if (!i || p[0] !== points[i - 1][0] || p[1] !== points[i - 1][1]) push(lower, p);
  }
  if (lower.length < 2) return lower;
  for (let i = points.length - 1; i >= 0; i--) {
    const p = points[i];
    if (i === points.length - 1 || p[0] !== points[i + 1][0] || p[1] !== points[i + 1][1]) push(upper, p);
  }
  return lower.slice(0, -1).concat(upper.slice(0, -1));
}

// A chord in Earth-centered coordinates preserves great-circle distance ordering.
const clusterChord = 2 * 6371 * Math.sin(150 / (2 * 6371));
const radians = Math.PI / 180;

function spatialClusters(points) {
  const unique = new Map();
  for (const coordinates of points) {
    const key = coordinates.join(',');
    const node = unique.get(key);
    if (node) node.count++;
    else unique.set(key, { coordinates, count: 1 });
  }

  function root(node) {
    while (node.parent !== node) {
      node.parent = node.parent.parent;
      node = node.parent;
    }
    return node;
  }

  const grid = new Map();
  for (const node of unique.values()) {
    const [lon, lat] = node.coordinates;
    const flat = 6371 * Math.cos(lat * radians);
    const x = node.x = flat * Math.cos(lon * radians);
    const y = node.y = flat * Math.sin(lon * radians);
    const z = node.z = 6371 * Math.sin(lat * radians);
    const i = Math.floor(x / clusterChord), j = Math.floor(y / clusterChord), k = Math.floor(z / clusterChord);
    node.parent = node;
    node.rank = 0;
    for (let a = i - 1; a <= i + 1; a++) {
      for (let b = j - 1; b <= j + 1; b++) {
        for (let c = k - 1; c <= k + 1; c++) {
          const neighbours = grid.get(`${a},${b},${c}`);
          if (!neighbours) continue;
          for (const other of neighbours) {
            let left = root(node), right = root(other);
            if (left === right || (x - other.x) ** 2 + (y - other.y) ** 2 + (z - other.z) ** 2 > clusterChord ** 2) continue;
            if (left.rank < right.rank) [left, right] = [right, left];
            right.parent = left;
            if (left.rank === right.rank) left.rank++;
          }
        }
      }
    }
    const cell = `${i},${j},${k}`;
    if (!grid.has(cell)) grid.set(cell, []);
    grid.get(cell).push(node);
  }

  const groups = new Map();
  for (const node of unique.values()) {
    const leader = root(node);
    if (!groups.has(leader)) groups.set(leader, { coordinates: [], count: 0 });
    const cluster = groups.get(leader);
    cluster.coordinates.push(node.coordinates);
    cluster.count += node.count;
  }
  return [...groups.values()].sort((a, b) => b.count - a.count);
}

function renderMove(feature) {
  const [from, to] = feature.geometry.coordinates;
  const a = map.project(latLng(from), 0);
  // Keep crossings of the date line on the shorter side of the map.
  const delta = to[0] - from[0];
  const b = map.project([to[1], to[0] + (delta > 180 ? -360 : delta < -180 ? 360 : 0)], 0);
  const chord = b.subtract(a);
  if (!chord.x && !chord.y) return;
  const control = a.add(chord.multiplyBy(0.5)).add(L.point(-chord.y, chord.x).multiplyBy(0.22));
  const arc = [];
  for (let i = 0; i <= 24; i++) {
    const t = i / 24, u = 1 - t;
    arc.push(map.unproject(a.multiplyBy(u * u).add(control.multiplyBy(2 * u * t)).add(b.multiplyBy(t * t)), 0));
  }
  const p = feature.properties;
  const color = colorFor(p);
  // Choose an arrow size in screen pixels, limited by the length of short moves.
  const tangent = b.subtract(control);
  const length = Math.hypot(tangent.x, tangent.y);
  const size = Math.min(11 / map.getZoomScale(map.getZoom(), 0), length / 2);
  const unit = tangent.divideBy(length);
  const base = b.subtract(unit.multiplyBy(size));
  const wing = L.point(-unit.y, unit.x).multiplyBy(size * 0.45);
  const arrow = [base.add(wing), b, base.subtract(wing)].map((p) => map.unproject(p, 0));
  return L.polyline([arc, arrow], { pane: 'moves', color, weight: 2, opacity: 0.9, interactive: false });
}

function sync(name, features, predicate, create) {
  const layer = layers[name];
  if (!map.hasLayer(layer)) return false;
  const previous = active.get(name) ?? new Set();
  const next = new Set();
  let added = false;
  for (const feature of features) {
    if (!predicate(feature)) continue;
    next.add(feature);
    if (previous.has(feature)) continue;
    let shapes = cachedShapes.get(feature);
    if (!shapes) {
      shapes = create(feature);
      cachedShapes.set(feature, shapes);
    }
    for (const shape of shapes) layer.addLayer(shape);
    added ||= shapes.length > 0;
  }
  for (const feature of previous) {
    if (!next.has(feature)) for (const shape of cachedShapes.get(feature)) layer.removeLayer(shape);
  }
  active.set(name, next);
  return added;
}

function renderMoves(window) {
  sync('moves', data.moves.features, ({ properties: p }) =>
    overlaps(p.from_year, p.to_year, window) && admitted(p), (feature) => {
    const arc = renderMove(feature);
    return arc ? [arc] : [];
  });
}

function addPersonTooltip(shape, p, description) {
  return shape.bindTooltip(element('span', `${person(p).name} · ${description} · ${interval(p.year_from, p.year_to)}`))
    .on('click', () => showPerson(p.xref));
}

function render() {
  animation = undefined;
  if (!data) return;
  const window = windowYears();
  lastWindow = window;
  const enabled = (name) => map.hasLayer(layers[name]);
  const visible = (p) => inWindow(p, window) && admitted(p);
  const selected = enabled('groups') ? new Map() : null;
  const points = enabled('people') || selected ? data.people.features.filter(({ properties }) => visible(properties)) : [];
  const addedNeighbourhoods = sync('neighbourhoods', data.neighbourhoods, (n) =>
    overlaps(n.start, n.end, window) && (!disabledGroups.size || n.members.some((xref) =>
      people.get(xref)?.some((feature) => admitted(feature.properties)))), (n) => [
    L.circle(latLng(n.center), { radius: n.radius_km * 1000, color: '#167b65', weight: 1, fillOpacity: 0.12 })
      .bindTooltip(element('span', `${n.surnames.join(', ')} · ${interval(n.start, n.end)} · ${n.families} families`)),
  ]);
  const addedRanges = sync('ranges', data.ranges.features, ({ properties }) => visible(properties), (feature) => {
    const p = feature.properties;
    return [addPersonTooltip(L.circle(point(feature), { radius: p.radius_km * 1000, color: colorFor(p),
      weight: 1, fillOpacity: 0.12, dashArray: '4 3' }), p, `home range (${p.radius_km} km)`)];
  });
  sync('people', points, () => true, (feature) => {
    const p = feature.properties;
    const center = point(feature), color = colorFor(p);
    const inferred = p.basis !== 'direct' || p.event_type === 'inferred';
    const confidence = Math.max(0, Math.min(1, p.confidence));
    const opacity = (0.25 + 0.75 * confidence) * (inferred ? 0.55 : 1);
    const site = p.site ? `${p.site}, ` : '';
    const shapes = [addPersonTooltip(L.circleMarker(center, { radius: inferred ? 4 : 5, color,
      weight: 2, opacity, fillOpacity: opacity * 0.85, dashArray: inferred ? '2 2' : null }),
    p, `${p.event_type} at ${site}${p.place} (${p.precision})`)];
    if (p.radius_km > 0) {
      shapes.push(L.circle(center, { pane: 'halos', interactive: false, radius: p.radius_km * 1000, color,
        weight: 1, opacity: opacity * 0.45, fillOpacity: opacity * 0.09 }));
    }
    return shapes;
  });
  if (addedNeighbourhoods) layers.ranges.eachLayer((range) => range.bringToFront());
  if (addedNeighbourhoods || addedRanges) layers.people.eachLayer((marker) => marker.bringToFront());
  if (selected) {
    layers.groups.clearLayers();
    for (const feature of points) {
      for (const id of person(feature.properties).groups) {
        if (disabledGroups.has(id)) continue;
        if (!selected.has(id)) selected.set(id, []);
        selected.get(id).push(feature.geometry.coordinates);
      }
    }
    for (const group of data.groups) {
      const coords = selected.get(group.id);
      if (!coords || !overlaps(group.start, group.end, window)) continue;
      const options = { pane: 'groups', interactive: false, color: group.color, weight: 2, fillOpacity: 0.12 };
      for (const cluster of spatialClusters(coords)) {
        const ring = hull(cluster.coordinates).map(latLng);
        const shape = ring.length > 2 ? L.polygon(ring, options) : ring.length === 2
          ? L.polyline(ring, options) : L.circleMarker(ring[0], { ...options, radius: 10 });
        shape.addTo(layers.groups);
      }
    }
  }
  if (enabled('moves')) renderMoves(window);
}

function queueRender(debounce = false) {
  if (debounce) clearTimeout(animation);
  if (animation === undefined || debounce) animation = setTimeout(render, 50);
}

function fit(bounds) {
  if (!bounds.isValid()) return;
  const left = $('filters').offsetWidth + 30;
  const right = $('details').hidden ? 30 : $('details').offsetWidth + 30;
  const narrow = map.getSize().x - left - right < 160;
  map.fitBounds(bounds, { maxZoom: 11, paddingTopLeft: narrow ? [24, 30] : [left, 30],
    paddingBottomRight: [narrow ? 24 : right, $('time').offsetHeight + 42] });
}

function focusGroup(group) {
  const window = windowYears();
  const coords = [];
  if (overlaps(group.start, group.end, window)) {
    for (const feature of data.people.features) {
      const p = feature.properties;
      if (inWindow(p, window) && person(p).groups.includes(group.id)) coords.push(feature.geometry.coordinates);
    }
  }
  const clusters = spatialClusters(coords);
  if (!clusters.length) {
    $('status').textContent = `No points for ${group.label} in ${interval(...window)}.`;
    return;
  }
  const key = window.join(',');
  const previous = focusSteps.get(group.id);
  const index = previous?.window === key ? (previous.index + 1) % clusters.length : 0;
  focusSteps.set(group.id, { index, window: key });
  fit(L.latLngBounds(clusters[index].coordinates.map(latLng)));
  $('status').textContent = `${group.label} · cluster ${index + 1} of ${clusters.length}`;
}

function populateGroups() {
  const list = $('group-list');
  list.replaceChildren();
  for (const group of data.groups) {
    const item = element('li', null, list);
    const row = element('div', null, item);
    row.className = 'row';
    const label = element('label', null, row);
    const check = element('input', null, label);
    check.type = 'checkbox';
    check.checked = true;
    check.addEventListener('change', () => {
      if (check.checked) disabledGroups.delete(group.id);
      else disabledGroups.add(group.id);
      queueRender();
    });
    const swatch = element('span', null, label);
    swatch.className = 'swatch';
    swatch.style.backgroundColor = group.color;
    label.append(group.label);
    button('Focus', () => {
      if (!check.checked) {
        check.checked = true;
        check.dispatchEvent(new Event('change'));
      }
      focusGroup(group);
    }, row).setAttribute('aria-label', `Focus ${group.label}`);
    const meta = [group.surnames.join(', '), group.generation != null ? `Gen. ${group.generation}` : '',
      group.side, `${group.members.length} members`];
    element('small', meta.filter(Boolean).join(' · '), item);
  }
  if (!data.groups.length) element('li', 'No family groups.', list);
}

function sampleDetail(xref) {
  const rows = people.get(xref).map(({ properties: p }) => p).sort((a, b) => a.year_from - b.year_from);
  const record = data.persons[xref];
  return {
    name: record.name, birth: record.birth_year, death: record.death_year,
    presence: rows.map((p) => ({ start_year: p.year_from, end_year: p.year_to, normalized: p.place,
      basis: p.basis, confidence: p.confidence })),
    groups: data.groups.filter((group) => group.members.includes(xref)),
    home_ranges: data.ranges.features.filter((feature) => feature.properties.xref === xref)
      .map(({ properties: p }) => ({ start_year: p.year_from, end_year: p.year_to, radius_km: p.radius_km })),
    parents: [], spouses: [], children: [],
  };
}

function focusPerson(xref) {
  const features = people.get(xref);
  if (!features?.length) return false;
  let window = windowYears();
  let visible = features.filter(({ properties }) => inWindow(properties, window));
  if (!visible.length) {
    const year = Math.min(years[1], Math.max(years[0], features[0].properties.year_from));
    if ($('mode').value === 'play') $('current').value = year;
    else $('start').value = $('end').value = year;
    showTime();
    window = windowYears();
    visible = features.filter(({ properties }) => inWindow(properties, window));
  }
  fit(L.latLngBounds((visible.length ? visible : features).map(point)));
  return true;
}

function detailList(parent, title, items, addItem) {
  element('h3', title, parent);
  if (!items.length) {
    element('p', 'None recorded.', parent);
    return;
  }
  const list = element('ul', null, parent);
  for (const item of items) addItem(item, element('li', null, list));
}

async function showPerson(xref, refocus = false) {
  detailRequest?.abort();
  const request = detailRequest = new AbortController();
  const details = $('details');
  const panel = $('detail-content');
  details.hidden = false;
  panel.textContent = 'Loading person…';
  if (refocus) stop();
  const focused = refocus && focusPerson(xref);
  try {
    const p = sample ? sampleDetail(xref) : await json('person', { xref }, request.signal);
    if (request.signal.aborted) return;
    if (refocus && !focused) {
      const bounds = L.latLngBounds([]);
      for (const row of p.presence) {
        if (row.lat != null && row.lon != null) bounds.extend([row.lat, row.lon]);
      }
      fit(bounds);
    }
    panel.replaceChildren();
    element('h2', p.name, panel);
    element('p', `Born: ${p.birth ?? 'Unknown'} · Died: ${p.death ?? 'Unknown'}`, panel);
    if (p.weakest_link_grade != null) element('p', `Weakest link grade: ${p.weakest_link_grade}`, panel);
    detailList(panel, 'Presence timeline', p.presence, (row, item) => {
      const confidence = row.confidence == null ? '' : ` · ${Math.round(row.confidence * 100)}%`;
      item.textContent = `${interval(row.start_year, row.end_year)} · ${row.normalized} · ${row.basis}${confidence}`;
    });
    detailList(panel, 'Home ranges', p.home_ranges, (row, item) => {
      const place = row.place ? ` · ${row.place}` : '';
      item.textContent = `${interval(row.start_year, row.end_year)}${place} · ${row.radius_km} km radius`;
    });
    detailList(panel, 'Groups', p.groups, (group, item) => { item.textContent = group.label; });
    for (const [title, key] of [['Parents', 'parents'], ['Spouses', 'spouses'], ['Children', 'children']]) {
      detailList(panel, title, p[key], (relative, item) => button(relative.name, () => showPerson(relative.xref, true), item));
    }
  } catch (error) {
    if (!request.signal.aborted) panel.textContent = `Could not load person: ${error.message}`;
  }
}

function stop() {
  clearInterval(timer);
  timer = undefined;
  $('play').textContent = 'Play';
}

function step(delta) {
  if (!years) return;
  if ($('mode').value === 'play') {
    $('current').value = Math.max(years[0], Math.min(years[1], +$('current').value + delta));
    if (+$('current').value === years[1]) stop();
  } else {
    const [start, end] = windowYears();
    if ((delta > 0 && end === years[1]) || (delta < 0 && start === years[0])) return;
    $('start').value = start + delta;
    $('end').value = end + delta;
  }
  showTime();
}

function start() {
  if (!years || years[0] === years[1]) return;
  if (+$('current').value >= years[1]) $('current').value = years[0];
  showTime();
  timer = setInterval(() => step(1), 1000 / +$('speed').value);
  $('play').textContent = 'Pause';
}

function setMode(mode) {
  if (!years) return;
  stop();
  if (mode === 'play') {
    $('current').value = Math.floor((+$('start').value + +$('end').value) / 2);
  } else {
    const year = +$('current').value, width = +$('width').value;
    $('start').value = Math.max(years[0], year - width);
    $('end').value = Math.min(years[1], year + width);
  }
  $('mode').value = mode;
  $('play-options').hidden = $('play-slider').hidden = mode !== 'play';
  $('window-sliders').hidden = mode !== 'window';
  showTime();
}

function togglePlay() {
  if (timer !== undefined) stop();
  else {
    if ($('mode').value !== 'play') setMode('play');
    start();
  }
}

async function load(root = '') {
  layerRequest?.abort();
  searchRequest?.abort();
  const request = layerRequest = new AbortController();
  stop();
  $('status').textContent = 'Loading map…';
  $('root-results').replaceChildren();
  try {
    const result = sample && data ? data : await (sample
      ? json('sample-layers.json', null, request.signal) : json('layers', { root }, request.signal));
    if (request.signal.aborted) return;
    stop();
    data = result;
    detailRequest?.abort();
    $('details').hidden = true;
    disabledGroups.clear();
    focusSteps.clear();
    people.clear();
    for (const layer of Object.values(layers)) layer.clearLayers();
    active.clear();
    cachedShapes = new WeakMap();
    decadeCounts = new Map();
    decadePeak = 1;
    for (const feature of data.people.features) {
      const p = feature.properties;
      if (!people.has(p.xref)) people.set(p.xref, []);
      people.get(p.xref).push(feature);
      if (p.year_from != null) {
        const decade = Math.floor(p.year_from / 10) * 10;
        const count = (decadeCounts.get(decade) ?? 0) + 1;
        decadeCounts.set(decade, count);
        decadePeak = Math.max(decadePeak, count);
      }
    }
    years = [data.meta.start, data.meta.end];
    for (const id of ['start', 'end', 'current']) {
      $(id).min = years[0];
      $(id).max = years[1];
    }
    $('start').value = years[0];
    $('end').value = years[1];
    $('current').value = Math.floor((years[0] + years[1]) / 2);
    $('width').max = Math.max(0, years[1] - years[0]);
    $('width').value = Math.min(+$('width').value, +$('width').max);
    $('first-year').textContent = years[0];
    $('last-year').textContent = years[1];
    $('clear-root').hidden = !root || sample;
    $('status').textContent = `${data.meta.tree} · ${data.meta.people} people${data.meta.root ? ` · Root: ${data.persons[data.meta.root]?.name ?? data.meta.root}` : ''}`;
    populateGroups();
    const window = windowYears();
    const bounds = L.latLngBounds([]);
    for (const feature of data.people.features) {
      if (inWindow(feature.properties, window)) bounds.extend(point(feature));
    }
    if (bounds.isValid()) fit(bounds);
    else if (map.getZoom() == null) map.setView([32, 0], 2);
    showTime();
    queueRender();
  } catch (error) {
    if (!request.signal.aborted) {
      if (map.getZoom() == null) map.setView([32, 0], 2);
      $('status').textContent = `Could not load map: ${error.message}`;
    }
  }
}

async function search(event) {
  event.preventDefault();
  const query = $('root-query').value.trim();
  if (!query) return;
  searchRequest?.abort();
  const request = searchRequest = new AbortController();
  const results = $('root-results');
  results.textContent = 'Searching…';
  try {
    const matches = sample ? Object.entries(data?.persons ?? {})
      .filter(([, record]) => record.name.toLowerCase().includes(query.toLowerCase())).slice(0, 20)
      .map(([xref, record]) => ({ xref, name: record.name, birth: record.birth_year, death: record.death_year }))
      : await json('search', { q: query, limit: 20 }, request.signal);
    if (request.signal.aborted) return;
    results.replaceChildren();
    if (!matches.length) results.textContent = 'No matching people.';
    else {
      const list = element('ul', null, results);
      for (const match of matches) button(match.birth || match.death
        ? `${match.name} (${interval(match.birth, match.death)})` : match.name, () => {
        if (sample) showPerson(match.xref, true);
        else load(match.xref);
      }, element('li', null, list));
    }
  } catch (error) {
    if (!request.signal.aborted) results.textContent = `Could not search: ${error.message}`;
  }
}

function init() {
  if (!globalThis.L) {
    $('status').textContent = 'Leaflet could not be loaded.';
    return;
  }
  map = L.map('map', { zoomControl: false, keyboard: false, preferCanvas: true });
  L.control.zoom({ position: 'bottomleft' }).addTo(map);
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
  }).addTo(map);
  for (const [name, z] of [['groups', 370], ['halos', 380], ['moves', 390]]) {
    const pane = map.createPane(name);
    pane.style.zIndex = z;
    pane.style.pointerEvents = 'none';
  }
  for (const toggle of $('layer-toggles').querySelectorAll('input')) {
    const layer = layers[toggle.value] = L.layerGroup();
    if (toggle.checked) layer.addTo(map);
    toggle.addEventListener('change', () => {
      if (toggle.checked) layer.addTo(map);
      else {
        layer.remove();
        layer.clearLayers();
        active.delete(toggle.value);
      }
      queueRender();
    });
  }
  map.on('zoomend', () => {
    if (!data) return;
    layers.moves.clearLayers();
    active.delete('moves');
    for (const move of data.moves.features) cachedShapes.delete(move);
    if (animation === undefined && map.hasLayer(layers.moves)) renderMoves(windowYears());
  });
  $('start').addEventListener('input', () => {
    if (!years) return;
    if (+$('start').value > +$('end').value) $('end').value = $('start').value;
    showTime(true);
  });
  $('end').addEventListener('input', () => {
    if (!years) return;
    if (+$('end').value < +$('start').value) $('start').value = $('end').value;
    showTime(true);
  });
  for (const id of ['current', 'width']) $(id).addEventListener('input', () => { if (years) showTime(true); });
  $('mode').addEventListener('change', () => setMode($('mode').value));
  $('prev').addEventListener('click', () => { stop(); step(-1); });
  $('next').addEventListener('click', () => { stop(); step(1); });
  $('play').addEventListener('click', togglePlay);
  $('speed').addEventListener('change', () => { if (timer !== undefined) { stop(); start(); } });
  $('root-form').addEventListener('submit', search);
  $('clear-root').addEventListener('click', () => load());
  $('close-details').addEventListener('click', () => {
    detailRequest?.abort();
    $('details').hidden = true;
  });
  document.addEventListener('keydown', (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey || event.target.closest?.('input, select, button, textarea, a, [contenteditable]')) return;
    if (event.key === ' ') { if (!event.repeat) togglePlay(); }
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      stop();
      step(event.key === 'ArrowLeft' ? -1 : 1);
    } else return;
    event.preventDefault();
  });
  new ResizeObserver(drawHistogram).observe($('histogram'));
  load();
}

init();
