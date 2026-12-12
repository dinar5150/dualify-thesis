# Dataset v4 pilot evaluation

**Date** 2026-12-12

**Environment** CPython 3.14.4, Z3 4.16.0.0, original Dualify oracle `7ffd1ae37822096d5b7b573785ee46e877903185`

**Scope** 50 hand-authored training tasks with 100 Single conversational records. Each task contributes a specification channel and a code channel.

## Dataset composition

| Difficulty | Exact | Property | Total |
|---|---:|---:|---:|
| Easy | 11 | 4 | 15 |
| Medium | 16 | 9 | 25 |
| Hard | 6 | 4 | 10 |
| Total | 33 | 17 | 50 |

The exact/property split is **66% / 34%**. Difficulty is an authoring label. Easy tasks have a direct relation or one decision. Medium tasks compose rules, operate on a structured value, or quantify over a small collection. Hard tasks combine guards, interacting constraints, several operations, or quantifiers. Difficulty was assigned by contract structure without model performance data.

| Semantic family | Easy | Medium | Hard | Exact | Property | Total |
|---|---:|---:|---:|---:|---:|---:|
| Resource accounting | 2 | 2 | 1 | 2 | 3 | 5 |
| Tiered adjustments | 1 | 2 | 0 | 2 | 1 | 3 |
| Decision policies | 4 | 1 | 0 | 2 | 3 | 5 |
| Integer batching | 2 | 3 | 1 | 5 | 1 | 6 |
| Real measurements | 2 | 3 | 1 | 5 | 1 | 6 |
| Text protocols | 2 | 3 | 2 | 5 | 2 | 7 |
| Sequence routing | 1 | 4 | 1 | 5 | 1 | 6 |
| Choice guarantees | 1 | 1 | 0 | 0 | 2 | 2 |
| Homogeneous records | 0 | 4 | 1 | 4 | 1 | 5 |
| Batch predicates | 0 | 2 | 3 | 3 | 2 | 5 |

## DSL coverage

Counts are by task and can overlap. Type counts include inputs and return values. Operator counts use the gold ASTs.

| Type or operation | Tasks | Verified examples |
|---|---:|---|
| `int` | 31 | Signed values, domains, offsets and bounded choices |
| Integer arithmetic | 22 | Inspection counting, transfer conservation and resource drawdown |
| `bool` | 23 | Decisions, input flags and controlled permission |
| Explicit Boolean connectives | 25 | Mandatory and discretionary outcomes, branch guards |
| `If` | 12 | Fees, defaults, orientation and record repair |
| `float` as Z3 `Real` | 6 | Calibration, gain, signed residual and a real interval property |
| Integer division `//` | 3 | Complete checkpoints, installments and page coordinates |
| Real division `/` | 2 | Nonzero scale and positive gain |
| Modulo `%` | 4 | Signed cycle slots, reserved pools, parity and page offsets |
| Homogeneous lists | 10 | Integer buffers and Boolean station flags |
| Homogeneous tuples | 8 | Fixed-width integer, Boolean and real records |
| `str` | 7 | Framing, marker policy, guarded rotation and label recognition |
| `Length` | 20 | Collection and string bounds |
| Indexing | 13 | Explicit positions, tuple fields, characters and quantified indices |
| `Concat` | 12 | Records, edge windows, conditional string assembly |
| `Extract` | 6 | Packet windows, interior labels and string slices |
| `Contains` | 2 | String membership in gold, plus typed sequence membership in an equivalent control |
| Bounded `ForAll` | 3 | Ceiling, floor and dispatch readiness |
| Bounded `Exists` | 3 | Opposed state, adjacent drop and any matching probe |

The return types are 19 integers, 12 Booleans, 5 reals, 5 strings, 3 lists and 6 homogeneous tuples. String collections are outside this pilot. The Real checks use exactly representable concrete samples in the intended Z3 abstraction. They provide no evidence about IEEE 754 behavior on arbitrary inputs. [Dataset v4 specification](../../../docs/research/dataset-v4.md)

## Validation results

| Check | Result |
|---|---|
| Existing regression suite | **144 passed**, 1 unchanged skip due to a missing historical repo-scan fixture |
| Existing demonstration set | **10/10** admitted with 64 solver queries |
| Pilot v4 validation | **50/50** admitted with 312 solver queries |
| Original checker self-comparison | **50/50** equivalent |
| Alternative formulations | **11/11** equivalent, with at least one per family |
| Same-domain negative control | **50/50** `case_post_code` with a SAT XOR witness |
| Property scope | **17/17** have a witnessed input admitting two distinct returns |
| Finite Python examples | **253** allowed inputs satisfied the gold postcondition and **73** out-of-domain examples raised `ValueError` |
| Conversational export | **100/100** parsed through the existing Single response parser |

The test vectors include empty and singleton collections, exact arity, zero and negative divisors, left and right slice boundaries, signed residues, equality at thresholds, absent and repeated matches, and branches inside and outside policy guards. The verifier compared the Python signature and declared types, executed only the fixed authored snippets, and checked each input and observed result against gold. One direct ground query for `pilot_monitored_drop` timed out. For finite Python examples with bounded quantifiers, the final check instantiates every index in the concrete range before the solver query. This preserves the quantified semantics of the examples, including empty ranges. The symbolic admission and equivalence checks use the original quantifiers and original timeout. The initial timeout is recorded in the machine-readable report.

Both English explanations were reviewed against the intended observable contract. The specification explanation refers to the written requirement. The code explanation refers to guards, branches, and return expressions. Every property implementation has a docstring that states the promised scope, so a deterministic implementation can be read as one permitted choice. The report retains the inputs, Python results, validation decisions and available solver witnesses. [Machine-readable evidence](validation_report.json)

## Duplicate and benchmark review

Pilot tasks were authored before the original benchmark profiles and gold were consulted for the overlap review. The mechanical screen compared contracts with identical multisets of Z3 argument sorts and identical result sorts. It tested sort-preserving argument alignments, first comparing domains by XOR and then comparing postconditions on a shared domain. It also checked postcondition AST shapes after removing argument names and literal values. The intent review covered all ten pilot families and all 40 original benchmark profiles. This combination can flag obvious semantic or template overlap. It cannot certify novelty across arbitrary type encodings, different problem abstractions, or all possible reformulations.

| Screen | All pairs | Sort-compatible pairs | Sort-preserving alignments | Different domains | Different posts on equal domains |
|---|---:|---:|---:|---:|---:|
| Inside the accepted pilot | 1 225 | 26 | 48 | 35 | 13 |
| Accepted pilot against original benchmark | 2 000 | 38 | 62 | 53 | 9 |

The retained set had zero equivalent alignments, unresolved SMT comparisons, or identical literal-blind postcondition shapes in the compatible pairs. Manual checks distinguished graded choices such as ordering readings from unconditional tuple swapping, searching for a single value from a two-sum or rolling anomaly task, and rotating an explicit string window from reversal. A draft near `next_departure` was excluded during this review.

## Rejected versions

The four full drafts and their reasons are saved in `validation_report.json` under `rejected`.

| Draft | Reason | Outcome |
|---|---|---|
| `pilot_uncovered_batches` | Benchmark near-overlap. Ceiling division was too close to the round-up-to-next-multiple mechanism of `next_departure`. | Replaced by a difference of two divisibility counts. |
| `pilot_optional_bypass` | Internal near-duplicate. One flag implied one fixed outcome and left the other case open, the polarity-dual template of another pilot task. | Replaced by a rule conditioned on agreement between two reports. |
| `pilot_isolated_tag_check` | `normalization_changed`. The checker wrapped a computed substring needle in `Unit`. | Replaced by an independent bracket-label recognition task using literal needles. |
| First draft of `pilot_choose_matching_probe` | `invalid_formula`. A symbolic index on the left of equality rewrote the scalar on the right as a subscript. | Rejected formula retained in the report. The accepted version uses equality with the scalar on the left. |

## Export and readiness

Each JSONL line contains `prompt` and `completion` lists with one role/content message each. The completion content is a JSON object with one `candidates` element containing `domain_constraints`, `postcondition` and a brief channel-specific `reasoning`. There is no confidence field. The prompt contains the selected input channel and the signature. Verified compatibility covers the current Single parser and candidate structure. The PEFT trainer and chat template were not exercised because a trainer is not present in this checkout.

**Readiness for 1,000 tasks** — The tested v4 authoring, validation and export path is ready for staged dataset construction in the supported fragment. Use family-level batches and keep full rejection logs, particularly for combined quantifiers, string rewrites, and partial operations. The 50-task pilot is evidence that the path works on these families. It does not estimate the acceptance rate of mass generation. Before a training run, load this exact JSONL with the intended trainer and check chat-template rendering and completion boundaries. Keep the 40 original tasks out of the training and development pools.

The source checker and both original benchmark directories match upstream by Git diff. The pilot uses the existing validator CLI and the current Single parser. This evaluation did not start training.

```bash
PYTHONHASHSEED=0 poetry run python -m experiments.synthetic.audit \
  experiments/synthetic/pilot/dataset_v4_pilot.json
poetry run pytest -q -rs
git diff --exit-code 7ffd1ae -- src/dualify benchmark/lifted benchmark/lifted_auto_eval
```

[50 Dataset v4 tasks](dataset_v4_pilot.json) · [100 Single training records](train_reasoning.jsonl) · [Validation and rejected drafts](validation_report.json)
