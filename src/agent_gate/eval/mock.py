"""Default eval provider used by ``agent-gate eval run``.

The CLI imports ``agent_gate.eval.mock:MockProvider`` and instantiates it with
no arguments; ``run_suite`` then binds the suite so the provider can replay its
scripted completions.
"""

from .mock_provider import MockProvider

__all__ = ["MockProvider"]
