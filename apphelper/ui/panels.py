"""편집 화면의 '메신저 상태' / 'PC 전원' 탭 (기존 mess, closet 기능)."""
from __future__ import annotations

import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from PySide6.QtCore import QTime, QTimer, Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QButtonGroup, QCheckBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
    QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QRadioButton, QSpinBox,
    QTableWidget, QTableWidgetItem, QTimeEdit, QVBoxLayout, QWidget,
)

from ..core.crash import average_color
from ..core.messenger import (
    KOR, Anchor, MessengerLog, Point, classify, import_mess_folder,
)
from ..core.power import MODE_NAMES, PowerScheduler
from .picker import pick_coordinate

if TYPE_CHECKING:
    from .editor import EditorWindow

COORD_MAX = 99999
STATE_COLORS = {"온라인": "#dc2626", "자리비움": "#2563eb", "오프라인": "#6b7280", "확인불가": "#a16207"}


def _spin(lo: int, hi: int, suffix: str = "") -> QSpinBox:
    s = QSpinBox()
    s.setRange(lo, hi)
    if suffix:
        s.setSuffix(suffix)
    return s


def _fmt_remaining(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


# ------------------------------------------------------------------ 메신저 상태

class MessengerPanel(QWidget):
    """메신저 상태 감시 설정. 바꾸면 editor.data.messenger 에 바로 반영되고 자동 저장된다."""

    def __init__(self, editor: "EditorWindow", log_dir: Path | None):
        super().__init__()
        self.editor = editor
        self.log_dir = log_dir
        self._loading = False

        self.enabled = QCheckBox("메신저 상태 감시 사용")
        self.enabled.toggled.connect(self._apply)

        # 주 대상
        self.name = QLineEdit()
        self.name.setPlaceholderText("이름 (페이지 표시용, 비워도 됨)")
        self.tx, self.ty = _spin(0, COORD_MAX), _spin(0, COORD_MAX)
        pick_t = QPushButton("좌표 따기")
        pick_t.clicked.connect(self._pick_target)
        self.target_now = QLabel()
        trow = QHBoxLayout()
        for w in (QLabel("X"), self.tx, QLabel("Y"), self.ty, pick_t):
            trow.addWidget(w)
        trow.addStretch()
        tbox = QGroupBox("주 대상 (상태 아이콘 정중앙)")
        tf = QFormLayout(tbox)
        tf.addRow("이름", self.name)
        tf.addRow("좌표", trow)
        tf.addRow("지금 읽은 상태", self.target_now)

        # 기준점
        self.ax, self.ay = _spin(0, COORD_MAX), _spin(0, COORD_MAX)
        self.anchor_rgb = QLabel()
        pick_a = QPushButton("좌표 따기")
        pick_a.clicked.connect(self._pick_anchor)
        self.tolerance = _spin(0, 255)
        arow = QHBoxLayout()
        for w in (QLabel("X"), self.ax, QLabel("Y"), self.ay, pick_a):
            arow.addWidget(w)
        arow.addStretch()
        abox = QGroupBox("기준점 (이름 목록 아래 '흰 빈 공간' — 로그인 화면·창 가림 감지)")
        af = QFormLayout(abox)
        af.addRow("좌표", arow)
        af.addRow("등록된 색", self.anchor_rgb)
        af.addRow("허용오차 (±)", self.tolerance)

        # 추가 인원
        self.others = QTableWidget(0, 4)
        self.others.setHorizontalHeaderLabels(["이름", "X", "Y", ""])
        self.others.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        self.others.verticalHeader().setVisible(False)
        self.others.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.others.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.others.setMinimumHeight(110)
        add = QPushButton("+ 사람 추가 (좌표 따기)")
        add.clicked.connect(self._add_other)
        delete = QPushButton("선택 삭제")
        delete.clicked.connect(self._delete_other)
        obox = QGroupBox("현황만 볼 사람 (인원 제한 없음)")
        ol = QVBoxLayout(obox)
        ol.addWidget(self.others)
        orow = QHBoxLayout()
        orow.addWidget(add)
        orow.addWidget(delete)
        orow.addStretch()
        ol.addLayout(orow)

        # 세부 설정
        self.interval = _spin(1, 3600, " 초")
        self.confirm = _spin(1, 100, " 회")
        self.rollover = _spin(0, 23, " 시")
        self.radius = _spin(0, 20, " px")
        dbox = QGroupBox("세부 설정")
        df = QFormLayout(dbox)
        df.addRow("확인 주기", self.interval)
        df.addRow("연속 확인 횟수 (깜빡임 방지)", self.confirm)
        df.addRow("하루 마감 시각", self.rollover)
        df.addRow("색 평균 반경", self.radius)
        self.auto_off = QCheckBox("매일 자동 해제")
        self.auto_off.setToolTip("매일 이 시각이 되면 '메신저 상태 감시 사용'을 끕니다. 다시 켤 때까지 꺼져 있습니다.")
        self.auto_off_time = QTimeEdit()
        self.auto_off_time.setDisplayFormat("HH:mm")
        arow2 = QHBoxLayout()
        arow2.addWidget(self.auto_off)
        arow2.addWidget(self.auto_off_time)
        arow2.addStretch()
        df.addRow("감시 자동 해제", arow2)
        self.auto_off.toggled.connect(self._apply)
        self.auto_off_time.timeChanged.connect(self._apply)

        # 미작동 시간 (이 시간에는 감시를 쉰다)
        qbox = QGroupBox("미작동 시간 (이 시간에는 감시를 쉼, 자정 넘김 가능)")
        ql = QVBoxLayout(qbox)
        self.quiet_rows = QVBoxLayout()
        ql.addLayout(self.quiet_rows)
        add_q = QPushButton("+ 미작동 시간 추가")
        add_q.clicked.connect(self._add_quiet)
        ql.addWidget(add_q)

        # 휴대폰 알림 (텔레그램)
        nbox = QGroupBox("휴대폰 알림 (텔레그램)")
        nf = QFormLayout(nbox)
        self.notify = QCheckBox("주 대상이 오프라인이 되면 알림")
        self.notify.setToolTip("온라인·자리비움이던 주 대상이 오프라인으로 바뀌면(연속 확인 횟수를 채웠을 때) 알립니다.\n"
                               "확인불가·미작동 시간에는 알리지 않습니다.")
        self.notify.toggled.connect(self._apply)
        self.tg_token = QLineEdit()
        self.tg_token.setEchoMode(QLineEdit.EchoMode.Password)
        self.tg_token.setPlaceholderText("@BotFather 에서 받은 봇 토큰")
        self.tg_token.editingFinished.connect(self._apply_telegram)
        from PySide6.QtWidgets import QComboBox
        self.tg_route = QComboBox()
        self.tg_route.addItem("GitHub 거쳐 보내기 (회사망에서 텔레그램이 막힌 경우)", "github")
        self.tg_route.addItem("PC 에서 직접 보내기", "direct")
        self.tg_route.setToolTip("GitHub 거쳐 보내기: PC 는 GitHub 에 알림 요청만 올리고 GitHub 가 텔레그램으로 보냅니다.\n"
                                 "저장소 Settings → Secrets and variables → Actions 에 TELEGRAM_TOKEN(봇 토큰)을 한 번 넣어야 합니다.")
        self.tg_route.currentIndexChanged.connect(self._apply_telegram)
        self.tg_chat = QLineEdit()
        self.tg_chat.setPlaceholderText("숫자 (텔레그램 @userinfobot 이 알려 주는 Id)")
        self.tg_chat.editingFinished.connect(self._apply_telegram)
        find = QPushButton("찾기")
        find.clicked.connect(self._find_chat)
        crow2 = QHBoxLayout()
        crow2.addWidget(self.tg_chat, 1)
        crow2.addWidget(find)
        test = QPushButton("시험 알림 보내기")
        test.clicked.connect(self._test_notify)
        self.notify_status = QLabel()
        self.notify_status.setWordWrap(True)
        self.notify_status.setStyleSheet("color: gray;")
        nf.addRow("", self.notify)
        nf.addRow("보내는 방법", self.tg_route)
        nf.addRow("봇 토큰", self.tg_token)
        nf.addRow("채팅 ID", crow2)
        nf.addRow("", test)
        nf.addRow("", self.notify_status)

        # 현재 상태
        self.live = QLabel("감시가 꺼져 있습니다")
        self.live.setTextFormat(Qt.TextFormat.RichText)
        self.live.setWordWrap(True)
        lbox = QGroupBox("현재 상태")
        QVBoxLayout(lbox).addWidget(self.live)

        imp = QPushButton("기존 mess 폴더에서 가져오기…")
        imp.setToolTip("messenger_status.exe 가 있던 폴더의 config.json(좌표)과 logs(기록)를 가져옵니다")
        imp.clicked.connect(self._import)
        note = QLabel("상태는 결과 페이지의 '메신저 상태'에서 볼 수 있습니다. "
                      "기록은 data\\messenger\\logs 에 날짜별 txt 로 남습니다.")
        note.setStyleSheet("color: gray;")
        note.setWordWrap(True)

        left = QVBoxLayout()
        left.addWidget(self.enabled)
        left.addWidget(tbox)
        left.addWidget(abox)
        left.addWidget(obox, 1)
        right = QVBoxLayout()
        right.addWidget(lbox)
        right.addWidget(dbox)
        right.addWidget(qbox)
        right.addWidget(nbox)
        right.addWidget(imp)
        right.addWidget(note)
        right.addStretch()
        lay = QHBoxLayout(self)
        lay.addLayout(left, 3)
        lay.addLayout(right, 2)

        for w in (self.tx, self.ty, self.ax, self.ay, self.tolerance, self.interval, self.confirm,
                  self.rollover, self.radius):
            w.valueChanged.connect(self._apply)
        self.name.editingFinished.connect(self._apply)
        self.load()

    # 데이터 ↔ 화면
    @property
    def cfg(self):
        return self.editor.data.messenger

    def load(self):
        self._loading = True
        c = self.cfg
        self.enabled.setChecked(c.enabled)
        self.name.setText(c.target.name)
        self.tx.setValue(c.target.x)
        self.ty.setValue(c.target.y)
        self.ax.setValue(c.anchor.x)
        self.ay.setValue(c.anchor.y)
        self.tolerance.setValue(c.anchor_tolerance)
        self.interval.setValue(c.poll_interval)
        self.confirm.setValue(c.confirm_count)
        self.rollover.setValue(c.rollover_hour)
        self.radius.setValue(c.sample_radius)
        self.notify.setChecked(c.notify_offline)
        self.auto_off.setChecked(c.auto_off is not None)
        off = c.auto_off if c.auto_off is not None else 6 * 60
        self.auto_off_time.setTime(QTime(off // 60, off % 60))
        self.auto_off_time.setEnabled(c.auto_off is not None)
        st = self.editor.data.settings
        self.tg_token.setText(st.telegram_token)
        self.tg_chat.setText(st.telegram_chat_id)
        self.tg_route.setCurrentIndex(max(0, self.tg_route.findData(st.telegram_route)))
        self._load_quiet()
        self.anchor_rgb.setText(f"RGB {tuple(c.anchor.rgb)}" if c.anchor.x else "미설정 (검사 안 함)")
        self.others.setRowCount(0)
        for p in c.others:
            r = self.others.rowCount()
            self.others.insertRow(r)
            for col, v in enumerate((p.name, str(p.x), str(p.y))):
                self.others.setItem(r, col, QTableWidgetItem(v))
            pick = QPushButton("좌표 따기")
            pick.clicked.connect(lambda _=False, row=r: self._repick_other(row))
            self.others.setCellWidget(r, 3, pick)
        self._loading = False
        self.refresh_target_now()

    def _apply(self, *_):
        if self._loading:
            return
        c = self.cfg
        c.enabled = self.enabled.isChecked()
        c.target = Point(self.name.text().strip(), self.tx.value(), self.ty.value())
        if (self.ax.value(), self.ay.value()) != (c.anchor.x, c.anchor.y):
            c.anchor.x, c.anchor.y = self.ax.value(), self.ay.value()
            c.anchor.rgb = self._read_rgb(c.anchor.x, c.anchor.y) or c.anchor.rgb
            self.anchor_rgb.setText(f"RGB {tuple(c.anchor.rgb)}" if c.anchor.x else "미설정 (검사 안 함)")
        c.anchor_tolerance = self.tolerance.value()
        c.poll_interval = self.interval.value()
        c.confirm_count = self.confirm.value()
        c.rollover_hour = self.rollover.value()
        c.sample_radius = self.radius.value()
        c.notify_offline = self.notify.isChecked()
        t = self.auto_off_time.time()
        c.auto_off = t.hour() * 60 + t.minute() if self.auto_off.isChecked() else None
        self.auto_off_time.setEnabled(self.auto_off.isChecked())
        self.refresh_target_now()
        self.editor.changed(refresh=False)

    def _source(self):
        """색을 읽을 곳 (화면). 화면 가리기 중에도 가려진 검은 화면이 아니라 실제 화면을 읽는다."""
        return self.editor.backend

    # 미작동 시간
    def _load_quiet(self):
        while self.quiet_rows.count():
            item = self.quiet_rows.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        self._quiet_edits = []
        for i, (a, b) in enumerate(self.cfg.quiet):
            row = QWidget()
            hl = QHBoxLayout(row)
            hl.setContentsMargins(0, 0, 0, 0)
            ea, eb = QTimeEdit(QTime(a // 60, a % 60)), QTimeEdit(QTime(b // 60, b % 60))
            for e in (ea, eb):
                e.setDisplayFormat("HH:mm")
                e.timeChanged.connect(self._apply_quiet)
            delete = QPushButton("삭제")
            delete.clicked.connect(lambda _=False, idx=i: self._delete_quiet(idx))
            hl.addWidget(ea)
            hl.addWidget(QLabel("~"))
            hl.addWidget(eb)
            hl.addStretch()
            hl.addWidget(delete)
            self.quiet_rows.addWidget(row)
            self._quiet_edits.append((ea, eb))
        if not self.cfg.quiet:
            empty = QLabel("없음 (항상 감시)")
            empty.setStyleSheet("color: gray;")
            self.quiet_rows.addWidget(empty)

    def _apply_quiet(self, *_):
        if self._loading:
            return
        q = []
        for ea, eb in self._quiet_edits:
            a = ea.time().hour() * 60 + ea.time().minute()
            b = eb.time().hour() * 60 + eb.time().minute()
            q.append((a, b))
        self.cfg.quiet = q  # 시작=끝인 줄은 아무 효과 없음 (저장했다 불러올 때 빠진다)
        self.editor.changed(refresh=False)

    def _add_quiet(self):
        self.cfg.quiet.append((22 * 60, 7 * 60))  # 기본: 밤 10시 ~ 아침 7시
        self._loading = True
        self._load_quiet()
        self._loading = False
        self.editor.changed(refresh=False)

    def _delete_quiet(self, idx: int):
        if 0 <= idx < len(self.cfg.quiet):
            del self.cfg.quiet[idx]
            self._loading = True
            self._load_quiet()
            self._loading = False
            self.editor.changed(refresh=False)

    # 텔레그램
    def _apply_telegram(self):
        if self._loading:
            return
        st = self.editor.data.settings
        st.telegram_token = self.tg_token.text().strip()
        st.telegram_chat_id = self.tg_chat.text().strip()
        st.telegram_route = self.tg_route.currentData() or "github"
        self.editor.changed(refresh=False)

    def _find_chat(self):
        from ..core import telegram
        from .dialogs import run_in_background
        self._apply_telegram()
        token = self.editor.data.settings.telegram_token
        self.notify_status.setText("찾는 중…")

        def work() -> str:
            try:
                return "id:" + telegram.find_chat_id(token)
            except telegram.TelegramError as e:
                return f"err:{e} — PC 에서 텔레그램 접속이 막혀 있으면 휴대폰 텔레그램의 @userinfobot 에게 시작(START)을 눌러 받은 Id 숫자를 넣으세요"
        run_in_background(work, self._found_chat)

    def _found_chat(self, result: str):
        kind, _, value = result.partition(":")
        if kind == "id":
            self.tg_chat.setText(value)
            self._apply_telegram()
            self.notify_status.setText("채팅 ID 를 찾았습니다. '시험 알림 보내기'로 확인해 보세요.")
        else:
            self.notify_status.setText(f"⚠ {value}")

    def _test_notify(self):
        from ..core import telegram
        from .dialogs import run_in_background
        self._apply_telegram()
        st = self.editor.data.settings
        token, chat = st.telegram_token, st.telegram_chat_id
        name = self.cfg.target.name or "주 대상"
        self.notify_status.setText("보내는 중…")
        send_test = getattr(self.editor, "_on_test_notify", None)
        if send_test is not None:  # 앱의 서비스로 보낸다 (설정한 보내는 방법 그대로)
            self.editor.flush()
            text = f"✅ Apphelper 시험 알림 — {name} 이(가) 오프라인이 되면 이렇게 알려 드립니다."
            run_in_background(lambda: send_test(text), self._notify_done)
            return

        def work() -> str:
            try:
                telegram.send(token, chat, f"✅ Apphelper 시험 알림 — {name} 이(가) 오프라인이 되면 이렇게 알려 드립니다.")
                return "시험 알림을 보냈습니다. 휴대폰을 확인하세요."
            except telegram.TelegramError as e:
                return f"⚠ {e}"
        run_in_background(work, self._notify_done)

    def _notify_done(self, text: str):
        self.notify_status.setText(text)

    def _read_rgb(self, x: int, y: int, source=None) -> tuple[int, int, int] | None:
        try:
            rgb = average_color(source or self._source(), x, y, self.cfg.sample_radius * 2 + 1)
        except ValueError:
            return None
        return tuple(int(round(v)) for v in rgb)

    def refresh_target_now(self):
        c = self.cfg
        if not c.ready:
            self.target_now.setText("좌표를 먼저 지정하세요")
            return
        rgb = self._read_rgb(c.target.x, c.target.y)
        if rgb is None:
            self.target_now.setText("⚠ 화면 밖 좌표입니다")
            return
        state = classify(rgb)
        name = KOR.get(state, "색이 애매함 — 아이콘 정중앙으로 다시 지정하세요")
        self.target_now.setText(f"{name}  (RGB {rgb})")

    # 좌표 따기
    def _pick(self):
        return pick_coordinate(self.editor.backend, [self.editor])

    def _pick_target(self):
        pt = self._pick()
        if pt:
            self.tx.setValue(pt[0])
            self.ty.setValue(pt[1])

    def _pick_anchor(self):
        pt = self._pick()
        if pt:
            rgb = self._read_rgb(*pt)
            self.cfg.anchor = Anchor(pt[0], pt[1], rgb or (255, 255, 255))  # 그 자리의 지금 색이 기준색
            self.load()
            self.editor.changed(refresh=False)

    def _add_other(self):
        name, ok = QInputDialog.getText(self, "사람 추가", "이름")
        name = name.strip()
        if not ok or not name:
            return
        pt = self._pick()
        if pt:
            self.cfg.others.append(Point(name, pt[0], pt[1]))
            self.load()
            self.editor.changed(refresh=False)

    def _repick_other(self, row: int):
        pt = self._pick()
        if pt and 0 <= row < len(self.cfg.others):
            p = self.cfg.others[row]
            self.cfg.others[row] = Point(p.name, pt[0], pt[1])
            self.load()
            self.editor.changed(refresh=False)

    def _delete_other(self):
        row = self.others.currentRow()
        if 0 <= row < len(self.cfg.others):
            del self.cfg.others[row]
            self.load()
            self.editor.changed(refresh=False)

    def _import(self):
        if self.log_dir is None:
            return
        folder = QFileDialog.getExistingDirectory(self, "mess (messenger_status.exe) 폴더 선택")
        if not folder:
            return
        cfg, n = import_mess_folder(Path(folder), MessengerLog(self.log_dir))
        if cfg is None and n == 0:
            QMessageBox.warning(self, "가져오기", "이 폴더에서 config.json 이나 logs 를 찾지 못했습니다.")
            return
        lines = []
        if cfg is not None:
            cfg.enabled = True
            old = self.cfg  # 좌표만 가져오고, Apphelper 에서 정한 알림·미작동 시간·자동 해제는 그대로 둔다
            cfg.notify_offline, cfg.quiet, cfg.auto_off = old.notify_offline, list(old.quiet), old.auto_off
            self.editor.data.messenger = cfg
            lines.append(f"좌표 설정을 가져왔습니다 (추가 인원 {len(cfg.others)}명).")
        lines.append(f"기록 파일 {n}개를 가져왔습니다.")
        self.load()
        self.editor.changed(refresh=False)
        QMessageBox.information(self, "가져오기", "\n".join(lines)
                                + "\n\n기존 messenger_status.exe 는 꺼 두세요 (같이 켜 두면 두 번 기록됩니다).")

    def show_live(self, snapshot: list[dict[str, str]]):
        if not self.cfg.enabled:
            self.live.setText("감시가 꺼져 있습니다")
            return
        if not snapshot:
            self.live.setText("확인 중…" if self.cfg.ready else "주 대상 좌표를 지정하세요")
            return
        rows = []
        for p in snapshot:
            color = STATE_COLORS.get(p["state"], "#6b7280")
            since = f" <span style='color:gray'>· {p['since'][11:16]}부터</span>" if p["since"] else ""
            rows.append(f"<b>{p['name']}</b> <span style='color:{color}'>● {p['state']}</span>{since}")
        quiet = self.cfg.quiet_range(datetime.now())
        if quiet is not None:
            from ..core.messenger import fmt_minutes
            rows.insert(0, f"<span style='color:#b45309'>⏸ 미작동 시간 ({fmt_minutes(quiet[0])}~{fmt_minutes(quiet[1])})"
                           " — 감시를 쉬는 중 (아래는 마지막 상태)</span>")
        self.live.setText("<br>".join(rows))


# ------------------------------------------------------------------ PC 전원

class PowerPanel(QWidget):
    """종료/다시시작 예약 (기존 closet). 예약 상태는 서비스의 PowerScheduler 가 들고 있다."""

    def __init__(self, editor: "EditorWindow", power: PowerScheduler,
                 on_power_now: Callable[[str], None],
                 autostart: tuple[Callable[[], bool], Callable[[bool], None]] | None = None):
        super().__init__()
        self.editor = editor
        self.power = power
        self.on_power_now = on_power_now
        self.autostart = autostart

        self.clock = QLabel()
        f = self.clock.font()
        f.setPointSize(22)
        f.setBold(True)
        self.clock.setFont(f)
        self.clock.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.state = QLabel("예약 없음")
        self.state.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sf = self.state.font()
        sf.setPointSize(12)
        self.state.setFont(sf)

        self.mode_shutdown = QRadioButton("종료")
        self.mode_restart = QRadioButton("다시시작")
        self.mode_shutdown.setChecked(True)
        group = QButtonGroup(self)
        group.addButton(self.mode_shutdown)
        group.addButton(self.mode_restart)
        mode_row = QHBoxLayout()
        mode_row.addWidget(QLabel("예약 종류"))
        mode_row.addWidget(self.mode_shutdown)
        mode_row.addWidget(self.mode_restart)
        mode_row.addStretch()

        self.time = QTimeEdit()
        self.time.setDisplayFormat("HH:mm")
        self.time.setTime(QTime.currentTime().addSecs(3600))
        sched = QPushButton("예약")
        sched.clicked.connect(self._schedule_at)
        time_row = QHBoxLayout()
        time_row.addWidget(QLabel("예약 시각"))
        time_row.addWidget(self.time)
        time_row.addWidget(sched)
        time_row.addStretch()

        quick = QHBoxLayout()
        for label, minutes in (("+30분", 30), ("+1시간", 60), ("+2시간", 120), ("+3시간", 180)):
            b = QPushButton(label)
            b.clicked.connect(lambda _=False, m=minutes: self.power.schedule(time.time() + m * 60, self.mode))
            quick.addWidget(b)
        quick.addStretch()

        cancel = QPushButton("예약 취소")
        cancel.clicked.connect(self.power.cancel)
        restart = QPushButton("지금 다시시작")
        restart.clicked.connect(lambda: self._now("restart"))
        shut = QPushButton("지금 종료")
        shut.setStyleSheet("color: #b91c1c;")
        shut.clicked.connect(lambda: self._now("shutdown"))
        actions = QHBoxLayout()
        for b in (cancel, restart, shut):
            actions.addWidget(b)
        actions.addStretch()

        self.force = QCheckBox("강제 종료/다시시작 (저장 안 된 프로그램도 닫음)")
        self.force.setChecked(editor.data.settings.power_force)
        self.force.toggled.connect(self._set_force)
        opts = QVBoxLayout()
        opts.addWidget(self.force)
        if autostart is not None:
            self.auto = QCheckBox("윈도우 시작 시 Apphelper 자동 실행")
            self.auto.setChecked(autostart[0]())
            self.auto.toggled.connect(self._set_autostart)
            opts.addWidget(self.auto)
        note = QLabel("예약 1분 전에 알림 창이 떠서 취소할 수 있습니다. 결과 페이지에서 원격으로 예약·종료하려면 "
                      "설정에서 '결과 페이지에서 PC 종료/다시시작 허용'을 켜세요. 트레이에서 Apphelper 를 "
                      "종료하면 예약도 취소됩니다.")
        note.setWordWrap(True)
        note.setStyleSheet("color: gray;")
        opts.addWidget(note)

        box = QGroupBox("종료 / 다시시작 예약")
        bl = QVBoxLayout(box)
        bl.addWidget(self.clock)
        bl.addWidget(self.state)
        bl.addLayout(mode_row)
        bl.addLayout(time_row)
        bl.addLayout(quick)
        bl.addLayout(actions)
        bl.addLayout(opts)
        lay = QVBoxLayout(self)
        lay.addWidget(box)
        lay.addStretch()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(500)
        self.refresh()

    @property
    def mode(self) -> str:
        return "restart" if self.mode_restart.isChecked() else "shutdown"

    def _schedule_at(self):
        t = self.time.time()
        now = datetime.now()
        target = now.replace(hour=t.hour(), minute=t.minute(), second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        self.power.schedule(target.timestamp(), self.mode)

    def _now(self, mode: str):
        name = MODE_NAMES[mode]
        if QMessageBox.question(self, f"지금 {name}", f"컴퓨터를 지금 {name}할까요?") \
                == QMessageBox.StandardButton.Yes:
            self.on_power_now(mode)

    def _set_force(self, on: bool):
        self.editor.data.settings.power_force = on
        self.editor.changed(refresh=False)

    def _set_autostart(self, on: bool):
        try:
            self.autostart[1](on)
        except OSError as e:
            QMessageBox.warning(self, "자동 실행", f"설정하지 못했습니다: {e}")
            self.auto.blockSignals(True)
            self.auto.setChecked(self.autostart[0]())
            self.auto.blockSignals(False)

    def refresh(self):
        self.clock.setText(datetime.now().strftime("%H:%M:%S"))
        st = self.power.state()
        at = st["scheduled_at"]
        if at is None:
            self.state.setText("예약 없음")
            self.state.setStyleSheet("")
            return
        when = datetime.fromtimestamp(at)
        day = "" if when.date() == datetime.now().date() else "내일 "
        remaining = at - time.time()
        self.state.setText(f"{day}{when:%H:%M} {MODE_NAMES[st['mode']]} 예정 (남은 시간 {_fmt_remaining(remaining)})")
        self.state.setStyleSheet("color: #b91c1c;" if remaining <= 60 else "")


class PowerWarning(QWidget):
    """예약 1분 전 알림 (항상 위). 비밀번호 없이 바로 취소할 수 있다."""

    def __init__(self, power: PowerScheduler):
        super().__init__(None, Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Dialog)
        self.power = power
        self.setWindowTitle("Apphelper")
        self.label = QLabel()
        f = self.label.font()
        f.setPointSize(13)
        self.label.setFont(f)
        cancel = QPushButton("예약 취소")
        cancel.setDefault(True)
        cancel.clicked.connect(self._cancel)
        lay = QVBoxLayout(self)
        lay.addWidget(self.label)
        lay.addWidget(cancel)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self.refresh)
        self._timer.start(500)
        self.refresh()

    def refresh(self):
        st = self.power.state()
        remaining = self.power.remaining()
        if st["scheduled_at"] is None or remaining is None:
            self.close()
            return
        self.label.setText(f"{int(max(0, remaining))}초 후 컴퓨터를 {MODE_NAMES[st['mode']]}합니다.")

    def _cancel(self):
        self.power.cancel()
        self.close()


# ------------------------------------------------------------------ 자동 로그인

def arrange_now(target) -> str:
    """지금 그 창을 찾아 설정한 배치로 맞춘다 (칸 좌표를 따기 전에). 결과 설명. 테스트에서 바꿔 끼운다."""
    import sys
    if sys.platform != "win32":
        return "Windows 에서만 됩니다"
    from ..autologin_win import WinLoginOps
    from ..core.autologin import LAYOUTS
    ops = WinLoginOps(None)
    w = ops.find(target)
    if w is None:
        return "창을 찾지 못했습니다. 프로그램(사이트)을 먼저 열어 주세요"
    w = ops.focus(w)
    if target.layout != "none":
        ops.arrange(w, target.layout)
    return f"창을 '{LAYOUTS[target.layout]}' 로 맞췄습니다. 이제 칸 좌표를 따세요"


def window_info_at(x: int, y: int):
    """화면 (x, y) 의 창 정보 dict (exe, title, x, y …). Windows 가 아니면 None. 테스트에서 바꿔 끼운다."""
    import sys
    if sys.platform != "win32":
        return None
    from ..wincapture import window_info_at as f
    return f(x, y)


class LoginPanel(QWidget):
    """자동 로그인 항목 설정과 실행 버튼. 항목은 editor.data.logins 에 바로 반영·자동 저장된다."""

    def __init__(self, editor: "EditorWindow", on_login: Callable[..., str]):
        from PySide6.QtWidgets import QDoubleSpinBox, QListWidget, QListWidgetItem, QPlainTextEdit  # noqa: F401
        super().__init__()
        self.editor = editor
        self.on_login = on_login
        self._loading = False
        self._busy = False

        run_all = self.run_all_btn = QPushButton("전체 자동 로그인")
        run_all.setStyleSheet("font-weight:600; padding: 6px 14px;")
        run_all.setToolTip("체크된 항목을 위에서부터 차례로 로그인합니다. 열려 있으면 그 창에, 없으면 열어서 로그인합니다.")
        run_all.clicked.connect(lambda: self._run([t for t in self.targets if t.enabled]))
        top = QHBoxLayout()
        top.addWidget(run_all)
        hint = QLabel("버튼을 누를 때만 실행됩니다. 실행 중에는 마우스·키보드를 건드리지 마세요.")
        hint.setStyleSheet("color: gray;")
        top.addWidget(hint, 1)

        self.list = QListWidget()
        self.list.currentRowChanged.connect(self._select)
        self.list.itemChanged.connect(self._item_changed)
        add_p = QPushButton("+ 프로그램")
        add_p.clicked.connect(lambda: self._add("program"))
        add_w = QPushButton("+ 웹 사이트")
        add_w.clicked.connect(lambda: self._add("web"))
        delete = QPushButton("삭제")
        delete.clicked.connect(self._delete)
        lrow = QHBoxLayout()
        for b in (add_p, add_w, delete):
            lrow.addWidget(b)
        left = QVBoxLayout()
        left.addWidget(QLabel("항목 (체크 = 전체 자동 로그인에 포함)"))
        left.addWidget(self.list, 1)
        left.addLayout(lrow)

        # 선택한 항목 편집
        self.name = QLineEdit()
        self.kind = QLabel()
        self.exe = QLineEdit()
        self.exe.setPlaceholderText("예: AtMessenger.exe (창 지정으로 채움)")
        self.title = QLineEdit()
        self.title.setPlaceholderText("창 제목에 들어가는 글자 (비우면 검사 안 함)")
        pick_win = QPushButton("창 지정 (좌표 따기)")
        pick_win.setToolTip("로그인할 창(로그인 화면)을 한 번 클릭하면 실행 파일 이름과 창 제목을 채웁니다.")
        pick_win.clicked.connect(self._pick_window)
        self.found = QLabel()
        self.found.setStyleSheet("color: gray;")
        self.found.setWordWrap(True)
        self.path = QLineEdit()
        browse = QPushButton("찾아보기…")
        browse.clicked.connect(self._browse)
        prow = QHBoxLayout()
        prow.addWidget(self.path, 1)
        prow.addWidget(browse)
        self.url = QLineEdit()
        self.url.setPlaceholderText("https://…")
        self.user = QLineEdit()
        self.pw = QLineEdit()
        self.pw.setEchoMode(QLineEdit.EchoMode.Password)
        self.id_pos, self.pw_pos = QLabel(), QLabel()
        id_pick, pw_pick = QPushButton("좌표 따기"), QPushButton("좌표 따기")
        id_clear, pw_clear = QPushButton("지우기"), QPushButton("지우기")
        id_pick.clicked.connect(lambda: self._pick_field("id"))
        pw_pick.clicked.connect(lambda: self._pick_field("pw"))
        id_clear.clicked.connect(lambda: self._clear_field("id"))
        pw_clear.clicked.connect(lambda: self._clear_field("pw"))
        idrow, pwrow = QHBoxLayout(), QHBoxLayout()
        for row, w in ((idrow, (self.id_pos, id_pick, id_clear)), (pwrow, (self.pw_pos, pw_pick, pw_clear))):
            row.addWidget(w[0], 1)
            row.addWidget(w[1])
            row.addWidget(w[2])
        self.enter = QCheckBox("마지막에 Enter 누르기")
        self.net = QCheckBox("네트워크가 끊기면 자동 로그인 (예: Genian 인증이 풀렸을 때)")
        self.net.setToolTip("인터넷이 정한 시간(분) 넘게 계속 끊기면 이 항목을 자동으로 로그인합니다.\n"
                            "5분 간격으로, 한 번 끊긴 동안 최대 3번까지 시도하고, 연결되면 다시 처음부터 셉니다.")
        self.net.toggled.connect(self._apply)
        self.net_after = _spin(1, 240, " 분 넘게 끊기면")
        self.net_after.valueChanged.connect(self._apply)
        netrow = QHBoxLayout()
        netrow.addWidget(self.net)
        netrow.addWidget(self.net_after)
        netrow.addStretch()
        from PySide6.QtWidgets import QComboBox
        from ..core.autologin import LAYOUTS
        self.layout_box = QComboBox()
        for key, label in LAYOUTS.items():
            self.layout_box.addItem(label, key)
        self.layout_box.setToolTip("로그인 전에 창을 이 위치·크기로 맞춥니다. 창이 매번 다른 크기로 떠도 칸 위치가 같아집니다.\n"
                                   "칸 좌표는 '지금 배치'로 맞춘 상태에서 따세요.")
        self.layout_box.currentIndexChanged.connect(self._apply)
        arrange_btn = QPushButton("지금 배치")
        arrange_btn.setToolTip("열려 있는 그 창을 지금 바로 설정한 배치로 맞춥니다 (칸 좌표를 따기 전에).")
        arrange_btn.clicked.connect(self._arrange_now)
        lrow2 = QHBoxLayout()
        lrow2.addWidget(self.layout_box, 1)
        lrow2.addWidget(arrange_btn)
        self.wait = _spin(1, 600, " 초")
        self.ready = QDoubleSpinBox()
        self.ready.setRange(0, 60)
        self.ready.setSingleStep(0.5)
        self.ready.setSuffix(" 초")
        run_one = self.run_one_btn = QPushButton("이 항목 로그인")
        run_one.clicked.connect(lambda: self._run([self.current] if self.current else []))

        self.form_box = QGroupBox("항목 설정")
        f = self.form = QFormLayout(self.form_box)
        f.addRow("이름", self.name)
        f.addRow("종류", self.kind)
        f.addRow("", pick_win)
        f.addRow("실행 파일 이름", self.exe)
        f.addRow("창 제목 포함 글자", self.title)
        f.addRow("", self.found)
        self.path_label = QLabel("실행 경로")
        f.addRow(self.path_label, prow)
        self.url_label = QLabel("웹 주소")
        f.addRow(self.url_label, self.url)
        f.addRow("로그인 전 창 배치", lrow2)
        f.addRow("아이디", self.user)
        f.addRow("비밀번호", self.pw)
        f.addRow("아이디 칸", idrow)
        f.addRow("비밀번호 칸", pwrow)
        f.addRow("", self.enter)
        f.addRow("", netrow)
        f.addRow("열고 창 기다리기 (최대)", self.wait)
        f.addRow("창이 뜬 뒤 준비 대기", self.ready)
        f.addRow("", run_one)

        # 로그인 후 동작 (예: AT메신저 — 비밀번호 변경 안내 확인, 내 상태 ON→OFF, 동료 펼치기, 최대화 후 가로 최소)
        self.post_box = QGroupBox("로그인 후 동작 (예: AT메신저)")
        pf = QFormLayout(self.post_box)
        self.post_wait = QDoubleSpinBox()
        self.post_wait.setRange(0, 120)
        self.post_wait.setSingleStep(1)
        self.post_wait.setSuffix(" 초")
        self.post_wait.setToolTip("로그인 Enter 뒤 메인 창이 뜰 때까지 기다리는 시간")
        self.dlg_ok = QCheckBox("안내 창이 뜨면 확인 누르기 — 창 제목에 들어간 글자:")
        self.dlg_title = QLineEdit()
        self.dlg_title.setPlaceholderText("예: 비밀번호")
        self.dlg_wait = _spin(1, 120, " 초까지 기다림")
        drow = QHBoxLayout()
        drow.addWidget(self.dlg_ok)
        drow.addWidget(self.dlg_title, 1)
        drow.addWidget(self.dlg_wait)
        self.clicks = []
        click_rows = []
        for i, hint in ((1, "예: 내 이름 왼쪽 ON 버튼 → OFF"), (2, "예: '동료' 펼치기")):
            on = QCheckBox(f"클릭 {i}")
            on.setToolTip(hint)
            pos = QLabel()
            pick = QPushButton("좌표 따기")
            pick.setToolTip(f"{hint}. 지금 상태(예: ON, 접힘)일 때 그 자리를 클릭해 따면 그때의 색을 기억합니다.")
            pick.clicked.connect(lambda _=False, n=i: self._pick_post(n))
            check = QCheckBox("딸 때와 같은 색일 때만")
            check.setToolTip("이미 OFF 이거나 이미 펼쳐져 있으면(색이 다르면) 클릭하지 않습니다 — 다시 누르면 되돌아가는 버튼용")
            row = QHBoxLayout()
            for w in (on, pos):
                row.addWidget(w)
            row.addStretch()
            row.addWidget(check)
            row.addWidget(pick)
            on.toggled.connect(self._apply)
            check.toggled.connect(self._apply)
            click_rows.append((hint, row))
            self.clicks.append((on, pos, check))
        self.shrink = QCheckBox("창 최대화 후 가로 길이를 오른쪽에서 왼쪽으로 최소까지 줄이기")
        post_only = self.post_only_btn = QPushButton("로그인 후 동작만 실행 (시험)")
        post_only.clicked.connect(lambda: self._run([self.current] if self.current else [], post_only=True))
        pf.addRow("1. 로그인 후 기다리기", self.post_wait)
        pf.addRow("2. 안내 창", drow)
        for n, (hint, row) in enumerate(click_rows, start=3):
            pf.addRow(f"{n}. {hint}", row)
        pf.addRow("5. 창 크기", self.shrink)
        pf.addRow("", post_only)
        for w in (self.dlg_ok, self.shrink):
            w.toggled.connect(self._apply)
        self.dlg_title.editingFinished.connect(self._apply)
        self.dlg_wait.valueChanged.connect(self._apply)
        self.post_wait.valueChanged.connect(self._apply)

        self.result = QPlainTextEdit()
        self.result.setReadOnly(True)
        self.result.setMaximumHeight(110)
        self.result.setPlaceholderText("실행 결과")

        from PySide6.QtWidgets import QScrollArea
        right_w = QWidget()
        rl = QVBoxLayout(right_w)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.addWidget(self.form_box)
        rl.addWidget(self.post_box)
        rl.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(right_w)
        body = QHBoxLayout()
        body.addLayout(left, 2)
        body.addWidget(scroll, 5)
        lay = QVBoxLayout(self)
        lay.addLayout(top)
        lay.addLayout(body, 1)
        lay.addWidget(self.result)

        for w in (self.name, self.exe, self.title, self.path, self.url, self.user):
            w.editingFinished.connect(self._apply)
        self.pw.editingFinished.connect(self._apply_password)
        self.enter.toggled.connect(self._apply)
        self.wait.valueChanged.connect(self._apply)
        self.ready.valueChanged.connect(self._apply)
        self.load()

    # 데이터
    @property
    def targets(self):
        return self.editor.data.logins

    @property
    def current(self):
        row = self.list.currentRow()
        return self.targets[row] if 0 <= row < len(self.targets) else None

    def load(self, row: int | None = None):
        from PySide6.QtWidgets import QListWidgetItem
        self._loading = True
        keep = self.list.currentRow() if row is None else row
        self.list.clear()
        for t in self.targets:
            it = QListWidgetItem(self._label(t))
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked if t.enabled else Qt.CheckState.Unchecked)
            self.list.addItem(it)
        self._loading = False
        self.list.setCurrentRow(min(max(keep, 0), len(self.targets) - 1) if self.targets else -1)
        self._select(self.list.currentRow())

    @staticmethod
    def _label(t) -> str:
        from ..core.autologin import KINDS
        return f"{t.name or '(이름 없음)'}  ·  {KINDS.get(t.kind, '')}"

    def _select(self, row: int):
        if self._loading:
            return
        t = self.current
        self.form_box.setEnabled(t is not None)
        if t is None:
            return
        from ..core.autologin import KINDS
        self._loading = True
        web = t.kind == "web"
        self.name.setText(t.name)
        self.kind.setText(KINDS.get(t.kind, t.kind))
        self.exe.setText(t.exe)
        self.title.setText(t.title)
        self.path.setText(t.path)
        self.path_label.setText("브라우저 경로 (비우면 기본 브라우저)" if web else "실행 경로 (창이 없을 때 열기)")
        self.url.setText(t.url)
        self.url.setVisible(web)
        self.url_label.setVisible(web)
        self.user.setText(t.user)
        self.pw.clear()
        self.pw.setPlaceholderText("저장됨 (바꾸려면 새로 입력)" if t.secret else "")
        self.id_pos.setText(f"창 기준 ({t.id_x}, {t.id_y})" if (t.id_x or t.id_y) else "지정 안 함 (커서가 있는 칸)")
        self.pw_pos.setText(f"창 기준 ({t.pw_x}, {t.pw_y})" if (t.pw_x or t.pw_y) else "지정 안 함 (아이디 뒤 Tab)")
        self.enter.setChecked(t.press_enter)
        self.net.setChecked(t.net_relogin)
        self.net_after.setValue(t.net_after)
        self.net_after.setEnabled(t.net_relogin)
        self.layout_box.setCurrentIndex(max(0, self.layout_box.findData(t.layout)))
        self.wait.setValue(t.launch_wait)
        self.ready.setValue(t.ready_delay)
        self.found.setText("")
        self.post_wait.setValue(t.post_wait)
        self.dlg_ok.setChecked(t.dlg_ok)
        self.dlg_title.setText(t.dlg_title)
        self.dlg_wait.setValue(t.dlg_wait)
        self.shrink.setChecked(t.shrink)
        for (on, pos, check), c in zip(self.clicks, (t.click1, t.click2)):
            on.setChecked(c.enabled)
            check.setChecked(c.check)
            pos.setText(f"창 기준 ({c.x}, {c.y})" + (f" · 색 {tuple(c.rgb)}" if c.rgb else "")
                        if (c.x or c.y) else "좌표 없음")
        self.post_box.setEnabled(True)
        self._loading = False

    def _changed(self):
        self.editor.changed(refresh=False)

    def _apply(self, *_):
        t = self.current
        if self._loading or t is None:
            return
        t.name = self.name.text().strip()
        t.exe = self.exe.text().strip()
        t.title = self.title.text().strip()
        t.path = self.path.text().strip().strip('"')
        t.url = self.url.text().strip()
        t.user = self.user.text()
        t.press_enter = self.enter.isChecked()
        t.net_relogin = self.net.isChecked()
        t.net_after = self.net_after.value()
        self.net_after.setEnabled(t.net_relogin)
        t.layout = self.layout_box.currentData() or "none"
        t.launch_wait = self.wait.value()
        t.ready_delay = float(self.ready.value())
        t.post_wait = float(self.post_wait.value())
        t.dlg_ok = self.dlg_ok.isChecked()
        t.dlg_title = self.dlg_title.text().strip() or "비밀번호"
        t.dlg_wait = self.dlg_wait.value()
        t.shrink = self.shrink.isChecked()
        for (on, _pos, check), c in zip(self.clicks, (t.click1, t.click2)):
            c.enabled, c.check = on.isChecked(), check.isChecked()
        item = self.list.currentItem()
        if item is not None:
            self._loading = True
            item.setText(self._label(t))
            self._loading = False
        self._changed()

    def _apply_password(self):
        t = self.current
        if self._loading or t is None or not self.pw.text():
            return
        t.password = self.pw.text()  # 보호해서 저장 (평문은 남기지 않음)
        self.pw.clear()
        self.pw.setPlaceholderText("저장됨 (바꾸려면 새로 입력)")
        self._changed()

    def _item_changed(self, item):
        if self._loading:
            return
        row = self.list.row(item)
        if 0 <= row < len(self.targets):
            self.targets[row].enabled = item.checkState() == Qt.CheckState.Checked
            self._changed()

    def _add(self, kind: str):
        from ..core.autologin import LoginTarget
        self.targets.append(LoginTarget(name="새 웹 사이트" if kind == "web" else "새 프로그램", kind=kind))
        self.load(len(self.targets) - 1)
        self._changed()

    def _delete(self):
        row = self.list.currentRow()
        if 0 <= row < len(self.targets):
            if QMessageBox.question(self, "삭제", f"'{self.targets[row].name}' 항목을 지울까요?") \
                    != QMessageBox.StandardButton.Yes:
                return
            del self.targets[row]
            self.load(row)
            self._changed()

    def _browse(self):
        t = self.current
        if t is None:
            return
        path, _ = QFileDialog.getOpenFileName(self, "실행 파일 선택", "", "프로그램 (*.exe *.lnk);;모든 파일 (*)")
        if path:
            self.path.setText(path.replace("/", "\\"))
            if t.kind == "program" and not self.exe.text() and path.lower().endswith(".exe"):
                self.exe.setText(Path(path).name)
            self._apply()

    # 좌표 따기
    def _pick(self):
        return pick_coordinate(self.editor.backend, [self.editor])

    def _pick_window(self):
        t = self.current
        pt = self._pick()
        if t is None or not pt:
            return
        info = window_info_at(*pt)
        if info is None:
            QMessageBox.warning(self, "창 지정", "그 자리에서 창을 찾지 못했습니다 (Windows 에서만 됩니다).")
            return
        self.exe.setText(info["exe"])
        if t.kind == "web":
            self.title.setText(info["title"])  # 페이지 제목 중 늘 들어가는 부분만 남기도록 고쳐 쓰면 된다
        self.found.setText(f"찾은 창: {info['exe']} · 제목 \"{info['title']}\"")
        self._apply()

    def _pick_post(self, n: int):
        """로그인 후 클릭할 자리: 메인 창 기준 좌표와 그 자리의 지금 색."""
        t = self.current
        pt = self._pick()
        if t is None or not pt:
            return
        info = window_info_at(*pt)
        if info is None:
            QMessageBox.warning(self, "좌표 따기", "그 자리에서 창을 찾지 못했습니다 (Windows 에서만 됩니다).")
            return
        if t.exe and info["exe"].lower() != t.exe.lower():
            if QMessageBox.question(self, "좌표 따기",
                                    f"지정한 프로그램({t.exe})이 아니라 {info['exe']} 창입니다. 이 창 기준으로 저장할까요?") \
                    != QMessageBox.StandardButton.Yes:
                return
        try:
            rgb = tuple(int(round(v)) for v in average_color(self.editor.backend, pt[0], pt[1], 3))
        except ValueError:
            rgb = None
        c = t.click1 if n == 1 else t.click2
        c.enabled, c.x, c.y, c.rgb = True, pt[0] - info["x"], pt[1] - info["y"], rgb
        self._select(self.list.currentRow())
        self._changed()

    def _pick_field(self, which: str):
        t = self.current
        pt = self._pick()
        if t is None or not pt:
            return
        info = window_info_at(*pt)
        if info is None:
            QMessageBox.warning(self, "좌표 따기", "그 자리에서 창을 찾지 못했습니다 (Windows 에서만 됩니다).")
            return
        if t.exe and info["exe"].lower() != t.exe.lower():
            if QMessageBox.question(self, "좌표 따기",
                                    f"지정한 프로그램({t.exe})이 아니라 {info['exe']} 창입니다. 이 창 기준으로 저장할까요?") \
                    != QMessageBox.StandardButton.Yes:
                return
        if not t.exe:
            t.exe = info["exe"]
        rx, ry = pt[0] - info["x"], pt[1] - info["y"]
        if which == "id":
            t.id_x, t.id_y = rx, ry
        else:
            t.pw_x, t.pw_y = rx, ry
        self._select(self.list.currentRow())
        self._changed()

    def _arrange_now(self):
        t = self.current
        if t is None:
            return
        self._apply()
        self.found.setText(arrange_now(t))

    def _clear_field(self, which: str):
        t = self.current
        if t is None:
            return
        if which == "id":
            t.id_x = t.id_y = 0
        else:
            t.pw_x = t.pw_y = 0
        self._select(self.list.currentRow())
        self._changed()

    # 실행
    def _run(self, targets: list, post_only: bool = False):
        if self._busy or not targets:
            if not targets:
                self.result.setPlainText("실행할 항목이 없습니다 (체크된 항목이 없음).")
            return
        self._apply()
        self.editor.flush()
        self._busy = True
        self.run_all_btn.setEnabled(False)
        self.run_one_btn.setEnabled(False)
        self.post_only_btn.setEnabled(False)
        self.result.setPlainText("실행 중… " + ", ".join(t.name for t in targets))
        import queue
        from .dialogs import run_in_background
        snapshot = [type(t).from_dict(t.to_dict()) for t in targets]  # 실행 중 편집해도 섞이지 않게
        self._progress = queue.SimpleQueue()
        if post_only:
            run_in_background(lambda: self.on_login(snapshot, self._progress.put, post_only=True), self._done)
        else:
            run_in_background(lambda: self.on_login(snapshot, self._progress.put), self._done)
        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self._poll_progress)
        self._poll_timer.start(150)

    def _poll_progress(self):
        """작업 스레드가 넘긴 진행 상황(1. Genian — 로그인 중 …)을 차례로 보여 준다."""
        import queue
        text = None
        while True:
            try:
                text = self._progress.get_nowait()
            except queue.Empty:
                break
        if text is not None and self._busy:
            self.result.setPlainText(text)

    def _done(self, text: str):
        if getattr(self, "_poll_timer", None) is not None:
            self._poll_timer.stop()
        self._busy = False
        self.run_all_btn.setEnabled(True)
        self.run_one_btn.setEnabled(True)
        self.post_only_btn.setEnabled(True)
        self.result.setPlainText(text)
        self.editor.raise_()
