# Graph clusters

A tree contains more than family relationships. Graph clusters group people by:

- **Place and decade:** births, deaths, or residences in the same county-level place and decade. A US city–state pair does not establish a county; include the county or equivalent district in the place. Outside the US, a four-part locality uses the two components before the country. Multiple kin components identify a possible friends, associates, and neighbors (FAN) group. Kinship paths can go through people outside the cluster (up to four links by default; change this with `--kin-hops`).
- **Shared record:** the same source and page, or the same Ancestry APID (database and record ID). Citations without a page or APID, authored trees, compiled family indexes, and groups with more than 12 people are excluded. Family-event citations count for the spouses.
- **Name set:** similar full-name patterns among couples, their children, and the couple's parents, using surnames as recorded (including maiden names). Families can match through three distinct full names, or through both partners' names with a decade in common. Common given-name and surname spelling variants can match. A profile already in both families doesn't count toward the three-name threshold. Siblings with matching given names and births within two years are also flagged.

The report flags kin with no recorded county and decade in common, duplicate names, and people whose co-citers span separate kin groups. When reporting multiple kinds, each kind gets at most an equal share of the limit, rounded up. These are leads, not proof of a bad relationship or a merged identity. Search keys combine a dated place with three or four usable names spanning at least two surnames, when available.

```sh
python -m genealogy_agent.graph_clusters --config config.yaml --tree example --kind place_decade
python -m genealogy_agent.graph_clusters --config config.yaml --anomalies --json
```

Omit `--tree` to use the configured default. Repeat `--kind` to select multiple kinds of clusters. The CLI reads the GEDCOM snapshot. When calling `TreeGraph` from Python, pass supported, confirmed, or refuted overlay assertions to analyze a revised view without changing the original tree. Parent–child edges in the view are reported as `parent_of`, even when the overlay supplies `child_of`.

In MCP or on the bus, use `graph_clusters` to filter by kind, cluster size, place, or decade, and
`graph_anomalies` to filter anomaly kinds. Both use the selected tree's reviewed overlay
relationships. `tasks_sync` includes anomaly checks by default and attaches FAN search keys from
the affected people's place-and-decade clusters. Duplicate-profile and record-split checks rank
by the least confident relationship touching the affected people. A kin location gap is queued
only if its subject has a weak, doubtful, or conflicted relationship, and ranks below that
relationship check. `kin_place_gap_limit` defaults to 150 per sync.
