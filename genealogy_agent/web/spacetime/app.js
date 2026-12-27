'use strict';

const $ = (id) => document.getElementById(id);
const queryParams = new URLSearchParams(location.search);
const sample = queryParams.get('sample') === '1';
const readYear = (key) => {
  const value = queryParams.get(key);
  return /^-?\d+$/.test(value ?? '') && Number.isSafeInteger(+value) ? +value : null;
};
let requestedYears = [readYear('start'), readYear('end')];
let requestedRoot = sample ? '' : queryParams.get('root') ?? '';
let requestedDistance = Math.max(0, readYear('distance') ?? 2);
let maxDistance = 2;
let includeInLaws = true;
const neutral = '#53688f';
const ungrouped = Symbol('Ungrouped');
const layers = {};
const disabledGroups = new Set();
const people = new Map();
let map, data, years, histogram, lastWindow, animation, timer, urlTimer;
let sortedGroups = [];
let availableGroups = [];
const groupIds = new Set();
let cachedShapes = new WeakMap();
const pathStyles = new WeakMap();
const active = new Map();
const activeFocus = new Map();
const bubbles = new Map();
let focusedGroup = null;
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
  const url = params
    ? `/api/spacetime/${path}?${new URLSearchParams({ ...params, private: $('private').checked ? '1' : '0' })}` : path;
  const response = await fetch(url, { signal });
  if (!response.ok) throw new Error(`Request failed (${response.status})`);
  return response.json();
}

const latLng = ([lon, lat]) => [lat, lon];
const point = (feature) => latLng(feature.geometry.coordinates);
const overlaps = (first, last, [start, end]) => first != null && last != null && first <= end && last >= start;
const inWindow = ({ year_from, year_to }, windowYears) => overlaps(year_from, year_to, windowYears);
const person = (p) => data.persons[p.xref];
const checked = (id) => groupIds.has(id) && !disabledGroups.has(id);
function visible(record, precisionAllowed = true, filterGroups = true) {
  if (!record || !precisionAllowed) return false;
  if (data.meta.root && (record.distance > maxDistance || (!includeInLaws && record.in_law))) return false;
  if (!filterGroups || !disabledGroups.size) return true;
  let grouped = false;
  for (const id of record.groups) {
    if (!groupIds.has(id)) continue;
    grouped = true;
    if (!disabledGroups.has(id)) return true;
  }
  return !grouped && !disabledGroups.has(ungrouped);
}
const hasGroup = (p, id) => person(p).groups.includes(id);
const hullPrecision = (p) => p.precision === 'city' || p.precision === 'county';
const imprecisePoint = (p) => p.radius_km > 50 || p.precision === 'state' || p.precision === 'country';
const colorFor = (p) => data.meta.colors[person(p).groups[0]] ?? neutral;
const interval = (start, end) => start === end ? String(start ?? 'Unknown') : `${start ?? '?'}–${end ?? '?'}`;

function updateUrl() {
  clearTimeout(urlTimer);
  urlTimer = undefined;
  const url = new URL(location.href);
  const values = {
    root: requestedRoot || null,
    distance: requestedRoot || (sample && data?.meta.root) ? maxDistance : null,
    private: !sample && $('private').checked ? '1' : null,
    groups: sample ? null : $('group-mode').value,
    start: requestedYears[0],
    end: requestedYears[1],
  };
  for (const [name, value] of Object.entries(values)) {
    if (value == null) url.searchParams.delete(name);
    else url.searchParams.set(name, value);
  }
  if (url.href !== location.href) history.replaceState(history.state, '', url);
}

function queueUrl() {
  if (urlTimer === undefined) urlTimer = setTimeout(updateUrl, 400);
}

function windowYears() {
  if ($('mode').value === 'play') {
    const center = +$('current').value;
    const width = Math.min(+$('width').max, Math.max(0, +$('width').value));
    return [Math.max(years[0], center - width), Math.min(years[1], center + width)];
  }
  return [+$('start').value, +$('end').value];
}

function showTime(debounce = false) {
  requestedYears = windowYears();
  const [start, end] = requestedYears;
  queueUrl();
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

function countDecades() {
  const bins = new Map();
  let peak = 1;
  let total = 0;
  const showImprecise = $('imprecise-ranges').checked;
  for (const { properties: p } of data.people.features) {
    if (p.year_from == null || !visible(person(p), showImprecise || !imprecisePoint(p))) continue;
    const decade = Math.floor(p.year_from / 10) * 10;
    const count = (bins.get(decade) ?? 0) + 1;
    bins.set(decade, count);
    peak = Math.max(peak, count);
    total++;
  }
  histogram = { bins, peak, total };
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
  const { bins, peak, total } = histogram;
  canvas.title = `${interval(first, last)}: ${total} people points by decade. Selected: ${interval(start, end)}.`;
  canvas.setAttribute('aria-label', canvas.title);
  context.fillStyle = '#0f3460';
  context.fillRect(0, 0, width, height);
  context.fillStyle = '#245579';
  context.fillRect((start - first) * scale, 0, (end - start + 1) * scale, height);
  for (const [decade, count] of bins) {
    const left = Math.max(decade, first);
    const right = Math.min(decade + 10, last + 1);
    if (right <= left) continue;
    const bar = (height - 2 * ratio) * count / peak;
    const size = (right - left) * scale;
    context.fillStyle = left <= end && right > start ? '#4ecca3' : '#627999';
    context.fillRect((left - first) * scale, height - bar, size - Math.min(ratio, size * 0.2), bar);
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

function spatialClusters(features, keepFeatures = false) {
  const unique = new Map();
  for (const feature of features) {
    const coordinates = feature.geometry.coordinates;
    const key = coordinates.join(',');
    let node = unique.get(key);
    if (!node) {
      node = { coordinates, count: 0 };
      if (keepFeatures) node.features = [];
      unique.set(key, node);
    }
    node.count++;
    if (keepFeatures) node.features.push(feature);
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
    if (!groups.has(leader)) {
      const cluster = { coordinates: [], count: 0 };
      if (keepFeatures) cluster.features = [];
      groups.set(leader, cluster);
    }
    const cluster = groups.get(leader);
    cluster.coordinates.push(node.coordinates);
    cluster.count += node.count;
    if (keepFeatures) for (const feature of node.features) cluster.features.push(feature);
  }
  return [...groups.values()].sort((a, b) => b.count - a.count);
}

const longitudeNear = (lon, reference) => lon + 360 * Math.round((reference - lon) / 360);

function bubbleSpread(features) {
  const reference = features[0].geometry.coordinates[0];
  let weight = 0, lat = 0, lon = 0, latSum = 0, lonSum = 0;
  const members = new Set();
  for (const feature of features) {
    const [x, y] = feature.geometry.coordinates;
    const unwrapped = longitudeNear(x, reference);
    const confidence = Math.max(0, feature.properties.confidence ?? 0);
    weight += confidence;
    lat += y * confidence;
    lon += unwrapped * confidence;
    latSum += y;
    lonSum += unwrapped;
    members.add(feature.properties.xref);
  }
  const center = L.latLng(weight ? lat / weight : latSum / features.length,
    weight ? lon / weight : lonSum / features.length).wrap();
  const distances = features.map((feature) => map.distance(center, point(feature))).sort((a, b) => a - b);
  const radius = Math.max(5000, distances[Math.ceil(0.8 * distances.length) - 1]);
  return { center, radius, memberCount: members.size };
}

function createBubble(group, center, radius) {
  const circle = L.circle(center, { radius, color: group.color, weight: 2 });
  const dot = L.circleMarker(center, { radius: 3, color: group.color, stroke: false, interactive: false });
  const trail = L.polyline([], { color: group.color, weight: 2, opacity: 0.25, interactive: false });
  circle.on('click', () => focusGroup(group, group.label, circle.getLatLng()));
  const label = element('span');
  circle.bindTooltip(label);
  const layer = L.layerGroup([trail, circle, dot]).addTo(layers.bubbles);
  return { layer, circle, dot, trail, label, history: [], trailWindow: '' };
}

function clearBubbleTrails() {
  for (const groupBubbles of bubbles.values()) {
    for (const bubble of groupBubbles) {
      bubble.history.length = 0;
      bubble.trailWindow = '';
      bubble.trail.setLatLngs([]);
    }
  }
}

function renderBubbles(group, clusters, windowKey) {
  const previous = bubbles.get(group.id) ?? [];
  const spreads = clusters.map((cluster) => bubbleSpread(cluster.features));
  // Match closest centers first, so cluster size/order changes don't swap trails.
  const candidates = [];
  for (const [i, { center }] of spreads.entries()) {
    for (const [j, bubble] of previous.entries()) {
      candidates.push({ i, j, distance: map.distance(center, bubble.circle.getLatLng()) });
    }
  }
  candidates.sort((a, b) => a.distance - b.distance);
  const next = [];
  const used = new Set();
  for (const { i, j } of candidates) {
    if (next[i] || used.has(j)) continue;
    next[i] = previous[j];
    used.add(j);
  }
  const dim = focusedGroup && group.id !== focusedGroup;
  const track = windowKey && focusedGroup === group.id;
  let added = false;
  for (const [i, { center, radius, memberCount }] of spreads.entries()) {
    if (!next[i]) {
      next[i] = createBubble(group, center, radius);
      added = true;
    }
    const bubble = next[i];
    bubble.circle.setLatLng(center).setRadius(radius).setStyle({ opacity: dim ? 0.08 : 0.85, fillOpacity: dim ? 0.008 : 0.1 });
    bubble.dot.setLatLng(center).setStyle({ fillOpacity: dim ? 0.08 : 0.9 });
    bubble.label.textContent = `${group.label} · ${memberCount} ${memberCount === 1 ? 'member' : 'members'} · ${Math.round(radius / 1000)} km radius`;
    if (track) {
      if (bubble.trailWindow !== windowKey) {
        bubble.history.push(center);
        if (bubble.history.length > 6) bubble.history.shift();
        bubble.trailWindow = windowKey;
      } else bubble.history[bubble.history.length - 1] = center;
      let longitude = center.lng;
      const trail = [];
      for (let j = bubble.history.length - 1; j >= 0; j--) {
        const location = bubble.history[j];
        longitude = longitudeNear(location.lng, longitude);
        trail.push([location.lat, longitude]);
      }
      bubble.trail.setLatLngs(trail);
    } else if (bubble.history.length) {
      bubble.history.length = 0;
      bubble.trailWindow = '';
      bubble.trail.setLatLngs([]);
    }
  }
  for (const [j, bubble] of previous.entries()) {
    if (!used.has(j)) layers.bubbles.removeLayer(bubble.layer);
  }
  bubbles.set(group.id, next);
  return added;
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

function sync(name, features, predicate, create, highlight = false) {
  const layer = layers[name];
  if (!map.hasLayer(layer)) return false;
  const previous = active.get(name) ?? new Set();
  const focusChanged = highlight && activeFocus.get(name) !== focusedGroup;
  const next = new Set();
  let added = false;
  for (const feature of features) {
    if (!predicate(feature)) continue;
    next.add(feature);
    const present = previous.has(feature);
    if (present && !focusChanged) continue;
    let shapes = cachedShapes.get(feature);
    if (!shapes) {
      shapes = create(feature);
      cachedShapes.set(feature, shapes);
    }
    for (const shape of shapes) {
      if (highlight) {
        if (!pathStyles.has(shape)) {
          const { opacity, fillOpacity } = shape.options;
          pathStyles.set(shape, { opacity, fillOpacity });
        }
        const normal = pathStyles.get(shape);
        const dim = focusedGroup && !hasGroup(feature.properties, focusedGroup);
        shape.setStyle(dim ? { opacity: Math.min(normal.opacity, 0.08), fillOpacity: normal.fillOpacity * 0.08 } : normal);
      }
      if (!present) layer.addLayer(shape);
    }
    added ||= !present && shapes.length > 0;
  }
  for (const feature of previous) {
    if (!next.has(feature)) for (const shape of cachedShapes.get(feature)) layer.removeLayer(shape);
  }
  active.set(name, next);
  if (highlight) activeFocus.set(name, focusedGroup);
  return added;
}

function renderMoves(window) {
  const moves = data.moves.features.filter(({ properties: p }) => overlaps(p.from_year, p.to_year, window) && visible(person(p)));
  let displayed = moves;
  if (moves.length > 150) {
    displayed = (focusedGroup ? moves.filter(({ properties }) => hasGroup(properties, focusedGroup)) : moves).slice(0, 150);
  }
  const hidden = moves.length - displayed.length;
  const hint = $('move-hint');
  hint.hidden = !hidden;
  hint.textContent = hidden ? `${hidden} moves hidden: focus a group` : '';
  sync('moves', displayed, () => true, (feature) => {
    const arc = renderMove(feature);
    return arc ? [arc] : [];
  }, true);
}

function addPersonTooltip(shape, p, description) {
  return shape.bindTooltip(element('span', `${person(p).name} · ${description} · ${interval(p.year_from, p.year_to)}`))
    .on('click', () => showPerson(p.xref));
}

function renderGroupLayers(points, window, showHulls, showBubbles) {
  const clustersByGroup = new Map();
  const visibleMembers = new Map();
  for (const feature of points) {
    const p = feature.properties;
    const precise = hullPrecision(p);
    for (const id of person(p).groups) {
      if (!checked(id)) continue;
      let members = visibleMembers.get(id);
      if (!members) visibleMembers.set(id, members = new Set());
      members.add(p.xref);
      if (!precise) continue;
      let features = clustersByGroup.get(id);
      if (!features) clustersByGroup.set(id, features = []);
      features.push(feature);
    }
  }
  let groups = data.groups.filter((group) => clustersByGroup.has(group.id) && overlaps(group.start, group.end, window));
  const restrict = visibleMembers.size > 30;
  if (restrict) {
    if (focusedGroup) groups = groups.filter((group) => group.id === focusedGroup);
    else groups.sort((a, b) => visibleMembers.get(b.id).size - visibleMembers.get(a.id).size)
      .splice(showBubbles ? 15 : 10);
  }
  if (showHulls) layers.groups.clearLayers();
  const bubbleIds = new Set();
  const windowKey = $('mode').value === 'play' ? window.join(',') : '';
  let addedBubbles = false;
  for (const [index, group] of groups.entries()) {
    const drawHull = showHulls && (!restrict || index < 10);
    const clusters = spatialClusters(clustersByGroup.get(group.id), showBubbles);
    if (showBubbles) {
      bubbleIds.add(group.id);
      if (renderBubbles(group, clusters, windowKey)) addedBubbles = true;
    }
    if (!drawHull) continue;
    const dim = focusedGroup && group.id !== focusedGroup;
    const options = { pane: 'groups', interactive: false, color: group.color, weight: 1.5,
      opacity: dim ? 0.08 : 1, fillOpacity: dim ? 0.008 : 0.10 };
    for (const cluster of clusters) {
      const ring = hull(cluster.coordinates).map(latLng);
      const shape = ring.length > 2 ? L.polygon(ring, options) : ring.length === 2
        ? L.polyline(ring, options) : L.circleMarker(ring[0], { ...options, radius: 10 });
      shape.addTo(layers.groups);
    }
  }
  for (const [id, groupBubbles] of bubbles) {
    if (bubbleIds.has(id)) continue;
    for (const bubble of groupBubbles) layers.bubbles.removeLayer(bubble.layer);
    bubbles.delete(id);
  }
  return addedBubbles;
}

function render() {
  animation = undefined;
  if (!data) return;
  const window = windowYears();
  lastWindow = window;
  const enabled = (name) => map.hasLayer(layers[name]);
  const showHulls = enabled('groups'), showBubbles = enabled('bubbles');
  const showImprecise = $('imprecise-ranges').checked;
  const points = enabled('people') || showHulls || showBubbles ? data.people.features.filter(({ properties: p }) =>
    inWindow(p, window) && visible(person(p), showImprecise || !imprecisePoint(p))) : [];
  const addedNeighbourhoods = sync('neighbourhoods', data.neighbourhoods, (n) =>
    overlaps(n.start, n.end, window) && n.members.some((xref) => visible(data.persons[xref])), (n) => [
    L.circle(latLng(n.center), { radius: n.radius_km * 1000, color: '#167b65', weight: 1, fillOpacity: 0.12 })
      .bindTooltip(() => {
        const members = n.members.filter((xref) => visible(data.persons[xref]));
        const all = members.length === n.members.length;
        const names = all ? n.surnames : [...new Set(members.map((xref) => data.persons[xref].surname).filter(Boolean))].sort();
        const count = all ? `${n.families} families` : `${members.length} people`;
        return element('span', [names.join(', '), interval(n.start, n.end), count].filter(Boolean).join(' · '));
      }),
  ]);
  const addedRanges = sync('ranges', data.ranges.features, ({ properties: p }) =>
    inWindow(p, window) && visible(person(p), showImprecise || p.radius_km <= 50), (feature) => {
    const p = feature.properties;
    const imprecise = p.radius_km > 50;
    return [addPersonTooltip(L.circle(point(feature), { radius: p.radius_km * 1000, color: colorFor(p),
      weight: 1, opacity: imprecise ? 0.35 : 0.85, fillOpacity: imprecise ? 0.03 : 0.12,
      dashArray: imprecise ? '5 5' : null }), p, `home range (${p.radius_km} km)`)];
  }, true);
  sync('people', points, () => true, (feature) => {
    const p = feature.properties;
    const center = point(feature), color = colorFor(p);
    const imprecise = imprecisePoint(p);
    const inferred = p.basis !== 'direct' || p.event_type === 'inferred';
    const confidence = Math.max(0, Math.min(1, p.confidence));
    const opacity = (0.25 + 0.75 * confidence) * (inferred ? 0.55 : 1);
    const site = p.site ? `${p.site}, ` : '';
    const shapes = [addPersonTooltip(L.circleMarker(center, { radius: imprecise ? 4 : 5, color,
      weight: 2, opacity, fill: !imprecise, fillOpacity: imprecise ? 0 : opacity * 0.12,
      dashArray: imprecise || inferred ? '2 2' : null }), p, `${p.event_type} at ${site}${p.place} (${p.precision})`)];
    if (p.radius_km > 0 && p.radius_km <= 50) {
      shapes.push(L.circle(center, { pane: 'halos', interactive: false, radius: p.radius_km * 1000, color,
        weight: 1, opacity: opacity * 0.45, fill: false, fillOpacity: 0, dashArray: imprecise ? '4 4' : null }));
    }
    return shapes;
  }, true);
  if (addedNeighbourhoods) layers.ranges.eachLayer((range) => range.bringToFront());
  const addedBubbles = (showHulls || showBubbles) && renderGroupLayers(points, window, showHulls, showBubbles);
  if (addedNeighbourhoods || addedRanges || addedBubbles) layers.people.eachLayer((marker) => marker.bringToFront());
  if (enabled('moves')) renderMoves(window);
  else $('move-hint').hidden = true;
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

function showTreeStatus() {
  const root = data.meta.root;
  $('status').textContent = `${data.meta.tree} · ${data.meta.people} people${root ? ` · Root: ${data.persons[root]?.name ?? root}` : ''}`;
}

function setFocus(id, label) {
  if (focusedGroup !== id) clearBubbleTrails();
  focusedGroup = id;
  $('focus-chip').hidden = !id;
  $('focus-name').textContent = id ? `Showing: ${label}` : '';
  if (!id && data) showTreeStatus();
  queueRender();
}

function checkGroups(checked) {
  disabledGroups.clear();
  if (!checked) {
    for (const group of sortedGroups) disabledGroups.add(group.id);
    if (focusedGroup) setFocus(null);
  }
  if (data) {
    countDecades();
    drawHistogram();
  }
  populateGroups();
  queueRender();
}

function focusGroup(group, displayLabel, bubbleCenter) {
  const window = windowYears();
  const precise = [], approximate = [];
  const showImprecise = $('imprecise-ranges').checked;
  if (overlaps(group.start, group.end, window)) {
    for (const feature of data.people.features) {
      const p = feature.properties;
      if (inWindow(p, window) && hasGroup(p, group.id) && visible(person(p), showImprecise || !imprecisePoint(p))) {
        (hullPrecision(p) ? precise : approximate).push(feature);
      }
    }
  }
  const clusters = spatialClusters(precise.length ? precise : approximate);
  const previous = focusedGroup === group.id ? focusSteps.get(group.id) : null;
  setFocus(group.id, displayLabel);
  if (!clusters.length) {
    $('status').textContent = `No points for ${displayLabel} in ${interval(...window)}.`;
    return;
  }
  const key = window.join(',');
  let index = previous?.window === key ? (previous.index + 1) % clusters.length : 0;
  if (bubbleCenter) {
    let nearest = Infinity;
    for (const [i, cluster] of clusters.entries()) {
      for (const coordinates of cluster.coordinates) {
        const distance = map.distance(bubbleCenter, latLng(coordinates));
        if (distance >= nearest) continue;
        index = i;
        nearest = distance;
      }
    }
  }
  focusSteps.set(group.id, { index, window: key });
  fit(L.latLngBounds(clusters[index].coordinates.map(latLng)));
  $('status').textContent = `${displayLabel} · cluster ${index + 1} of ${clusters.length}`;
}

function updateDistanceLabel() {
  const description = ['Direct line', '+ siblings', '+ nieces/nephews & cousins’ parents'][maxDistance] ?? '+ further cousins';
  const label = `${maxDistance} ${description}`;
  $('distance-label').textContent = label;
  $('distance').setAttribute('aria-valuetext', label);
}

function updateGroupAvailability() {
  // Keep unchecked groups available so people can turn them back on.
  availableGroups = [];
  for (const group of sortedGroups) {
    let memberCount = 0;
    for (const xref of group.members) {
      if (visible(data.persons[xref], true, false)) memberCount++;
    }
    if (memberCount) availableGroups.push({ group, memberCount });
  }
  if (focusedGroup && !availableGroups.some(({ group }) => group.id === focusedGroup)) setFocus(null);
}

function applyRelationshipFilter() {
  if (!data?.meta.root) return;
  includeInLaws = $('include-in-laws').checked;
  updateDistanceLabel();
  updateGroupAvailability();
  focusSteps.clear();
  clearBubbleTrails();
  populateGroups();
  countDecades();
  drawHistogram();
  queueRender();
  queueUrl();
}

function populateGroups() {
  const list = $('group-list');
  list.replaceChildren();
  $('check-none').disabled = disabledGroups.size === sortedGroups.length;
  $('check-all').disabled = !disabledGroups.size;
  const query = $('group-query').value.trim().toLowerCase();
  const matches = query ? availableGroups.filter(({ group }) => group.label.toLowerCase().includes(query)
    || group.surnames.some((name) => name.toLowerCase().includes(query))) : availableGroups;
  const shown = Math.min(50, matches.length);
  $('group-count').textContent = `Showing ${shown} of ${matches.length} ${query ? 'matching ' : ''}groups`;
  // Keep the Ungrouped checkbox accessible even when the regular list is capped.
  const pseudo = matches.find(({ group }) => group.id === ungrouped);
  const shownGroups = pseudo && matches.length > shown
    ? [...matches.slice(0, shown - 1), pseudo] : matches.slice(0, shown);
  for (const { group, memberCount } of shownGroups) {
    const item = element('li', null, list);
    const row = element('div', null, item);
    row.className = 'row';
    const label = element('label', null, row);
    const check = element('input', null, label);
    check.type = 'checkbox';
    check.checked = !disabledGroups.has(group.id);
    check.addEventListener('change', () => {
      if (check.checked) disabledGroups.delete(group.id);
      else {
        disabledGroups.add(group.id);
        if (focusedGroup === group.id) setFocus(null);
      }
      $('check-none').disabled = disabledGroups.size === sortedGroups.length;
      $('check-all').disabled = !disabledGroups.size;
      countDecades();
      drawHistogram();
      queueRender();
    });
    const swatch = element('span', null, label);
    swatch.className = 'swatch';
    swatch.style.backgroundColor = group.color;
    const fullSurnames = group.surnames.join(', ');
    const names = group.surnames.slice(0, 3).join(', ');
    const extra = group.surnames.length - 3;
    const shortNames = extra > 0 ? `${names} +${extra} more` : names;
    const displayLabel = group.label === fullSurnames ? shortNames : group.label;
    label.title = fullSurnames;
    label.append(displayLabel);
    if (group.id !== ungrouped) {
      button('Focus', () => {
        if (!check.checked) {
          check.checked = true;
          check.dispatchEvent(new Event('change'));
        }
        focusGroup(group, displayLabel);
      }, row).setAttribute('aria-label', `Focus ${displayLabel}`);
    }
    const meta = [displayLabel === shortNames ? '' : shortNames, group.generation != null ? `Gen. ${group.generation}` : '',
      group.side, `${memberCount} members`];
    element('small', meta.filter(Boolean).join(' · '), item).title = fullSurnames;
  }
  if (!matches.length) element('li', query ? 'No matching groups.' : 'No family groups.', list);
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
  const record = data.persons[xref];
  if (!visible(record)) return false;
  const eligible = $('imprecise-ranges').checked ? features : features.filter(({ properties }) => !imprecisePoint(properties));
  if (!eligible.length) return false;
  let window = windowYears();
  let pointsInWindow = eligible.filter(({ properties }) => inWindow(properties, window));
  if (!pointsInWindow.length) {
    const year = Math.min(years[1], Math.max(years[0], eligible[0].properties.year_from));
    if ($('mode').value === 'play') $('current').value = year;
    else $('start').value = $('end').value = year;
    showTime();
    window = windowYears();
    pointsInWindow = eligible.filter(({ properties }) => inWindow(properties, window));
  }
  fit(L.latLngBounds((pointsInWindow.length ? pointsInWindow : eligible).map(point)));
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
    if (refocus && !focused && !people.has(xref) && !data?.meta.root) {
      const bounds = L.latLngBounds([]);
      for (const row of p.presence) {
        if (row.lat != null && row.lon != null) bounds.extend([row.lat, row.lon]);
      }
      fit(bounds);
    }
    panel.replaceChildren();
    element('h2', p.name, panel);
    const record = data?.persons[xref];
    if (record?.distance != null) element('p', `Distance ${record.distance}${record.in_law ? ' · in-law' : ''}`, panel);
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
  if (mode !== 'play') clearBubbleTrails();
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

async function load(root = requestedRoot) {
  requestedRoot = root;
  $('relationship-filter').hidden = true;
  layerRequest?.abort();
  searchRequest?.abort();
  detailRequest?.abort();
  $('details').hidden = true;
  $('detail-content').replaceChildren();
  $('clear-root').hidden = !root || sample;
  const request = layerRequest = new AbortController();
  stop();
  $('status').textContent = 'Loading map…';
  $('root-results').replaceChildren();
  try {
    const result = sample && data ? data : await (sample
      ? json('sample-layers.json', null, request.signal)
      : json('layers', { root, groups: $('group-mode').value, distance_max: 6 }, request.signal));
    if (request.signal.aborted) return;
    stop();
    data = result;
    $('relationship-filter').hidden = !data.meta.root;
    if (data.meta.root) {
      const slider = $('distance');
      slider.max = data.meta.max_distance_present ?? 0;
      maxDistance = Math.min(requestedDistance, +slider.max);
      slider.value = maxDistance;
      includeInLaws = $('include-in-laws').checked;
      updateDistanceLabel();
    }
    updateUrl();
    detailRequest?.abort();
    $('details').hidden = true;
    disabledGroups.clear();
    focusSteps.clear();
    setFocus(null);
    people.clear();
    for (const layer of Object.values(layers)) layer.clearLayers();
    bubbles.clear();
    active.clear();
    activeFocus.clear();
    cachedShapes = new WeakMap();
    sortedGroups = [...data.groups].sort((a, b) =>
      (a.generation ?? Infinity) - (b.generation ?? Infinity) || b.members.length - a.members.length || a.label.localeCompare(b.label));
    groupIds.clear();
    for (const { id } of sortedGroups) groupIds.add(id);
    const ungroupedMembers = [];
    for (const [xref, record] of Object.entries(data.persons)) {
      if (!record.groups.some((id) => groupIds.has(id))) ungroupedMembers.push(xref);
    }
    if (ungroupedMembers.length) {
      sortedGroups.push({ id: ungrouped, label: 'Ungrouped', surnames: [], color: neutral, members: ungroupedMembers });
    }
    updateGroupAvailability();
    for (const feature of data.people.features) {
      const { xref } = feature.properties;
      if (!people.has(xref)) people.set(xref, []);
      people.get(xref).push(feature);
    }
    countDecades();
    years = [data.meta.start, data.meta.end];
    for (const id of ['start', 'end', 'current']) {
      $(id).min = years[0];
      $(id).max = years[1];
    }
    const clamp = (year) => Math.max(years[0], Math.min(years[1], year));
    const defaultEnd = years[0] < 1600 ? new Date().getFullYear() : years[1];
    const end = clamp(requestedYears[1] ?? defaultEnd);
    const start = Math.min(clamp(requestedYears[0] ?? 1600), end);
    $('mode').value = 'window';
    $('play-options').hidden = $('play-slider').hidden = true;
    $('window-sliders').hidden = false;
    $('start').value = start;
    $('end').value = end;
    $('current').value = Math.floor((start + end) / 2);
    $('width').max = Math.max(0, years[1] - years[0]);
    $('width').value = Math.min(+$('width').value, +$('width').max);
    $('first-year').textContent = years[0];
    $('last-year').textContent = years[1];
    showTreeStatus();
    populateGroups();
    const window = windowYears();
    const bounds = L.latLngBounds([]);
    const showImprecise = $('imprecise-ranges').checked;
    for (const feature of data.people.features) {
      const p = feature.properties;
      if (inWindow(p, window) && visible(person(p), showImprecise || !imprecisePoint(p))) bounds.extend(point(feature));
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
        if (toggle.value === 'bubbles') bubbles.clear();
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
  $('data-options').hidden = sample;
  $('private').checked = !sample && queryParams.get('private') === '1';
  $('group-mode').value = queryParams.get('groups') === 'community' ? 'community' : 'lines';
  $('root-form').addEventListener('submit', search);
  $('clear-root').addEventListener('click', () => load(''));
  $('private').addEventListener('change', () => {
    if (!$('private').checked && data) {
      clearTimeout(animation);
      animation = undefined;
      for (const layer of Object.values(layers)) layer.clearLayers();
      bubbles.clear();
      active.clear();
      activeFocus.clear();
      $('move-hint').hidden = true;
      setFocus(null);
      data = undefined;
      people.clear();
      sortedGroups = [];
      availableGroups = [];
      groupIds.clear();
      disabledGroups.clear();
      cachedShapes = new WeakMap();
      histogram = undefined;
      populateGroups();
      const canvas = $('histogram');
      canvas.getContext('2d').clearRect(0, 0, canvas.width, canvas.height);
      canvas.title = '';
    }
    load();
  });
  $('group-mode').addEventListener('change', () => load());
  $('distance').addEventListener('input', () => {
    requestedDistance = maxDistance = +$('distance').value;
    applyRelationshipFilter();
  });
  $('include-in-laws').addEventListener('change', applyRelationshipFilter);
  $('group-query').addEventListener('input', populateGroups);
  $('imprecise-ranges').addEventListener('change', () => {
    clearBubbleTrails();
    if (data) {
      countDecades();
      drawHistogram();
    }
    queueRender();
  });
  $('clear-focus').addEventListener('click', () => setFocus(null));
  $('check-none').addEventListener('click', () => checkGroups(false));
  $('check-all').addEventListener('click', () => checkGroups(true));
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
