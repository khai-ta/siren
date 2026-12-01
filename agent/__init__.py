"""Autonomous investigation agent package"""

__all__ = ["build_investigation_graph", "run_agent_investigation", "run_investigation"]


def __getattr__(name):
    # Lazy so that importing agent.state does not pull in LangGraph and the LLM clients
    if name == "build_investigation_graph":
        from agent.graph import build_investigation_graph
        return build_investigation_graph
    if name in ("run_agent_investigation", "run_investigation"):
        from agent import run
        return getattr(run, name)
    raise AttributeError(name)
