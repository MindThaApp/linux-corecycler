"""CoreX hardware-monitor engine and widgets, vendored for the Monitor tab.

CoreX is by Edewin (Eduard Soltuzu), MIT licensed (see ``LICENSE`` next to this file).
Upstream: https://github.com/Edewin/corex  ·  vendored version: 2.3.1

Changes made for CoreCycler: imports point here; settings and history live under
CoreCycler's own config and data folders (``monitor`` subfolder); colours follow the
desktop palette; psutil, pynvml and pyqtgraph are replaced by /proc, /sys and small
QPainter widgets; the main window became an embeddable widget; autostart and the
first-run dialog were dropped. The files keep upstream's module layout.
"""

__version__ = "2.3.1"
UPSTREAM = "https://github.com/Edewin/corex"
