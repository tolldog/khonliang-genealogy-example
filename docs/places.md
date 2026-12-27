# Researching by place and period

`people_by_place` finds people with documented or probable ties to a place. Use
`events_by_place` when you need the underlying birth, baptism, marriage, death,
burial, census, or other documented events rather than one result per person.
Both accept country, admin1 (state/province), admin2 (county/district), locality,
inclusive year bounds, and `near=[latitude, longitude, kilometers]`. A radius
query measures distance to the stored point, which may be an administrative
centroid. It does not assume missing coordinates are near the requested point.

```text
people_by_place(country="US", admin1="MD", start=1790, end=1850,
                min_confidence=0.6, sort="grade")
events_by_place(event_type="census", near=[39.0, -77.0, 30], start=1850, end=1880)
place_summary(ancestors_of="@I1@", group="admin1", by="decade")
```

People results use the highest-confidence matching presence. `sort` can be
`confidence`, `year` (earliest first), or `grade` (weakest recorded parent link
first). `include_inferred=false` keeps only documented presences. The ancestor
scope excludes the starting person. Direct and inferred summary counts are
separate: overlapping years are counted once per person, region, and category,
so do not add both categories to estimate unique person-years. Undated results
are included only without year filters; summaries use a null period for
undated-only observations and do not assign them years. One-sided dates such as
`BEF 1850` match the correct side of the boundary, but do not supply a point
year for interpolation or count as open-ended spans of ancestor-years.

## Documented places and hypotheses

One direct row is stored for each placed source event, even when the same person
has several events of the same type in the same year. Rows retain the event
type, date precision, ISO date when known, and a named site such as a cemetery
or church when identifiable. Place precision (`country`, `state`, `county`, or
`city`) is the finest geography actually supplied, not the finest geography
GeoNames can infer. Evidence and assertion values use the same normalizer.
Supported and confirmed place assertions add direct presence; refuting a place
removes the matching observation without changing the GEDCOM.

`probable_locations` shows the dated and undated hypotheses behind a search.
`nearest_presence` picks the closest interval, breaking ties on confidence.
Relatives can supply leads for people with no place of their own. Interpolation,
possible migration windows, and extrapolation are hypotheses rather than new
records. `app.presence` in the application config accepts confidence overrides
(`city`, `county`, `state`, `country`, `child_birth`, `spouse`, `parent`,
`sibling`, `relative`, `interpolated`, `migration_window`, `extrapolated`) and
interval/size overrides (`child_prior_years`, `parent_window_years`,
`childhood_years`, `extrapolation_years`, `home_radius_km`, `move_km`). The index
is refreshed lazily per tree and GEDCOM snapshot and invalidated by changes to
place data, assertions, or settings.

`home_ranges` groups dated, spatially precise places into approximate centers
and radii. Travel, military, probate, and burial events do not define a home
range when residential evidence is available. `migrations` reports dated jumps
whose centers are more than 150 km apart after accounting for uncertainty.
`neighbourhoods` allows nearby observations from different years to overlap.
Each member must be near a common seed and overlap it in time; chains of
nearby towns cannot link distant ranges into one group. Ranges with uncertainty
above twice the search radius (or 30 km, whichever is larger) cannot seed or
join a neighbourhood. Results include
surnames, kin components, and search keys for friends,
associates, and neighbours (FAN). You can also request it as the opt-in
`geo_neighbourhood` kind in `graph_clusters`.

`rank_sources` scores connector declarations by geographical and date overlap,
record density, and presence confidence. The score measures where it makes
sense to look, not whether a record exists. `coverage_report` counts distinct
person-years and people covered by each source, excluding uncertain hierarchy
matches and undated presences. No remote search is performed by either
function. When planning a remote search, the queue uses a relative's inferred
place only if that relative is public, and omits the site name. A public
person without an eligible place can still get
name-only plans for sources with worldwide coverage.

## Install the offline gazetteer

From the checkout, using the agent's Python environment:

```sh
python -m scripts.fetch_gazetteer /path/to/data
```

This downloads the US, GB, DE, CH, NL, AU, FR and BE exports and administrative
code files, and atomically replaces `data/gazetteer/geonames.sqlite`. Keep the
archives and SQLite database out of git. The default data directory for the
lookup is the directory containing `evidence.db`; to use another install, set
`app.gazetteer_db` to the gazetteer SQLite path. Removing a local archive causes
it to be fetched again on the next build. Runtime queries are offline. Without
GeoNames, the hierarchy still works for text filtering and search routing.

Data: [GeoNames](https://www.geonames.org/), [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
Coordinates describe a city point, county centroid, or state centroid, with an
uncertainty radius. State and county centroids are calculated from populated
places, or use the administrative feature's point where population points are
missing. Unresolved city names may use an explicitly labeled administrative
centroid. Ambiguous city matches retain their alternatives and do not claim one
city point. Historical German names are search aliases for modern jurisdictions,
not assertions about historical borders.

## Historical counties

Historical boundaries are not bundled. The `historical_jurisdictions` table in
the evidence database is an extension point for a sourced, dated county alias
whose modern county is known. Use normalized country/admin1/admin2 names,
inclusive start/end years, a normalized `modern_admin2`, and a source citation.
Enter only non-overlapping date ranges with a defensible modern equivalent;
places with no event year do not use these overrides. For split or overlapping
historical counties, do not guess an equivalent—use the
[Atlas of Historical County Boundaries](https://digital.newberry.org/ahcb/)
for research, or import a reviewed dated polygon resolver using this extension
point. Text normalization alone is not a historical boundary lookup.
