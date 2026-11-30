"""Standard effects a worker can serve:

entelia.effects.llm        llm:generate on any OpenAI-compatible endpoint (extra effect-llm)
entelia.effects.mcp        the tools of MCP servers as effects (extra effect-mcp)
entelia.effects.workspace  workspace:read/list/write/edit/delete in the run's workspace
entelia.effects.sandbox    sandbox:exec, commands in the run's workspace, once per key

entelia worker --effects entelia.effects.llm --effects entelia.effects.workspace
"""
