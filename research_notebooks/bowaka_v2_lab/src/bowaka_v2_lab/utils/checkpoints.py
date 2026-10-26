"""Atomic, identity-checked checkpoints for fixed finalist evaluations."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str, separators=(",", ":")).encode()).hexdigest()


def atomic_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, sort_keys=True, indent=2, default=str)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def source_digest(repo: Path) -> str:
    files = []
    for lab in ("bowaka_v2_lab", "bowaka_common"):
        files.extend((repo / "research_notebooks" / lab / "src").rglob("*.py"))
    files.append(repo / "research_notebooks/bowaka_v2_lab/scripts/topn_robustness_sweep.py")
    return digest({p.relative_to(repo).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(files)})


class FinalistCheckpoint:
    def __init__(self, root: Path, identity: dict, *, resume: bool = False):
        self.root = Path(root)
        self.identity_hash = digest(identity)
        self._orders = {}
        manifest = self.root / "manifest.json"
        if self.root.exists():
            if not resume:
                raise FileExistsError(f"Checkpoint exists: {self.root}; use --resume or a new --out")
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            if saved.get("schema_version") != 1 or saved.get("identity_hash") != self.identity_hash:
                raise ValueError("Checkpoint identity mismatch (data, code, configuration or candidates changed)")
        else:
            if resume:
                raise FileNotFoundError(f"No checkpoint to resume: {self.root}")
            self.root.mkdir(parents=True, exist_ok=False)
            # Store digests, not configurations which may contain storage credentials.
            atomic_json(manifest, {"schema_version": 1, "identity_hash": self.identity_hash})

    def load(self, candidate: dict):
        path = self.root / f"trial_{int(candidate['number'])}.json"
        if not path.exists():
            return None
        saved = json.loads(path.read_text(encoding="utf-8"))
        if saved.get("identity_hash") != self.identity_hash or saved.get("candidate_hash") != digest(candidate):
            raise ValueError(f"Checkpoint candidate mismatch: {path}")
        result = saved["result"]
        order = saved.get("completion_order")
        if (not isinstance(order, int) or order < 0
                or saved.get("result_hash") != digest({"result": result, "completion_order": order})
                or result.get("number") != candidate["number"]):
            raise ValueError(f"Corrupt finalist checkpoint: {path}")
        if order in self._orders.values() and self._orders.get(candidate["number"]) != order:
            raise ValueError("Duplicate checkpoint completion order")
        self._orders[candidate["number"]] = order
        return result

    def save(self, candidate: dict, result: dict):
        if result.get("number") != candidate["number"]:
            raise ValueError("Finalist result belongs to a different trial")
        order = self._orders.get(candidate["number"], max(self._orders.values(), default=-1) + 1)
        atomic_json(self.root / f"trial_{int(candidate['number'])}.json", {
            "identity_hash": self.identity_hash, "candidate_hash": digest(candidate),
            "completion_order": order,
            "result_hash": digest({"result": result, "completion_order": order}), "result": result,
        })
        self._orders[candidate["number"]] = order

    def in_completion_order(self, results):
        # Existing finalist ranking uses stable sorting. Preserve completion
        # order on resume so a score tie does not select a different winner.
        return sorted(results, key=lambda r: self._orders[r["number"]])
