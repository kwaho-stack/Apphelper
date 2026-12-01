"""메신저 감시: 매일 자동 해제, 페이지에서 켜기/끄기, mess 가져오기가 알림 설정을 지우지 않음, 항목별 원격 로그인."""
import json
import os
from datetime import datetime

import pytest

from apphelper.core.messenger import MessengerConfig, Point
from apphelper.core.model import AppData
from apphelper.service import Service
from tests.fakes import FakeScreen
from tests.test_results_publisher import FakeGitHub
from tests.test_service_remote import NOW, NOW_DT, last_tree


def test_auto_off_at_six_only_when_crossing(tmp_path):
    t = {"now": datetime(2026, 12, 1, 5, 58)}
    d = AppData()
    d.messenger.enabled, d.messenger.target = True, Point("", 5, 5)
    svc = Service(d, FakeScreen(), "", now=lambda: t["now"], messenger_log_dir=tmp_path / "logs")
    calls = []
    svc.on_messenger_set = calls.append
    assert d.messenger.auto_off == 360 and not svc.check_auto_off()     # 첫 확인은 기준만 잡는다
    t["now"] = datetime(2026, 12, 1, 5, 59, 58)
    assert not svc.check_auto_off()
    t["now"] = datetime(2026, 12, 1, 6, 0, 3)
    assert svc.check_auto_off() and calls == [False] and not svc.data.messenger.enabled
    svc.data.messenger.enabled = True                                    # 다시 켜면 다음 날 6시까지 유지
    t["now"] = datetime(2026, 12, 1, 9, 0)
    assert not svc.check_auto_off()
    t["now"] = datetime(2026, 12, 2, 6, 1)
    assert svc.check_auto_off()       # 절전 등으로 6시를 건너뛰었어도 깨어나면 끈다
    svc.data.messenger.enabled, svc.data.messenger.auto_off = True, None
    t["now"] = datetime(2026, 12, 3, 6, 5)
    assert not svc.check_auto_off()                                      # 끄기 설정이면 안 함
    c = MessengerConfig.from_dict({"auto_off": None})
    assert c.auto_off is None and MessengerConfig.from_dict({}).auto_off == 360
    assert MessengerConfig.from_dict(MessengerConfig(auto_off=420).to_dict()).auto_off == 420


def test_messenger_toggle_request_and_status(tmp_path):
    gh = FakeGitHub(request={"messenger": {"id": "M1", "at": NOW * 1000, "on": True}})
    d = AppData()
    s = d.settings
    s.github_owner, s.github_repo, s.github_token, s.remote_messenger = "o", "r", "tok", True
    svc = Service(d, FakeScreen(), "", transport=gh, now=lambda: NOW_DT, clock=lambda: NOW,
                  remote_state_path=tmp_path / "rs.json")
    got = []
    svc.on_messenger_set = got.append
    svc.check_remote()
    svc.check_remote()
    assert got == [True]
    assert svc.send_status(force=True)
    st = json.loads(last_tree(gh)[1]["status.json"])
    assert st["remote_messenger"] and st["messenger"] == {"on": False, "ready": False, "request": "M1"}


os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture
def tray(tmp_path, monkeypatch):
    QtWidgets = pytest.importorskip("PySide6.QtWidgets")
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    import apphelper.app as appmod
    from apphelper.core.model import Store
    monkeypatch.setattr(appmod, "Store", lambda: Store(tmp_path / "data"))
    t = appmod.TrayApp(app)
    yield t
    t.service.stop()
    if t.editor:
        t.editor.close()


def test_app_sets_messenger_with_and_without_editor(tray):
    tray.set_messenger_enabled(True)
    assert tray.data.messenger.enabled and tray.service.data.messenger.enabled and tray.store.load().messenger.enabled
    tray._skip_lock_once = True
    tray.open_editor()
    tray.set_messenger_enabled(False)
    ed = tray.editor
    assert not ed.data.messenger.enabled and not ed.messenger_panel.enabled.isChecked()
    assert not tray.service.data.messenger.enabled and not tray.store.load().messenger.enabled


def test_remote_login_selected_items(tray, monkeypatch):
    ran = []
    monkeypatch.setattr(tray, "run_logins", lambda targets, run_id=None, by="app": ran.append([t.name for t in targets]))
    import threading

    class Now(threading.Thread):
        def start(self):
            self.run()
    monkeypatch.setattr(threading, "Thread", Now)
    tray.data.logins[0].enabled = False
    tray.start_remote_login("r1", items=[{"i": 0, "name": "Genian"}])          # 체크 안 된 것도 골라서 가능
    tray.start_remote_login("r2", items=[{"i": 0, "name": "AT메신저"}, {"i": 9, "name": "웹 사이트"}])  # 이름 우선
    tray.start_remote_login("r3")                                                # 전체 = 체크된 것
    assert ran == [["Genian"], ["AT메신저", "웹 사이트"], ["웹 사이트", "AT메신저"]]


def test_mess_import_keeps_alert_and_quiet_settings(tmp_path, monkeypatch):
    QtWidgets = pytest.importorskip("PySide6.QtWidgets")
    QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    import apphelper.ui.panels as panels
    from tests.test_ui_panels import MB, editor
    monkeypatch.setattr(panels, "QMessageBox", MB())
    src = tmp_path / "mess"
    (src / "logs").mkdir(parents=True)
    (src / "config.json").write_text(json.dumps({"target": {"x": 50, "y": 60}}), encoding="utf-8")
    ed = editor(tmp_path)
    c = ed.data.messenger
    c.notify_offline, c.quiet, c.auto_off = True, [(1320, 420)], 400
    monkeypatch.setattr(panels.QFileDialog, "getExistingDirectory", staticmethod(lambda *a: str(src)))
    ed.messenger_panel._import()
    c = ed.data.messenger
    assert (c.target.x, c.target.y) == (50, 60) and c.notify_offline and c.quiet == [(1320, 420)] and c.auto_off == 400
    ed.close()
