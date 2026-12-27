# Relationship verification

The verifier reviews relationships **as recorded in the GEDCOM**. Use it to decide which edges to
research first, especially where a single incorrect parent could redirect an ancestral line. It does
not inspect external record images or change the tree.

## How scores work

Both parent–child and spouse edges start at 0.55: inclusion in a tree is weak evidence. For each
signal, multiply its value (−1 to +1) by its weight and add the product to the prior's log-odds:

```text
z = log(0.55 / 0.45) + sum(signal.value * signal.weight)
score = 1 / (1 + exp(-z))
```

Missing evidence contributes zero. A tree-only claim is not missing evidence: it is a claim that
lacks independent documentary support and is scored accordingly. A citation's tier is estimated
from the collection title. Original records get 1.0, derivative records (including web indexes and
transcriptions) 0.6, authored sources 0.15, and unclassified sources 0.3. User-submitted trees stay
authored even when found through an online tree index. Repeated citations do not increase the
best-source tier contribution.

| Edge | Signal | Weight | What affects the score |
| --- | --- | ---: | --- |
| Parent–child | `parent_age` | 0.55 | +1 for maternal ages 18–40 or paternal ages 20–50 (18–50 if role unknown); −0.5 for otherwise allowable ages under 16; +0.45 for other allowable ages. |
| Parent–child | `place` | 0.45 | Compare the child's birthplace with the parent's dated birth, death, or residence within 15 years. +1 for a shared US state or exact normalized place (except country-only US); +0.35 for a country-only match; −0.35 for incompatible jurisdictions if no positive match. |
| Parent–child | `surname` | 0.30 | Paternal surname only: +1 exact ignoring case and diacritics, +0.45 one insertion/deletion/substitution away, −0.55 otherwise. |
| Parent–child | `sibling_spacing` | 0.35 | −1 if the closest sibling is over 20 years away; otherwise +1 inside the siblings' birth span ±3 years, −0.45 outside it. |
| Parent–child | `documentary_support` | 1.55 | Highest source tier weight among the child's birth citations and the parent's name or residence/census citations. −1 if they are all user-tree citations, or if there are only general person citations and those are all user trees. |
| Spouse | `marriage_recorded` | 0.45 | +0.5 for a recorded marriage date and +0.5 for a recorded place. |
| Spouse | `marriage_age` | 0.50 | +1 if both recorded ages at marriage are at least 14, +0.5 if only one is known and at least 14, −1 if either known age is 10–13. |
| Spouse | `spouse_age_gap` | 0.40 | −1 for a birth-year gap over 30 years. The gap is a reason to check identities, not a contradiction in itself. |
| Spouse | `shared_children` | 0.30 | +1 if the family links at least one child to the spouses. |
| Spouse | `marriage_citations` | 1.55 | Highest source tier weight among family marriage citations; −1 if they are all user-tree citations. |
| Both | `census_co_residence` | 1.05 | +1 for the same year and normalized place in both residence lists. Place normalization folds case and diacritics, strips `County`, and expands US country aliases and state abbreviations. |
| Both | `same_record_page` | 1.35 | +1 if both people cite the same nonempty page for the same source or Ancestry database ID. Authored sources do not count. Use +0.55 instead when co-residence already contributes. |
| Parent–child | `parent_born_too_late`, `parent_age_conflict`, `parent_died_too_early` | 0 (cap) | A child born in or before the parent's birth year; a parent under 12, a father over 60, or a mother over 52; a mother dead before the birth year, or a father dead more than a year before it. |
| Spouse | `marriage_age_conflict`, `marriage_after_death` | 0 (cap) | A spouse under 10 at the recorded marriage, or a marriage dated after a spouse's death year. |

Hard conflicts apply a score cap of 0.15 even when other signals are strong. They indicate that the
link **or its dates** need investigation. Otherwise a score of 0.80 or higher is **strong**, 0.60 to
under 0.80 is **moderate**, 0.40 to under 0.60 is **weak**, and below 0.40 is **doubtful**. An edge
with a hard conflict is always **conflicted**.

## Reading the report

The histogram counts the returned edges, after any filters or limit. Edges appear weakest first.
With a root selected, only links in the requested ancestral generations and spouse links in those
same families are included. Collateral children and unrelated marriages are not included.

Questions turn gaps and contradictions into record searches. For example, if a child predates a
proposed parent, compare their birth or baptism records and look for a same-name relative in an
earlier generation. When two residences coincide, look at the original household listing: a common
page or place can contain multiple households, and the record may not identify the relationship.

## Limitations

Scores are not calibrated probabilities, and a strong score is not proof. The verifier sees only
GEDCOM dates, links, places and citation metadata. A title can misrepresent whether the cited item
is an image or an index; several facts can come from the same document; and an index, residence,
shared surname or marriage mention need not name the relationship being scored. Conversely, a real
relationship can be uncited or carry a variant name, an adoptive relationship, a migration, or a date
error. Year-only comparisons use the first year parsed from a date and do not resolve ranges, date
qualifiers, or precision within a year.

Before accepting or changing a link, apply the [Genealogical Proof Standard](https://bcgcertification.org/ethics-standards/):
conduct reasonably exhaustive research, cite sources, analyze and correlate the evidence, resolve
conflicts, and write a reasoned conclusion.
