# SPDX-License-Identifier: AGPL-3.0-or-later
import catalog_torrent as ct


def test_catalog_status_exposes_relay_diagnostics(tmp_path):
    cfg = {"catalogo_fuente": "nostr", "catalogo_relays": ["wss://a", "wss://b"]}
    mgr = ct.CatalogManager(lambda: cfg, lambda *_: None, datos=str(tmp_path))
    initial = mgr.status()
    assert initial["relays"] == ["wss://a", "wss://b"]
    assert [r["ok"] for r in initial["relay_status"]] == [None, None]
    assert [r["checked_at"] for r in initial["relay_status"]] == [None, None]

    mgr._record_relay_status(["wss://a", "wss://b"], {
        "wss://a": {"ok": True, "error": None, "eose": True, "checked_at": 100},
        "wss://b": {"ok": False, "error": "timeout", "eose": False, "checked_at": 100},
    })
    st = mgr.status()
    assert st["relay_status"] == [
        {"relay": "wss://a", "ok": True, "error": None, "eose": True, "checked_at": 100},
        {"relay": "wss://b", "ok": False, "error": "timeout", "eose": False, "checked_at": 100},
    ]
