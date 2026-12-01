"""Evaluation package"""

__all__ = ["run_acceptance_gate", "score_investigation", "run_benchmark"]


def __getattr__(name):
    # Lazy so offline baselines can be imported without the retrieval stack
    if name == "run_acceptance_gate":
        from evaluation.gate import main
        return main
    if name == "score_investigation":
        from evaluation.ragas_eval import score_investigation
        return score_investigation
    if name == "run_benchmark":
        from evaluation.run_benchmark import run_benchmark
        return run_benchmark
    raise AttributeError(name)
