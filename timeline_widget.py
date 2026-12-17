"""
timeline_widget.py — Timeline ដែល drag-drop បានពិត

- Clip អាច drag ផ្លាស់ទីលើ track (ឆ្វេង/ស្ដាំ = ផ្លាស់ពេលវេលា)
- Click clip = ជ្រើស (select)
- Drag គែម clip = trim (កាត់ខ្លី/វែង)
- Click លើ ruler = ផ្លាស់ playhead
"""

from PyQt5.QtWidgets import QWidget, QMenu, QAction
from PyQt5.QtCore import Qt, pyqtSignal, QRectF, QPointF
from PyQt5.QtGui import QPainter, QPen, QBrush, QColor, QFont


class Clip:
    """ trepresents មួយ clip លើ timeline"""
    def __init__(self, start, duration, label, path=None, kind="video"):
        self.start = start          # វិនាទី
        self.duration = duration    # វិនាទី
        self.label = label
        self.path = path
        self.kind = kind            # video/audio/image/text


class TimelineWidget(QWidget):
    clip_selected = pyqtSignal(object)     # ផ្ញើ clip ដែលជ្រើស
    playhead_moved = pyqtSignal(float)     # ផ្ញើពេលវេលា (វិនាទី)

    def __init__(self, theme):
        super().__init__()
        self.t = theme
        self.setMinimumHeight(240)
        self.setMouseTracking(True)

        self.seconds_total = 300       # 5 នាទី
        self.label_w = 120
        self.track_h = 46
        self.gap = 8
        self.top = 30

        # tracks: list នៃ dict {name, color_key, clips}
        self.tracks = [
            {"name": "ផលប៉ះពាល់", "color": "track_fx1", "clips": []},
            {"name": "វីដេអូ", "color": "track_v", "clips": []},
            {"name": "អូឌីយ៉ូ", "color": "track_a", "clips": []},
            {"name": "អក្សរបទ", "color": "track_t", "clips": []},
        ]

        self.playhead = 0.0
        self.selected = None           # (track_idx, clip)

        # drag state
        self._drag = None              # dict: mode, track_idx, clip, grab_offset
        self._edge = 8                 # pixels សម្រាប់ចាប់គែម trim

    def set_theme(self, theme):
        self.t = theme
        self.update()

    def add_clip(self, track_idx, clip):
        """បន្ថែម clip ទៅ track"""
        self.tracks[track_idx]["clips"].append(clip)
        self.update()

    def clear(self):
        for tr in self.tracks:
            tr["clips"] = []
        self.selected = None
        self.update()

    # ---------- geometry helpers ----------
    def _avail_w(self):
        return self.width() - self.label_w - 20

    def _sec_to_x(self, sec):
        return self.label_w + (sec / self.seconds_total) * self._avail_w()

    def _x_to_sec(self, x):
        return max(0, (x - self.label_w) / self._avail_w() * self.seconds_total)

    def _track_y(self, ti):
        return self.top + ti * (self.track_h + self.gap)

    def _clip_rect(self, ti, clip):
        x = self._sec_to_x(clip.start)
        w = (clip.duration / self.seconds_total) * self._avail_w()
        y = self._track_y(ti) + 4
        return QRectF(x, y, w, self.track_h - 8)

    def _hit_test(self, pos):
        """រកថា pos ប៉ះ clip ណា — return (track_idx, clip, edge)"""
        for ti, tr in enumerate(self.tracks):
            for clip in tr["clips"]:
                r = self._clip_rect(ti, clip)
                if r.contains(pos):
                    # ពិនិត្យថាជិតគែម (trim) ឬកណ្ដាល (move)
                    if abs(pos.x() - r.left()) < self._edge:
                        return ti, clip, "left"
                    if abs(pos.x() - r.right()) < self._edge:
                        return ti, clip, "right"
                    return ti, clip, "move"
        return None, None, None

    # ---------- mouse events ----------
    def mousePressEvent(self, e):
        pos = e.pos()
        # click លើ ruler → ផ្លាស់ playhead
        if pos.y() < self.top:
            self.playhead = self._x_to_sec(pos.x())
            self.playhead_moved.emit(self.playhead)
            self.update()
            return

        ti, clip, edge = self._hit_test(QPointF(pos))
        if clip:
            self.selected = (ti, clip)
            self.clip_selected.emit(clip)
            grab = self._x_to_sec(pos.x()) - clip.start
            self._drag = {"mode": edge, "track": ti, "clip": clip, "grab": grab}
        else:
            self.selected = None
            self.clip_selected.emit(None)
        self.update()

    def mouseMoveEvent(self, e):
        pos = e.pos()
        if self._drag:
            clip = self._drag["clip"]
            sec = self._x_to_sec(pos.x())
            if self._drag["mode"] == "move":
                clip.start = max(0, sec - self._drag["grab"])
            elif self._drag["mode"] == "left":
                new_start = max(0, min(sec, clip.start + clip.duration - 0.5))
                clip.duration += clip.start - new_start
                clip.start = new_start
            elif self._drag["mode"] == "right":
                clip.duration = max(0.5, sec - clip.start)
            self.update()
        else:
            # cursor feedback
            ti, clip, edge = self._hit_test(QPointF(pos))
            if edge in ("left", "right"):
                self.setCursor(Qt.SizeHorCursor)
            elif edge == "move":
                self.setCursor(Qt.OpenHandCursor)
            elif pos.y() < self.top:
                self.setCursor(Qt.PointingHandCursor)
            else:
                self.setCursor(Qt.ArrowCursor)

    def mouseReleaseEvent(self, e):
        self._drag = None

    def contextMenuEvent(self, e):
        ti, clip, edge = self._hit_test(QPointF(e.pos()))
        if clip:
            menu = QMenu(self)
            act_del = QAction("លុប clip", self)
            act_del.triggered.connect(lambda: self._delete_clip(ti, clip))
            menu.addAction(act_del)
            menu.exec_(e.globalPos())

    def _delete_clip(self, ti, clip):
        self.tracks[ti]["clips"].remove(clip)
        if self.selected and self.selected[1] is clip:
            self.selected = None
            self.clip_selected.emit(None)
        self.update()

    # ---------- paint ----------
    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        t = self.t
        W = self.width()

        # ruler
        p.setFont(QFont("Segoe UI", 8))
        for i in range(6):
            sec = self.seconds_total * i / 5
            x = self._sec_to_x(sec)
            p.setPen(QPen(QColor(t["muted"])))
            mins = int(sec // 60)
            p.drawText(int(x) + 2, 18, f"{mins}:00")
            p.setPen(QPen(QColor(t["border"])))
            p.drawLine(int(x), 22, int(x),
                       self.top + len(self.tracks) * (self.track_h + self.gap))

        # tracks + clips
        for ti, tr in enumerate(self.tracks):
            y = self._track_y(ti)
            p.setPen(QPen(QColor(t["text"])))
            p.setFont(QFont("Khmer OS Siemreap", 9))
            p.drawText(10, y + self.track_h // 2 + 5, tr["name"])
            # lane
            p.setBrush(QBrush(QColor(t["panel2"])))
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(self.label_w, y, self._avail_w(), self.track_h, 6, 6)
            # clips
            for clip in tr["clips"]:
                r = self._clip_rect(ti, clip)
                is_sel = self.selected and self.selected[1] is clip
                p.setBrush(QBrush(QColor(t[tr["color"]])))
                if is_sel:
                    p.setPen(QPen(QColor("#ffffff"), 2))
                else:
                    p.setPen(Qt.NoPen)
                p.drawRoundedRect(r, 6, 6)
                p.setPen(QPen(QColor("#ffffff")))
                p.setFont(QFont("Khmer OS Siemreap", 8))
                p.drawText(r.adjusted(8, 0, -4, 0),
                           Qt.AlignVCenter | Qt.AlignLeft, clip.label)

        # playhead
        px = self._sec_to_x(self.playhead)
        p.setPen(QPen(QColor(t["playhead"]), 2))
        p.drawLine(int(px), 22,
                   int(px), self.top + len(self.tracks) * (self.track_h + self.gap))
        p.setBrush(QBrush(QColor(t["playhead"])))
        p.drawEllipse(int(px) - 5, 20, 10, 10)
