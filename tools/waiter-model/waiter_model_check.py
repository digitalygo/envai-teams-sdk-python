#!/usr/bin/env python3
"""Finite-state model checker for the Envai Teams job waiter lifecycle.

Standard library only. No third-party dependency, no network, no global state.

Reproducible command:

    python3 waiter_model_check.py --model waiter-model.json --check --negative

Exit status 0 when the canonical model satisfies every required invariant and
every declared mutant is caught; 1 otherwise.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import deque

CHECKER_VERSION = "envai-waiter-model-checker/1.1.0"

TERMINAL_STATUSES = ("completed", "failed", "cancelled")


# ---------------------------------------------------------------------------
# predicate evaluation
# ---------------------------------------------------------------------------
def lookup(state, name):
    """Resolve a possibly dotted variable name (pre.polls, post.phase)."""
    node = state
    for part in name.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def evaluate(pred, state):
    """Evaluate a declarative predicate against a state mapping."""
    if pred is True:
        return True
    if "compare" in pred:
        c = pred["compare"]
        left, right, op = lookup(state, c["left"]), lookup(state, c["right"]), c["op"]
        if left is None or right is None:
            return False
        if op == "lte":
            return left <= right
        if op == "gte":
            return left >= right
        if op == "eq":
            return left == right
        if op == "neq":
            return left != right
        raise ValueError(f"unsupported comparison {op!r}")
    if "all" in pred:
        return all(evaluate(p, state) for p in pred["all"])
    if "any" in pred:
        return any(evaluate(p, state) for p in pred["any"])
    if "not" in pred:
        return not evaluate(pred["not"], state)
    if "implies" in pred:
        return (not evaluate(pred["implies"]["if"], state)) or evaluate(pred["implies"]["then"], state)
    if "const" in pred:
        return bool(pred["const"])
    var = pred["var"]
    value = lookup(state, var)
    if "equals" in pred:
        return value == pred["equals"]
    if "not_equals" in pred:
        return value != pred["not_equals"]
    if "in" in pred:
        return value in pred["in"]
    if "not_in" in pred:
        return value not in pred["not_in"]
    if "lte" in pred:
        return value is not None and value <= pred["lte"]
    if "gte" in pred:
        return value is not None and value >= pred["gte"]
    raise ValueError(f"unsupported predicate {pred!r}")


def describe(pred):
    return json.dumps(pred, sort_keys=True, separators=(",", ":"))


# ---------------------------------------------------------------------------
# model
# ---------------------------------------------------------------------------
def identity_accepted(model, state, identity, mutant=None):
    rules = model["identity_rules"][state["mode"]]
    rule = rules.get(identity)
    if rule is None:
        raise ValueError(f"no identity rule for {state['mode']}/{identity}")
    overrides = model.get("mutant_identity_overrides", {}).get(mutant or "", {})
    key = f"{state['mode']}/{identity}"
    if key in overrides:
        return bool(overrides[key])
    if rule.get("accept"):
        return True
    if rule.get("accept_when_origin_unknown") and not state["origin_known"]:
        return True
    return False


def apply_observation(model, state, obs, mutant):
    s = dict(state)
    s["polls"] = state["polls"] + 1
    s["last_observation"] = obs["id"]
    s["last_identity_accepted"] = identity_accepted(model, state, obs["identity"], mutant)
    if obs["status"] == "unknown":
        s["task_unknown_observed"] = True
    label = "poll:" + obs["id"]

    if not s["last_identity_accepted"]:
        if mutant == "resubmit_on_identity_failure":
            s["resubmitted"] = True
        if mutant == "continue_after_identity_failure" and s["polls"] < model["bounds"]["max_polls"]:
            return label, dict(s, phase="polling")
        return label, dict(s, phase="failed", error_kind="protocol")

    status = obs["status"]
    if status == "unknown":
        if mutant == "task_unknown_as_cancelled":
            return label, dict(s, phase="returned", returned_status="cancelled", outcome="terminal")
        return label, dict(s, phase="failed", error_kind="api_task_unknown")
    if status in TERMINAL_STATUSES:
        return label, dict(s, phase="returned", returned_status=status, outcome="terminal")
    if status == "running":
        return label, dict(s, phase="polling")
    # any other status is outside the pinned production envelope
    if mutant == "blocked_as_terminal":
        return label, dict(s, phase="returned", returned_status=status, outcome="terminal")
    return label, dict(s, phase="failed", error_kind="protocol")


def timeout_transition(model, state, mutant):
    s = dict(state)
    s["phase"] = "failed"
    s["error_kind"] = "timeout"
    s["outcome"] = "unknown"
    if mutant == "remote_cancel_on_timeout":
        s["remote_cancel_sent"] = True
    if mutant == "timeout_reports_terminal":
        s["outcome"] = "terminal"
        s["returned_status"] = "running"
    return "timeout", s


def cancel_transition(model, state, mutant):
    s = dict(state)
    s["phase"] = "failed"
    s["error_kind"] = "cancelled"
    s["outcome"] = "unknown"
    if mutant == "remote_cancel_on_cancel":
        s["remote_cancel_sent"] = True
    return "caller_cancel", s


def transitions(model, state, mutant):
    out = []
    phase = state["phase"]
    if phase == "init":
        if mutant == "skip_capability_gate":
            out.append(("read_without_negotiation",
                        dict(state, phase="polling", polls=state["polls"] + 1)))
        elif state["capability_advertised"]:
            out.append(("negotiate", dict(state, phase="polling")))
        else:
            out.append(("negotiate_missing_capability",
                        dict(state, phase="failed", error_kind="compatibility")))
        return out
    if phase == "polling":
        if state["polls"] < model["bounds"]["max_polls"]:
            for obs in model["observations"]:
                out.append(apply_observation(model, state, obs, mutant))
        if state["polls"] >= model["bounds"]["max_polls"]:
            out.append(timeout_transition(model, state, mutant))
        out.append(cancel_transition(model, state, mutant))
        return out
    if phase == "failed" and mutant == "retry_after_timeout" and state["error_kind"] == "timeout":
        out.append(("retry_after_timeout", dict(state, phase="polling", polls=state["polls"] + 1)))
    return out


def initial_states(model):
    states = []
    for mode in model["domains"]["mode"]:
        for advertised in model["domains"]["capability_advertised"]:
            for origin_known in model["domains"]["origin_known"]:
                states.append({
                    "phase": "init",
                    "mode": mode,
                    "capability_advertised": advertised,
                    "origin_known": origin_known,
                    "polls": 0,
                    "last_observation": "none",
                    "last_identity_accepted": True,
                    "task_unknown_observed": False,
                    "remote_cancel_sent": False,
                    "resubmitted": False,
                    "error_kind": "none",
                    "outcome": "none",
                    "returned_status": "none",
                })
    return states


# ---------------------------------------------------------------------------
# exploration
# ---------------------------------------------------------------------------
def freeze(state):
    return tuple(sorted(state.items()))


def check_invariants(model, invariants, state, pre=None):
    violations = []
    for inv in invariants:
        if inv["kind"] == "state":
            if not evaluate(inv["predicate"], state):
                violations.append(inv["id"])
        elif inv["kind"] == "edge":
            if pre is None:
                continue
            merged = {"pre": pre, "post": state}
            if evaluate(inv["pre"], pre) and not evaluate(inv["post"], merged):
                violations.append(inv["id"])
        else:
            raise ValueError(f"unknown invariant kind {inv['kind']!r}")
    return violations


def explore(model, mutant=None):
    bounds = model["bounds"]
    invariants = model["invariants"]
    seen = {}
    queue = deque()
    violations = {}
    edges = 0
    max_depth = 0

    for state in initial_states(model):
        key = freeze(state)
        if key not in seen:
            seen[key] = {"state": state, "trace": [], "depth": 0}
            queue.append(key)

    while queue:
        key = queue.popleft()
        node = seen[key]
        state = node["state"]
        depth = node["depth"]
        max_depth = max(max_depth, depth)

        for inv_id in check_invariants(model, invariants, state):
            violations.setdefault(inv_id, node["trace"] + [f"<state {describe_state(state)}>"])

        if depth >= bounds["max_depth"]:
            continue

        for label, nxt in transitions(model, state, mutant):
            edges += 1
            for inv_id in check_invariants(model, invariants, nxt, pre=state):
                violations.setdefault(inv_id, node["trace"] + [label])
            nkey = freeze(nxt)
            if nkey not in seen:
                if len(seen) >= bounds["max_states"]:
                    return {
                        "explored": len(seen), "edges": edges, "max_depth": max_depth,
                        "violations": violations, "truncated": True,
                    }
                seen[nkey] = {"state": nxt, "trace": node["trace"] + [label], "depth": depth + 1}
                queue.append(nkey)

    return {
        "explored": len(seen), "edges": edges, "max_depth": max_depth,
        "violations": violations, "truncated": False,
    }


def describe_state(state):
    keys = ("phase", "mode", "capability_advertised", "origin_known", "polls",
            "last_observation", "last_identity_accepted", "task_unknown_observed",
            "error_kind", "outcome", "returned_status", "remote_cancel_sent", "resubmitted")
    return {k: state[k] for k in keys}


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------
def run(model, negative):
    result = {
        "checker_version": CHECKER_VERSION,
        "model_id": model["model_id"],
        "model_version": model["model_version"],
        "canonical": explore(model, mutant=None),
        "mutants": [],
    }
    canonical_violations = result["canonical"]["violations"]
    result["canonical_ok"] = not canonical_violations and not result["canonical"]["truncated"]

    if negative:
        for mutant in model["mutants"]:
            outcome = explore(model, mutant=mutant["id"])
            caught = sorted(outcome["violations"].keys())
            expected = sorted(mutant["expected_violations"])
            result["mutants"].append({
                "id": mutant["id"],
                "description": mutant["description"],
                "expected_violations": expected,
                "caught_violations": caught,
                "caught": bool(caught),
                "matches_expectation": set(expected).issubset(set(caught)),
                "truncated": outcome["truncated"],
                "explored": outcome["explored"],
                "counterexample": {k: v for k, v in list(outcome["violations"].items())[:2]},
            })

    result["all_mutants_caught"] = all(m["caught"] for m in result["mutants"]) if negative else None
    result["ok"] = result["canonical_ok"] and (not negative or result["all_mutants_caught"])
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="path to waiter-model.json")
    parser.add_argument("--check", action="store_true", help="run the canonical model")
    parser.add_argument("--negative", action="store_true", help="also run the declared mutants")
    parser.add_argument("--json", help="write the machine readable report to this path")
    parser.add_argument("--max-states", type=int, help="override the state bound")
    args = parser.parse_args(argv)

    with open(args.model, "rb") as fh:
        raw = fh.read()
    model = json.loads(raw)
    if args.max_states:
        model["bounds"]["max_states"] = args.max_states

    result = run(model, args.negative)
    result["model_sha256"] = hashlib.sha256(raw).hexdigest()

    print(f"checker        : {CHECKER_VERSION}")
    print(f"model          : {model['model_id']} v{model['model_version']} sha256={result['model_sha256'][:16]}")
    print(f"bounds         : max_states={model['bounds']['max_states']} "
          f"max_depth={model['bounds']['max_depth']} max_polls={model['bounds']['max_polls']}")
    canonical = result["canonical"]
    print(f"canonical      : states={canonical['explored']} edges={canonical['edges']} "
          f"depth={canonical['max_depth']} truncated={canonical['truncated']}")
    if canonical["violations"]:
        print("canonical violations:")
        for inv_id, trace in canonical["violations"].items():
            print(f"  - {inv_id}: {' -> '.join(trace)}")
    else:
        print("canonical      : all invariants hold")

    if args.negative:
        print("negative checks:")
        for m in result["mutants"]:
            status = "caught" if m["caught"] else "MISSED"
            print(f"  - {m['id']}: {status} ({', '.join(m['caught_violations']) or 'none'})")
            for inv_id, trace in m["counterexample"].items():
                print(f"      {inv_id}: {' -> '.join(trace)}")
        print(f"mutants caught : {sum(1 for m in result['mutants'] if m['caught'])}/{len(result['mutants'])}")

    if args.json:
        with open(args.json, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=2, sort_keys=True)
            fh.write("\n")

    print("result         :", "OK" if result["ok"] else "FAIL")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
