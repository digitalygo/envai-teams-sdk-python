"""The shared waiter model must stay byte-identical and must pass from this copy."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL_DIR = ROOT / "tools/waiter-model"
#: Preserved 1.1.0 baseline of the rejected candidate.
BASELINE_DIGESTS = {
    "waiter_model_check.py": "070d03165011b0fe1ac24d36890910c62613505639a8af66bc4ad91f5c7ffb5d",
    "waiter-model.json": "13b10c1e095d38c55c787328bb1a3eaf55384ca2a654bdcb5bec51ed2b55b017",
    "checker-report.json": "30a6ff404d3d2e31a9f35478d980e1bc7ad15e140cb442ffc0d425a71a8902cf",
}
#: Preserve revision 1.2.0 alongside the dispatch and delivery model.
DIGESTS = {
    "waiter_model_check.py": "070d03165011b0fe1ac24d36890910c62613505639a8af66bc4ad91f5c7ffb5d",
    "waiter-model.v2.json": "3ef96e4391ac8c27d528ad4c611a141032a6e0d917c97c24512a358fb1be8168",
    "checker-report.v2.json": "1f727e470040dec8e81a400f3f346e37ab450d4b7856e11c5013c79bad1247ab",
}


V3_DIGESTS = {
    "waiter_model_check_v3.py": "8133d72c7fd3620dca6a010eee52a514a2fbefad4ee10a9d61067d596a410b58",
    "waiter-model.v3.json": "20def64d01fa96113695c3ea83fbbb6eb1b7ac7a4d2e31db09bb525f59c93c1a",
    "checker-report.v3.json": "c13c710a58efd64b2a281b1c27c70abf5f25429193341c166461b1eb4c4cccb0",
    "README.v3.md": "1a3f321b5b378cfee770c70e76b350ff0e0ae3f37032174fa1dd40082326f298",
}


def test_distribution_copies_are_byte_identical():
    assert (MODEL_DIR / "SHA256SUMS.v3").read_text() == "".join(
        f"{digest}  {name}\n" for name, digest in V3_DIGESTS.items()
    )
    for name, digest in {**BASELINE_DIGESTS, **DIGESTS, **V3_DIGESTS}.items():
        raw = (MODEL_DIR / name).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == digest, name


def test_model_is_pinned_to_the_dispatch_server_commit():
    model = json.loads((MODEL_DIR / "waiter-model.v2.json").read_text())
    assert model["server_pin"] == "942e61b745914617d2c146ace2a4b311850729f7"
    assert model["model_version"] == "1.2.0"
    assert model["bounds"]["max_polls"] == 3
    late = [
        invariant["id"]
        for invariant in model["invariants"]
        if "independent.timeout.terminal_after_deadline" in invariant["evidence_case_ids"]
    ]
    assert late == ["P1", "P6", "P8"]


def test_v3_replays_dispatch_expiry_and_late_delivery(tmp_path):
    model = json.loads((MODEL_DIR / "waiter-model.v3.json").read_text())
    assert model["server_pin"] == "942e61b745914617d2c146ace2a4b311850729f7"
    assert model["model_version"] == "1.3.0"
    assert model["bounds"]["max_polls"] == 3
    for mode in ("independent", "delegated"):
        witness = model["witnesses"][f"{mode}.timeout.terminal_after_deadline"]
        assert witness["trace"] == [
            "start_capability", "authorize", "start_poll", "receive:running_ok",
            "start_poll", "expire", "late:completed_ok",
        ]
    report = tmp_path / "report.json"
    subprocess.run([
        sys.executable, str(MODEL_DIR / "waiter_model_check_v3.py"),
        "--model", str(MODEL_DIR / "waiter-model.v3.json"),
        "--check", "--negative", "--json", str(report),
    ], check=True, cwd=ROOT)
    assert report.read_bytes() == (MODEL_DIR / "checker-report.v3.json").read_bytes()


def test_repository_copy_reproduces_the_recorded_check():
    result = subprocess.run(
        [
            sys.executable,
            str(MODEL_DIR / "waiter_model_check.py"),
            "--model",
            str(MODEL_DIR / "waiter-model.v2.json"),
            "--check",
            "--negative",
        ],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "mutants caught : 11/11" in result.stdout
    assert "result         : OK" in result.stdout
