"""SC Agent package.

Keep heavyweight LangChain imports lazy so dependency-free state, routing and
evaluation modules can be imported by local tooling and focused tests.
"""


def create_agent(*args, **kwargs):
    from agent.graph import create_agent as _create_agent

    return _create_agent(*args, **kwargs)

__all__ = ["create_agent"]
