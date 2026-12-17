import ctypes
import sys
import tempfile
import threading
import time
from ctypes import wintypes
from pathlib import Path

import mss
import win32api
import win32con
import win32gui

from PySide6.QtCore import (
    QPoint,
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    QThread,
    QTimer,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QGuiApplication,
    QIcon,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygon,
    QPolygonF,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)


# ============================================================
# CAMINHOS
# ============================================================

BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
ASSETS_DIR = BASE_DIR / "assets"

ICON_PATH = ASSETS_DIR / "logo.ico"
LOGO_PATH = ASSETS_DIR / "logo.jpeg"


# ============================================================
# ENTRADA DE MOUSE (SendInput)
# ============================================================

INPUT_MOUSE = 0


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [
        ("type", wintypes.DWORD),
        ("union", _INPUT_UNION),
    ]


def send_mouse_input(flags: int, mouse_data: int = 0) -> None:
    """Envia um evento de mouse para o Windows usando SendInput."""
    inp = INPUT(
        type=INPUT_MOUSE,
        union=_INPUT_UNION(
            mi=MOUSEINPUT(
                dx=0,
                dy=0,
                mouseData=wintypes.DWORD(mouse_data & 0xFFFFFFFF),
                dwFlags=wintypes.DWORD(flags),
                time=0,
                dwExtraInfo=0,
            )
        ),
    )
    ctypes.windll.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


_PRESS_FLAGS = {
    Qt.MouseButton.LeftButton: win32con.MOUSEEVENTF_LEFTDOWN,
    Qt.MouseButton.RightButton: win32con.MOUSEEVENTF_RIGHTDOWN,
    Qt.MouseButton.MiddleButton: win32con.MOUSEEVENTF_MIDDLEDOWN,
}

_RELEASE_FLAGS = {
    Qt.MouseButton.LeftButton: win32con.MOUSEEVENTF_LEFTUP,
    Qt.MouseButton.RightButton: win32con.MOUSEEVENTF_RIGHTUP,
    Qt.MouseButton.MiddleButton: win32con.MOUSEEVENTF_MIDDLEUP,
}


# ============================================================
# THREAD DE CAPTURA
# ============================================================

class CaptureThread(QThread):
    frame_ready = Signal()
    error_occurred = Signal(str)

    def __init__(self, monitor_index: int = 1, fps: int = 60):
        super().__init__()
        self.monitor_index = monitor_index
        self.target_fps = max(1, fps)
        self.running = False

        self.lock = threading.Lock()
        self.latest_frame = None
        self.frame_width = 0
        self.frame_height = 0
        self._frame_id = 0

        self.capture_fps = 0.0

    def set_monitor(self, monitor_index: int) -> None:
        with self.lock:
            self.monitor_index = monitor_index

    def set_fps(self, fps: int) -> None:
        self.target_fps = max(1, fps)

    def get_latest_frame(self):
        """Retorna (frame, width, height, frame_id) de forma thread-safe."""
        with self.lock:
            return (
                self.latest_frame,
                self.frame_width,
                self.frame_height,
                self._frame_id,
            )

    def run(self) -> None:
        self.running = True
        frame_counter = 0
        fps_start = time.perf_counter()

        try:
            with mss.mss() as sct:
                monitors = sct.monitors
                if len(monitors) <= 1:
                    raise RuntimeError("Nenhum monitor disponível para captura.")

                next_frame_time = time.perf_counter()

                while self.running:
                    with self.lock:
                        idx = self.monitor_index

                    if idx < 1 or idx >= len(monitors):
                        idx = 1

                    monitor = monitors[idx]
                    screenshot = sct.grab(monitor)

                    width = screenshot.width
                    height = screenshot.height
                    # MSS retorna BGRA; mantemos os bytes diretamente para evitar
                    # conversões desnecessárias com NumPy/PIL.
                    frame = bytes(screenshot.bgra)

                    with self.lock:
                        self.latest_frame = frame
                        self.frame_width = width
                        self.frame_height = height
                        self._frame_id += 1

                    self.frame_ready.emit()

                    frame_counter += 1
                    now = time.perf_counter()
                    elapsed = now - fps_start
                    if elapsed >= 1.0:
                        self.capture_fps = frame_counter / elapsed
                        frame_counter = 0
                        fps_start = now

                    frame_interval = 1.0 / max(1, self.target_fps)
                    next_frame_time += frame_interval
                    sleep_time = next_frame_time - time.perf_counter()

                    if sleep_time > 0:
                        time.sleep(sleep_time)
                    else:
                        next_frame_time = time.perf_counter()

        except Exception as e:
            self.error_occurred.emit(str(e))
        finally:
            self.running = False

    def stop(self) -> None:
        self.running = False
        if self.isRunning():
            self.wait(2000)


# ============================================================
# PREVIEW
# ============================================================

class PreviewWidget(QWidget):

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(400, 250)

        self.image = None
        self._frame_buffer = None
        self._scaled_pixmap: QPixmap | None = None
        self.frame_width = 0
        self.frame_height = 0

        self.control_enabled = False
        self.monitor_geometry = QRect()
        self.show_welcome = True

        self._cursor_on_remote = False
        self._reentry_blocked_until = 0.0
        self._last_cursor_pos: tuple[int, int] | None = None
        self._cursor_cache: dict[int, tuple[QPixmap, int, int]] = {}
        self._cursor_timer = QTimer(self)
        self._cursor_timer.setInterval(8)
        self._cursor_timer.timeout.connect(self._check_remote_cursor_exit)

        self._logo_pixmap = (
            QPixmap(str(LOGO_PATH)) if LOGO_PATH.exists() else QPixmap()
        )

        self._credits_label = QLabel(self)
        self._credits_label.setObjectName("creditsLabel")
        self._credits_label.setOpenExternalLinks(True)
        self._credits_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._credits_label.setTextFormat(Qt.TextFormat.RichText)
        self._credits_label.setText(
            '<div style="color: #8b949e; font-size: 9.5pt; line-height: 1.7;">'
            'Desenvolvido por '
            '<a href="https://github.com/valeedimilson" '
            'style="color: #60a5fa; text-decoration: none; font-weight: 600;">valeedimilson</a><br>'
            'GitHub: <a href="https://github.com/valeedimilson" '
            'style="color: #60a5fa; text-decoration: none;">https://github.com/valeedimilson</a><br>'
            'Repositório: <a href="https://github.com/valeedimilson/PyScreenControl" '
            'style="color: #60a5fa; text-decoration: none;">https://github.com/valeedimilson/PyScreenControl</a>'
            '</div>'
        )
        self._credits_label.setStyleSheet("background: transparent;")

        self.setMouseTracking(True)
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Expanding,
        )

    def set_monitor_geometry(self, geometry: QRect) -> None:
        self.monitor_geometry = geometry

    def set_control_enabled(self, enabled: bool) -> None:
        self.control_enabled = enabled
        self._cursor_on_remote = False
        self._last_cursor_pos = None
        if enabled and not self.show_welcome:
            self._cursor_timer.start()
        else:
            self._cursor_timer.stop()

    def set_welcome(self, enabled: bool) -> None:
        self.show_welcome = enabled
        self._credits_label.setVisible(enabled)
        if enabled:
            self._cursor_timer.stop()
            self._cursor_on_remote = False
            self._last_cursor_pos = None
            self.image = None
            self._frame_buffer = None
            self._scaled_pixmap = None
            self.frame_width = 0
            self.frame_height = 0
            self._update_credits_geometry()
        elif self.control_enabled:
            self._cursor_timer.start()
        self.update()

    def set_frame(self, frame: bytes, width: int, height: int) -> None:
        if not frame or width <= 0 or height <= 0:
            return

        try:
            image = QImage(
                frame,
                width,
                height,
                width * 4,
                QImage.Format.Format_RGB32,
            )
        except Exception as e:
            print(f"Erro ao criar QImage: {e}")
            return

        # Mantém referência ao buffer enquanto a QImage estiver ativa.
        self._frame_buffer = frame
        self.image = image
        self._scaled_pixmap = None
        self.frame_width = width
        self.frame_height = height
        self.show_welcome = False
        self._credits_label.setVisible(False)
        if self.control_enabled and not self._cursor_timer.isActive():
            self._cursor_timer.start()
        self.update()

    def _welcome_metrics(self) -> tuple[int, int]:
        height = self.height()
        logo_size = min(110, max(70, int(height * 0.22)))
        logo_y = int(height * 0.22)
        return logo_size, logo_y

    def _update_credits_geometry(self) -> None:
        logo_size, logo_y = self._welcome_metrics()
        credits_y = logo_y + logo_size + 25 + 40 + 44
        self._credits_label.setGeometry(0, credits_y, self.width(), 80)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._scaled_pixmap = None
        self._update_credits_geometry()

    def _get_render_rect(self) -> QRect | None:
        """Calcula o retângulo de exibição mantendo a proporção do frame."""
        if self.frame_width <= 0 or self.frame_height <= 0:
            return None

        widget_width = self.width()
        widget_height = self.height()
        if widget_width <= 0 or widget_height <= 0:
            return None

        scale = min(
            widget_width / self.frame_width,
            widget_height / self.frame_height,
        )
        draw_width = int(self.frame_width * scale)
        draw_height = int(self.frame_height * scale)
        offset_x = (widget_width - draw_width) // 2
        offset_y = (widget_height - draw_height) // 2

        return QRect(offset_x, offset_y, draw_width, draw_height)

    def preview_to_screen(self, pos: QPoint) -> QPoint | None:
        render_rect = self._get_render_rect()
        if render_rect is None or render_rect.width() <= 0 or render_rect.height() <= 0:
            return None

        rel_x = (pos.x() - render_rect.x()) / render_rect.width()
        rel_y = (pos.y() - render_rect.y()) / render_rect.height()

        if not (0 <= rel_x < 1 and 0 <= rel_y < 1):
            return None

        monitor_x = int(self.monitor_geometry.x() + rel_x * self.monitor_geometry.width())
        monitor_y = int(self.monitor_geometry.y() + rel_y * self.monitor_geometry.height())
        return QPoint(monitor_x, monitor_y)

    def _is_self_on_target_monitor(self) -> bool:
        if self.monitor_geometry.isEmpty():
            return False
        return self.monitor_geometry.contains(
            self.mapToGlobal(self.rect().center())
        )

    def _move_remote_cursor(self, pos: QPoint, clamp_interior: bool = True) -> bool:
        screen_pos = self.preview_to_screen(pos)
        if screen_pos is None:
            return False

        x, y = screen_pos.x(), screen_pos.y()
        geo = self.monitor_geometry
        if clamp_interior and geo.width() > 4 and geo.height() > 4:
            x = min(max(x, geo.left() + 2), geo.right() - 2)
            y = min(max(y, geo.top() + 2), geo.bottom() - 2)

        win32api.SetCursorPos((x, y))
        if not self._is_self_on_target_monitor():
            self._cursor_on_remote = True
        return True

    def _check_remote_cursor_exit(self) -> None:
        if (
            not self.control_enabled
            or self.show_welcome
            or not self.isVisible()
            or self.window().isMinimized()
            or self._is_self_on_target_monitor()
        ):
            self._cursor_on_remote = False
            return

        geo = self.monitor_geometry
        render_rect = self._get_render_rect()
        if geo.width() <= 4 or geo.height() <= 4 or render_rect is None:
            return

        cx, cy = win32api.GetCursorPos()
        left, top = geo.left(), geo.top()
        right, bottom = geo.right(), geo.bottom()

        if left + 2 <= cx <= right - 2 and top + 2 <= cy <= bottom - 2:
            self._cursor_on_remote = True
            if (cx, cy) != self._last_cursor_pos:
                self._last_cursor_pos = (cx, cy)
                self.update()
            return

        if not self._cursor_on_remote:
            return

        if cx <= left or cx >= right or cy <= top or cy >= bottom:
            rel_x = min(max((cx - left) / geo.width(), 0.0), 1.0)
            rel_y = min(max((cy - top) / geo.height(), 0.0), 1.0)

            global_tl = self.mapToGlobal(render_rect.topLeft())
            gx = global_tl.x() + rel_x * render_rect.width()
            gy = global_tl.y() + rel_y * render_rect.height()

            exit_offset = 6
            if cx <= left:
                gx = global_tl.x() - exit_offset
            elif cx >= right:
                gx = global_tl.x() + render_rect.width() + exit_offset

            if cy <= top:
                gy = global_tl.y() - exit_offset
            elif cy >= bottom:
                gy = global_tl.y() + render_rect.height() + exit_offset

            win32api.SetCursorPos((int(round(gx)), int(round(gy))))
            self._cursor_on_remote = False
            self._last_cursor_pos = None
            self._reentry_blocked_until = time.monotonic() + 0.25
            self.update()

    def _get_system_cursor(self) -> tuple[QPixmap, int, int] | None:
        """Obtém e faz cache do cursor atual do Windows (com hotspot)."""
        try:
            flags, hcursor, _ = win32gui.GetCursorInfo()
            if not (flags & win32con.CURSOR_SHOWING) or not hcursor:
                return None

            cached = self._cursor_cache.get(hcursor)
            if cached is not None:
                return cached

            info = win32gui.GetIconInfo(hcursor)
            try:
                hx, hy = int(info[1]), int(info[2])
            finally:
                if info[3]:
                    win32gui.DeleteObject(info[3])
                if info[4]:
                    win32gui.DeleteObject(info[4])

            image = QImage.fromHICON(hcursor)
            if image.isNull():
                return None

            pixmap = QPixmap.fromImage(image)
            if pixmap.isNull():
                return None

            if len(self._cursor_cache) >= 64:
                self._cursor_cache.clear()
            self._cursor_cache[hcursor] = (pixmap, hx, hy)
            return pixmap, hx, hy
        except Exception:
            return None

    def draw_cursor(self, painter: QPainter, render_rect: QRect) -> None:
        if not self.control_enabled:
            return

        monitor_width = self.monitor_geometry.width()
        monitor_height = self.monitor_geometry.height()
        if monitor_width <= 0 or monitor_height <= 0:
            return

        cursor_pos = win32api.GetCursorPos()
        rel_x = (cursor_pos[0] - self.monitor_geometry.x()) / monitor_width
        rel_y = (cursor_pos[1] - self.monitor_geometry.y()) / monitor_height

        if not (0 <= rel_x <= 1 and 0 <= rel_y <= 1):
            return

        x = int(render_rect.x() + rel_x * render_rect.width())
        y = int(render_rect.y() + rel_y * render_rect.height())

        system_cursor = self._get_system_cursor()
        if system_cursor is not None:
            pixmap, hx, hy = system_cursor
            painter.drawPixmap(x - hx, y - hy, pixmap)
            return

        # Fallback vetorial com antialiasing caso o cursor do sistema falhe.
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pointer = QPolygonF([
            QPointF(x, y),
            QPointF(x, y + 16.0),
            QPointF(x + 4.2, y + 12.2),
            QPointF(x + 7.4, y + 18.2),
            QPointF(x + 9.6, y + 17.1),
            QPointF(x + 6.4, y + 11.2),
            QPointF(x + 11.8, y + 11.2),
        ])
        painter.setPen(QPen(QColor(0, 0, 0), 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        painter.setBrush(QBrush(QColor(255, 255, 255)))
        painter.drawPolygon(pointer)
        painter.restore()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.fillRect(self.rect(), QColor("#111111"))

        if self.show_welcome or self.image is None:
            self.draw_welcome(painter)
            painter.end()
            return

        render_rect = self._get_render_rect()
        if render_rect is None:
            painter.end()
            return

        if (
            self._scaled_pixmap is None
            or self._scaled_pixmap.size() != render_rect.size()
        ):
            scaled_image = self.image.scaled(
                render_rect.size(),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._scaled_pixmap = QPixmap.fromImage(scaled_image)

        painter.drawPixmap(render_rect.topLeft(), self._scaled_pixmap)
        self.draw_cursor(painter, render_rect)
        painter.end()

    def draw_welcome(self, painter: QPainter) -> None:
        width = self.width()
        height = self.height()
        center_x = width // 2

        logo_size, logo_y = self._welcome_metrics()
        logo_x = center_x - logo_size // 2

        if not self._logo_pixmap.isNull():
            scaled_logo = self._logo_pixmap.scaled(
                logo_size,
                logo_size,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            painter.drawPixmap(logo_x, logo_y, scaled_logo)

        title_y = logo_y + logo_size + 25
        painter.setPen(QColor("#f2f2f2"))
        font = painter.font()
        font.setBold(True)
        font.setPointSize(24)
        painter.setFont(font)
        painter.drawText(
            QRect(0, title_y, width, 40),
            Qt.AlignmentFlag.AlignCenter,
            "PyScreenControl",
        )

        subtitle_y = title_y + 40
        font.setBold(False)
        font.setPointSize(11)
        painter.setFont(font)
        painter.setPen(QColor("#aaaaaa"))
        painter.drawText(
            QRect(0, subtitle_y, width, 30),
            Qt.AlignmentFlag.AlignCenter,
            "Visualização e controle da segunda tela",
        )

    # --------------------------------------------------------
    # Mouse
    # --------------------------------------------------------

    def mouseMoveEvent(self, event) -> None:
        if not self.control_enabled:
            return
        if time.monotonic() < self._reentry_blocked_until:
            return
        self._move_remote_cursor(event.position().toPoint())

    def mousePressEvent(self, event) -> None:
        if not self.control_enabled:
            return
        if not self._move_remote_cursor(event.position().toPoint()):
            return
        flag = _PRESS_FLAGS.get(event.button())
        if flag is not None:
            send_mouse_input(flag)

    def mouseReleaseEvent(self, event) -> None:
        if not self.control_enabled:
            return
        flag = _RELEASE_FLAGS.get(event.button())
        if flag is not None:
            send_mouse_input(flag)

    def mouseDoubleClickEvent(self, event) -> None:
        if not self.control_enabled:
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if not self._move_remote_cursor(event.position().toPoint()):
            return
        # O 1º clique já foi enviado por mousePressEvent/mouseReleaseEvent;
        # o mouseReleaseEvent subsequente completará este 2º clique.
        send_mouse_input(win32con.MOUSEEVENTF_LEFTDOWN)

    def wheelEvent(self, event) -> None:
        if not self.control_enabled:
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        self._move_remote_cursor(event.position().toPoint())
        send_mouse_input(win32con.MOUSEEVENTF_WHEEL, delta)


# ============================================================
# LAYOUT RESPONSIVO
# ============================================================

class FlowLayout(QLayout):
    """Layout que quebra os controles em novas linhas quando a janela estreita."""

    def __init__(self, parent=None, margin: int = 8, spacing: int = 8):
        super().__init__(parent)
        self._items = []
        self._spacing = spacing
        self.setContentsMargins(margin, margin, margin, margin)

    def addItem(self, item) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int):
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self):
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, width: int) -> int:
        return self._do_layout(QRect(0, 0, width, 0), test_only=True)

    def setGeometry(self, rect: QRect) -> None:
        super().setGeometry(rect)
        self._do_layout(rect, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(margins.left() + margins.right(), margins.top() + margins.bottom())
        return size

    def _do_layout(self, rect: QRect, test_only: bool) -> int:
        margins = self.contentsMargins()
        effective = rect.adjusted(
            margins.left(), margins.top(), -margins.right(), -margins.bottom()
        )
        x = effective.x()
        y = effective.y()
        line_height = 0
        lines = []
        current_line = []

        for item in self._items:
            hint = item.sizeHint().expandedTo(item.minimumSize())
            next_x = x + hint.width() + self._spacing
            if next_x - self._spacing > effective.right() + 1 and line_height > 0:
                lines.append((y, line_height, current_line))
                current_line = []
                x = effective.x()
                y += line_height + self._spacing
                next_x = x + hint.width() + self._spacing
                line_height = 0

            current_line.append((item, x, hint))
            x = next_x
            line_height = max(line_height, hint.height())

        if current_line:
            lines.append((y, line_height, current_line))

        if not test_only:
            for line_y, lh, row_items in lines:
                for item, item_x, hint in row_items:
                    item_y = line_y + (lh - hint.height()) // 2
                    item.setGeometry(QRect(QPoint(item_x, item_y), hint))

        return y + line_height - rect.y() + margins.bottom()


def _build_ui_icons(directory: Path) -> dict[str, str]:
    """Gera ícones PNG com antialiasing para setas e checkbox do QSS."""

    def save_path_icon(filename: str, color: str, points: list[tuple[float, float]]) -> str:
        pixmap = QPixmap(24, 24)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(
            QColor(color),
            2.6,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin,
        )
        painter.setPen(pen)
        path = QPainterPath()
        path.moveTo(QPointF(*points[0]))
        for x, y in points[1:]:
            path.lineTo(QPointF(x, y))
        painter.drawPath(path)
        painter.end()
        out = directory / filename
        pixmap.save(str(out), "PNG")
        return out.as_posix()

    return {
        "down": save_path_icon("down.png", "#475569", [(6, 9), (12, 15), (18, 9)]),
        "down_disabled": save_path_icon(
            "down_disabled.png", "#94a3b8", [(6, 9), (12, 15), (18, 9)]
        ),
        "up": save_path_icon("up.png", "#475569", [(6, 15), (12, 9), (18, 15)]),
    }


def _render_icon_pixmap(draw_fn) -> QPixmap:
    pixmap = QPixmap(24, 24)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    draw_fn(painter)
    painter.end()
    return pixmap


def _make_refresh_icon() -> QIcon:
    def draw(color: str):
        def _inner(painter: QPainter) -> None:
            pen = QPen(
                QColor(color),
                2.2,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            painter.setPen(pen)
            painter.drawArc(QRectF(4.5, 4.5, 15.0, 15.0), 40 * 16, 280 * 16)
            arrow = QPolygonF([
                QPointF(16.0, 3.5),
                QPointF(20.0, 8.2),
                QPointF(14.5, 8.8),
            ])
            painter.setBrush(QBrush(QColor(color)))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawPolygon(arrow)
        return _inner

    icon = QIcon()
    icon.addPixmap(_render_icon_pixmap(draw("#334155")), QIcon.Mode.Normal)
    icon.addPixmap(_render_icon_pixmap(draw("#94a3b8")), QIcon.Mode.Disabled)
    return icon


def _make_pin_icon() -> QIcon:
    def draw(color: str):
        def _inner(painter: QPainter) -> None:
            pen = QPen(
                QColor(color),
                2.0,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            painter.setPen(pen)
            painter.setBrush(QBrush(QColor(color)))
            # Cabeça e corpo do alfinete
            head = QPolygonF([
                QPointF(9.0, 4.5),
                QPointF(15.0, 4.5),
                QPointF(14.0, 10.5),
                QPointF(17.0, 13.5),
                QPointF(7.0, 13.5),
                QPointF(10.0, 10.5),
            ])
            painter.drawPolygon(head)
            painter.drawLine(QPointF(12.0, 13.5), QPointF(12.0, 20.0))
        return _inner

    icon = QIcon()
    icon.addPixmap(_render_icon_pixmap(draw("#475569")), QIcon.Mode.Normal, QIcon.State.Off)
    icon.addPixmap(_render_icon_pixmap(draw("#ffffff")), QIcon.Mode.Normal, QIcon.State.On)
    return icon


def _make_cursor_icon() -> QIcon:
    def draw(color: str):
        def _inner(painter: QPainter) -> None:
            pen = QPen(
                QColor(color),
                1.8,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            painter.setPen(pen)
            painter.setBrush(QBrush(QColor(color)))
            pointer = QPolygonF([
                QPointF(6.5, 4.0),
                QPointF(6.5, 18.0),
                QPointF(10.2, 14.5),
                QPointF(13.2, 20.0),
                QPointF(15.3, 19.0),
                QPointF(12.3, 13.5),
                QPointF(17.5, 13.5),
            ])
            painter.drawPolygon(pointer)
        return _inner

    icon = QIcon()
    icon.addPixmap(_render_icon_pixmap(draw("#475569")), QIcon.Mode.Normal, QIcon.State.Off)
    icon.addPixmap(_render_icon_pixmap(draw("#ffffff")), QIcon.Mode.Normal, QIcon.State.On)
    return icon


# ============================================================
# JANELA PRINCIPAL
# ============================================================

class ScreenMirror(QMainWindow):

    def __init__(self):
        super().__init__()
        self.setWindowTitle("PyScreenControl")
        if ICON_PATH.exists():
            self.setWindowIcon(QIcon(str(ICON_PATH)))
        self.resize(1100, 700)
        self.setMinimumSize(840, 550)

        self.capture_thread: CaptureThread | None = None
        self._last_rendered_frame_id = -1
        self._icon_temp_dir = tempfile.TemporaryDirectory(prefix="pyscreencontrol_")
        self._ui_icons = _build_ui_icons(Path(self._icon_temp_dir.name))

        self.setup_ui()
        self.refresh_monitors()

        app = QGuiApplication.instance()
        if app is not None:
            app.screenAdded.connect(self.on_screens_changed)
            app.screenRemoved.connect(self.on_screens_changed)

        self.fps_timer = QTimer(self)
        self.fps_timer.setInterval(500)
        self.fps_timer.timeout.connect(self.update_fps)

    # ========================================================
    # INTERFACE
    # ========================================================

    def setup_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)

        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(10, 10, 10, 10)
        main_layout.setSpacing(8)

        controls = QFrame()
        controls.setObjectName("controls")
        controls.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Minimum,
        )
        controls_outer_layout = QHBoxLayout(controls)
        controls_outer_layout.setContentsMargins(10, 10, 10, 10)
        controls_outer_layout.setSpacing(8)

        controls_left = QWidget()
        controls_left.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Minimum,
        )
        controls_layout = FlowLayout(controls_left, margin=0, spacing=8)

        # Monitor
        controls_layout.addWidget(QLabel("Monitor:"))
        self.monitor_combo = QComboBox()
        self.monitor_combo.setMinimumWidth(210)
        self.monitor_combo.setMinimumHeight(34)
        self.monitor_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToContents
        )
        self.monitor_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self.monitor_combo.currentIndexChanged.connect(self.monitor_changed)
        controls_layout.addWidget(self.monitor_combo)

        self.refresh_button = QPushButton("")
        self.refresh_button.setObjectName("iconButton")
        self.refresh_button.setIcon(_make_refresh_icon())
        self.refresh_button.setIconSize(QSize(18, 18))
        self.refresh_button.setFixedSize(34, 34)
        self.refresh_button.setToolTip("Atualizar lista de monitores")
        self.refresh_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_button.clicked.connect(self.refresh_monitors)
        controls_layout.addWidget(self.refresh_button)

        # FPS
        controls_layout.addWidget(QLabel("FPS:"))
        self.fps_spin = QSpinBox()
        self.fps_spin.setRange(15, 120)
        self.fps_spin.setValue(60)
        self.fps_spin.setMinimumHeight(34)
        self.fps_spin.setFixedWidth(68)
        self.fps_spin.valueChanged.connect(self.fps_changed)
        controls_layout.addWidget(self.fps_spin)

        # Controle pela janela
        self.control_button = QPushButton("")
        self.control_button.setObjectName("iconToggleButton")
        self.control_button.setCheckable(True)
        self.control_button.setIcon(_make_cursor_icon())
        self.control_button.setIconSize(QSize(18, 18))
        self.control_button.setFixedSize(34, 34)
        self.control_button.setToolTip("Controle pela janela: Desativado")
        self.control_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.control_button.toggled.connect(self.control_mode_toggled)
        controls_layout.addWidget(self.control_button)

        # Sempre no topo
        self.always_on_top = QPushButton("")
        self.always_on_top.setObjectName("iconToggleButton")
        self.always_on_top.setCheckable(True)
        self.always_on_top.setIcon(_make_pin_icon())
        self.always_on_top.setIconSize(QSize(18, 18))
        self.always_on_top.setFixedSize(34, 34)
        self.always_on_top.setToolTip("Sempre no topo: Desativado")
        self.always_on_top.setCursor(Qt.CursorShape.PointingHandCursor)
        self.always_on_top.toggled.connect(self.toggle_always_on_top)
        controls_layout.addWidget(self.always_on_top)

        # FPS real e Status
        self.fps_label = QLabel("Captura: -- FPS")
        self.fps_label.setObjectName("badge")
        self.fps_label.setMinimumHeight(34)
        controls_layout.addWidget(self.fps_label)

        self.status_label = QLabel("Parado")
        self.status_label.setObjectName("statusBadge")
        self.status_label.setProperty("state", "idle")
        self.status_label.setMinimumHeight(34)
        # controls_layout.addWidget(self.status_label)

        # Botão Iniciar/Parar (alinhado à direita)
        self.start_button = QPushButton("Iniciar")
        self.start_button.setObjectName("primaryButton")
        self.start_button.setProperty("capturing", "false")
        self.start_button.setMinimumWidth(104)
        self.start_button.setMinimumHeight(34)
        self.start_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.start_button.clicked.connect(self.toggle_capture)

        controls_outer_layout.addWidget(controls_left, 1)
        controls_outer_layout.addWidget(
            self.start_button,
            0,
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
        )

        main_layout.addWidget(controls)

        # Preview
        self.preview = PreviewWidget()
        self.preview.setObjectName("preview")
        main_layout.addWidget(self.preview, 1)

        stylesheet = """
            QMainWindow {
                background: #f1f5f9;
            }
            QWidget {
                font-family: "Segoe UI", sans-serif;
                font-size: 9.5pt;
                color: #0f172a;
            }
            #preview {
                background: #111111;
                border: 1px solid #334155;
                border-radius: 8px;
            }
            #controls {
                background: #ffffff;
                border: 1px solid #e2e8f0;
                border-radius: 8px;
            }
            QLabel {
                color: #475569;
                font-weight: 500;
            }
            #badge {
                background: #f1f5f9;
                color: #334155;
                border: 1px solid #e2e8f0;
                border-radius: 12px;
                padding: 4px 10px;
                font-weight: 600;
            }
            #statusBadge {
                border-radius: 12px;
                padding: 4px 10px;
                font-weight: 600;
            }
            #statusBadge[state="idle"] {
                background: #f1f5f9;
                color: #475569;
                border: 1px solid #e2e8f0;
            }
            #statusBadge[state="running"] {
                background: #dcfce7;
                color: #166534;
                border: 1px solid #bbf7d0;
            }
            #statusBadge[state="error"] {
                background: #fee2e2;
                color: #991b1b;
                border: 1px solid #fecaca;
            }
            QComboBox,
            QSpinBox {
                background: #ffffff;
                border: 1px solid #cbd5e1;
                border-radius: 6px;
                padding: 4px 10px;
                color: #0f172a;
            }
            QComboBox {
                padding-right: 28px;
            }
            QComboBox:hover,
            QSpinBox:hover {
                border-color: #94a3b8;
                background: #f8fafc;
            }
            QComboBox:focus,
            QComboBox:on,
            QSpinBox:focus {
                border-color: #2563eb;
                background: #ffffff;
            }
            QComboBox:disabled,
            QSpinBox:disabled {
                background: #f1f5f9;
                color: #94a3b8;
                border-color: #e2e8f0;
            }
            QComboBox::drop-down {
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 26px;
                border-left: none;
                border-top-right-radius: 6px;
                border-bottom-right-radius: 6px;
            }
            QComboBox::down-arrow {
                image: url(__ICON_DOWN__);
                width: 12px;
                height: 12px;
            }
            QComboBox::down-arrow:disabled {
                image: url(__ICON_DOWN_DISABLED__);
            }
            QComboBox QAbstractItemView {
                background: #ffffff;
                border: 1px solid #cbd5e1;
                border-radius: 6px;
                padding: 4px;
                outline: none;
                selection-background-color: #eff6ff;
                selection-color: #1d4ed8;
            }
            QComboBox QAbstractItemView::item {
                min-height: 28px;
                padding: 4px 8px;
                border-radius: 4px;
            }
            QSpinBox::up-button,
            QSpinBox::down-button {
                subcontrol-origin: border;
                width: 22px;
                border: none;
                background: transparent;
            }
            QSpinBox::up-button {
                subcontrol-position: top right;
                border-top-right-radius: 6px;
            }
            QSpinBox::down-button {
                subcontrol-position: bottom right;
                border-bottom-right-radius: 6px;
            }
            QSpinBox::up-button:hover,
            QSpinBox::down-button:hover {
                background: #e2e8f0;
            }
            QSpinBox::up-arrow {
                image: url(__ICON_UP__);
                width: 10px;
                height: 10px;
            }
            QSpinBox::down-arrow {
                image: url(__ICON_DOWN__);
                width: 10px;
                height: 10px;
            }
            #primaryButton {
                background: #2563eb;
                color: #ffffff;
                border: none;
                border-radius: 6px;
                padding: 6px 18px;
                font-weight: 600;
            }
            #primaryButton:hover {
                background: #1d4ed8;
            }
            #primaryButton:pressed {
                background: #1e40af;
            }
            #primaryButton[capturing="true"] {
                background: #dc2626;
            }
            #primaryButton[capturing="true"]:hover {
                background: #b91c1c;
            }
            #primaryButton[capturing="true"]:pressed {
                background: #991b1b;
            }
            #iconButton,
            #iconToggleButton {
                background: #ffffff;
                border: 1px solid #cbd5e1;
                border-radius: 6px;
                padding: 0px;
            }
            #iconButton:hover,
            #iconToggleButton:hover {
                background: #f8fafc;
                border-color: #94a3b8;
            }
            #iconButton:pressed,
            #iconToggleButton:pressed {
                background: #e2e8f0;
            }
            #iconButton:disabled {
                background: #f1f5f9;
                border-color: #e2e8f0;
            }
            #iconToggleButton:checked {
                background: #2563eb;
                border-color: #2563eb;
            }
            #iconToggleButton:checked:hover {
                background: #1d4ed8;
                border-color: #1d4ed8;
            }
        """
        stylesheet = (
            stylesheet.replace("__ICON_DOWN__", self._ui_icons["down"])
            .replace("__ICON_DOWN_DISABLED__", self._ui_icons["down_disabled"])
            .replace("__ICON_UP__", self._ui_icons["up"])
        )
        self.setStyleSheet(stylesheet)

    # ========================================================
    # MONITORES
    # ========================================================

    def on_screens_changed(self, _screen) -> None:
        if self.capture_thread is None:
            self.refresh_monitors()

    def refresh_monitors(self) -> None:
        previous_count = self.monitor_combo.count()
        previous_data = self.monitor_combo.currentData()
        self.monitor_combo.blockSignals(True)
        self.monitor_combo.clear()

        primary_combo_index = None

        try:
            with mss.mss() as sct:
                monitors = sct.monitors
                # monitors[0] é o desktop virtual inteiro; começamos no monitor 1.
                for index in range(1, len(monitors)):
                    monitor = monitors[index]
                    is_primary = monitor["left"] == 0 and monitor["top"] == 0
                    suffix = " (Principal)" if is_primary else ""
                    text = (
                        f"Monitor {index} - "
                        f"{monitor['width']}x{monitor['height']}{suffix}"
                    )
                    self.monitor_combo.addItem(text, index)
                    if is_primary:
                        primary_combo_index = self.monitor_combo.count() - 1
        except Exception as e:
            self._set_status(f"Erro: {e}", "error")

        self.monitor_combo.blockSignals(False)

        count = self.monitor_combo.count()
        if count > 0:
            target_idx = self.monitor_combo.findData(previous_data)

            # Se há exatamente 2 monitores (na inicialização ou ao conectar o 2º),
            # seleciona automaticamente o monitor que não é o principal.
            if count == 2 and primary_combo_index is not None and (
                previous_data is None or previous_count < 2 or target_idx < 0
            ):
                target_idx = 1 - primary_combo_index
            elif target_idx < 0:
                target_idx = 0

            self.monitor_combo.setCurrentIndex(target_idx)
            self.update_monitor_geometry()

    def monitor_changed(self, index: int) -> None:
        self.update_monitor_geometry()
        if self.capture_thread:
            monitor_index = self.monitor_combo.itemData(index)
            if monitor_index is not None:
                self.capture_thread.set_monitor(monitor_index)

    def update_monitor_geometry(self) -> None:
        index = self.monitor_combo.currentData()
        if index is None:
            return

        try:
            with mss.mss() as sct:
                monitor = sct.monitors[index]
                geometry = QRect(
                    monitor["left"],
                    monitor["top"],
                    monitor["width"],
                    monitor["height"],
                )
                self.preview.set_monitor_geometry(geometry)
        except Exception as e:
            self._set_status(f"Erro ao obter monitor: {e}", "error")

    # ========================================================
    # CONTROLES
    # ========================================================

    def fps_changed(self, value: int) -> None:
        if self.capture_thread:
            self.capture_thread.set_fps(value)

    def control_mode_toggled(self, enabled: bool) -> None:
        self.preview.set_control_enabled(enabled)
        self.control_button.setToolTip(
            "Controle pela janela: Ativado"
            if enabled
            else "Controle pela janela: Desativado"
        )

    def toggle_always_on_top(self, enabled: bool) -> None:
        self.always_on_top.setToolTip(
            "Sempre no topo: Ativado"
            if enabled
            else "Sempre no topo: Desativado"
        )
        was_maximized = self.isMaximized()
        geometry = self.geometry()

        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, enabled)
        self.show()

        if was_maximized:
            self.showMaximized()
        else:
            self.setGeometry(geometry)

    # ========================================================
    # CAPTURA
    # ========================================================

    def toggle_capture(self) -> None:
        if self.capture_thread is None:
            self.start_capture()
        else:
            self.stop_capture()

    def start_capture(self) -> None:
        monitor_index = self.monitor_combo.currentData()
        if monitor_index is None:
            self._set_status("Nenhum monitor disponível", "error")
            return

        fps = self.fps_spin.value()
        self.update_monitor_geometry()
        self.preview.set_welcome(False)
        self._last_rendered_frame_id = -1

        self.capture_thread = CaptureThread(monitor_index=monitor_index, fps=fps)
        self.capture_thread.frame_ready.connect(
            self.update_preview,
            Qt.ConnectionType.QueuedConnection,
        )
        self.capture_thread.error_occurred.connect(
            self.on_capture_error,
            Qt.ConnectionType.QueuedConnection,
        )
        self.capture_thread.start()
        self.fps_timer.start()

        self.start_button.setText("Parar")
        self._set_widget_property(self.start_button, "capturing", "true")
        self._set_status("Capturando", "running")
        self.monitor_combo.setEnabled(False)
        self.refresh_button.setEnabled(False)

    def stop_capture(self) -> None:
        self.fps_timer.stop()

        if self.capture_thread:
            self.capture_thread.stop()
            self.capture_thread = None

        self._last_rendered_frame_id = -1
        self.preview.set_welcome(True)

        self.start_button.setText("Iniciar")
        self._set_widget_property(self.start_button, "capturing", "false")
        self._set_status("Parado", "idle")
        self.fps_label.setText("Captura: -- FPS")
        self.monitor_combo.setEnabled(True)
        self.refresh_button.setEnabled(True)

    def on_capture_error(self, message: str) -> None:
        self.stop_capture()
        self._set_status(f"Erro: {message}", "error")

    @staticmethod
    def _set_widget_property(widget: QWidget, name: str, value: str) -> None:
        widget.setProperty(name, value)
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _set_status(self, text: str, state: str = "idle") -> None:
        self.status_label.setText(text)
        self._set_widget_property(self.status_label, "state", state)

    def update_preview(self) -> None:
        if not self.capture_thread:
            return

        frame, width, height, frame_id = self.capture_thread.get_latest_frame()
        if frame is None or frame_id == self._last_rendered_frame_id:
            return

        self._last_rendered_frame_id = frame_id
        self.preview.set_frame(frame, width, height)

    def update_fps(self) -> None:
        if not self.capture_thread:
            self.fps_label.setText("Captura: -- FPS")
            return
        self.fps_label.setText(f"Captura: {self.capture_thread.capture_fps:.0f} FPS")

    def closeEvent(self, event) -> None:
        self.fps_timer.stop()
        if self.capture_thread:
            self.capture_thread.stop()
            self.capture_thread = None
        event.accept()


# ============================================================
# MAIN
# ============================================================

if __name__ == "__main__":
    app = QApplication(sys.argv)

    if ICON_PATH.exists():
        app.setWindowIcon(QIcon(str(ICON_PATH)))

    window = ScreenMirror()
    window.show()
    sys.exit(app.exec())
