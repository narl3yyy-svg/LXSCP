"""Image thumbnails and the image preview window.

Images are read into memory (over a separate SFTP channel for remote files) and decoded in a
background thread: nothing is written to disk.
"""

from __future__ import annotations

import itertools
import os
import threading
from collections import OrderedDict
from typing import Callable, List, Optional, Sequence, Tuple

from PyQt6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QSize, Qt, pyqtSignal
from PyQt6.QtGui import QIcon, QImage, QImageReader, QKeySequence, QPainter, QPixmap, QShortcut
from PyQt6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout

from lxscp.core import FileEntry, format_size

THUMBNAIL_SIDE = 128  # pixels; thumbnails are decoded at this size at most
THUMBNAIL_LIMIT = 20 * 1024 * 1024  # bigger files get no thumbnail (they would be read whole)
PREVIEW_LIMIT = 256 * 1024 * 1024
PREVIEW_SIDE = 4096  # bigger images are scaled down while decoding, to keep memory in check
_CACHE_SIZE = 300  # thumbnails kept in memory, across all panels (~20 MB at most)

ReadBytes = Callable[[str, int], bytes]
ThumbnailKey = Tuple[str, int, float]  # path, size, mtime: a changed file gets a new thumbnail

_image_exts: Optional[frozenset] = None
_tokens = itertools.count(1)
_thumbnails: "OrderedDict[ThumbnailKey, QIcon]" = OrderedDict()


def image_extensions() -> frozenset:
    """Extensions (".png", ...) Qt can decode here, looked up once."""
    global _image_exts
    if _image_exts is None:
        formats = {bytes(f).decode().lower() for f in QImageReader.supportedImageFormats()}
        _image_exts = frozenset("." + f for f in formats)
    return _image_exts


def is_image(entry: FileEntry) -> bool:
    return not entry.is_dir and os.path.splitext(entry.name)[1].lower() in image_extensions()


def thumbnail_key(entry: FileEntry) -> ThumbnailKey:
    return entry.path, entry.size, entry.mtime


def cached_thumbnail(key: ThumbnailKey) -> Optional[QIcon]:
    icon = _thumbnails.get(key)
    if icon is not None:
        _thumbnails.move_to_end(key)
    return icon


def cache_thumbnail(key: ThumbnailKey, image: QImage) -> QIcon:
    # Centred on a square, so names line up under wide and tall pictures alike.
    side = max(image.width(), image.height())
    canvas = QPixmap(side, side)
    canvas.fill(Qt.GlobalColor.transparent)
    painter = QPainter(canvas)
    painter.drawImage((side - image.width()) // 2, (side - image.height()) // 2, image)
    painter.end()
    icon = QIcon(canvas)
    _thumbnails[key] = icon
    while len(_thumbnails) > _CACHE_SIZE:
        _thumbnails.popitem(last=False)
    return icon


def decode_image(data: bytes, max_side: int) -> QImage:
    """Decode image bytes, scaled down to fit ``max_side`` (JPEGs decode faster that way)."""
    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buffer)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid() and (size.width() > max_side or size.height() > max_side):
        reader.setScaledSize(size.scaled(max_side, max_side, Qt.AspectRatioMode.KeepAspectRatio))
    image = reader.read()
    if image.isNull():
        raise ValueError(f"Cannot show this image: {reader.errorString()}")
    if image.width() > max_side or image.height() > max_side:
        image = image.scaled(max_side, max_side, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
    return image


class ImageLoader(QObject):
    """Reads and decodes images in one background thread.

    A requested preview goes first; thumbnails are worked through in the order asked for, and
    a new thumbnail request replaces the old one (e.g. after scrolling or changing folder).
    """

    thumbnail_ready = pyqtSignal(object, object)  # key, QImage
    thumbnail_failed = pyqtSignal(object)  # key
    image_ready = pyqtSignal(int, object, object)  # token, QImage or None, error or None

    def __init__(self, read: ReadBytes, parent=None):
        super().__init__(parent)
        self._read: Optional[ReadBytes] = read
        self._cond = threading.Condition()
        self._thumbs: List[Tuple[ThumbnailKey, str]] = []
        self._image: Optional[Tuple[int, str]] = None
        self._thread: Optional[threading.Thread] = None
        self._closed = False
        self._working = False
        self.on_close: Optional[Callable[[], None]] = None

    def want_thumbnails(self, wanted: Sequence[Tuple[ThumbnailKey, str]]) -> None:
        with self._cond:
            self._thumbs = list(wanted)
            self._wake()

    def load_image(self, path: str) -> int:
        """Start loading a full image; ``image_ready`` reports it with the returned token."""
        token = next(_tokens)
        with self._cond:
            self._image = (token, path)
            self._wake()
        return token

    def cancel_image(self) -> None:
        with self._cond:
            self._image = None

    def busy(self) -> bool:
        with self._cond:
            return bool(self._thumbs or self._image or self._working)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._thumbs, self._image = [], None
            self._read = None
            self._cond.notify_all()
        if self.on_close is not None:
            self.on_close()

    def _wake(self) -> None:
        if self._closed:
            return
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._work, name="lxscp-images", daemon=True)
            self._thread.start()
        self._cond.notify_all()

    def _emit(self, signal, *args) -> None:
        try:
            signal.emit(*args)
        except RuntimeError:
            pass  # the panel was closed meanwhile

    def _work(self) -> None:
        while True:
            with self._cond:
                self._working = False
                self._cond.notify_all()
                while not self._closed and self._image is None and not self._thumbs:
                    self._cond.wait()
                if self._closed:
                    return
                read = self._read
                image, self._image = self._image, None
                thumb = None if image is not None else self._thumbs.pop(0)
                self._working = True
            if image is not None:
                token, path = image
                try:
                    result = decode_image(read(path, PREVIEW_LIMIT), PREVIEW_SIDE)
                except Exception as exc:  # noqa: BLE001 - shown in the preview
                    self._emit(self.image_ready, token, None, exc)
                else:
                    self._emit(self.image_ready, token, result, None)
            else:
                key, path = thumb
                try:
                    result = decode_image(read(path, THUMBNAIL_LIMIT), THUMBNAIL_SIDE)
                except Exception:  # noqa: BLE001 - the file keeps its type icon
                    self._emit(self.thumbnail_failed, key)
                else:
                    self._emit(self.thumbnail_ready, key, result)


class _ScaledLabel(QLabel):
    """Shows a pixmap scaled to fit, never bigger than its real size."""

    def __init__(self):
        super().__init__()
        self._pixmap: Optional[QPixmap] = None
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        self.setMinimumSize(200, 150)

    def set_image(self, pixmap: Optional[QPixmap], text: str = "") -> None:
        self._pixmap = pixmap
        if pixmap is None:
            self.setPixmap(QPixmap())
            self.setText(text)
        else:
            self.setText("")
            self._rescale()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._rescale()

    def _rescale(self) -> None:
        if self._pixmap is None:
            return
        ratio = self.devicePixelRatioF()
        target = QSize(int(self.width() * ratio), int(self.height() * ratio))
        if self._pixmap.width() > target.width() or self._pixmap.height() > target.height():
            shown = self._pixmap.scaled(target, Qt.AspectRatioMode.KeepAspectRatio,
                                        Qt.TransformationMode.SmoothTransformation)
        else:
            shown = QPixmap(self._pixmap)
        shown.setDevicePixelRatio(ratio)
        self.setPixmap(shown)


class ImagePreview(QDialog):
    """Shows the images of a panel's folder one at a time, without downloading them.

    Left/Right (or Space/Backspace) go through the folder; Escape closes.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Preview")
        self.resize(900, 650)
        self.panel = None
        self.entries: List[FileEntry] = []
        self.index = 0
        self._token = 0
        self._loader: Optional[ImageLoader] = None
        self.image_size: Optional[QSize] = None  # of the shown image, once loaded
        self.error = ""

        self.view = _ScaledLabel()
        self.info = QLabel()
        self.info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.prev_button = QPushButton("◀ Previous")
        self.next_button = QPushButton("Next ▶")
        self.prev_button.clicked.connect(lambda: self.step(-1))
        self.next_button.clicked.connect(lambda: self.step(1))
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        for button in (self.prev_button, self.next_button, close):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        bottom = QHBoxLayout()
        bottom.addWidget(self.prev_button)
        bottom.addWidget(self.info, 1)
        bottom.addWidget(self.next_button)
        bottom.addWidget(close)
        layout = QVBoxLayout(self)
        layout.addWidget(self.view, 1)
        layout.addLayout(bottom)
        for keys, step in ((("Right", "Space", "PgDown"), 1), (("Left", "Backspace", "PgUp"), -1)):
            for key in keys:
                QShortcut(QKeySequence(key), self).activated.connect(lambda s=step: self.step(s))
        QShortcut(QKeySequence("Home"), self).activated.connect(lambda: self.show_index(0))
        QShortcut(QKeySequence("End"), self).activated.connect(lambda: self.show_index(len(self.entries) - 1))

    def show_entries(self, panel, entries: List[FileEntry], index: int) -> None:
        """Preview ``entries[index]``, with the others reachable by Next/Previous."""
        self._set_panel(panel)
        self.entries = list(entries)
        self.show_index(index)
        self.show()
        self.raise_()
        self.activateWindow()

    def _set_panel(self, panel) -> None:
        loader = panel.image_loader() if panel is not None else None
        if loader is self._loader:
            self.panel = panel
            return
        if self._loader is not None:
            self._loader.cancel_image()
            try:
                self._loader.image_ready.disconnect(self._on_image)
            except (TypeError, RuntimeError):
                pass
        self.panel, self._loader = panel, loader
        if loader is not None:
            loader.image_ready.connect(self._on_image)

    def step(self, delta: int) -> None:
        if self.entries:
            self.show_index((self.index + delta) % len(self.entries))

    def show_index(self, index: int) -> None:
        if not self.entries or self._loader is None:
            return
        self.index = max(0, min(index, len(self.entries) - 1))
        entry = self.entries[self.index]
        self.image_size, self.error = None, ""
        self.setWindowTitle(f"{entry.name} - Preview")
        self.view.set_image(None, "Loading…")
        self._update_info()
        self._token = self._loader.load_image(entry.path)
        many = len(self.entries) > 1
        self.prev_button.setEnabled(many)
        self.next_button.setEnabled(many)
        if self.panel is not None:
            self.panel.select_name(entry.name)

    def _on_image(self, token: int, image: Optional[QImage], error) -> None:
        if token != self._token:
            return  # an image the user has already moved past
        if image is None:
            self.error = str(error)
            self.view.set_image(None, self.error)
        else:
            self.image_size = image.size()
            self.view.set_image(QPixmap.fromImage(image))
        self._update_info()

    def _update_info(self) -> None:
        if not self.entries:
            self.info.clear()
            return
        entry = self.entries[self.index]
        parts = [entry.name, format_size(entry.size)]
        if self.image_size is not None:
            parts.insert(1, f"{self.image_size.width()} × {self.image_size.height()}")
        if len(self.entries) > 1:
            parts.append(f"{self.index + 1} of {len(self.entries)}")
        self.info.setText("   ·   ".join(parts))

    def closeEvent(self, event):
        self._set_panel(None)
        self.entries = []
        self.view.set_image(None)  # let go of the (possibly large) image
        super().closeEvent(event)

    def done(self, result):
        # Escape: same clean-up as closing the window.
        self._set_panel(None)
        self.entries = []
        self.view.set_image(None)
        super().done(result)
