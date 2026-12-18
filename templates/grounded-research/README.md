# grounded-research

## What it is

Ground once, fan out analysis. The orchestrator does a small, controlled set of web
searches up front, writes one cited corpus, and then fans N analysis workers out over
that same corpus. The workers never touch the web.

This is the search-efficient inverse of "N workers each search the web". A worker that
searches on every step can fire dozens of searches per run, hit rate limits mid-run and
cite pages nobody vetted. Grounding once means one small set of searches per research
question, and a single source list you have read yourself.

## How it differs from `research-with-proof`

- `research-with-proof` proves a claim **by code**: workers search and cite, and a proof
  task's check executes the claim (a script that prints `PROOF OK`).
- `grounded-research` proves a claim **by citation from a source list you have vetted**:
  workers may cite only URLs from your corpus, and the check fails any report that cites
  a URL the corpus does not contain.

Use `research-with-proof` when the claim can be run. Use `grounded-research` when the
claim is about the world (markets, competitors, policy, landscape) and the best you can
do is trace every statement to a source you checked.

## When to use

- Research, market, landscape or prediction briefs where the web data can be gathered
  up front (most of them).
- When you want source control: you vet the citations once, so no worker can slip in a
  hallucinated URL.
- When the analysis has parallel slices (per competitor, per dimension, per question)
  worth fanning out. A single reasoning answer is not swarm-worthy: ground and write it
  yourself.

When the research is too broad to gather up front, workers must search live; use
`research-with-proof` or `competitive-teardown` instead.

## The flow

1. **Ground (orchestrator).** Run a handful of targeted searches and page reads, one
   small set per research question, not per worker. Vet the sources.
2. **Write the corpus.** Put the findings and every source URL into one `corpus.md` at
   `{{CORPUS_PATH}}`, an absolute path every worker can read (outside any task worktree).
   Give each fact its URL on the same line.
3. **Fan out analysis.** Each worker reads the corpus as its source material and writes
   its slice to `report.md`, citing corpus URLs exactly. The instructions live in the
   spec; the corpus is only material.
4. **Verify.** `checks/grounded-analysis.py` cross-references every URL in the report
   against the corpus. One URL that is not in the corpus fails the task and is named in
   the check output. It also enforces a minimum number of corpus citations and words.
5. **Synthesize.** The orchestrator writes the final answer from the analysis slices.

## Fill in

| Placeholder | What goes there |
|---|---|
| `{{TOPIC}}` | Short topic slug for the run name. |
| `{{WORKDIR}}` | Absolute scratch dir where Ringer creates task directories. |
| `{{ENGINE}}` | A plain engine: `codex` or `opencode`. No web tools are needed. |
| `{{MODEL}}` | For `opencode`, `openrouter/<model-id>`; delete the field for `codex`. |
| `{{CORPUS_PATH}}` | Absolute path to the `corpus.md` you wrote in step 2. |
| `{{CHECK_SCRIPT_PATH}}` | Absolute path to `templates/grounded-research/checks/grounded-analysis.py`. |
| `{{ANALYSIS_KEY}}` | Stable task key per analysis slice. Copy the task once per slice. |
| `{{ANALYSIS_INSTRUCTIONS}}` | What this slice must analyse, self-contained. |
| `{{MIN_CORPUS_URLS}}` | Minimum corpus URLs the report must cite (for example 2 or 3). |

## Notes

- URL matching is exact after light normalisation (scheme, trailing slash, trailing
  punctuation and `#fragment` dropped; host lowercased). Bare `www.` citations are checked too;
  citations with neither a scheme nor `www.` (`example.com/page`) are not, because that
  shape also matches ordinary text such as `Node.js/Deno`. A deeper path on a corpus domain does not count; add that exact URL to
  the corpus if workers should cite it.
- The corpus is the single source of truth: fix a bad source once and every downstream
  analysis inherits the fix on the next run.
- Cheap models do well here because the hard part (finding and vetting sources) is
  already done. Mind the privacy of the corpus before you send it to a free model.
