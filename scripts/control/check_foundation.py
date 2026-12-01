#!/usr/bin/env python3
"""Dependency-free, read-only verification of the Control foundation snapshot."""
from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REQUIRED = (
    "AGENTS.md",
    "CONTROL.md",
    "docs/control/project-context.md",
    "docs/control/project-state.json",
    "docs/control/task-contract.md",
    "docs/control/verification-handoff.md",
    "docs/control/decision-template.md",
    "docs/control/incident-template.md",
    ".github/PULL_REQUEST_TEMPLATE.md",
    ".github/workflows/control-foundation.yml",
)
STATES = {"UNKNOWN", "ASSUMED", "OBSERVED", "TESTED", "VERIFIED", "USER ACCEPTED"}
SHA = re.compile(r"^[0-9a-f]{40}$")


def require(condition: bool, explanation: str) -> None:
    if not condition:
        raise ValueError(explanation)


def validate(doc: dict) -> list[tuple[str, int, int]]:
    require(isinstance(doc, dict), "state must be an object")
    require(doc.get("schema_version") == 1, "unsupported schema version")
    require(doc.get("governing_protocol") == "Control Protocol v1", "v1 owner authority changed")
    require(isinstance(doc.get("project"), str) and bool(doc["project"]), "missing project")
    require(bool(SHA.fullmatch(str(doc.get("observed_main_sha", "")))), "invalid observed main SHA")
    require(doc.get("snapshot_kind") == "baseline-scoped (not live)", "snapshot is not qualified")
    sources = doc.get("authoritative_sources")
    require(isinstance(sources, list) and bool(sources),
            "missing source-of-truth references")
    require(isinstance(doc.get("known_open_items"), list), "missing limitations")
    require(isinstance(doc.get("milestones"), list) and bool(doc["milestones"]),
            "missing milestones")
    progress: list[tuple[str, int, int]] = []
    milestone_ids: set[str] = set()
    for milestone in doc["milestones"]:
        require(isinstance(milestone, dict), "milestone must be object")
        mid = milestone.get("id")
        require(isinstance(mid, str) and bool(mid) and mid not in milestone_ids, "bad milestone id")
        milestone_ids.add(mid)
        gates = milestone.get("acceptance_gates")
        require(isinstance(gates, list) and bool(gates), "milestone has no acceptance gates")
        require(milestone.get("risk_tier") in {"R0", "R1", "R2", "R3", "R4", "R5"}, "invalid tier")
        done = 0
        seen: set[str] = set()
        for gate in gates:
            require(isinstance(gate, dict), "gate must be object")
            gid, status = gate.get("id"), gate.get("state")
            require(isinstance(gid, str) and bool(gid) and gid not in seen, "invalid gate id")
            seen.add(gid)
            require(status in STATES, "invalid evidence state")
            if status in {"VERIFIED", "USER ACCEPTED"}:
                require(bool(SHA.fullmatch(str(gate.get("verified_head_sha", "")))),
                        "verified gate has no exact revision")
                require(isinstance(gate.get("evidence_ref"), str) and bool(gate["evidence_ref"]),
                        "verified gate lacks independent evidence reference")
                done += 1
            if status == "USER ACCEPTED":
                require(isinstance(gate.get("owner_acceptance_ref"), str)
                        and bool(gate["owner_acceptance_ref"]),
                        "owner acceptance lacks owner decision reference")
        progress.append((mid, done, len(gates)))
    return progress


def self_test(valid: dict) -> None:
    # The validator must fail closed on forged completion and authority changes.
    cases = [
        ("wrong authority", lambda d: d.update(governing_protocol="Control Protocol v2")),
        ("wrong baseline", lambda d: d.update(observed_main_sha="unknown")),
        ("forged verified gate", lambda d: d["milestones"][0]["acceptance_gates"][0].update(
            state="VERIFIED", verified_head_sha="", evidence_ref="")),
        ("forged owner acceptance", lambda d: d["milestones"][0]["acceptance_gates"][0].update(
            state="USER ACCEPTED", verified_head_sha="", evidence_ref="", owner_acceptance_ref="")),
        ("missing gate", lambda d: d["milestones"][0].update(acceptance_gates=[])),
    ]
    for label, mutate in cases:
        sample = copy.deepcopy(valid)
        mutate(sample)
        try:
            validate(sample)
        except ValueError:
            continue
        raise AssertionError("negative case unexpectedly accepted: " + label)
    print("PASS: 5 negative governance cases rejected")


def main() -> int:
    missing = [p for p in REQUIRED if not (ROOT / p).is_file()]
    if missing:
        raise ValueError("missing foundation files: " + ", ".join(missing))
    document = json.loads((ROOT / "docs/control/project-state.json").read_text(encoding="utf-8"))
    for milestone_id, verified, total in validate(document):
        print(f"{milestone_id}: {verified}/{total} acceptance gates verified "
              f"({100 * verified / total:.0f}% equal-weight); not a release claim")
    if "--self-test" in sys.argv[1:]:
        self_test(document)
    print("PASS: Control v1 repository foundation contract")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, json.JSONDecodeError, AssertionError) as error:
        print("FAIL:", error, file=sys.stderr)
        sys.exit(1)
