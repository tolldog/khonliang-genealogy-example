# Name matching and surname lines

Use `genealogy_agent.names` for person-name comparisons:

- `fold(text)` removes case and accents. Matching also recognizes umlaut digraphs, such as `ü` / `ue`.
- `soundex(surname)` returns the primary [NARA census Soundex][nara] code. `soundex_codes(surname)` adds the alternate code for a recognized particle, such as `Van Deusen` or `VanDeusen`; `Mc` and `Mac` are retained. `dm_soundex(name)` returns the set of Daitch–Mokotoff codes, including branching encodings.
- `given_equivalents(given)` returns normalized spellings of the given name, including nicknames, record abbreviations, and equivalents across languages. `Johann Georg` is indexed under the Rufname `Georg`.
- `name_match(a_given, a_surname, b_given, b_surname, ...)` returns a `NameMatch` with a score from 0 to 1, a `kind`, and `reasons`. An omitted middle name gives a lower score than agreeing given names; initials are weaker still. A name match does not prove identity.
- `name_candidates(given, surname, sex=..., pool=..., min_score=0.25, limit=200)` ranks `(given, surname, sex, item)` pool entries and returns `(item, NameMatch)` pairs. Weak suggestions are for review, not automatic linkage.

## Adding variants

For a spelling you found in a record, add the record as evidence, then call `assertion_add` with `predicate="name_variant"`, the person's GEDCOM xref as `subject`, the surname exactly as recorded as `obj`, and the evidence IDs. Review the claim with `assertion_update`. Only `supported` and `confirmed` claims from the selected tree feed matching and surname-line searches. Proposed or refuted spellings are ignored.

Add generally applicable names to an existing group in `genealogy_agent/names_data.py`, or add a new group if none fits. The first spelling in each given-name group is its search key. Add a synthetic example to `tests/test_names.py`. Use person-specific assertions instead of a global surname group unless the equivalence should apply to unrelated people too.

## Finding paternal lines

Call `surname_lines` in the research workflow, MCP, or bus, optionally with `name` or `xref` and `generations`. It lists paternal lines in the selected ancestry (or whole tree) from oldest to youngest. It returns recorded surname spellings and codes, male given names, places, decades, and search keys for one-name studies, Y-DNA surname projects, and compiled paternal trees. `oldest_proven_generation` counts consecutive explicitly confirmed links from the youngest man; `oldest_recorded_generation` can extend beyond those links. A generation limit or a cycle is not a dead end. Select `surname_line` in `research_avenues` to prioritize actual dead ends.

Each generation also lists recorded wives, their maiden surnames, and known paternal spellings. `affinal_groups` connects the surname groups through dated and located marriages where known. `combined_affinal_keys` pairs both families' surnames with a place and period for searches of wills, deeds, and records that name witnesses.

Use `lines_for(xref, max_generations=12)` to see all distinct paternal lines feeding one person's ancestry, including maternal branches. Each result gives the earliest junction in the searched pedigree: its ancestor couple, generation, ahnentafel number, and side of the person’s ancestry. If a woman’s father is unknown, her recorded maiden surname is still a research lead; it does not establish her father’s identity.

[nara]: https://www.archives.gov/research/census/soundex
