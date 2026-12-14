#!/usr/bin/env python3
"""Exact bounded waiter exploration, standard library only. See waiter-model.v3.json."""

import argparse
import hashlib
import json
from collections import deque
from pathlib import Path

VERSION = 'envai-waiter-model-checker/1.3.0'
TERMINAL = ('completed', 'failed', 'cancelled')
MODES = ('independent', 'delegated')
DEADLINE = 2


def initial_states():
    for mode in MODES:
        for advertised in (True, False):
            for known in (True, False):
                yield dict(mode=mode, capability_advertised=advertised, origin_known=known,
                           phase='init', authorized=False, polls=0, elapsed=0, deadline=DEADLINE,
                           stopped='none', pending='none', last_observation='none', late='none',
                           last_identity_accepted=True, task_unknown_observed=False,
                           remote_cancel_sent=False, resubmitted=False, error_kind='none',
                           outcome='none', returned_status='none')


def observe(model, s, obs, mutant):
    identity = obs['identity']
    mode = s['mode']
    rule = model['identity_rules'][mode][identity]
    accepted = rule['accept'] or (rule.get('accept_when_origin_unknown', False) and not s['origin_known'])
    overrides = model['mutant_identity_overrides'].get(mutant, {})
    accepted = overrides.get(f'{mode}/{identity}', accepted)
    if mutant == 'resume_empty_origin' and mode == 'delegated' and not s['origin_known'] and identity == 'origin_empty':
        accepted = True
    status = obs['status']
    t = dict(s, last_observation=obs['id'], last_identity_accepted=accepted,
             task_unknown_observed=status == 'unknown')
    if not accepted:
        if mutant == 'resubmit_on_identity_failure':
            t['resubmitted'] = True
        if mutant == 'continue_after_identity_failure' and s['polls'] < model['bounds']['max_polls']:
            return dict(t, phase='ready')
        return dict(t, phase='failed', error_kind='protocol')
    if status == 'unknown':
        if mutant == 'task_unknown_as_cancelled':
            return dict(t, phase='returned', returned_status='cancelled', outcome='terminal')
        return dict(t, phase='failed', error_kind='api_task_unknown')
    if status == 'running':
        return dict(t, phase='ready')
    if mutant == 'drop_timely_terminal' and obs['id'] == 'completed_ok':
        return dict(t, phase='failed', error_kind='protocol')
    if status in TERMINAL or mutant == 'blocked_as_terminal':
        return dict(t, phase='returned', returned_status=status, outcome='terminal')
    return dict(t, phase='failed', error_kind='protocol')


def stop(s, reason, mutant):
    pending = s['phase'] if s['phase'] in ('capability', 'poll') else 'none'
    t = dict(s, phase='failed', pending=pending, stopped=reason, error_kind=reason, outcome='unknown')
    if reason == 'timeout':
        t['elapsed'] = DEADLINE
        if mutant == 'timeout_reports_terminal':
            t.update(outcome='terminal', returned_status='running')
        if mutant == 'remote_cancel_on_timeout':
            t['remote_cancel_sent'] = True
    elif mutant == 'remote_cancel_on_cancel':
        t['remote_cancel_sent'] = True
    return t


def transitions(model, s, mutant):
    phase = s['phase']
    limit = model['bounds']['max_polls']
    if phase == 'returned':
        return
    if phase == 'failed':
        if s['pending'] == 'capability':
            yield 'late:capability', dict(s, pending='none', late='capability')
        if s['pending'] == 'poll':
            for obs in model['observations']:
                t = dict(s, pending='none', late=obs['id'])
                if ((mutant, s['stopped']) in (('return_late_terminal', 'timeout'), ('ignore_cancel', 'cancelled'))
                        and obs['id'] == 'completed_ok'):
                    t.update(phase='returned', error_kind='none', outcome='terminal', returned_status='completed')
                yield 'late:' + obs['id'], t
        if mutant == 'retry_after_timeout' and s['stopped'] == 'timeout' and s['authorized'] and s['polls'] < limit:
            yield 'retry', dict(s, polls=s['polls'] + 1, pending='none')
        return

    yield 'caller_cancel', stop(s, 'cancelled', mutant)
    if s['elapsed'] == 0 and phase != 'init':
        yield 'spend', dict(s, elapsed=1)
    if s['deadline'] > DEADLINE and s['elapsed'] < DEADLINE:
        yield 'expire', dict(s, elapsed=DEADLINE)
    else:
        yield 'expire', stop(s, 'timeout', mutant)
    if phase == 'init':
        if mutant == 'skip_capability_gate':
            yield 'start_poll', dict(s, phase='poll', polls=1)
        else:
            yield 'start_capability', dict(s, phase='capability')
    elif phase == 'capability':
        if s['capability_advertised']:
            deadline = DEADLINE + s['elapsed'] if mutant == 'reset_after_negotiation' else s['deadline']
            yield 'authorize', dict(s, phase='ready', authorized=True, deadline=deadline)
        else:
            yield 'deny', dict(s, phase='failed', error_kind='compatibility')
    elif phase == 'ready' and s['polls'] < limit:
        yield 'start_poll', dict(s, phase='poll', polls=s['polls'] + 1)
        if mutant == 'start_poll_after_expiry':
            yield 'expire_then_start_poll', dict(s, elapsed=DEADLINE, phase='poll', polls=s['polls'] + 1)
    elif phase == 'poll':
        for obs in model['observations']:
            yield 'receive:' + obs['id'], observe(model, s, obs, mutant)


def violations(pre, action, s):
    # The observer uses the original deadline, not the waiter's mutable budget.
    failed = s['phase'] == 'failed'
    returned = s['phase'] == 'returned'
    protocol = failed and s['error_kind'] == 'protocol'
    accepted = s['last_identity_accepted']
    obs = s['last_observation']
    mode = s['mode']
    unknown = s['outcome'] == 'unknown' and s['returned_status'] == 'none'
    if s['remote_cancel_sent']:
        yield 'P1'
    if s['resubmitted']:
        yield 'P2'
    if (s['polls'] and not (s['authorized'] and s['capability_advertised'])) or (
            not s['capability_advertised'] and (s['phase'] not in ('init', 'capability', 'failed') or
                                                s['error_kind'] not in ('none', 'compatibility', 'timeout', 'cancelled'))):
        yield 'P3'
    if returned and s['returned_status'] not in TERMINAL:
        yield 'P4'
    if not accepted and not protocol:
        yield 'P5'
    if s['error_kind'] in ('timeout', 'cancelled') and (not unknown or s['remote_cancel_sent']):
        yield 'P6'
    if s['task_unknown_observed'] and (s['outcome'] == 'terminal' or s['returned_status'] != 'none'):
        yield 'P7'
    if pre['phase'] == 'failed' and s['polls'] > pre['polls']:
        yield 'P8'
    if obs == 'target_omitted':
        if mode == 'delegated' and (not accepted or s['error_kind'] == 'protocol'):
            yield 'P9'
        if mode == 'independent' and (accepted or not protocol):
            yield 'P10'
    if mode == 'delegated':
        if obs in ('origin_empty', 'origin_omitted') and (accepted or not protocol):
            yield 'D.origin_required'
        if obs == 'origin_conflict' and (accepted == s['origin_known'] or
                                         (protocol if not s['origin_known'] else not protocol)):
            yield 'D.origin_comparison'
    if (s['deadline'] != DEADLINE or s['elapsed'] < pre['elapsed'] or
            (s['elapsed'] >= DEADLINE and s['stopped'] != 'timeout')):
        yield mode + '.whole_wait'
    if s['polls'] > pre['polls'] and (s['elapsed'] >= DEADLINE or pre['stopped'] != 'none'):
        yield mode + '.live_start'
    reason = {'expire': 'timeout', 'caller_cancel': 'cancelled'}.get(action, pre['stopped'])
    if (reason != 'none' and not (failed and s['stopped'] == reason and s['error_kind'] == reason and unknown)) or (
            s['elapsed'] >= DEADLINE and returned):
        yield mode + '.stop_wins'
    if action.startswith('receive:') and obs in ('completed_ok', 'failed_ok', 'cancelled_ok'):
        if not (returned and s['returned_status'] == obs.split('_')[0] and s['outcome'] == 'terminal'):
            yield mode + '.timely_terminal'


def matches(state, fields):
    return all(state[k] == v for k, v in fields.items())


def replay(model, spec):
    # BFS merges states reached by different traces. Replay the specified path
    # over the actual transition relation, including non-shortest witnesses.
    for start in initial_states():
        if start['mode'] != spec['expect']['mode']:
            continue
        s = start
        for action in spec['trace']:
            s = dict(transitions(model, s, None)).get(action)
            if s is None:
                break
        else:
            if matches(s, spec['expect']):
                return dict(initial=start, trace=spec['trace'], state=s)
    return None


def explore(model, mutant=None):
    bounds = model['bounds']
    queue = deque()
    seen = set()
    found = {}
    witnesses = {}
    edges = depth = 0

    def enqueue(s, trace):
        key = tuple(sorted(s.items()))
        if key in seen:
            return
        if len(seen) >= bounds['max_states'] or len(trace) > bounds['max_depth']:
            raise RuntimeError(f'incomplete exploration: {mutant or "canonical"}, states={len(seen)}, depth={len(trace)}')
        seen.add(key)
        queue.append((s, trace))

    for s in initial_states():
        enqueue(s, [])
        for prop in violations(s, 'init', s):
            found.setdefault(prop, dict(trace=[], state=s))
    while queue:
        s, trace = queue.popleft()
        depth = max(depth, len(trace))
        for action, t in transitions(model, s, mutant):
            edges += 1
            path = trace + [action]
            for prop in violations(s, action, t):
                found.setdefault(prop, dict(trace=path, pre=s, state=t))
            enqueue(t, path)
    if mutant is None:
        for name, spec in model['witnesses'].items():
            witness = replay(model, spec)
            if witness and tuple(sorted(witness['state'].items())) in seen:
                witnesses[name] = witness
    return dict(explored=len(seen), edges=edges, max_depth=depth, truncated=False,
                violations=found, witnesses=witnesses)


def run(model, negative):
    if model['checker_version'] != VERSION or model['bounds']['deadline'] != DEADLINE:
        raise ValueError('incompatible checker or deadline')
    canonical = explore(model)
    missing = sorted(set(model['witnesses']) - canonical['witnesses'].keys())
    ok = (not canonical['violations'] and not missing and
          'independent.timeout.terminal_after_deadline' in canonical['witnesses'])
    result = dict(checker_version=VERSION, model_id=model['model_id'], model_version=model['model_version'],
                  bounds=model['bounds'], canonical=canonical, canonical_ok=ok, missing_witnesses=missing, mutants=[])
    if negative:
        for item in model['mutants']:
            outcome = explore(model, item['id'])
            actual = sorted(outcome['violations'])
            expected = sorted(item['expected_violations'])
            outcome.pop('witnesses')
            result['mutants'].append(dict(item, **outcome, caught_violations=actual,
                                          caught=bool(actual), matches_expectation=actual == expected))
        declared = {inv['id'] for inv in model['invariants']}
        caught = {prop for m in result['mutants'] for prop in m['caught_violations']}
        result['uncovered_invariants'] = sorted(declared - caught)
        result['undeclared_violations'] = sorted(caught - declared)
        ok_mutants = (bool(declared) and declared == caught and
                      all(m['caught'] and m['matches_expectation'] for m in result['mutants']))
        result['all_mutants_caught'] = ok_mutants
        ok = ok and ok_mutants
    result['ok'] = ok
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', type=Path, required=True)
    parser.add_argument('--check', action='store_true', required=True)
    parser.add_argument('--negative', action='store_true')
    parser.add_argument('--json', type=Path)
    parser.add_argument('--max-states', type=int)
    parser.add_argument('--max-depth', type=int)
    args = parser.parse_args()
    raw = args.model.read_bytes()
    model = json.loads(raw)
    for key in ('max_states', 'max_depth'):
        if getattr(args, key) is not None:
            model['bounds'][key] = getattr(args, key)
    result = run(model, args.negative)
    result['model_sha256'] = hashlib.sha256(raw).hexdigest()
    result['checker_sha256'] = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if args.json:
        args.json.write_text(json.dumps(result, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    c = result['canonical']
    print(VERSION, model['model_version'], result['model_sha256'])
    print('canonical:', c['explored'], 'states,', c['edges'], 'edges, depth', c['max_depth'],
          'violations:', sorted(c['violations']), 'missing witnesses:', result['missing_witnesses'])
    for m in result['mutants']:
        print(m['id'], m['caught_violations'], 'exact:', m['matches_expectation'])
    print('result:', 'OK' if result['ok'] else 'FAIL')
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
