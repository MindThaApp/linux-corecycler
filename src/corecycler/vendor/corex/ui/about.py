"""Credits for the vendored sensor engine."""

from __future__ import annotations

import platform

from PySide6 import __version__ as pyside_version
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QVBoxLayout

from corecycler.vendor.corex import UPSTREAM, __version__
from corecycler.vendor.corex.ui import theme


class AboutDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("About the sensor engine")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(28, 24, 28, 18)
        lay.setSpacing(10)
        logo = QLabel()
        logo.setPixmap(theme.icon_pixmap("cpu", theme.ACCENT, 48))
        logo.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        lay.addWidget(logo)
        title = QLabel(f"<span style='font-size:16pt; font-weight:700'>Hardware monitor</span>"
                       f"<br><span style='color:{theme.MUTED}'>built on CoreX {__version__}</span>")
        title.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        lay.addWidget(title)
        text = QLabel(
            "The sensor engine, dashboard, history, alerts and floating widget of this tab<br>"
            "come from CoreX by Edewin, used under the MIT License.<br>"
            f"<a style='color:{theme.ACCENT}' href='{UPSTREAM}'>{UPSTREAM.removeprefix('https://')}</a><br><br>"
            "Not affiliated with or endorsed by AMD. Ryzen is a trademark of Advanced Micro Devices, Inc.<br><br>"
            f"<span style='color:{theme.MUTED}; font-size:9pt'>"
            f"Qt for Python (PySide6 {pyside_version}, LGPLv3)<br>"
            f"Python {platform.python_version()} · {platform.system()} {platform.release()}</span>"
        )
        text.setAlignment(Qt.AlignmentFlag.AlignHCenter)
        text.setOpenExternalLinks(True)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        lay.addWidget(text)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
