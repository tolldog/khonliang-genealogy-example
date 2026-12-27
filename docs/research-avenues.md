# Research avenues

Research avenues turn evidence already in a GEDCOM into ranked leads. Each lead
explains what the tree records, suggests collections or repositories to check,
and gives search queries to start with. The planner does not search those
collections or change the tree. A lead is not proof of a fact or relationship.

```bash
genealogy avenues family.ged "Ada Example" --generations 8 --limit 20
genealogy avenues family.ged --kinds conflict,dead_end --json
GEDCOM_FILE=family.ged python -m genealogy_agent.tool avenues "Ada Example"
```

MCP clients can call `research_avenues(name="Ada Example", kinds="conflict,dead_end")`.
Use `format="json"` for structured results. The CLI, module command and MCP tool
all default to 12 generations and 25 leads. Omit the name to scan the entire
tree. With a name, only direct ancestors are assessed; parents are generation 1,
and an ancestor appearing on several branches is counted at their nearest
relationship to the root.

## Kinds and priority

| Kind | When it appears | Base score and adjustments |
| --- | --- | --- |
| `conflict` | Vital dates or linked parent/child dates are inconsistent or imply an exceptional age. Check the relationship before extending the line. | 0.90 + 0.01 per distinct issue, up to +0.03 |
| `immigrant` | A birth place and a later residence or death place are on opposite sides of the US border. | 0.76 |
| `dead_end` | The person has no parents linked in the tree. | 0.55; +0.08 for known birth year and place, −0.10 for a birth before 1650, −0.12 if no place is known |
| `census_gap` | A US federal census year between 1850 and 1950 is compatible with the available dates and places, but no residence or census entry is dated to that year. | 0.43 + 0.025 per missing year, up to +0.20 |
| `unsourced_vital` | A recorded birth or death date or place has no citation attached to that event. A general citation on the person does not count. | 0.42; +0.04 if both events are uncited |
| `missing_vital` | The birth year cannot be read, or the person was born more than 110 years ago and has no death date. | 0.35 |
| `surname_line` | A paternal line ends at a man with no recorded father. Search one-name studies, surname DNA projects, and compiled paternal trees. | 0.70 |

A scoped lead adds `0.08 / generation`; whole-tree leads get no generation bonus.
Scores are rounded to three decimal places and capped at 1. Higher scores come
first; ties go to the nearer ancestor, then GEDCOM xref and kind order as listed
above. Markdown groups the ranked leads by kind and gives a count of the
returned leads. JSON preserves their overall rank and includes details such as
`missing_census_years`.

The census check uses recorded years, not exact dates: a person is eligible from
their recorded birth year through their death year, or for fewer than 100 years
after birth if their death year is unknown. Dated geography constrains the
suggestions: a move between dated foreign and US evidence may have happened
anywhere in that interval, while a dated foreign residence can interrupt US
coverage. The 1890 census mostly did not survive; check the surviving
fragments or substitutes such as state censuses and city directories. Place
matching is heuristic; ambiguous or unfamiliar places may need manual review.

## Suggested collections

| Region or evidence | Where to look |
| --- | --- |
| United States, when plausibly resident and alive | Federal census (1850+ names household members; 1880+ identifies relationships), county probate and wills, land deeds, marriage registers, church records, newspapers and obituaries, Find a Grave and BillionGraves. |
| United States, appropriate dates | State death certificates (start dates vary; often around 1900–1920), SSDI (strongest from 1962), WWI draft registrations (men born about 1872–1900), WWII Fourth Registration (men born 1877–1897), and Revolutionary War pensions or bounty-land files for likely service-age men. |
| Immigration | Passenger and border-crossing records, naturalization declarations and petitions (check county/local courts before 1906 and federal records after), origin-country emigration registers, and 1900–1930 US census immigration columns where applicable. For plausible Pennsylvania arrivals in 1727–1808, check Strassburger & Hinke's *Pennsylvania German Pioneers*. |
| Germany, including Palatinate, Baden-Württemberg and Kraichgau | Protestant Kirchenbücher on Archion, Catholic registers on Matricula, Ortsfamilienbücher, and the regional Staatsarchiv's emigration files. |
| Switzerland | Parish registers in the cantonal Staatsarchiv; Bürgerort and municipal family registers. |
| France, Alsace and Flanders | French departmental archives for *registres paroissiaux* and *état civil*; Belgian State Archives for Belgian Flanders; municipal registers and notarial records. |
| England, Ireland, Scotland and Wales | Parish and civil records, census returns, probate and land archives. |
| Other or unresolved places | Start with local parish registers, civil registration and archive catalogs. |
| Conflicting dates or parent links | Re-check the tree's attached citations and the original documents for both people. Look for documents that identify the child and parent together. |
