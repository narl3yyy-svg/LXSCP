"""The dockable transfer queue panel shown at the bottom of the main window."""

from __future__ import annotations

import os
import posixpath
from typing import Dict, List

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QProgressBar,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lxscp.core import format_size
from lxscp.transfers import (
    CANCELLED,
    DELETE,
    DONE,
    FAILED,
    PAUSED,
    QUEUED,
    RUNNING,
    UPLOAD,
    TransferJob,
    TransferQueue,
)

_DIRECTION = {UPLOAD: "↑ Upload", "download": "↓ Download", DELETE: "✕ Delete"}
COLUMNS = ["Direction", "Source → Destination", "Progress", "Speed", "Status"]


class QueueSignals(QObject):
    """Carries queue events from the worker thread to the GUI thread."""

    changed = pyqtSignal(object, object)  # owner (e.g. the session tab), TransferJob
    finished = pyqtSignal(object)  # TransferJob whose on_finished should run on the GUI thread
    removed = pyqtSignal(object, object)  # owner, TransferJob dropped from the list

    def __init__(self, parent=None):
        super().__init__(parent)
        self.finished.connect(self._run_finished, Qt.ConnectionType.QueuedConnection)

    def _run_finished(self, job) -> None:
        if job.on_finished is not None:
            job.on_finished(job)


def describe(job: TransferJob) -> str:
    def name(path: str) -> str:
        return os.path.basename(path.rstrip("/")) or path

    sources = name(job.sources[0]) if len(job.sources) == 1 else f"{len(job.sources)} items"
    if job.label:
        return job.label
    if job.kind == DELETE:
        return f"{sources} in {posixpath.dirname(job.sources[0].rstrip('/')) or '/'}"
    return f"{sources} → {job.destination}"


class TransferPanel(QWidget):
    """One row per job, with Pause, Resume, Cancel, Retry and Clear completed."""

    def __init__(self, queue: TransferQueue, parent=None):
        super().__init__(parent)
        self.queue = queue
        self._items: Dict[int, QTreeWidgetItem] = {}
        self._bars: Dict[int, QProgressBar] = {}
        self._jobs: Dict[int, TransferJob] = {}

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(COLUMNS)
        self.tree.setRootIsDecorated(False)
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.tree.setColumnWidth(0, 100)
        self.tree.setColumnWidth(1, 420)
        self.tree.setColumnWidth(2, 160)
        self.tree.setColumnWidth(3, 90)
        self.tree.itemSelectionChanged.connect(self._update_buttons)

        def button(text, slot, tip):
            b = QPushButton(text)
            b.setToolTip(tip)
            b.clicked.connect(slot)
            return b

        self.pause_button = button("Pause", lambda: self._each(self.queue.pause), "Pause the selected transfers")
        self.resume_button = button("Resume", lambda: self._each(self.queue.resume), "Resume the selected transfers")
        self.cancel_button = button("Cancel", lambda: self._each(self.queue.cancel), "Cancel the selected transfers")
        self.retry_button = button("Retry", lambda: self._each(self.queue.retry), "Run failed or cancelled transfers again")
        self.clear_button = button("Clear completed", self.clear_completed, "Remove finished transfers from the list")

        buttons = QHBoxLayout()
        for b in (self.pause_button, self.resume_button, self.cancel_button, self.retry_button):
            buttons.addWidget(b)
        buttons.addStretch(1)
        buttons.addWidget(self.clear_button)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.addWidget(self.tree, 1)
        layout.addLayout(buttons)
        self._update_buttons()

    def selected_jobs(self) -> List[TransferJob]:
        ids = {item.data(0, Qt.ItemDataRole.UserRole) for item in self.tree.selectedItems()}
        return [self._jobs[i] for i in ids if i in self._jobs]

    def _each(self, action) -> None:
        for job in self.selected_jobs():
            action(job)

    def clear_completed(self) -> None:
        for job in self.queue.clear_completed():
            self.remove_job(job)

    def remove_job(self, job: TransferJob) -> None:
        """Drop a job's row and its progress bar widget."""
        item = self._items.pop(job.id, None)
        self._bars.pop(job.id, None)
        self._jobs.pop(job.id, None)
        if item is not None:
            self.tree.removeItemWidget(item, 2)
            self.tree.takeTopLevelItem(self.tree.indexOfTopLevelItem(item))
        self._update_buttons()

    def update_job(self, job: TransferJob) -> None:
        """Show the current state of ``job`` (GUI thread only)."""
        item = self._items.get(job.id)
        if item is None:
            item = QTreeWidgetItem([_DIRECTION.get(job.kind, job.kind), describe(job), "", "", ""])
            item.setData(0, Qt.ItemDataRole.UserRole, job.id)
            item.setToolTip(1, "\n".join(job.sources) + f"\n→ {job.destination}")
            self.tree.addTopLevelItem(item)
            bar = QProgressBar()
            bar.setRange(0, 1000)
            bar.setTextVisible(True)
            self.tree.setItemWidget(item, 2, bar)
            self._items[job.id], self._bars[job.id], self._jobs[job.id] = item, bar, job
        bar = self._bars[job.id]
        bar.setValue(int(job.fraction * 1000))
        if job.total_bytes:
            bar.setFormat(f"{int(job.fraction * 100)}%  {format_size(job.done_bytes)} of {format_size(job.total_bytes)}")
        else:
            bar.setFormat("%p%")
        item.setText(3, f"{format_size(int(job.speed))}/s" if job.status == RUNNING and job.speed else "")
        status = job.status
        if job.message:
            status += f": {job.message}"
        item.setText(4, status)
        item.setToolTip(4, status)
        self._update_buttons()

    def _update_buttons(self) -> None:
        jobs = self.selected_jobs()
        self.pause_button.setEnabled(any(j.status in (QUEUED, RUNNING) and not j.paused for j in jobs))
        self.resume_button.setEnabled(any(j.paused for j in jobs))
        self.cancel_button.setEnabled(any(j.status in (QUEUED, RUNNING, PAUSED) for j in jobs))
        self.retry_button.setEnabled(any(j.status in (FAILED, CANCELLED) for j in jobs))
        self.clear_button.setEnabled(any(j.status == DONE for j in self._jobs.values()))

    def row_texts(self, job: TransferJob) -> List[str]:
        """The texts shown for a job (for tests)."""
        item = self._items[job.id]
        return [item.text(i) for i in range(len(COLUMNS))]
