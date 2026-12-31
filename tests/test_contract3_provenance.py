"""Independent byte pins from the reviewed immutable backend commit."""

import hashlib
import json
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).parents[1]
PINS = {'events-v2.json': (47787,
                    '88d41835f88c0cc4ad071b06ed4623882c6b64144baf312c4a095504c98cd7d6',
                    '02b13b23cd06eacd81059d1ed99e0027769d75e4'),
 'events.json': (77165,
                 '991c54a2a7d3a759b82bd996c43512fb15da29694e705f5fc5a500679c991a1a',
                 '13579bb0e4c3d276c0df8b1254bef1f43e919ff4'),
 'openapi.yaml': (535839,
                  '11015f276ac49f3b2c920c4ab2436a383c550d681c28a2fb5df91c8f64242091',
                  '7cd8ea4b1280b00bf4f99355c7538e755cff1747'),
 'smidja-native.json': (13825,
                        '035065640fa4946a2e54297b1a22c69ea736827d38765b0cdaa80a28c3058f8b',
                        '6fd7074e23381d8875fc6e0b3aef4df99ab6297d'),
 'terminal-snapshot.json': (8793,
                            '4cd4f6b661f8f933aff49eefee666c7be07014ffaf5ca785543ee93432a4bb75',
                            'e1a0fe1d419789e363c045be972301112a78eea5'),
 'wiki.json': (21977,
               '60dba54f287dd9233a9908b6989b166f9f04f334794177709a7fb79097130015',
               '839e5ea2813178d03faa6f8d5f95091dec6f8198')}


def test_current_contract_sources_are_exact_and_separate_from_legacy():
    manifest = json.loads((ROOT / "tests/fixtures/contract3-provenance.json").read_text())
    assert manifest["repository"] == "digitalygo/envai-teams"
    assert manifest["source_state"] == "immutable_backend_commit"
    assert manifest["commit"] == "3d0ea93c37c311d37311a352781117978d7c27b7"
    assert manifest["contract_version"] == 3 and manifest["operations"] == 93
    assert manifest["server_operations"] == 150
    assert len(PINS) == 6
    assert set(manifest["sources"]) == set(PINS)
    for name, (size, digest, blob) in PINS.items():
        raw = (ROOT / "src/envai/_contracts" / name).read_bytes()
        assert manifest["sources"][name] == {
            "repository_path": "packages/contracts/" + name,
            "bytes": size,
            "sha256": digest,
            "git_blob_sha": blob,
        }
        assert len(raw) == size
        assert hashlib.sha256(raw).hexdigest() == digest
        assert hashlib.sha1(b"blob " + str(size).encode() + b"\0" + raw).hexdigest() == blob
        if name.endswith(".json"):
            Draft202012Validator.check_schema(json.loads(raw))


def test_actual_http_fixture_hashes_and_origin():
    fixtures = ROOT / "tests/fixtures/contract3-http"
    manifest = json.loads((fixtures / "provenance.json").read_text())
    current = json.loads((ROOT / "tests/fixtures/contract3-provenance.json").read_text())
    assert manifest["backend_commit"] == "c27963d0848540679bccf30d2aeab354097b1a38"
    assert manifest["backend_commit"] != current["commit"]
    assert manifest["origin"].startswith(
        "Synthetic authenticated control-plane HTTP-kernel integration test"
    )
    for name, digest in manifest["sha256"].items():
        assert hashlib.sha256((fixtures / name).read_bytes()).hexdigest() == digest


def test_derived_snapshots_and_shared_attachment_fixtures_have_distinct_provenance():
    manifest = json.loads((ROOT / "tests/fixtures/contract3-provenance.json").read_text())
    assert set(manifest["derived_artifacts"]) == {"openapi.json", "operations.json"}
    assert set(manifest["shared_fixtures"]) == {
        "failed.json",
        "pending.json",
        "ready.json",
        "recoverable.json",
    }
    for collection in ("derived_artifacts", "shared_fixtures"):
        for name, metadata in manifest[collection].items():
            raw = (ROOT / metadata["snapshot_path"]).read_bytes()
            assert hashlib.sha256(raw).hexdigest() == metadata["sha256"]
            assert metadata["origin"]
            if collection == "derived_artifacts":
                assert len(raw) == metadata["bytes"]
                assert metadata["source_repository_path"] == "packages/contracts/openapi.yaml"
            else:
                assert (
                    metadata["repository_path"]
                    == "packages/contracts/fixtures/chat-attachments/" + name
                )


def test_pii_overlay_has_separate_derived_provenance_and_scope():
    manifest = json.loads((ROOT / "tests/fixtures/contract3-provenance.json").read_text())
    metadata = manifest["pii_overlay"]
    raw = (ROOT / metadata["snapshot_path"]).read_bytes()
    overlay = json.loads(raw)
    assert hashlib.sha256(raw).hexdigest() == metadata["sha256"]
    assert overlay["source_commit"] == metadata["source_commit"]
    assert overlay["source_sha256"] == metadata["source_sha256"]
    assert overlay["base_commit"] == manifest["commit"]
    assert set(overlay["paths"]) == {"/atp/v3/chats/{chat_id}/protected-context"}
    assert manifest["effective_operations"] == 94
    assert manifest["effective_server_operations"] == 151
