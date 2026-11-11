"""Functional SR control plane (Studio): privacy/spend gate, O14 tokenomics, AODL topology executor + vllm-sr v0.5 compiler.

Stdlib only. The vllm-sr router itself stays <private:host-name>; this package decides *which* endpoint a request may use and runs
race/fanout/quorum/reducer topologies across them. See README.md.
"""
__all__ = ["config", "registry", "security", "tokenomics", "upstream", "aodl_bridge", "server", "cli"]
