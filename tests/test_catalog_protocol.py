# SPDX-License-Identifier: AGPL-3.0-or-later
import copy
import hashlib
import json
import os

import pytest

import catalog_protocol as cp


PRIV = "01" * 32
PUB = "1b84c5567b126440995d3ed5aaba0565d71e1834604819ff9c17f5e9d5dd078f"
OTHER_PRIV = "02" * 32


def _manifest(**over):
    m = {
        "format": cp.CATALOG_FORMAT,
        "publisher": PUB,
        "sequence": 1,
        "created_at": 1790000000,
        "prev_manifest_sha256": None,
        "files": [{"path": "catalog.tsv.gz", "size": 3, "sha256": cp.sha256_hex(b"abc")}],
        "catalog": {"books": 1, "torrents": 1, "snapshot_date": "2026-02-08"},
    }
    m.update(over)
    return m


def _bundle(tmp_path, manifest, files=None):
    d = tmp_path / cp.bundle_name(manifest["publisher"], manifest["sequence"])
    d.mkdir(parents=True)
    for name, data in (files if files is not None else {"catalog.tsv.gz": b"abc"}).items():
        (d / name).write_bytes(data)
    raw = json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode()
    (d / "manifest.json").write_bytes(raw)
    return d, raw


def test_canonical_json_deterministic():
    a = {"b": 1, "a": {"ñ": "é", "z": [2, 1]}}
    b = {"a": {"z": [2, 1], "ñ": "é"}, "b": 1}
    assert cp.canonical_json(a) == cp.canonical_json(b)
    assert cp.canonical_json(a) == '{"a":{"z":[2,1],"ñ":"é"},"b":1}'.encode("utf-8")


def test_keypair_and_npub():
    priv, pub = cp.generate_keypair()
    assert len(priv) == 64 and len(pub) == 64
    assert cp.pubkey_from_private(PRIV) == PUB
    npub = cp.npub_encode(PUB)
    assert npub.startswith("npub1")
    assert cp.npub_decode(npub) == PUB
    assert cp.parse_pubkey(npub) == PUB
    assert cp.parse_pubkey(PUB.upper()) == PUB
    with pytest.raises(cp.ProtocolError):
        cp.parse_pubkey("npub1invalid")


def test_manifest_sign_verify_and_tamper():
    signed = cp.sign_manifest(_manifest(), PRIV)
    assert cp.verify_manifest(signed) is True
    for field, value in (("sequence", 2), ("created_at", 1), ("catalog", {"books": 2})):
        bad = copy.deepcopy(signed)
        bad[field] = value
        with pytest.raises(cp.ProtocolError):
            cp.verify_manifest(bad)
    bad = copy.deepcopy(signed)
    bad["sig"] = "00" * 64
    with pytest.raises(cp.ProtocolError):
        cp.verify_manifest(bad)
    bad = copy.deepcopy(signed)
    bad["publisher"] = cp.pubkey_from_private(OTHER_PRIV)
    with pytest.raises(cp.ProtocolError):
        cp.verify_manifest(bad)


def test_verify_bundle_hashes_and_chain(tmp_path):
    signed = cp.sign_manifest(_manifest(), PRIV)
    d, raw = _bundle(tmp_path, signed)
    m, got_raw, digest = cp.verify_bundle(d, cp.sha256_hex(raw), PUB)
    assert m["sequence"] == 1 and got_raw == raw

    # manifest hash mismatch
    with pytest.raises(cp.ProtocolError, match="manifest sha256"):
        cp.verify_bundle(d, "00" * 32, PUB)

    # wrong publisher
    with pytest.raises(cp.ProtocolError, match="trusted"):
        cp.verify_bundle(d, cp.sha256_hex(raw), cp.pubkey_from_private(OTHER_PRIV))

    # sequence rollback and chain mismatch
    with pytest.raises(cp.ProtocolError, match="rollback"):
        cp.verify_bundle(d, None, PUB, {"sequence": 1, "manifest_sha256": digest})
    with pytest.raises(cp.ProtocolError, match="chain"):
        cp.verify_bundle(d, None, PUB, {"sequence": 0, "manifest_sha256": "11" * 32})
    cp.verify_bundle(d, None, PUB, {"sequence": 0, "manifest_sha256": None})

    # file hash mismatch
    (d / "catalog.tsv.gz").write_bytes(b"abd")
    with pytest.raises(cp.ProtocolError, match="sha256"):
        cp.verify_bundle(d, None, PUB)

    # undeclared file
    (d / "catalog.tsv.gz").write_bytes(b"abc")
    (d / "evil").write_bytes(b"x")
    with pytest.raises(cp.ProtocolError, match="undeclared"):
        cp.verify_bundle(d, None, PUB)


def test_verify_bundle_missing_file(tmp_path):
    signed = cp.sign_manifest(_manifest(), PRIV)
    d, _ = _bundle(tmp_path, signed, files={})
    with pytest.raises(cp.ProtocolError, match="missing bundle file"):
        cp.verify_bundle(d, None, PUB)


# Real NIP-01 event fetched from a public relay; proves id serialization + BIP-340 verify.
NIP01_VECTOR = {
    "content": "\U0001f916 Reuters: OpenAI has released the GPT-6.3 Astra model with expanded functionality for making financial decisions and conducting specialized reasoning\n\n#ai #crypto #blockchain",
    "created_at": 1797966718,
    "id": "e882e0fff30bb2db6ecd8214556fff26d6e54af3edd801b5774cba5e5c4a44f7",
    "kind": 1,
    "pubkey": "9d44867c76164559615a13813c478293c215d28fdf353de2463c492255a53281",
    "sig": "8968a9b2a953396a501d5eefbfe6669fe13ac40c6df0c82099d4a9ac10ba0bfbe3cb027e1599892473985b16800041525bafe5c8a06557bbb621932a5b84c25e",
    "tags": [],
}


def test_nip01_vector():
    assert cp.event_id(NIP01_VECTOR) == NIP01_VECTOR["id"]
    assert cp.verify_event(NIP01_VECTOR) is True
    tampered = dict(NIP01_VECTOR, content="tampered")
    with pytest.raises(cp.ProtocolError, match="id mismatch"):
        cp.verify_event(tampered)
    badsig = dict(NIP01_VECTOR, sig="00" * 64)
    with pytest.raises(cp.ProtocolError, match="signature"):
        cp.verify_event(badsig)
    for key in ("id", "pubkey", "sig"):
        broken = dict(NIP01_VECTOR)
        broken[key] = "zz"
        with pytest.raises(cp.ProtocolError):
            cp.verify_event(broken)


def test_announcement_build_sign_parse():
    content = {
        "format": cp.ANNOUNCE_FORMAT,
        "manifest_sha256": "ab" * 32,
        "sequence": 42,
        "infohash": "cd" * 20,
        "magnet": "magnet:?xt=urn:btih:" + "cd" * 20 + "&dn=x",
        "size": 123,
        "files": ["manifest.json", "catalog.tsv.gz"],
        "mirrors": ["https://mirror.example/catalog/x/"],
        "notes": "",
    }
    unsigned = cp.build_announcement(PUB, 1790000000, content)
    ev = cp.sign_event(unsigned, PRIV, aux=b"\x00" * 32)
    assert cp.verify_event(ev) is True
    parsed = cp.parse_announcement_event(ev)
    assert parsed["sequence"] == 42 and parsed["pubkey"] == PUB
    assert parsed["infohash"] == "cd" * 20
    assert parsed["mirrors"] == content["mirrors"]

    # Wrong d tag, wrong kind, foreign author signature are rejected.
    bad = copy.deepcopy(ev)
    bad["tags"] = [["d", "other"]]
    bad = cp.sign_event(bad, PRIV)
    with pytest.raises(cp.ProtocolError, match="missing"):
        cp.parse_announcement_event(bad)
    wrong_author = dict(ev, pubkey=cp.pubkey_from_private(OTHER_PRIV))
    with pytest.raises(cp.ProtocolError):
        cp.parse_announcement_event(wrong_author)


def test_rollback_sequence_zero_accepted_for_fresh_state(tmp_path):
    signed = cp.sign_manifest(_manifest(sequence=0), PRIV)
    d, raw = _bundle(tmp_path, signed)
    cp.verify_bundle(d, cp.sha256_hex(raw), PUB)
    with pytest.raises(cp.ProtocolError, match="rollback"):
        cp.verify_bundle(d, None, PUB, {"sequence": 0, "manifest_sha256": "aa" * 32})
