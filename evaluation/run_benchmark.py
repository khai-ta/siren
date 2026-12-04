"""Benchmark SIREN against baselines and ablations on simulated incidents

Usage:
    python evaluation/run_benchmark.py                      # offline heuristics only, 5 seeds
    python evaluation/run_benchmark.py --systems all --seeds 3
    python evaluation/run_benchmark.py --systems siren,single_agent --ragas

Offline systems need no API keys. Online systems need ANTHROPIC_API_KEY (single_agent)
or the full SIREN stack (siren*). Results go to data/results/.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import statistics
import sys
import time
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv

load_dotenv(PROJECT_ROOT / ".env")

from detection import detect
from evaluation.baselines import HEURISTICS, named_service
from simulator.incidents import INCIDENT_TYPES, get_incident_profile
from simulator.log_generator import generate_logs
from simulator.metric_generator import generate_metrics
from simulator.trace_generator import generate_traces

ORIGIN_SERVICES = {
    "cascading_timeout": "database",
    "memory_leak": "recommendation-service",
    "database_lock": "database",
    "bad_deployment": "payment-service",
    "network_spike": "api-gateway",
    "cache_eviction_storm": "cache",
}

GROUND_TRUTH_ROOT_CAUSES = {
    "cascading_timeout": "The database is the root cause because a timeout cascade starts there and spreads through dependent services",
    "memory_leak": "The recommendation-service memory leak is the root cause because memory growth drives rising latency and errors",
    "database_lock": "The database lock contention is the root cause because the lock storm sharply raises database latency and error rate",
    "bad_deployment": "The payment-service bad deployment is the root cause because the faulty release introduces elevated payment errors",
    "network_spike": "The api-gateway network spike is the root cause because gateway instability increases latency and then impacts downstream services",
    "cache_eviction_storm": "The cache eviction storm is the root cause because cache churn increases miss rates and degrades dependent services",
}

OFFLINE_SYSTEMS = list(HEURISTICS)
SIREN_VARIANTS = {
    "siren": {},
    "siren_no_verifier": {"no_verifier": True},
    "siren_no_rival": {"no_rival": True},
    "siren_no_weights": {"no_weights": True},
}
ONLINE_SYSTEMS = ["single_agent", *SIREN_VARIANTS]
ALL_SYSTEMS = OFFLINE_SYSTEMS + ONLINE_SYSTEMS


def _write_dict_csv(file_path: Path, rows: list[dict]) -> None:
    if not rows:
        file_path.write_text("", encoding="utf-8")
        return
    with file_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def build_bundle(incident_name: str, seed: int) -> dict[str, Any]:
    """Generate a seeded incident bundle, write it to data/, and run detection"""
    incident = get_incident_profile(incident_name)
    random.seed(seed * 1000 + INCIDENT_TYPES.index(incident_name))

    # Fixed start time: detection buckets on absolute time, so now() would make runs irreproducible
    metrics = generate_metrics(incident=incident, start_time=datetime(2026, 1, 1, tzinfo=timezone.utc))
    logs = generate_logs(metrics=metrics, incident=incident)
    traces = generate_traces(incident=incident, metrics=metrics)

    stem = f"{incident_name}_s{seed}_benchmark"
    paths = {}
    for kind, rows in (("metrics", metrics), ("logs", logs), ("traces", [asdict(t) for t in traces])):
        folder = PROJECT_ROOT / "data" / kind
        folder.mkdir(parents=True, exist_ok=True)
        paths[kind] = folder / f"{stem}.csv"
        _write_dict_csv(paths[kind], rows)

    typed_metrics = [
        {k: (v if k in {"timestamp", "service", "instance"} else float(v)) for k, v in row.items()}
        for row in metrics
    ]
    anomalies, detected = detect(typed_metrics)
    return {
        "metrics": typed_metrics,
        "logs": logs,
        "anomalies": anomalies,
        "incident_type": detected.get("anomaly_type"),
        "metrics_path": paths["metrics"],
    }


def _run_system(system: str, bundle: dict[str, Any], reindex: bool, ragas: bool, ground_truth: str) -> dict[str, Any]:
    if system in HEURISTICS:
        service = HEURISTICS[system](bundle["anomalies"])
        return {"final_root_cause": service, "final_confidence": None, "current_step": 0}

    if system == "single_agent":
        from evaluation.baselines import single_agent_rca

        return single_agent_rca(bundle["metrics"], bundle["logs"], bundle["anomalies"])

    from investigate import run_investigation

    ablations = SIREN_VARIANTS[system]
    previous = os.environ.get("SIREN_DISABLE_WEIGHTS")
    if ablations.get("no_weights"):
        os.environ["SIREN_DISABLE_WEIGHTS"] = "1"
    try:
        result = run_investigation(metrics_csv=bundle["metrics_path"], reindex=reindex, ablations=ablations)
    finally:
        if previous is None:
            os.environ.pop("SIREN_DISABLE_WEIGHTS", None)
        else:
            os.environ["SIREN_DISABLE_WEIGHTS"] = previous

    if ragas:
        from evaluation.ragas_eval import score_agent_investigation

        score = score_agent_investigation(result, ground_truth)
        result["ragas"] = {k: v for k, v in score.items() if isinstance(v, (int, float)) and not isinstance(v, bool)}
    return result


def run_benchmark(systems: list[str], seeds: int, ragas: bool = False) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for seed in range(seeds):
        for incident_name in INCIDENT_TYPES:
            bundle = build_bundle(incident_name, seed)
            expected = ORIGIN_SERVICES[incident_name]
            indexed = False
            for system in systems:
                print(f"[seed {seed}] {incident_name:22} {system}", flush=True)
                started = time.perf_counter()
                try:
                    result = _run_system(
                        system,
                        bundle,
                        reindex=not indexed,
                        ragas=ragas,
                        ground_truth=GROUND_TRUTH_ROOT_CAUSES[incident_name],
                    )
                    error = ""
                    if system.startswith("siren"):
                        indexed = True
                except Exception as exc:  # keep going; record the failure
                    result, error = {}, f"{type(exc).__name__}: {exc}"
                    print(f"    failed: {error}", flush=True)
                elapsed = time.perf_counter() - started

                predicted = named_service(result.get("final_root_cause"))
                rows.append(
                    {
                        "system": system,
                        "incident": incident_name,
                        "seed": seed,
                        "incident_type_detected": bundle["incident_type"],
                        "n_anomalies": len(bundle["anomalies"]),
                        "expected": expected,
                        "predicted": predicted or "",
                        "correct": bool(predicted == expected) if not error else "",
                        "confidence": result.get("final_confidence"),
                        "steps": result.get("current_step"),
                        "tools_called": len(result.get("tool_history", []) or []),
                        "tokens": result.get("tokens"),
                        "latency_s": round(elapsed, 3),
                        "final_root_cause": (result.get("final_root_cause") or "")[:300],
                        "ragas": json.dumps(result.get("ragas")) if result.get("ragas") else "",
                        "error": error,
                    }
                )
    return rows


def summarize(rows: list[dict[str, Any]], systems: list[str]) -> str:
    by_system: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["correct"] != "":
            by_system[r["system"]].append(r)

    lines = ["| System | Accuracy | " + " | ".join(INCIDENT_TYPES) + " | Mean conf. | Mean steps | Mean latency (s) |"]
    lines.append("| --- " * (len(INCIDENT_TYPES) + 5) + "|")
    for system in systems:
        done = by_system.get(system, [])
        if not done:
            continue
        correct = sum(1 for r in done if r["correct"])
        cells = []
        for inc in INCIDENT_TYPES:
            sub = [r for r in done if r["incident"] == inc]
            cells.append(f"{sum(1 for r in sub if r['correct'])}/{len(sub)}" if sub else "")
        confs = [float(r["confidence"]) for r in done if r["confidence"] not in (None, "")]
        steps = [float(r["steps"]) for r in done if r["steps"] not in (None, "")]
        lat = [r["latency_s"] for r in done]
        conf = f"{statistics.mean(confs):.2f}" if confs else ""
        mean_steps = f"{statistics.mean(steps):.1f}" if steps else ""
        lines.append(
            f"| {system} | {correct}/{len(done)} ({correct / len(done):.0%}) | "
            + " | ".join(cells)
            + f" | {conf} | {mean_steps} | {statistics.mean(lat):.2f} |"
        )
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--systems", default="offline", help="comma list, or 'offline' / 'online' / 'all'")
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--ragas", action="store_true", help="also score SIREN runs with RAGAS (needs OpenAI)")
    args = parser.parse_args()

    groups = {"offline": OFFLINE_SYSTEMS, "online": ONLINE_SYSTEMS, "all": ALL_SYSTEMS}
    systems = groups.get(args.systems) or [s.strip() for s in args.systems.split(",") if s.strip()]
    unknown = [s for s in systems if s not in ALL_SYSTEMS]
    if unknown:
        parser.error(f"unknown systems {unknown}; choose from {ALL_SYSTEMS}")

    rows = run_benchmark(systems, args.seeds, ragas=args.ragas)

    out_dir = PROJECT_ROOT / "data" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path = out_dir / f"benchmark_{stamp}.csv"
    _write_dict_csv(csv_path, rows)

    table = summarize(rows, systems)
    (out_dir / f"benchmark_{stamp}.md").write_text(table + "\n", encoding="utf-8")
    print("\n" + table)
    print(f"\nRaw rows: {csv_path.relative_to(PROJECT_ROOT)}")


if __name__ == "__main__":
    main()
