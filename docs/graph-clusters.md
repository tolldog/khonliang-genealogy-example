# Graph clusters

A tree contains more than family relationships. Graph clusters group people by:

- **Place and decade:** births, deaths, or residences in the same county-level place and decade. Places are folded to lowercase, accents and US country labels are removed, and the last two remaining place components are used as the county-level key. A state-only place won't form a county cluster. Multiple kin components identify a possible friends, associates, and neighbors (FAN) group.
- **Shared record:** the same source and page, or the same Ancestry APID (database and record ID). A collection citation with no page or record ID is not a shared record. Family-event citations count for the spouses.
- **Name set:** similar full-name patterns among couples, their children, and the couple's parents, using surnames as recorded (including maiden names). A match needs at least three distinct names in common and at least 50% overlap relative to the union of both name sets. Small spelling variations can match, and repeated names across generations are reported. Profiles already shared by both families don't count as duplicate evidence.

The report flags kin with no recorded county and decade in common, duplicate name sets, and people whose co-citers span separate kin groups. These are leads, not proof of a bad relationship or a merged identity. Search keys combine a dated place with three or four usable names spanning at least two surnames, when available.

```sh
python -m genealogy_agent.graph_clusters --config config.yaml --tree example --kind place_decade
python -m genealogy_agent.graph_clusters --config config.yaml --anomalies --json
```

Omit `--tree` to use the configured default. Repeat `--kind` to select multiple kinds of clusters. The CLI reads the GEDCOM snapshot. When calling `TreeGraph` from Python, pass supported, confirmed, or refuted overlay assertions to analyze a revised view without changing the original tree. Parent–child edges in the view are reported as `parent_of`, even when the overlay supplies `child_of`.
