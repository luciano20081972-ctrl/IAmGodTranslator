"""Prepare and compare saved Chinese-to-English translations using local files only."""

from __future__ import annotations

import argparse
from decimal import Decimal
from hashlib import sha256
from html import escape
import json
import math
from pathlib import Path
import re
import unicodedata


DEFAULT_BENCHMARK = Path(__file__).resolve().parents[1] / "benchmarks/translation/tide-gate-v1.json"
INSTRUCTIONS = (
    "Translate the Chinese source into natural literary English. Preserve meaning, speaker, negation, "
    "paragraph order and paragraph breaks. Use the supplied glossary for source terms that occur. "
    "Return only the translated prose, with blank lines between paragraphs. Do not summarize or add events."
)
VERSION = 1
ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
COST = re.compile(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,12})?")
DETERMINISTIC_SCOPE = (
    "Targeted evidence only. Missing expected phrasing calls for bilingual review and may be a valid paraphrase. "
    "Absence of a listed contradiction or invention does not establish fidelity or completeness. "
    "Dialogue, readability and final semantic judgments require human review."
)


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def object_without_duplicates(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Duplicate JSON field.")
    return result


def reject_constant(value):
    raise ValueError(f"Invalid JSON number {value}.")


def read_json(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=object_without_duplicates, parse_constant=reject_constant)


def digest(value):
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return sha256(data.encode("utf-8")).hexdigest()


def is_text(value):
    return isinstance(value, str) and bool(value.strip())


def text_list(value):
    return isinstance(value, list) and all(is_text(item) for item in value)


def benchmark_passages(benchmark):
    require(isinstance(benchmark, dict) and benchmark.get("schema_version") == VERSION
            and is_text(benchmark.get("id")) and is_text(benchmark.get("provenance"))
            and benchmark.get("source_language") == "zh" and benchmark.get("target_language") == "en",
            "Expected a version 1 Chinese-to-English benchmark with provenance.")
    glossary = benchmark.get("glossary")
    require(isinstance(glossary, list) and glossary, "Benchmark glossary is missing.")
    require(all(isinstance(term, dict) and is_text(term.get("source")) and is_text(term.get("english"))
                and text_list(term.get("known_variants")) for term in glossary),
            "Each glossary entry needs source, preferred English and a known-variants list.")
    require(len({term["source"] for term in glossary}) == len(glossary), "Duplicate glossary source term.")
    cases = benchmark.get("passages")
    require(isinstance(cases, list) and cases, "Benchmark passages are missing.")
    seen = set()
    chapters = set()
    for case in cases:
        require(isinstance(case, dict) and isinstance(case.get("id"), str) and ID.fullmatch(case["id"])
                and is_text(case.get("title")) and is_text(case.get("series"))
                and type(case.get("chapter")) is int and case["chapter"] > 0,
                "Each passage needs an ID, title, series and positive chapter number.")
        key = case["series"], case["chapter"]
        require(case["id"] not in seen and key not in chapters, "Duplicate passage ID or series chapter.")
        seen.add(case["id"])
        chapters.add(key)
        require(text_list(case.get("source")) and case["source"] and text_list(case.get("reference"))
                and len(case["source"]) == len(case["reference"]),
                f'{case["id"]} needs a source and one reference per paragraph.')
        checks = case.get("checks")
        require(isinstance(checks, list) and checks, f'{case["id"]} needs authored checks.')
        check_ids = set()
        for check in checks:
            require(isinstance(check, dict) and isinstance(check.get("id"), str) and ID.fullmatch(check["id"])
                    and check["id"] not in check_ids and is_text(check.get("source_note"))
                    and text_list(check.get("expected")) and text_list(check.get("forbidden")),
                    f'{case["id"]} has invalid or duplicate check metadata.')
            kind = check.get("kind")
            expected, forbidden = check["expected"], check["forbidden"]
            require((kind == "anchor" and expected and not forbidden) or
                    (kind == "negation" and expected and forbidden) or
                    (kind == "invention" and not expected and forbidden),
                    f'{case["id"]} has a check without the appropriate phrase lists.')
            check_ids.add(check["id"])
    return cases


def prepare(benchmark):
    cases = benchmark_passages(benchmark)
    glossary = [{"source": term["source"], "english": term["english"]} for term in benchmark["glossary"]]
    terms = "\n".join(f'{term["source"]} = {term["english"]}' for term in glossary)
    inputs = {
        "instructions": INSTRUCTIONS,
        "glossary": glossary,
        "passages": [{"id": case["id"], "series": case["series"], "chapter": case["chapter"],
                      "source_paragraphs": case["source"],
                      "prompt": f"{INSTRUCTIONS}\n\nGlossary\n{terms}\n\nChinese source\n" + "\n\n".join(case["source"])}
                     for case in cases],
    }
    return {"schema_version": VERSION, "benchmark_id": benchmark["id"], "benchmark_sha256": digest(benchmark),
            "protocol_sha256": digest(inputs), **inputs}


def normalize(text):
    return " ".join(unicodedata.normalize("NFC", text).casefold().replace("’", "'").split())


def paragraphs(text):
    return [normalize(part) for part in re.split(r"\n[ \t]*\n+", text.strip().replace("\r\n", "\n"))
            if part.strip()]


def matches(output, phrases):
    hits = []
    for phrase in phrases:
        pattern = re.compile(r"(?<!\w)" + re.escape(normalize(phrase)) + r"(?!\w)")
        positions = [pos for pos, paragraph in enumerate(output, 1) if pattern.search(paragraph)]
        if positions:
            hits.append({"phrase": phrase, "paragraphs": positions})
    return hits


def check_output(case, glossary, text):
    output = paragraphs(text)
    seen = set()
    repeated = []
    for position, paragraph in enumerate(output, 1):
        if paragraph in seen:
            repeated.append(position)
        seen.add(paragraph)
    checks = []
    for check in case["checks"]:
        positive = matches(output, check["expected"])
        negative = matches(output, check["forbidden"])
        if negative:
            result = "possible_invention" if check["kind"] == "invention" else "possible_negation_inversion"
        elif positive:
            result = "expected_phrase_found"
        else:
            result = "no_listed_phrase_found" if check["kind"] == "invention" else "expected_phrase_unconfirmed"
        checks.append({"id": check["id"], "kind": check["kind"], "result": result, "source_note": check["source_note"],
                       "expected_hits": positive, "forbidden_hits": negative})
    source = "\n".join(case["source"])
    terms = []
    for term in glossary:
        if term["source"] in source:
            preferred = matches(output, [term["english"]])
            variants = matches(output, term["known_variants"])
            outcome = "known_variant_detected" if variants else "preferred_found" if preferred else "preferred_unconfirmed"
            terms.append({"source": term["source"], "preferred": term["english"], "result": outcome,
                          "preferred_hits": preferred, "variant_hits": variants})
    return {
        "paragraphs": {"source": len(case["source"]), "output": len(output),
                       "count_matches": len(case["source"]) == len(output), "repeated_output": repeated},
        "checks": checks, "glossary": terms,
    }


def read_metrics(entry, label):
    seconds = entry.get("elapsed_seconds")
    require(seconds is None or (type(seconds) in {int, float} and 0 <= seconds <= 10**12 and math.isfinite(seconds)),
            f"{label} has an invalid elapsed_seconds.")
    cost = entry.get("cost_usd")
    basis = entry.get("cost_basis")
    require((cost is None and basis is None) or
            (isinstance(cost, str) and COST.fullmatch(cost) and basis in ("reported", "estimate")),
            f"{label} needs a decimal cost_usd string and a reported or estimate basis.")
    return {"elapsed_seconds": seconds, "cost_usd": cost, "cost_basis": basis}


def index_run(run, prepared, known_cases):
    require(isinstance(run, dict) and run.get("schema_version") == VERSION
            and isinstance(run.get("run_id"), str) and ID.fullmatch(run["run_id"])
            and all(is_text(run.get(key)) for key in ("model", "model_revision", "engine", "settings")),
            "Run needs a schema version, run_id, model, model_revision, engine and settings.")
    run_id = run["run_id"]
    for key in ("benchmark_sha256", "protocol_sha256"):
        require(run.get(key) == prepared[key], f"{run_id} has a different {key}.")
    outputs = run.get("outputs")
    require(isinstance(outputs, list), f"{run_id} needs an outputs list.")
    entries = {}
    for entry in outputs:
        require(isinstance(entry, dict) and isinstance(entry.get("passage_id"), str)
                and entry["passage_id"] in known_cases and entry["passage_id"] not in entries,
                f"{run_id} contains an unknown or duplicate passage ID.")
        status = entry.get("status")
        text = entry.get("text")
        require((status in ("complete", "partial") and is_text(text)) or (status == "failed" and text in (None, "")),
                f'{run_id}/{entry["passage_id"]} needs a valid status and compatible text.')
        read_metrics(entry, f'{run_id}/{entry["passage_id"]}')
        entries[entry["passage_id"]] = entry
    return entries


def cross_chapter(benchmark, results):
    comparisons = []
    by_id = {result["passage_id"]: result for result in results}
    for series in dict.fromkeys(case["series"] for case in benchmark["passages"]):
        cases = [case for case in benchmark["passages"] if case["series"] == series]
        for term in benchmark["glossary"]:
            present = [case["id"] for case in cases if term["source"] in "\n".join(case["source"])]
            if len(present) < 2:
                continue
            signals = {}
            for case_id in present:
                evidence = by_id[case_id]["evidence"]
                signals[case_id] = next((item["result"] for item in evidence["glossary"]
                                         if item["source"] == term["source"]), "unreviewed") if evidence else "unreviewed"
            state = ("known_drift" if "known_variant_detected" in signals.values() else
                     "preferred_found_in_all" if set(signals.values()) == {"preferred_found"} else "unconfirmed")
            comparisons.append({"series": series, "term": term["english"], "result": state, "passages": signals})
    return comparisons


def sum_metrics(results):
    values = [x["metrics"] for x in results if x["metrics"] is not None]
    seconds = [item["elapsed_seconds"] for item in values if item["elapsed_seconds"] is not None]
    costs = [item for item in values if item["cost_usd"] is not None]
    by_basis = {basis: format(sum((Decimal(item["cost_usd"]) for item in costs
                                  if item["cost_basis"] == basis), Decimal(0)), "f")
                for basis in sorted({item["cost_basis"] for item in costs})}
    return {"expected_passages": len(results), "timed_passages": len(seconds),
            "recorded_elapsed_seconds": math.fsum(seconds) if seconds else None,
            "costed_passages": len(costs), "recorded_cost_usd_by_basis": by_basis}


def evaluate(benchmark, runs):
    prepared = prepare(benchmark)
    cases = benchmark["passages"]
    known = {case["id"] for case in cases}
    reports = []
    seen = set()
    for run in runs:
        entries = index_run(run, prepared, known)
        run_id = run["run_id"]
        require(run_id not in seen, "Run IDs must be unique in a comparison.")
        seen.add(run_id)
        results = []
        for case in cases:
            entry = entries.get(case["id"])
            has_text = entry and entry["status"] != "failed"
            results.append({"passage_id": case["id"], "long_chapter": case.get("long_chapter", False),
                            "status": entry["status"] if entry else "missing",
                            "metrics": read_metrics(entry, f'{run_id}/{case["id"]}') if entry else None,
                            "evidence": check_output(case, benchmark["glossary"], entry["text"]) if has_text else None})
        reports.append({
            **{key: run[key] for key in ("run_id", "model", "model_revision", "engine", "settings")},
            "results": results, "cross_chapter": cross_chapter(benchmark, results), "measurements": sum_metrics(results),
        })
    require(reports, "Supply at least one saved run.")
    return {
        "schema_version": VERSION, "benchmark_id": prepared["benchmark_id"],
        "benchmark_sha256": prepared["benchmark_sha256"], "protocol_sha256": prepared["protocol_sha256"],
        "deterministic_scope": DETERMINISTIC_SCOPE, "human_assessment": "pending", "runs": reports,
    }


def markdown_value(value):
    text = escape(" ".join(str(value).split()))
    return re.sub(r"[][|*!_`~\\]", lambda character: f"&#{ord(character[0])};", text)


def markdown(report):
    lines = ["# Translation comparison", "", report["deterministic_scope"], "",
             f'Benchmark `{report["benchmark_id"]}` SHA-256 `{report["benchmark_sha256"]}`',
             f'Protocol SHA-256 `{report["protocol_sha256"]}`', "",
             "Human assessment pending. Recorded time and cost are subtotals with separate coverage counts.", ""]
    for run in report["runs"]:
        label = " · ".join(markdown_value(run[key]) for key in ("run_id", "model", "model_revision", "engine"))
        metrics = run["measurements"]
        cost = ", ".join(f'USD {value} ({basis})' for basis, value in metrics["recorded_cost_usd_by_basis"].items()) or "unmeasured"
        seconds = metrics["recorded_elapsed_seconds"]
        expected = metrics["expected_passages"]
        lines.extend([f"## {label}", "", f'Settings {markdown_value(run["settings"])}', "",
                      f'Time {seconds if seconds is not None else "unmeasured"} seconds across {metrics["timed_passages"]}/{expected}. '
                      f'Cost {cost} across {metrics["costed_passages"]}/{expected}.', "",
                      "| Passage | Capture status | Paragraphs output/source | Evidence requiring review |",
                      "| --- | --- | --- | --- |"])
        for row in run["results"]:
            evidence = row["evidence"]
            structure = "—"
            flags = []
            if evidence:
                counts = evidence["paragraphs"]
                structure = f'{counts["output"]}/{counts["source"]}'
                if counts["repeated_output"]:
                    flags.append(f'Repeated output paragraphs {counts["repeated_output"]}')
                flags.extend(f'{check["id"]} ({check["result"]})' for check in evidence["checks"]
                             if check["result"] not in {"expected_phrase_found", "no_listed_phrase_found"})
                flags.extend(f'{term["preferred"]} ({term["result"]})' for term in evidence["glossary"]
                             if term["result"] != "preferred_found")
            passage_id = row["passage_id"] + (" (long chapter)" if row["long_chapter"] else "")
            lines.append(f'| {passage_id} | {row["status"]} | {structure} | {markdown_value(", ".join(flags) or "—")} |')
        lines.extend(["", "Cross-chapter terminology", ""])
        lines.extend(f'- {markdown_value(item["series"])} · {markdown_value(item["term"])} · {item["result"]} '
                     f'({markdown_value(", ".join(f"{cid}={signal}" for cid, signal in item["passages"].items()))})'
                     for item in run["cross_chapter"])
        lines.append("")
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", type=Path, default=DEFAULT_BENCHMARK)
    commands = parser.add_subparsers(dest="command", required=True)
    pack = commands.add_parser("prepare", help="Export shared inputs without English references or check phrases.")
    compare = commands.add_parser("evaluate", help="Compare one or more saved run JSON files.")
    compare.add_argument("runs", type=Path, nargs="+")
    compare.add_argument("--format", choices=("markdown", "json"), default="markdown")
    for command in (pack, compare):
        command.add_argument("--output", type=Path, help="Write UTF-8 to a new file, otherwise print to stdout.")
    args = parser.parse_args()
    try:
        benchmark = read_json(args.benchmark)
        if args.command == "prepare":
            output = json.dumps(prepare(benchmark), ensure_ascii=False, indent=2)
        else:
            report = evaluate(benchmark, [read_json(path) for path in args.runs])
            output = markdown(report) if args.format == "markdown" else json.dumps(report, ensure_ascii=False, indent=2)
        if args.output:
            with args.output.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(output.rstrip() + "\n")
        else:
            print(output.rstrip())
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
