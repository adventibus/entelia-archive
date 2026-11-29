"""entelia-console: the visualizer, over the runtime API only.

python -m entelia_console --config entelia.yaml
from entelia_console import console_app; app = console_app(runtime)
"""

from .app import console_app
from .model import graph, machine, registry, servers

__all__ = ["console_app", "graph", "machine", "registry", "servers"]
