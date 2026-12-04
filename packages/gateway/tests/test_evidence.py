from __future__ import annotations

import json
import threading
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from verita_gateway import InMemoryEvidenceStore, sign_checkpoint, verify_chain, verify_checkpoint
from verita_gateway.cli import main


def _store(n: int = 5) -> InMemoryEvidenceStore:
    s = InMemoryEvidenceStore()
    for i in range(n):
        s.append("t1", "decision", f"r{i}", {"i": i, "customer": f"c{i}"})
    return s


def test_chain_verifies() -> None:
    s = _store()
    assert verify_chain(s.records("t1"), s.payloads("t1")).ok


def test_editing_a_record_breaks_the_chain() -> None:
    s = _store()
    recs = s.records("t1")
    recs[2] = recs[2].model_copy(update={"kind": "approved"})
    report = verify_chain(recs)
    assert not report.ok and report.first_bad_seq == 3


def test_editing_a_payload_is_detected() -> None:
    s = _store()
    payloads = s.payloads("t1")
    payloads[2] = {"i": 999, "customer": "c1"}
    report = verify_chain(s.records("t1"), payloads)
    assert not report.ok and "payload was modified" in (report.reason or "")


def test_erasing_a_payload_keeps_the_chain_valid() -> None:
    s = _store()
    s.erase_payload("t1", 2)
    report = verify_chain(s.records("t1"), s.payloads("t1"))
    assert report.ok and report.erased_payloads == 1


def test_deleting_a_record_is_detected() -> None:
    s = _store()
    recs = s.records("t1")
    del recs[1]
    assert not verify_chain(recs).ok


def test_concurrent_appends_never_fork() -> None:
    s = InMemoryEvidenceStore()
    threads = [threading.Thread(target=lambda i=i: s.append("t1", "decision", f"r{i}", {"i": i})) for i in range(50)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    recs = s.records("t1")
    assert len(recs) == 50 and verify_chain(recs).ok


def test_checkpoint_detects_rewritten_history() -> None:
    key = Ed25519PrivateKey.generate()
    s = _store()
    cp = sign_checkpoint(s.records("t1"), "t1", key)
    assert verify_checkpoint(cp, s.records("t1"), key.public_key())
    # An attacker rebuilds the whole chain with different content: it verifies on its own,
    # but no longer matches the signed checkpoint.
    forged = InMemoryEvidenceStore()
    for i in range(5):
        forged.append("t1", "decision", f"r{i}", {"i": i, "customer": "someone-else"})
    assert verify_chain(forged.records("t1")).ok
    assert not verify_checkpoint(cp, forged.records("t1"), key.public_key())


def test_cli_verify(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    s = _store()
    ev = tmp_path / "evidence.jsonl"
    ev.write_text("\n".join(r.model_dump_json() for r in s.records("t1")))
    assert main(["verify", str(ev)]) == 0
    lines = [json.loads(line) for line in ev.read_text().splitlines()]
    lines[1]["kind"] = "tampered"
    ev.write_text("\n".join(json.dumps(line) for line in lines))
    assert main(["verify", str(ev)]) == 1
    assert "BROKEN at seq 2" in capsys.readouterr().out
