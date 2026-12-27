# Space-time visualizer contract

Engine repo: ~/dev/khonliang-genealogy-example (Python 3.10+ compatible, stdlib only for the server; no new Python deps).
Branch: feat/spacetime-visualizer (one shared worktree: ~/dev/khonliang-genealogy-example-wt-spacetime). Each unit edits ONLY its listed files.

## 1. Data layer (unit Backend): `genealogy_agent/spacetime.py`
`build_layers(workflow, *, root=None, start=None, end=None, include_inferred=True, min_confidence=0.0, include_private=False, group_mode="lines", max_distance=6) -> dict`
`person_detail(workflow, xref, *, include_private=False) -> dict`
`search_roots(workflow, query, limit=20) -> list[dict]`  (people matching a name; private people only when include_private)

`build_layers` returns JSON-serializable:
```json
{
  "meta": {"tree": "...", "root": "@I1@|null", "start": 1650, "end": 1950,
           "generated_at": "ISO8601", "people": 1234, "private_excluded": 141,
           "max_distance_present": 2, "colors": {"<group_id>": "#rrggbb"}},
  "persons": {
    "@I1@": {"name": "John Toll", "surname": "Toll", "sex": "M", "birth_year": 1810,
             "death_year": 1860, "groups": ["grp:toll", "nb:12"], "generation": 3,
             "side": "paternal|maternal|null", "distance": 0, "in_law": false}
  },
  "people": {"type": "FeatureCollection", "features": [
     {"type": "Feature", "geometry": {"type": "Point", "coordinates": [lon, lat]},
      "properties": {"xref": "@I1@",
        "event_type": "birth|baptism|marriage|death|burial|residence|census|emigration|immigration|military|probate|other|inferred",
        "basis": "direct|child_birth|spouse|parent|sibling|interpolated|extrapolated|overlay",
        "year_from": 1840, "year_to": 1840, "confidence": 0.95,
        "place": "Lexington, Fayette, Kentucky, USA", "precision": "city|county|state|country",
        "radius_km": 1.0, "site": "St. Paul's|null"}}]},
  "ranges": {"type": "FeatureCollection", "features": [
     {"geometry": {"type": "Point", "coordinates": [lon, lat]},
      "properties": {"xref": "@I1@", "year_from": 1830, "year_to": 1860,
                      "radius_km": 12.5}}]},
  "moves": {"type": "FeatureCollection", "features": [
     {"geometry": {"type": "LineString", "coordinates": [[lon, lat], [lon, lat]]},
      "properties": {"xref": "@I1@", "from_year": 1830, "to_year": 1835,
                      "km": 640.2, "from_place": "...", "to_place": "..."}}]},
  "neighbourhoods": [
     {"id": "nb:12", "center": [lon, lat], "radius_km": 25, "start": 1780, "end": 1820,
      "members": ["@I1@"], "families": 3, "surnames": ["Toll", "Thomas"]}],
  "groups": [
     {"id": "grp:toll", "label": "Toll", "kind": "surname_line|affinal|community",
      "surnames": ["Toll", "Tolle"], "generation": 0, "side": "paternal", "ahnentafel": 1,
      "members": ["@I1@"], "start": 1720, "end": 1976, "color": "#rrggbb"}]
}
```
Rules:
- Coordinates [lon, lat] (GeoJSON order), rounded to four decimal places. Omit points without coordinates (count them in meta.unlocated). Confidence is rounded to two decimal places.
- Each feature refers to its person by `xref`; use `persons[xref]` for display, group membership and ancestry metadata. Birth and death years may be null.
- `start`/`end` filter by year overlap; years may be null when unknown (omit those features).
- With a root, relationship distance is 0 for the root and their direct ancestors and descendants, 1 for their siblings (including half-siblings), and increases by one per generation of collateral descent. Use the shortest blood path. Spouses also qualify at their blood relative partner's distance; `in_law` is true only when this is the shortest path and no blood path ties it. In-law links are not followed further.
- `max_distance` defaults to 6 and is clamped to 0–10. People beyond the cutoff or without a qualifying path are absent from all layers and member lists. `meta.max_distance_present` is the largest distance in `persons` (0 if empty). Without a root, the cutoff is ignored, distances and `meta.max_distance_present` are null, and `in_law` is false.
- Groups: when `root` is given, use `ancestral_groups(root)` (descendant-centric surname lines with junction generation, side and ahnentafel). A line whose junction is private remains visible if it has public members, without identifying the junction person. Identical groups by kind and visible membership retain the lowest ahnentafel. Without a root, `group_mode="lines"` shows paternal surname lines; `"community"` shows community and affinal family groups.
- Neighbourhoods come from `neighbourhoods`, ranges and moves from `home_ranges` and `migrations`, and points from `person_presence` (one row per direct event plus inferred rows when enabled).
- Colors: deterministic per group id (stable hash → HSL → hex), returned in meta.colors and group.color.
- Privacy: `privacy.classify`. When include_private=False, private people are excluded from `persons`, every layer and every member list (count in meta.private_excluded). A private `root` still scopes the map to their ancestry. When True, private people are included (localhost-only server).
- Performance: < 2 s for the whole real tree (~2k people); cache per (snapshot hash, args) in-process.

`person_detail`: {xref, name, birth, death, presence timeline (probable_locations), home_ranges, groups, parents/spouses/children (xref + name), weakest link grade}.

## 2. HTTP server (unit Server): `genealogy_agent/spacetime_server.py`
- stdlib `http.server.ThreadingHTTPServer`, bound to `visualizer.host` (default 127.0.0.1), port `visualizer.port` (default 8796).
- Routes:
  - `GET /` → 302 to `/spacetime/`
  - `GET /spacetime/` and its static assets from `genealogy_agent/web/spacetime/`
  - `GET /api/spacetime/layers?root=&start=&end=&inferred=1&min_confidence=&private=0&groups=lines&distance_max=6` → build_layers (`groups=community` selects whole-tree community groups; `distance_max` sets `max_distance` and must be an integer from 0 to 10, otherwise 400)
  - `GET /api/spacetime/person?xref=` → person_detail
  - `GET /api/spacetime/search?q=&limit=` → search_roots
  - `GET /api/spacetime/health` → {"ok": true, "tree": ...}
  - JSON content type, gzip when the client accepts it, 400 on bad params, 404 unknown xref, no directory listing, path traversal blocked.
- `start_visualizer(workflow_factory, config) -> server` runs in a daemon thread; `workflow_factory()` returns the current ResearchWorkflow (so reloads are picked up).
- Started from the bus agent when `visualizer.enabled` is true (default false); add `visualizer: {enabled: true, host: 127.0.0.1, port: 8796}` to deploy/config.tolltop.yaml; document access via `ssh -L 8796:localhost:8796 tolltop-ai` then http://localhost:8796/.

## 3. Front end (unit Frontend): `genealogy_agent/web/spacetime/{index.html, app.js, app.css, sample-layers.json}`
- No build step. Leaflet 1.9 from unpkg (pinned version + SRI) and OSM tiles (attribution shown). No other libraries.
- Loads `/api/spacetime/layers` (falls back to `sample-layers.json` when opened with `?sample=1`).
- Time slider: a dual-handle window (from–to years) plus a single "current year" play mode with a configurable window width (e.g. ±10 years) and speed; a histogram strip of event counts per decade under the slider.
- Spatial groupings: neighbourhoods as translucent circles; family groups as colored point clusters (convex hull or circle per group per time window); home ranges as circles scaled by radius_km; moves as curved arcs with direction arrows. Layer toggles for each.
- Group panel: list of groups (label, surnames, generation, side, member count) with checkbox filter, color swatch, "focus" (fit bounds). Root picker: search box → `/api/spacetime/search`, then reload with root.
- Click a point/range → side panel with `/api/spacetime/person` details.
- Inferred points dimmed (opacity by confidence); precision shown as a halo (radius_km).
- `sample-layers.json`: SYNTHETIC data only (invented names and places), matching the contract above, ≥3 groups, ≥2 neighbourhoods, ≥3 moves, years 1700–1900.
