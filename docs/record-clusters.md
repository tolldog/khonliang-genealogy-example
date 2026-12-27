# Record and family clustering

Clusters are research leads, not changes to the GEDCOM or assertions that two people are identical. All tools work on the selected tree, its local overlay, and its queued source hits.

- `cluster_records(mode, scope='all', xref=None, surname=None, place=None, start=None, end=None, threshold=None)` rebuilds a saved view for the current snapshot. Use `identity` to review duplicate profiles and candidate records, or `community` to group families. The other scopes are `person`, `surname_line`, and `place`.
- `observation_matches(xref, limit=25)` ranks source hits and evidence for a person and shows the individual scoring components. This is a shortlist for the fit judge, not the judge's verdict.
- `cluster_tasks(sync=True)` previews or queues possible duplicate profiles and merged identities. Sync preserves existing task IDs and manual dispositions and prioritizes the least confident cases first.
- `family_groups(xref=None, surname=None, affinal_hops=2, start=None, end=None)` shows marriage-linked and nearby families, marriages, approximate centers, open tasks, and records worth reviewing. Supply either `xref` or `surname`. The default two affinal hops can reach a spouse's birth family and a sibling's spouse's birth family; connected generations of the same paternal line do not consume an affinal hop. Marriage can bridge a long distance. A proximity-only link requires overlapping periods and dated locations within 25 km by default.
- `ancestral_groups(xref, max_generations=12)` shows the surname lines feeding into a descendant's pedigree, including maternal lines. Each group identifies where the line enters the pedigree, which ancestor couple contributed it, its search keys, and which candidate records or tree fragments reached the descendant through that path.

## Reading the scores

The default identity threshold is **0.70**. The score uses a weighted geometric mean of spelling (**0.25**), time (**0.30**), location (**0.25**) and relatives (**0.20**). Dates get the largest weight because same-name relatives can otherwise look identical; a small value in any observed component is harder to compensate for than in a weighted sum. Missing components, including country-only places, are omitted and the remaining weights are normalized. A date outside a known lifespan, incompatible sex, two participants in the same record, or a refuted identity prevents a link rather than just reducing the score.

Candidates must share a phonetic surname block or a given-name equivalence plus a surname typo block, have compatible birth decades (intervals within 20 years), and share a country or be within 300 km. Census age uncertainty widens for early and rounded ages. Dated presences and migration boundaries decide which location to compare; a person does not have to stay in their birthplace. A woman's surname forms follow the known marriage chronology, without discarding her maiden name. Spouse evidence is compared only for the relevant marriage period.

Community groups carry combined surname and place searches for wills, deeds, witnesses, sponsors, and guardianships. An attached or textually matched fragment is a candidate extension only; confirm the underlying person and relationships before importing anything into the tree.
