"""Build a source-attributed, opt-in copy of the ten frozen author DEV cases."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

from dualify.discovery import _annotation_to_type, _extract_spec_parts, _format_signature

ROOT = Path(__file__).resolve().parents[2]
MANIFEST = ROOT / 'docs/rq1/benchmark-manifest.json'
COMPANION = ROOT / 'docs/rq1/research/autonomous-dev'

# Paraphrases of author prose, linked task by task in autonomous-data.md.
SPEC_CONTEXT = {
    'next_departure': (
        'The buses start departing at timestamp zero. Each bus departs again at regular '
        'intervals of as many minutes as its ID. A departure exactly at the earliest '
        'time is catchable.'
    ),
    'parse_input': (
        'The map is a rectangular grid. The lines run from top to bottom and each '
        'row has the same width.'
    ),
    'determine_column': (
        'The column identifier consists of the final three letters of a boarding pass. '
        'Start with columns 0 through 7 and read the letters from left to right. '
        'L keeps the lower half and R keeps the upper half until one column remains.'
    ),
    'solve': (
        'After the preamble, each number should be the sum of two different values '
        'drawn from the immediately preceding numbers, using a window as long as the '
        'preamble. Find the first number after the preamble that breaks this rule.'
    ),
    'duration': 'The start and end are integer day-of-year values of a booking in one year.',
}

# Input guards are transcribed from source declarations. No reference postcondition
# or held-out helper body participates in constructing generation inputs.
CODE_CONTEXT = {
    'average': 'The author requires at least one number.',
    'next_departure': 'The author requires a positive bus ID and a nonnegative earliest time.',
    'extract_expression': (
        'The author requires a string that starts with an opening parenthesis and has a '
        'closing parenthesis after at least one non-newline character on the first line. '
        'The total counts of opening and closing parentheses must be equal.'
    ),
    'parse_input': 'The author requires at least one row and all rows to have the same width.',
    'determine_column': 'The author requires exactly three letters, each either L or R.',
    'solve': 'The author requires more numbers than the preamble length and no negative numbers.',
    'duration': (
        'The lifted arguments come from Entry. Its constructor accepts start and end '
        'day numbers from 1 through 366 and requires that the start be on or before the end.'
    ),
}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def frozen_records() -> dict[str, dict]:
    records = json.loads(MANIFEST.read_text())['cases']
    dev = {row['benchmark_id']: row for row in records if row['split'] == 'dev'}
    if len(dev) != 10:
        raise ValueError('Expected ten frozen DEV records')
    return dev


def generation_cases() -> list[dict]:
    """Read only the ten manifest-verified DEV Python files, without opening gold."""
    cases = []
    for benchmark_id, record in frozen_records().items():
        path = ROOT / record['input_path']
        raw = path.read_bytes()
        if digest(raw) != record['input_sha256']:
            raise ValueError(f'Input digest mismatch for {benchmark_id}')
        source = raw.decode('utf-8')
        (function,) = ast.parse(source).body
        if not isinstance(function, ast.FunctionDef):
            raise ValueError(f'Expected a lifted function for {benchmark_id}')
        name = function.name
        code = ast.get_source_segment(source, function)
        if code is None:
            raise ValueError(f'Could not extract source for {benchmark_id}')
        spec, context = _extract_spec_parts(function, source.splitlines())
        if context:
            raise ValueError(f'Unexpected extra context for {benchmark_id}')
        corrected_code = code
        if name == 'swap':
            corrected_code = '\n'.join(
                line for line in code.splitlines() if not line.lstrip().startswith('post:')
            )
        if name in CODE_CONTEXT:
            corrected_code = f'# {CODE_CONTEXT[name]}\n{corrected_code}'
        corrected_spec = f'{spec}\n\n{SPEC_CONTEXT[name]}' if name in SPEC_CONTEXT else spec
        cases.append({
            'benchmark_id': benchmark_id,
            'task': name,
            'signature': _format_signature(function),
            'arg_types': {
                arg.arg: _annotation_to_type(arg.annotation, path, arg.arg)
                for arg in function.args.args
            },
            'return_type': _annotation_to_type(function.returns, path, 'return'),
            'original_spec': spec,
            'original_code': code,
            'corrected_spec': corrected_spec,
            'corrected_code': corrected_code,
        })
    return cases


# Reference changes are used only by the offline companion builder.
REFERENCE_REVISIONS = {
    'parse_input': 'restored_author_domain',
    'solve': 'distinct_value_and_author_domain_repair',
    'duration': 'restored_constructor_domain',
    'extract_expression': 'projection_omits_author_domain',
}
REFERENCE_SCOPE = {
    'swap': 'Exact on typed two-component tuples; legacy SMT sequences lose arity.',
    'average': 'Intentional min/max interval on real-valued, nonempty inputs.',
    'csv_first_column': 'Exact prefix before the first comma, in list order.',
    'zipped_pairs': 'Intentional author guarantee of output length only.',
    'next_departure': 'Exact next departure on the declared nonnegative domain.',
    'extract_expression': (
        'Intentional substring property; SMT strictly overapproximates the author domain.'
    ),
    'parse_input': 'Intentional dimensions and flattened length; content unspecified.',
    'determine_column': 'Intentional column range; exact decoded value unspecified.',
    'solve': ('First invalid entry or None for nonnegative values and a positive preamble; '
              'legacy SMT sequences lose the arity of the non-None result.'),
    'duration': 'Exact inclusive duration on ordered day-of-year endpoints from 1 to 366.',
}
PARTIAL = {'average', 'zipped_pairs', 'extract_expression', 'parse_input', 'determine_column'}
SOURCE_LINKS = {
    'next_departure': 'https://adventofcode.com/2020/day/13',
    'parse_input': 'https://adventofcode.com/2020/day/3',
    'determine_column': 'https://adventofcode.com/2020/day/5',
    'solve': 'https://adventofcode.com/2020/day/9',
    'duration': (
        'https://github.com/mristin/python-by-contract-corpus/blob/'
        'aab538be62f549660b18ed1b262dc2534b4ba72e/'
        'python_by_contract_corpus/correct/ethz_eprog_2019/exercise_05/problem_04.py#L1-L75'
    ),
}


def corrected_gold(gold: dict, name: str) -> dict:
    before = list(gold['reference_pre'])
    after = gold['reference_post']
    notes = gold['notes']
    if name == 'parse_input':
        before.append(
            'ForAll([i], Implies(And(0 <= i, i < Length(lines)), '
            'Length(lines[i]) == Length(lines[0])))'
        )
    elif name == 'duration':
        before.extend(['And(1 <= self_start, self_start <= 366)',
                       'And(1 <= self_end, self_end <= 366)'])
        notes += '\n\nCompanion: restored the day-of-year bounds from the Entry constructor.'
    elif name == 'solve':
        before.append(
            'ForAll([n], Implies(And(0 <= n, n < Length(puzzle_input)), '
            'puzzle_input[n] >= 0))'
        )
        notes += (
            '\n\nCompanion: restored the nonnegative data guard from the corpus. '
            'A positive preamble follows the AoC reading of its length as a window size. '
            'The corpus decorators also accept nonpositive preamble lengths. '
            'Compare values, following the puzzle author, profile and implementation.'
        )
        # The same error occurs in the None branch, return branch and minimality clause.
        pieces = after.split('i != j,')
        indices = ('k', 'ret[0]', 'k')
        after = pieces[0]
        for index, piece in zip(indices, pieces[1:], strict=True):
            base = f'{index} - preamble_length'
            after += f'puzzle_input[{base} + i] != puzzle_input[{base} + j],{piece}'
    elif name == 'extract_expression':
        old = 'strict under-approximation of the true domain'
        if old not in notes:
            raise ValueError('Expected the historical extract_expression scope note')
        return {**gold, 'notes': notes.replace(
            old, 'strict over-approximation of the author domain',
        )}
    else:
        return gold
    return {
        **gold,
        'notes': notes,
        'reference_pre': before,
        'reference_post': after,
        'reference_normalized': {'pre': before, 'post': after},
    }


def write_companion(destination: Path = COMPANION) -> dict:
    """Copy all ten corrected inputs and references after checking frozen digests."""
    import yaml

    records = frozen_records()
    data = {'frozen_manifest_sha256': digest(MANIFEST.read_bytes()), 'cases': []}
    for case in generation_cases():
        benchmark_id, name = case['benchmark_id'], case['task']
        frozen = records[benchmark_id]
        source_path = Path(frozen['input_path'])
        gold_path = Path(frozen['gold_path'])
        frozen_gold = (ROOT / gold_path).read_bytes()
        if digest(frozen_gold) != frozen['gold_sha256']:
            raise ValueError(f'Gold digest mismatch for {benchmark_id}')
        original_gold = yaml.safe_load(frozen_gold)
        revised_gold = corrected_gold(original_gold, name)
        if original_gold == revised_gold:
            gold_bytes = frozen_gold
        else:
            gold_bytes = yaml.safe_dump(revised_gold, sort_keys=False, allow_unicode=True).encode()
        documents = {
            'code': (Path('code') / f'{source_path.name}.txt',
                     case['corrected_code'].encode() + b'\n'),
            'spec': (Path('spec') / source_path.with_suffix('.txt').name,
                     case['corrected_spec'].encode() + b'\n'),
            'gold': (Path('gold') / gold_path.name, gold_bytes),
        }
        row = {
            'benchmark_id': benchmark_id,
            'task': name,
            'frozen_input_path': frozen['input_path'],
            'frozen_input_sha256': frozen['input_sha256'],
            'frozen_gold_path': frozen['gold_path'],
            'frozen_gold_sha256': frozen['gold_sha256'],
            'spec_changed': case['original_spec'] != case['corrected_spec'],
            'code_changed': case['original_code'] != case['corrected_code'],
            'code_provenance': CODE_CONTEXT.get(name),
            'published_prose': SOURCE_LINKS.get(name),
            'gold_revision': REFERENCE_REVISIONS.get(name, 'unchanged'),
            'original_partial': name in PARTIAL,
            'corrected_partial': name in PARTIAL,
            'reference_scope': REFERENCE_SCOPE[name],
        }
        if name == 'swap':
            row['code_provenance'] = 'Remove embedded PEP316 postconditions from the source.'
        for kind, (path, contents) in documents.items():
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(contents)
            row[f'{kind}_path'] = str(path)
            row[f'{kind}_sha256'] = digest(contents)
        data['cases'].append(row)
    return data


# Each control uses an original source argument and one or more ordinary return values.
# A hypothetical return probes reference strength independently of generation.
CONTROLS = {
    'swap': [({'things': (2, 1)}, [(1, 2, 0)]), ({'things': (2, 1, 3)}, [])],
    'average': [({'numbers': [0.0, 2.0]}, [0.0, 3.0]), ({'numbers': []}, [])],
    'csv_first_column': [
        ({'lines': ['a,b,c', ',x', 'a,']}, [['a,b', '', 'a']]),
        ({'lines': []}, []),
        ({'lines': ['abc']}, []),
    ],
    'zipped_pairs': [
        ({'x': []}, []),
        ({'x': [1]}, []),
        ({'x': [1, 2, 3]}, [[(2, 1), (3, 2)]]),
    ],
    'next_departure': [
        ({'bus_id': 7, 'min_time': 0}, []),
        ({'bus_id': 7, 'min_time': 14}, []),
        ({'bus_id': 7, 'min_time': 15}, [15]),
        ({'bus_id': 7, 'min_time': -1}, []),
        ({'bus_id': 0, 'min_time': 1}, []),
    ],
    'extract_expression': [
        ({'expr': '(a)'}, ['(a)']),
        ({'expr': '((a))tail'}, []),
        ({'expr': '(()'}, []),
        ({'expr': '()x'}, []),
        ({'expr': '(a\n)'}, []),
    ],
    'parse_input': [
        ({'lines': ['..', '#']}, []),
        ({'lines': ['..', '##']}, [(2, 2, '....')]),
        ({'lines': ['', '']}, []),
        ({'lines': []}, []),
    ],
    'determine_column': [
        ({'identifier': symbol}, [0] if symbol == 'LRR' else [])
        for symbol in ('LLL', 'LLR', 'LRL', 'LRR', 'RLL', 'RLR', 'RRL', 'RRR', 'LL')
    ],
    'solve': [
        ({'puzzle_input': [5, 5, 10], 'preamble_length': 2}, [None, (2, 10, 99)]),
        ({'puzzle_input': [3, 7, 10], 'preamble_length': 2}, []),
        ({'puzzle_input': [3, 7, 10, 20], 'preamble_length': 2}, [(3, 20, 99)]),
        ({'puzzle_input': [-1, 2, 1], 'preamble_length': 2}, []),
        ({'puzzle_input': [4, 7, 9], 'preamble_length': 0}, []),
        ({'puzzle_input': [4, 7, 9], 'preamble_length': -1}, []),
    ],
    'duration': [
        ({'self_start': 7, 'self_end': 7}, [0]),
        ({'self_start': 1, 'self_end': 366}, []),
        ({'self_start': 10, 'self_end': 8}, []),
        ({'self_start': 0, 'self_end': 0}, []),
        ({'self_start': 360, 'self_end': 367}, []),
    ],
}


def author_domain(name: str, inputs: dict) -> bool:
    """Replay the original declaration or type guard independently of SMT."""
    import re

    if name == 'swap':
        return len(inputs['things']) == 2
    if name == 'average':
        return len(inputs['numbers']) > 0
    if name == 'csv_first_column':
        return all(',' in line for line in inputs['lines'])
    if name == 'next_departure':
        return inputs['bus_id'] > 0 and inputs['min_time'] >= 0
    if name == 'extract_expression':
        expr = inputs['expr']
        return bool(re.match(r'^\(.+\)', expr)) and expr.count('(') == expr.count(')')
    if name == 'parse_input':
        lines = inputs['lines']
        return bool(lines) and all(len(line) == len(lines[0]) for line in lines)
    if name == 'determine_column':
        return bool(re.match(r'^[LR]{3}\Z', inputs['identifier']))
    if name == 'solve':
        numbers = inputs['puzzle_input']
        return len(numbers) > inputs['preamble_length'] and all(n >= 0 for n in numbers)
    if name == 'duration':
        return 1 <= inputs['self_start'] <= inputs['self_end'] <= 366
    assert name == 'zipped_pairs'
    return True


def offline_helper(name: str):
    """Independent fixture stand-ins for the missing dependencies. Never used live."""
    if name == 'zip_exact':
        return lambda left, right: list(zip(left, right, strict=True))
    assert name == 'apply'

    def choose_half(first: int, last: int, directive: str) -> tuple[int, int]:
        mid = (first + last) // 2
        return (first, mid) if directive == 'L' else (mid + 1, last)

    return choose_half


def _ground_value(data, sort):
    import z3

    from scripts.research.corrected_gold_audit import value

    if sort.kind() == z3.Z3_REAL_SORT:
        return z3.RealVal(data)
    if sort.kind() == z3.Z3_SEQ_SORT and sort.basis().kind() == z3.Z3_REAL_SORT:
        units = [z3.Unit(z3.RealVal(item)) for item in data]
        if not units:
            return z3.Empty(sort)
        return units[0] if len(units) == 1 else z3.Concat(*units)
    return value(data, sort)


def _assess_term(terms, term, values: dict) -> str:
    import z3

    from scripts.research.corrected_gold_audit import unroll_ground
    from scripts.research.oracle_audit import query

    bindings = [(terms.scope[key], _ground_value(val, terms.scope[key].sort()))
                for key, val in values.items()]
    lengths = [len(val) for key, val in values.items()
               if key != 'ret' and isinstance(val, (tuple, list, str))]
    body = z3.substitute(term, *bindings)
    grounded = z3.simplify(unroll_ground(body, max(lengths, default=0)))
    if query(z3.Not(grounded))['status'] == 'unsat':
        return 'true'
    if query(grounded)['status'] == 'unsat':
        return 'false'
    return 'undecided'


def audit_cases(manifest: dict, destination: Path) -> dict:
    """Compare actual execution and concrete SMT checks without model calls."""
    import yaml

    from dualify.gold_scoring import _gold_formulas
    from dualify.phases.p03_smt_checking import CaseSpec
    from scripts.research.corrected_gold_audit import corpus_records
    from scripts.research.oracle_audit import translate

    evidence = {}
    source_records = corpus_records(frozen_records().keys())
    for row in manifest['cases']:
        benchmark_id, name = row['benchmark_id'], row['task']
        path = ROOT / row['frozen_input_path']
        source = f'from __future__ import annotations\n{path.read_text()}'
        namespace = {}
        exec(compile(source, str(path), 'exec', dont_inherit=True), namespace)
        function = namespace[name]
        old = yaml.safe_load((ROOT / row['frozen_gold_path']).read_text())
        new = yaml.safe_load((destination / row['gold_path']).read_text())
        case = CaseSpec(benchmark_id, old['arg_types'], old['return_type'])
        original = _gold_formulas(old)
        corrected = _gold_formulas(new)
        typed_tuple = name == 'parse_input'
        old_terms = translate(case, original, original, typed_tuple=typed_tuple)
        new_terms = translate(case, corrected, corrected, typed_tuple=typed_tuple)
        channels = {}
        helper_name = {'zipped_pairs': 'zip_exact', 'determine_column': 'apply'}.get(name)
        if helper_name:
            first_inputs = CONTROLS[name][0][0]
            try:
                function(**first_inputs)
            except NameError as error:
                assert error.name == helper_name
                channels['original_code_missing_dependency'] = helper_name
            else:
                raise AssertionError(f'Expected an absent dependency in {name}')
            namespace[helper_name] = offline_helper(helper_name)
        observations = []
        for inputs, alternatives in CONTROLS[name]:
            try:
                output = function(**inputs)
            except (ArithmeticError, AssertionError, IndexError, ValueError) as error:
                observed = {'exception': type(error).__name__, 'message': str(error)}
            except Exception as error:
                if name != 'extract_expression' or str(error) != 'I should never end up here!':
                    raise
                observed = {'exception': type(error).__name__, 'message': str(error)}
            else:
                observed = {'return': output}
            projections = {}
            results = ([observed['return']] if 'return' in observed else []) + alternatives
            for kind, terms in (('original', old_terms), ('corrected', new_terms)):
                projections[kind] = {
                    'pre': _assess_term(terms, terms.gold_pre, inputs),
                    'post': [_assess_term(terms, terms.gold_post, {**inputs, 'ret': result})
                             for result in results],
                }
            observations.append({
                'inputs': inputs,
                'python': observed,
                'author_domain': author_domain(name, inputs),
                'test_only_comparison_returns': alternatives,
                **projections,
            })
        raw = source_records[benchmark_id]
        evidence[benchmark_id] = {
            'task': name,
            'author_corpus_file': raw['source_file'],
            'author_function_id': raw['source_function_id'],
            'author_pre_annotations': [
                item['raw'] for item in raw['raw_contract_blocks'] if item['kind'] == 'pre'
            ],
            'author_post_annotations': [
                item['raw'] for item in raw['raw_contract_blocks'] if item['kind'] == 'post'
            ],
            'reference_sort': 'typed mixed tuple' if typed_tuple else 'historical',
            'input_observations': channels,
            'controls': observations,
        }
    by_task = {row['task']: row['controls'] for row in evidence.values()}
    parse_input = by_task['parse_input'][0]
    assert parse_input['python']['return'] == (2, 2, '..#')
    assert parse_input['original'] == {'pre': 'true', 'post': ['false']}
    assert parse_input['corrected'] == {'pre': 'false', 'post': ['false']}
    solve = by_task['solve'][0]
    assert solve['author_domain'] and solve['python']['return'] == (2, 10)
    assert solve['original']['post'][:2] == ['false', 'true']
    assert solve['corrected']['post'][:2] == ['true', 'false']
    for row in (by_task['solve'][3], by_task['duration'][3], by_task['duration'][4]):
        assert not row['author_domain']
        assert row['original']['pre'] == 'true' and row['corrected']['pre'] == 'false'
    for row in by_task['solve'][4:]:
        assert row['author_domain']
        assert row['original']['pre'] == row['corrected']['pre'] == 'false'
    extract = by_task['extract_expression'][2]
    assert 'exception' in extract['python'] and not extract['author_domain']
    assert extract['original']['pre'] == extract['corrected']['pre'] == 'true'
    return {'cases': evidence}


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=COMPANION)
    destination = parser.parse_args().output
    manifest = write_companion(destination)
    evidence = audit_cases(manifest, destination)
    for name, contents in (('manifest', manifest), ('evidence', evidence)):
        (destination / f'{name}.json').write_text(
            json.dumps(contents, indent=2, ensure_ascii=False) + '\n'
        )


if __name__ == '__main__':
    main()
