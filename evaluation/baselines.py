"""Baseline root-cause systems that SIREN is compared against

Offline (no API keys): three detection-only heuristics.
Online (ANTHROPIC_API_KEY): a single-agent LLM baseline that sees the same
telemetry in one prompt, with no planning, hypotheses, tools or verifier.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from statistics import mean
from typing import Any

from simulator.topology import ANOMALY_SERVICE_ORDER, DEPENDENCIES

SERVICE_NAMES = list(DEPENDENCIES.keys())


def named_service(text: str | None) -> str | None:
    """Return the service a root-cause statement blames: the first service name it mentions"""
    if not text:
        return None
    lowered = text.lower()
    hits = []
    for service in SERVICE_NAMES:
        short = service.replace("-service", "")
        pattern = rf"\b({re.escape(service)}|{re.escape(short)}(?:[\s_-]service)?)\b"
        match = re.search(pattern, lowered)
        if match:
            hits.append((match.start(), service))
    return min(hits)[1] if hits else None


def heuristic_earliest(anomalies: list[dict[str, Any]]) -> str | None:
    """Blame the service with the earliest anomaly (ties broken by a fixed service order).

    This is the same rule SIREN uses to choose its initial origin-service candidate.
    """
    if not anomalies:
        return None
    ordered = sorted(
        anomalies,
        key=lambda a: (a["timestamp"], ANOMALY_SERVICE_ORDER.get(a["service"], 99)),
    )
    return ordered[0]["service"]


def heuristic_max_z(anomalies: list[dict[str, Any]]) -> str | None:
    """Blame the service with the largest summed |z-score| (loudest symptom)"""
    totals: dict[str, float] = defaultdict(float)
    for a in anomalies:
        z = float(a.get("zscore", 0.0) or 0.0)
        if z == -99.0:  # IsolationForest sentinel, not a real z-score
            z = 3.0
        totals[a["service"]] += abs(z)
    return max(totals, key=totals.get) if totals else None


def heuristic_topology(anomalies: list[dict[str, Any]]) -> str | None:
    """Blame the anomalous service none of whose own dependencies are anomalous.

    Ties go to the service whose first anomaly is earliest.
    """
    if not anomalies:
        return None
    first_seen: dict[str, str] = {}
    for a in sorted(anomalies, key=lambda a: a["timestamp"]):
        first_seen.setdefault(a["service"], a["timestamp"])
    anomalous = set(first_seen)
    roots = [s for s in anomalous if not (set(DEPENDENCIES.get(s, [])) & anomalous)]
    pool = roots or list(anomalous)
    return min(pool, key=lambda s: (first_seen[s], ANOMALY_SERVICE_ORDER.get(s, 99)))


HEURISTICS = {
    "heuristic_earliest": heuristic_earliest,
    "heuristic_max_z": heuristic_max_z,
    "heuristic_topology": heuristic_topology,
}


def _metric_summary(metrics: list[dict[str, Any]]) -> str:
    """Baseline (first 30% of rows) mean vs incident-window peak, per service"""
    by_service: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in metrics:
        by_service[row["service"]].append(row)
    lines = []
    for service, rows in sorted(by_service.items()):
        rows.sort(key=lambda r: r["timestamp"])
        cut = max(1, int(len(rows) * 0.3))
        base, rest = rows[:cut], rows[cut:] or rows
        parts = []
        for key in ("error_rate", "latency_p99", "latency_p50", "rps", "cpu", "memory"):
            try:
                b = mean(float(r[key]) for r in base)
                p = max(float(r[key]) for r in rest)
            except (KeyError, ValueError):
                continue
            parts.append(f"{key} {b:.4g}->{p:.4g}")
        lines.append(f"- {service}: " + ", ".join(parts))
    return "\n".join(lines)


SINGLE_AGENT_PROMPT = """You are an expert Site Reliability Engineer. Given the telemetry for an incident
in a microservice system, identify the single service where the incident ORIGINATED.

Return only a JSON object:
{"root_cause_service": "<service name>", "root_cause": "<one sentence>", "confidence": <0.0-1.0>}"""


def single_agent_rca(
    metrics: list[dict[str, Any]],
    logs: list[dict[str, Any]],
    anomalies: list[dict[str, Any]],
    model: str = "claude-sonnet-4-6",
    max_log_lines: int = 150,
) -> dict[str, Any]:
    """One LLM call with all telemetry in context: the single-agent baseline"""
    import anthropic

    from processing.log_compressor import cluster_similar_logs

    anomaly_lines = "\n".join(
        f"- {a['timestamp']} {a['service']} {a['metric']}={a.get('value')} z={a.get('zscore')}"
        for a in sorted(anomalies, key=lambda a: a["timestamp"])[:40]
    )
    log_lines = "\n".join(cluster_similar_logs(logs, max_per_cluster=3)[:max_log_lines])
    deps = "\n".join(f"- {s} depends on: {', '.join(d) or '(none)'}" for s, d in DEPENDENCIES.items())

    user = (
        f"Service dependencies:\n{deps}\n\n"
        f"Detected anomalies (earliest first):\n{anomaly_lines}\n\n"
        f"Metrics, baseline mean -> incident peak:\n{_metric_summary(metrics)}\n\n"
        f"Logs (clustered):\n{log_lines}"
    )

    client = anthropic.Anthropic()
    response = client.messages.create(
        model=model,
        max_tokens=512,
        system=SINGLE_AGENT_PROMPT,
        messages=[{"role": "user", "content": user}],
    )
    text = "".join(block.text for block in response.content if block.type == "text")
    start, end = text.find("{"), text.rfind("}")
    try:
        parsed = json.loads(text[start : end + 1]) if start != -1 else {}
    except json.JSONDecodeError:
        parsed = {}

    root_cause = str(parsed.get("root_cause") or text)
    service = parsed.get("root_cause_service") or named_service(root_cause)
    return {
        "final_root_cause": f"{service}: {root_cause}" if service else root_cause,
        "final_confidence": parsed.get("confidence"),
        "current_step": 1,
        "tokens": response.usage.input_tokens + response.usage.output_tokens,
    }
