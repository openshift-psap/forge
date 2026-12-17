"""
Hard kill-switch for the agentic review agents.

The LiteMaas endpoint backing the agents' model configuration (vault
`psap-models-corp-rh`, content `agent-models.yaml`) is going EOL. Until the
follow-up PR wires the agents to an EnMaaS endpoint, both the config review
agent and the on-failure agent must not run, whatever the `agentic_review.*`
project configuration says.

Ref: https://github.com/openshift-psap/forge/issues/565
"""

AGENTS_HARD_DISABLED = True
