# Judge whether a record fits a person

Use the bus skill or MCP tool `judge_person_fit` with an `xref` or `name` and, when needed,
`tree`. The default search checks all loaded trees and overlay evidence. Pass `records` for
ad-hoc candidates and `external_hits` for hits already retrieved elsewhere. These tools do
not fetch new external hits. Python callers can pass `sources=()` to judge supplied records
only. For example, this bus payload compares one synthetic census lead:

```json
{
  "xref": "@I1@",
  "sources": [],
  "records": [
    {
      "name": "Bill Smith",
      "date": "1880",
      "age": 40,
      "place": "Albany County, New York",
      "household": [{"name": "Ada Smith", "role": "spouse", "age": 37}]
    }
  ],
  "max_candidates": 10,
  "votes": 1,
  "record": false
}
```

Names can be variants or typos. The judge uses vital dates, historical place proximity when
available, and relatives to rank the candidates before sending at most `max_candidates`
(default 25) to the model. It considers maiden and married names against the marriage timeline
and includes the couples' children in the comparison. When the place index is available, the
judge compares dated records against the target's home ranges for that period, not merely the
last known home. Without usable geographic data it falls back to place labels and never applies
a distance penalty based on guessed coordinates.

Read `fit`, `score`, `agreements`, `conflicts`, `reasons`, `questions`, and `route` together. A
record outside the person's known lifespan is rejected without calling the model. A `different`
verdict cannot score above 0.15, a name-only fit cannot score above 0.5, and a place more than
300 km outside all documented home ranges for its period cannot score above 0.4. `votes` above
1 averages independent samples and reports the fraction agreeing on the most frequent verdict.
A malformed result is retried once; a second failure is marked `unparsed`. Transport failures
are marked `unavailable`. Cached results are reused until the target profile, candidate, model,
route, vote count, or prompt version changes.

`record=true` saves `same_person` leads with scores of at least 0.75 as **proposed** assertions,
with evidence where available. The saved assertion confidence is at most 0.6 because the model
is not independent evidence. `fit_review(task_id)` appends the ranked summary to the task notes
without changing the task status or saving assertions.

## Model and privacy configuration

```yaml
ollama:
  url: http://localhost:11434
  models:
    fit_judge: qwen2.5:7b
  fit_judge_concurrency: 2
  fit_judge_timeout: 120
fit_judge:
  remote_model: ""
  remote_url: ""
```

Local Ollama is the default. On a synthetic three-record comparison at 4,096 tokens of context,
`qwen2.5:7b` occupied 4.77 GiB entirely on the 11 GiB RTX 2080 Ti. `qwen3:14b` occupied 9.41 GiB
of GPU VRAM and 10.10 GiB total, so it was only partly GPU-resident and took longer. It can be
selected explicitly when the greater VRAM and latency cost is acceptable.

Remote judging is off unless `fit_judge.remote_model` and an Ollama-compatible
`fit_judge.remote_url` are configured. It is restricted to structured tree comparisons where the
target, every candidate, and their included relatives all have a recorded death or were born at
least 100 years ago. Unknown people, unchecked name assertions, free text, and external or ad-hoc
records stay local. The returned route identifies `local`, `remote`, or `deterministic` judgments.
