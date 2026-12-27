# Graph clusters

A tree contains more than family relationships. Graph clusters group people by:

- **Place and decade:** births, deaths, or residences in the same county-level place and decade. Places are folded to lowercase, accents and US country labels are removed, and the last two remaining place components are used as the county-level key. A state-only place won't form a county cluster. Multiple kin components identify a possible friends, associates, and neighbors (FAN) group. Kinship paths can go through people outside the cluster (up to four links by default; change this with `--kin-hops`).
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
the affected people's place-and-decade clusters. It ranks them by the least confident
relationship touching any of the affected people, using anomaly strength only for ties.
