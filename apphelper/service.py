"""스케줄러, 슬롯 실행, 결과 기록, GitHub Pages 갱신, 메신저 상태 감시, 원격 요청(스크린샷·전원)을
묶는 서비스 계층 (UI 독립)."""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from .core.crash import ScreenBackend
from .core.messenger import MessengerLog, MessengerMonitor
from .core.model import AppData, Settings, Slot
from .core.power import PowerScheduler, parse_command
from .core.publisher import HttpError, Publisher, Transport, make_publisher, urllib_transport
from .core.results import Results
from .core.runner import run_slot
from .core.scheduler import Scheduler

log = logging.getLogger(__name__)


def load_page_template() -> str:
    """번들된 페이지 템플릿(pages/index.html)을 읽는다."""
    import sys
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    return (base / "pages" / "index.html").read_text(encoding="utf-8")


def default_net_probe() -> bool:
    """인터넷(GitHub)에 닿는지. 응답이 오면(상태 코드와 상관없이) True."""
    import urllib.error
    import urllib.request
    try:
        urllib.request.urlopen(urllib.request.Request("https://github.com", method="HEAD"), timeout=10).close()
        return True
    except urllib.error.HTTPError:
        return True
    except Exception:  # noqa: BLE001
        return False


class Service:
    def __init__(
        self,
        data: AppData,
        backend: ScreenBackend,
        page_html: str,
        transport: Transport = urllib_transport,
        now: Callable[[], datetime] = datetime.now,
        shots_dir: Path | None = None,
        capture_image: Callable[[], tuple[bytes, str]] | None = None,
        messenger_log_dir: Path | None = None,
        remote_state_path: Path | None = None,
        clock: Callable[[], float] = time.time,
        net_probe: Callable[[], bool] | None = None,
        notifier: Callable[[str, str, str], None] | None = None,
    ):
        self.data = data.clone()
        self.clock = clock
        # 휴대폰 알림 (텔레그램): notifier(토큰, 채팅 ID, 글). 주 대상이 온라인·자리비움 → 오프라인일 때
        self.notifier = notifier
        self._main_last_real: str | None = None  # 주 대상의 마지막 실제 상태 (ON/AWAY/OFF, 확인불가 제외)
        self._messenger_quiet = False
        # 매일 정한 시각(기본 오전 6시)에 메신저 감시를 끈다 → 앱이 설정을 바꿔 저장 (on_messenger_set(False))
        self.on_messenger_set: Callable[[bool], None] | None = None
        self._auto_off_checked: datetime | None = None
        self.last_notify: str = ""               # 마지막 알림 결과 (편집 화면 표시용)
        # 메신저 상태 감시 (설정에서 켜고 좌표가 있을 때만 돈다)
        self.messenger_log = MessengerLog(messenger_log_dir) if messenger_log_dir else None
        self.monitor: MessengerMonitor | None = None
        self._monitor_lock = threading.Lock()
        self._messenger_thread: threading.Thread | None = None
        # PC 종료/다시시작 예약 (GUI 와 원격이 함께 쓴다)
        self.power = PowerScheduler(clock=clock)
        self.remote_state_path = remote_state_path
        state = self._load_remote_state()
        self._last_power_id = state.get("last_power_id")
        # 페이지의 매크로 조정 명령: 처리한 id (다시 켜도 같은 명령을 또 하지 않게), 앱에 넘길 콜백(다른 스레드에서 불림)
        self._done_macro: list[str] = [str(i) for i in state.get("done_macro_ids") or []]
        self.on_macro_ops: Callable[[list[dict]], None] | None = None
        self._macro_acked: list[str] = []  # 실제로 적용까지 끝난 명령 id (페이지가 '반영됨'을 확인)
        self._macro_rev = 0  # 매크로 상태(켜짐·프로필·시간대)가 바뀔 때마다 +1 → PC 상태를 바로 다시 올린다
        # 페이지의 '전체 자동 로그인' 요청과 진행 상황
        self._last_login_id = state.get("last_login_id")
        self.on_login_request: Callable[[str, list | None], None] | None = None
        self.login_state: dict | None = None  # {"id", "by", "started", "done", "items": [{name, state, msg}]}
        self._kick = threading.Event()        # 진행 상황이 바뀌면 원격 루프를 바로 깨워 상태를 올린다
        # 페이지의 '화면 가리기' 요청과 가리기 상태
        self._last_cover_id = state.get("last_cover_id")
        self.on_cover_request: Callable[[str], None] | None = None
        self.cover_state: dict = {"active": False, "since": None, "error": None, "request": None}
        # 페이지의 '모든 창 종료' 요청과 마지막 결과 {"request", "at", "count", "error"}
        self._last_closeall_id = state.get("last_closeall_id")
        self.on_closeall_request: Callable[[str], None] | None = None
        self.closeall_state: dict | None = None
        self._last_messenger_id = state.get("last_messenger_id")
        # 네트워크 끊김 감지 → '네트워크가 끊기면 자동 로그인' 항목(예: Genian) 실행
        self.net_probe = net_probe or default_net_probe
        self.on_net_relogin: Callable[[], None] | None = None
        self._net_fail_since: float | None = None
        self._net_last_probe = -1e9
        self._relogin_tries = 0
        self._relogin_last = -1e9
        # 인터넷이 계속 끊기면 화면 가리기 해제 (한 번 끊긴 동안 한 번만). 앱이 가리는 중일 때만 실제로 푼다
        self.on_net_cover_release: Callable[[], None] | None = None
        self._cover_released = False
        # 화면 가리기 입력 비상종료 시각 ("YYYY-MM-DD HH:MM:SS"). 다음 가리기를 시작할 때 지운다.
        self.emergency_at: str | None = state.get("emergency_at")
        self.emergency_kind: str = state.get("emergency_kind") or "입력 비상종료"
        self._status_version = -1
        self._status_sent_at = 0.0
        self._last_publish = -1e9
        # 원격 스크린샷: capture_image() -> (이미지 바이트, MIME). 최신 1장을 메모리에만 들고 있다.
        self.capture_image = capture_image
        self._screen: tuple[str, bytes, dict] | None = None  # (만든 토큰, 암호문, 메타)
        self._last_request_id: str | None = None
        self._stop = threading.Event()
        self._remote_thread: threading.Thread | None = None
        self.shots_dir = shots_dir  # None 이면 스크린샷을 남기지 않는다
        self._run_lock = threading.Lock()  # 예약 실행과 시범 작동이 동시에 클릭하지 않게
        self.backend = backend
        self.page_html = page_html
        self.transport = transport
        self.now = now
        self.results = Results()
        self.last_status = ""  # 마지막 슬롯 실행 결과 (편집 화면 표시용)
        self._remote_loaded = False
        self._publish_lock = threading.Lock()
        self._publish_pending = threading.Event()
        self._request_lock = threading.Lock()
        self._worker_running = False
        self.scheduler = Scheduler(self.data, self._execute, on_hour=self._on_hour, now=now)

    # ------------------------------------------------------------ 수명
    REMOTE_POLL_SECONDS = 5       # 원격 요청(전원·스크린샷) 확인 주기
    HEARTBEAT_SECONDS = 60        # PC 켜짐 상태 갱신 주기
    MIN_PUBLISH_INTERVAL = 30     # 결과 페이지 갱신 최소 간격 (Pages 빌드가 너무 잦지 않게)

    def start(self) -> None:
        self.scheduler.start()
        if self._remote_thread is None:
            self._remote_thread = threading.Thread(target=self._remote_loop, daemon=True,
                                                   name="apphelper-remote")
            self._remote_thread.start()
        if self.messenger_log is not None and self._messenger_thread is None:
            self._messenger_thread = threading.Thread(target=self._messenger_loop, daemon=True,
                                                      name="apphelper-messenger")
            self._messenger_thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._kick.set()
        self.scheduler.stop()

    @property
    def paused(self) -> bool:
        return self.scheduler.paused

    def set_paused(self, paused: bool) -> None:
        self.data.settings.running = not paused
        self.scheduler.set_paused(paused)
        self._macro_rev += 1

    def update_data(self, data: AppData) -> None:
        self.data = data.clone()
        self.scheduler.update_data(self.data)
        self._macro_rev += 1
        self.request_publish()

    # ------------------------------------------------------------ 스케줄 콜백
    def _recorder(self, slot: Slot, label: str = ""):
        if self.shots_dir is None:
            return None
        from .screenshots import ShotRecorder  # Qt 이미지 기능은 스크린샷이 필요할 때만
        return ShotRecorder(self.backend, self.shots_dir, slot.hour, slot.debug, label, now=self.now)

    def _run(self, data: AppData, slot: Slot, label: str = "",
             cancel: Callable[[], bool] | None = None):
        """cancel() 이 True 가 되면 다음 단계에서 멈춘다 (대기 중이면 0.05초 안에)."""
        recorder = self._recorder(slot, label)

        def stopped() -> bool:
            return self.scheduler.stopping or (cancel is not None and cancel())

        def sleep(seconds: float) -> None:
            if cancel is None:
                self.scheduler.sleep(seconds)
                return
            end = time.monotonic() + max(seconds, 0)
            while not stopped() and time.monotonic() < end:
                self.scheduler.sleep(min(0.05, end - time.monotonic()))

        with self._run_lock:
            result = run_slot(data, slot, self.backend, sleep=sleep, should_stop=stopped, observer=recorder)
        return result, (recorder.saved if recorder else [])

    def _execute(self, slot: Slot, data: AppData, when: datetime) -> None:
        log.debug("%d시 슬롯 실행 시작 (%d분)", slot.hour, when.minute)
        result, shots = self._run(data, slot)
        self.results.record(when, result.ok, result.key_results, window=slot.window)
        if result.ok:
            detail = " · ".join(result.key_results) or "완료"
        else:
            detail = f"실패: {result.error}"
        if shots:
            detail += f" (스크린샷 {len(shots)}장)"
        self.last_status = f"{when.month}/{when.day} {when.hour}시 {when.minute}분 — {detail}"
        self.request_publish()

    def trial_run(self, data: AppData, hour: int) -> str:
        """시간대 하나를 지금 바로 한 번 실행한다 (결과 페이지에는 올리지 않음). 결과 설명을 돌려준다."""
        slot = data.slots[hour]
        if not slot.blocks:
            return f"{hour}시에 배치된 블록이 없습니다."
        # 시범 작동은 Esc 로 취소할 수 있다 (예약 실행은 다른 프로그램에서 Esc 를 눌러도 멈추지 않게 제외)
        esc = getattr(self.backend, "escape_pressed", None)
        cancelled = False
        if esc is not None:
            esc()  # 시작 전에 눌렸던 기록은 버린다

            def cancel() -> bool:
                nonlocal cancelled
                cancelled = cancelled or bool(esc())
                return cancelled
        else:
            cancel = None
        result, shots = self._run(data, slot, label="시범", cancel=cancel)
        if cancelled:
            msg = f"{hour}시 시범 작동을 Esc 로 취소했습니다."
            if shots:
                msg += f"\n스크린샷 {len(shots)}장 저장: {shots[0].parent}"
            return msg
        lines = [f"{hour}시 시범 작동 " + ("완료" if result.ok else "실패")]
        if result.key_results:
            lines.append("핵심 crash 결과: " + " · ".join(result.key_results))
        if not result.ok:
            lines.append(f"이유: {result.error}")
        if shots:
            lines.append(f"스크린샷 {len(shots)}장 저장: {shots[0].parent}")
        return "\n".join(lines)

    def _on_hour(self, now: datetime) -> None:
        self.request_publish()

    # ------------------------------------------------------------ 결과 갱신
    def _publisher(self, settings: Settings | None = None) -> Publisher | None:
        return make_publisher(settings or self.data.settings, self.page_html, self.transport)

    def reset_results(self) -> None:
        """전체 데이터 삭제 시 메모리의 결과도 비운다."""
        with self._publish_lock:
            self.results = Results()
            self._remote_loaded = False

    def build_results(self) -> dict:
        now = self.now()
        self.results.mark_checked(now.date(), self.data.enabled_windows())
        self.results.sweep_missed(now)
        self.results.prune(now.date())
        return self.results.to_json(updated=now)

    def publish_now(self, settings: Settings | None = None) -> str | None:
        """동기 갱신. settings 를 주면 그 GitHub 설정으로 갱신한다(설정 화면의 테스트용). 설정이 없으면 None."""
        publisher = self._publisher(settings)
        if publisher is None:
            return None
        with self._publish_lock:
            if not self._remote_loaded:
                self.results.merge_remote(publisher.fetch_results())
                self._remote_loaded = True
            results = self.build_results()
            settings = settings or self.data.settings
            results["repo"] = f"{settings.github_owner}/{settings.github_repo}"
            if self.emergency_at:
                results["emergency"] = self.emergency_at
                results["emergency_kind"] = self.emergency_kind
            messenger = self.messenger_web_data()
            if messenger is not None:
                results["messenger"] = messenger
            from .core.remote import DATA_FILE, SCREEN_FILE, encrypt_json, envelope
            binaries = {}
            screen = self._screen
            if screen is not None and screen[0] == settings.github_token:  # 토큰이 바뀌면 못 푸니 뺀다
                binaries[SCREEN_FILE] = screen[1]
                results["screen"] = screen[2]
            # 공개 페이지에는 '암호화됨' 표시만, 결과 전체는 토큰으로 암호화해서 올린다
            binaries[DATA_FILE] = encrypt_json(results, publisher.key)
            return publisher.publish(envelope(results["repo"]), binaries)

    # ------------------------------------------------------------ 메신저 상태
    def _ensure_monitor(self) -> MessengerMonitor | None:
        cfg = self.data.messenger
        if self.messenger_log is None or not (cfg.enabled and cfg.ready):
            self.monitor = None
            return None
        with self._monitor_lock:
            if self.monitor is None or not self.monitor.same_layout(cfg):
                self.monitor = MessengerMonitor(cfg, self.messenger_log, self.now())
                if self.monitor.main.state in ("ON", "AWAY", "OFF"):
                    self._main_last_real = self.monitor.main.state
            else:
                self.monitor.config = cfg  # 확인 주기·허용오차 같은 값은 그대로 반영
            return self.monitor

    def messenger_step(self) -> bool:
        """메신저 상태를 한 번 확인한다. 바뀐 게 있으면 결과 페이지 갱신을 요청하고 True."""
        monitor = self._ensure_monitor()
        if monitor is None:
            return False
        quiet = monitor.config.quiet_range(self.now()) is not None
        if quiet != self._messenger_quiet:  # 미작동 시간에 들어가거나 끝남 → 페이지에 표시
            self._messenger_quiet = quiet
            self.request_publish()
        if quiet:
            return False
        with self._monitor_lock:
            changed, main_changed = monitor.step(self.backend, self.now())
        if main_changed:
            self._main_changed(monitor)
        if changed:
            self.request_publish()
        return changed

    def _main_changed(self, monitor) -> None:
        """주 대상 상태가 바뀜. 온라인·자리비움이던 사람이 오프라인이 되면 휴대폰 알림."""
        state = monitor.main.state
        if state not in ("ON", "AWAY", "OFF"):
            return  # 확인불가는 무시 (가림·로그인 화면)
        prev, self._main_last_real = self._main_last_real, state
        if state != "OFF" or prev not in ("ON", "AWAY") or not monitor.config.notify_offline:
            return
        name = monitor.config.target.name or "주 대상"
        since = (monitor.main.since or "")[11:16]
        self.notify(f"🔴 {name} 오프라인" + (f" ({since})" if since else ""))

    def _send_via_github(self, token: str, chat_id: str, text: str) -> None:
        """GitHub 에 알림 요청만 보내고, GitHub Actions(notify.yml)가 텔레그램으로 보낸다."""
        from .core.telegram import NOTIFY_EVENT, TelegramError, seal
        if not (token and chat_id):
            raise TelegramError("봇 토큰과 채팅 ID 를 먼저 넣으세요")
        publisher = self._publisher()
        if publisher is None:
            raise TelegramError("GitHub 설정(소유자·레포·토큰)이 필요합니다")
        publisher.dispatch(NOTIFY_EVENT, {"m": seal(token, chat_id, text)})

    def notify(self, text: str, wait: bool = False) -> str:
        """텔레그램 알림. 기본은 백그라운드로 보내고, wait=True 면 결과 설명을 돌려준다 (시험 알림용)."""
        s = self.data.settings
        send = self.notifier
        if send is None:
            send = self._send_via_github if s.telegram_route == "github" else None
        if send is None:
            from .core.telegram import send

        def go() -> str:
            try:
                send(s.telegram_token, s.telegram_chat_id, text)
                how = ("GitHub 에 알림 요청 보냄 — 보통 20~40초 뒤 도착" if send == self._send_via_github
                       else "알림 보냄")
                self.last_notify = f"{self.now():%m/%d %H:%M} {how}: {text}"
            except Exception as e:  # noqa: BLE001 - 알림 실패로 감시가 멈추지 않게
                self.last_notify = f"{self.now():%m/%d %H:%M} 알림 실패: {e}"
                log.debug("텔레그램 알림 실패: %s", e)
            return self.last_notify

        if wait:
            return go()
        threading.Thread(target=go, daemon=True, name="apphelper-notify").start()
        return ""

    def check_auto_off(self) -> bool:
        """지난 확인 뒤 '자동 해제 시각'을 지났고 감시가 켜져 있으면 끄게 한다. 껐으면 True."""
        now = self.now()
        last, self._auto_off_checked = self._auto_off_checked, now
        cfg = self.data.messenger
        if last is None or cfg.auto_off is None or not cfg.enabled:
            return False
        at = now.replace(hour=cfg.auto_off // 60, minute=cfg.auto_off % 60, second=0, microsecond=0)
        if not (last < at <= now):
            return False
        log.debug("메신저 감시 자동 해제 (%s)", at.strftime("%H:%M"))
        cfg.enabled = False  # 앱이 저장해 줄 때까지도 바로 멈춘다
        self.monitor = None
        if self.on_messenger_set is not None:
            self.on_messenger_set(False)
        self.request_publish()
        return True

    def _messenger_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.check_auto_off()
                self.messenger_step()
            except Exception as e:  # noqa: BLE001 - 화면 읽기 실패로 멈추지 않게
                log.debug("메신저 상태 확인 실패: %s", e)
            self._stop.wait(max(1, self.data.messenger.poll_interval))

    def messenger_snapshot(self) -> list[dict[str, str]]:
        monitor = self.monitor
        return monitor.snapshot() if monitor else []

    def messenger_web_data(self) -> dict | None:
        """페이지용 메신저 데이터. 감시가 꺼져 있어도 좌표가 있으면 기록에 남은 마지막 상태를 보여 주고 off 로 표시."""
        cfg = self.data.messenger
        if self.messenger_log is None or not cfg.ready:
            return None
        monitor = self._ensure_monitor()
        if monitor is None:  # 감시 꺼짐: 기록 파일만 읽어 마지막 상태를 만든다
            data = MessengerMonitor(cfg, self.messenger_log, self.now()).web_data(self.now())
            data["off"] = True
            return data
        with self._monitor_lock:
            data = monitor.web_data(self.now())
        quiet = cfg.quiet_range(self.now())
        if quiet is not None:  # 미작동 시간: 마지막 상태를 그대로 보여 주고 쉬는 중이라고 표시
            from .core.messenger import fmt_minutes
            data["off"] = True
            data["off_reason"] = f"미작동 시간 ({fmt_minutes(quiet[0])}~{fmt_minutes(quiet[1])})"
        return data

    # ------------------------------------------------------------ 화면 가리기 비상종료
    def record_emergency(self, when: datetime | None = None, kind: str = "입력 비상종료") -> None:
        """비상종료(검은 화면 입력, 인터넷 끊김)를 남기고 페이지에 바로 알린다."""
        self.emergency_at = f"{when or self.now():%Y-%m-%d %H:%M:%S}"
        self.emergency_kind = kind
        self._save_remote_state()
        self._last_publish = -1e9  # 최소 간격을 기다리지 않고 바로 올린다
        self.request_publish()
        self._macro_rev += 1
        self._kick.set()

    def clear_emergency(self) -> None:
        if self.emergency_at is None:
            return
        self.emergency_at = None
        self._save_remote_state()
        self.request_publish()
        self._macro_rev += 1
        self._kick.set()

    # ------------------------------------------------------------ 원격 요청 (스크린샷·전원)
    def _load_remote_state(self) -> dict:
        try:
            with open(self.remote_state_path, encoding="utf-8") as f:  # type: ignore[arg-type]
                return json.load(f)
        except (OSError, ValueError, TypeError):
            return {}

    def _save_remote_state(self) -> None:
        if self.remote_state_path is None:
            return
        try:
            self.remote_state_path.parent.mkdir(parents=True, exist_ok=True)
            self.remote_state_path.write_text(json.dumps({"last_power_id": self._last_power_id,
                                                          "done_macro_ids": self._done_macro,
                                                          "last_login_id": self._last_login_id,
                                                          "last_cover_id": self._last_cover_id,
                                                          "last_closeall_id": self._last_closeall_id,
                                                          "last_messenger_id": self._last_messenger_id,
                                                          "emergency_at": self.emergency_at,
                                                          "emergency_kind": self.emergency_kind}),
                                              encoding="utf-8")
        except OSError as e:
            log.debug("원격 상태 저장 실패: %s", e)

    def _remote_enabled(self) -> bool:
        s = self.data.settings
        return s.github_ready and (s.remote_power or s.remote_macro or s.remote_login or s.remote_cover or s.remote_closeall or s.remote_messenger
                                   or (s.remote_screenshot and self.capture_image is not None))

    def _remote_loop(self) -> None:
        while not self._stop.is_set():
            ok = None
            if self._remote_enabled():
                try:
                    self.check_remote()
                    ok = True
                except HttpError as e:  # GitHub 가 답했다 = 네트워크는 됨
                    ok = True
                    log.debug("원격 요청 확인 실패: %s", e)
                except Exception as e:  # noqa: BLE001 - 네트워크 오류로 멈추지 않게
                    ok = False
                    log.debug("원격 요청 확인 실패: %s", e)
                try:
                    self.send_status()
                except Exception as e:  # noqa: BLE001
                    log.debug("PC 상태 갱신 실패: %s", e)
            elif self._net_watch() and self.clock() - self._net_last_probe >= self.NET_PROBE_SECONDS:
                self._net_last_probe = self.clock()
                ok = self._safe_probe()
            if ok is not None:
                self.net_result(ok)
            self._kick.wait(self.REMOTE_POLL_SECONDS)
            self._kick.clear()

    # ------------------------------------------------------------ 네트워크 끊김 → 자동 로그인
    NET_PROBE_SECONDS = 60       # 원격 기능을 안 쓸 때 연결 확인 주기
    NET_RELOGIN_AFTER = 180      # 항목에 시간이 없을 때 기본값 (항목별 '몇 분 넘게 끊기면'이 우선)
    NET_RELOGIN_COOLDOWN = 300   # 시도 간격
    NET_RELOGIN_MAX = 3          # 한 번 끊긴 동안 최대 시도 횟수 (연결되면 다시 0)

    def _safe_probe(self) -> bool:
        try:
            return bool(self.net_probe())
        except Exception:  # noqa: BLE001
            return False

    def _relogin_targets(self) -> list:
        return [t for t in self.data.logins if t.net_relogin]

    def _net_watch(self) -> bool:
        """인터넷 끊김을 지켜볼 일이 있는지 (자동 로그인 항목이나 가리기 해제 설정)."""
        s = self.data.settings
        return bool(self._relogin_targets() or (s.cover_release_net and self.cover_state.get("active")))

    def net_result(self, ok: bool) -> None:
        """연결 확인 결과. 계속 끊겨 있으면 '네트워크가 끊기면 자동 로그인' 항목을 실행하게 한다."""
        now = self.clock()
        if ok:
            if self._net_fail_since is not None:
                log.debug("네트워크 다시 연결됨")
            self._net_fail_since, self._relogin_tries, self._cover_released = None, 0, False
            return
        if self._net_fail_since is None:
            self._net_fail_since = now
        s = self.data.settings
        # 먼저 화면 가리기를 푼다 (Genian 로그인 창이 보이게). 자동 로그인보다 앞에 둔다
        if (s.cover_release_net and not self._cover_released and self.cover_state.get("active")
                and self.on_net_cover_release is not None
                and now - self._net_fail_since >= max(1, s.cover_release_after) * 60):
            self._cover_released = True
            log.debug("인터넷이 %d초째 끊김 → 화면 가리기 해제", now - self._net_fail_since)
            self.on_net_cover_release()
        targets = self._relogin_targets()
        after = min((t.net_after * 60 for t in targets), default=self.NET_RELOGIN_AFTER)
        if (targets and self.on_net_relogin is not None
                and now - self._net_fail_since >= after
                and now - self._relogin_last >= self.NET_RELOGIN_COOLDOWN
                and self._relogin_tries < self.NET_RELOGIN_MAX):
            self._relogin_tries += 1
            self._relogin_last = now
            log.debug("네트워크가 %d초째 끊김 → 자동 로그인 시도 %d", now - self._net_fail_since, self._relogin_tries)
            self.on_net_relogin()

    def check_remote(self, now_utc: datetime | None = None) -> bool:
        """페이지가 보낸 요청(request.json)을 확인해 처리한다. 스크린샷을 찍었으면 True."""
        if not self._remote_enabled():
            return False
        publisher = self._publisher()
        if publisher is None:
            return False
        raw = publisher.fetch_remote_request() or {}
        self._handle_power(raw.get("power"))
        self._handle_macro(raw.get("macro"))
        self._handle_login(raw.get("login"))
        self._handle_cover(raw.get("cover"))
        self._handle_closeall(raw.get("closeall"))
        self._handle_messenger(raw.get("messenger"))
        return self._handle_screenshot(raw, now_utc)

    def _handle_power(self, cmd) -> None:
        if not isinstance(cmd, dict) or not cmd.get("id") or cmd["id"] == self._last_power_id:
            return
        # 다시시작 뒤 같은 명령을 또 실행하지 않도록, 실행 전에 처리한 id 를 파일로 남긴다
        self._last_power_id = str(cmd["id"])
        self._save_remote_state()
        parsed = parse_command(cmd, self.clock())
        if parsed and self.data.settings.remote_power:
            log.debug("원격 전원 명령: %s", parsed)
            self.power.apply_remote(parsed)
        self._status_version = -1  # 받았다는 걸 바로 알린다

    MACRO_OP_MAX_AGE_MS = 10 * 60 * 1000  # 이보다 오래된 명령은 무시 (앱을 늦게 켰을 때 엉뚱하게 바꾸지 않게)

    def _handle_macro(self, ops) -> None:
        """페이지가 쌓아 둔 매크로 조정 명령 목록 중 새것을 앱에 넘긴다 (실제 적용은 앱의 화면 스레드에서)."""
        if not self.data.settings.remote_macro or not isinstance(ops, list):
            return
        new = [op for op in ops if isinstance(op, dict) and op.get("id") and str(op["id"]) not in self._done_macro]
        if not new:
            return
        now_ms = self.clock() * 1000
        fresh = [op for op in new if now_ms - float(op.get("at") or 0) <= self.MACRO_OP_MAX_AGE_MS]
        self._done_macro = (self._done_macro + [str(op["id"]) for op in new])[-100:]
        self._save_remote_state()
        stale = [str(op["id"]) for op in new if op not in fresh]
        if fresh and self.on_macro_ops is not None:
            log.debug("원격 매크로 조정 %d건", len(fresh))
            self.on_macro_ops(fresh)  # 앱이 적용한 뒤 macro_applied() 를 부른다
        else:
            stale += [str(op["id"]) for op in fresh]
        if stale:
            self.macro_applied(stale)

    def macro_applied(self, ids: list[str]) -> None:
        """명령을 적용했다(또는 너무 오래돼 버렸다) → 다음 PC 상태에 '반영됨'으로 싣는다."""
        self._macro_acked = (self._macro_acked + [str(i) for i in ids])[-30:]
        self._macro_rev += 1

    LOGIN_REQUEST_MAX_AGE_MS = 2 * 60 * 1000

    def _handle_login(self, cmd) -> None:
        """페이지의 '전체 자동 로그인' 요청. 2분 넘게 지난 요청은 무시 (앱을 늦게 켰을 때 갑자기 실행하지 않게)."""
        if not self.data.settings.remote_login or not isinstance(cmd, dict) or not cmd.get("id"):
            return
        rid = str(cmd["id"])
        if rid == self._last_login_id:
            return
        self._last_login_id = rid
        self._save_remote_state()
        if self.clock() * 1000 - float(cmd.get("at") or 0) > self.LOGIN_REQUEST_MAX_AGE_MS:
            return
        if self.on_login_request is not None:
            items = cmd.get("items")
            self.on_login_request(rid, items if isinstance(items, list) else None)

    def _handle_cover(self, cmd) -> None:
        """페이지의 '화면 가리기' 요청 (2분 넘게 지난 요청은 무시)."""
        if not self.data.settings.remote_cover or not isinstance(cmd, dict) or not cmd.get("id"):
            return
        rid = str(cmd["id"])
        if rid == self._last_cover_id:
            return
        self._last_cover_id = rid
        self._save_remote_state()
        if self.clock() * 1000 - float(cmd.get("at") or 0) > self.LOGIN_REQUEST_MAX_AGE_MS:
            return
        if self.on_cover_request is not None:
            self.on_cover_request(rid)

    def _handle_closeall(self, cmd) -> None:
        """페이지의 '모든 창 종료' 요청 (2분 넘게 지난 요청은 무시)."""
        if not self.data.settings.remote_closeall or not isinstance(cmd, dict) or not cmd.get("id"):
            return
        rid = str(cmd["id"])
        if rid == self._last_closeall_id:
            return
        self._last_closeall_id = rid
        self._save_remote_state()
        if self.clock() * 1000 - float(cmd.get("at") or 0) > self.LOGIN_REQUEST_MAX_AGE_MS:
            return
        if self.on_closeall_request is not None:
            self.on_closeall_request(rid)

    def _handle_messenger(self, cmd) -> None:
        """페이지의 메신저 감시 켜기/끄기 {"id", "at", "on"} (2분 넘게 지난 요청은 무시)."""
        if not self.data.settings.remote_messenger or not isinstance(cmd, dict) or not cmd.get("id"):
            return
        rid = str(cmd["id"])
        if rid == self._last_messenger_id:
            return
        self._last_messenger_id = rid
        self._save_remote_state()
        if self.clock() * 1000 - float(cmd.get("at") or 0) > self.LOGIN_REQUEST_MAX_AGE_MS:
            return
        if self.on_messenger_set is not None:
            self.on_messenger_set(bool(cmd.get("on")))

    def set_closeall_state(self, request: str, count: int | None, error: str | None = None) -> None:
        self.closeall_state = {"request": request, "at": f"{self.now():%Y-%m-%d %H:%M:%S}",
                               "count": count, "error": error}
        self._macro_rev += 1
        self._kick.set()

    def set_cover_state(self, active: bool, error: str | None = None, request: str | None = None,
                        note: str | None = None) -> None:
        """화면 가리기 상태가 바뀌었다 (앱이 알림). 바로 페이지에 올린다. note: 풀린 이유 등."""
        was = self.cover_state
        since = was["since"] if (active and was["active"]) else (f"{self.now():%Y-%m-%d %H:%M:%S}" if active else None)
        self.cover_state = {"active": active, "since": since, "error": error,
                            "request": request or was.get("request"), "note": note}
        self._macro_rev += 1
        self._kick.set()

    def set_login_state(self, state: dict | None) -> None:
        """자동 로그인 진행 상황 (어느 스레드에서나). 바뀌면 바로 페이지에 알린다."""
        self.login_state = state
        self._macro_rev += 1
        self._kick.set()

    def macro_state(self) -> dict:
        """페이지의 매크로 조정 화면에 보여 줄 지금 상태."""
        d = self.data
        return {"running": not self.paused, "profile": d.profile, "profiles": d.profile_names(),
                "slots": [[s.enabled, s.minute_start, s.minute_end] for s in d.slots]}

    def _handle_screenshot(self, raw: dict, now_utc: datetime | None) -> bool:
        from .core.remote import derive_key, encrypt, parse_request
        settings = self.data.settings
        if not (settings.remote_screenshot and self.capture_image is not None):
            return False
        req = parse_request(raw)
        if req is None or req.id == self._last_request_id:
            return False
        self._last_request_id = req.id
        if not req.is_fresh(now_utc or datetime.now(timezone.utc)):
            return False
        data, mime = self.capture_image()
        taken = self.now()
        meta = {"id": req.id, "at": f"{taken:%Y-%m-%d %H:%M:%S}", "type": mime}
        self._screen = (settings.github_token, encrypt(data, derive_key(settings.github_token)), meta)
        log.debug("원격 스크린샷 %s (%d bytes)", req.id, len(data))
        self.publish_now()
        return True

    def status_dict(self, online: bool = True) -> dict:
        st = self.power.state()
        at = st["scheduled_at"]
        return {
            "online": online,
            "updated_at": int(self.clock() * 1000),
            "scheduled_at": int(at * 1000) if at else None,
            "scheduled_mode": st["mode"] if at else None,
            "last_command_id": self._last_power_id,
            "remote_power": self.data.settings.remote_power,
            "remote_macro": self.data.settings.remote_macro,
            "macro": self.macro_state() if self.data.settings.remote_macro else None,
            "macro_done": self._macro_acked if self.data.settings.remote_macro else [],
            "remote_login": self.data.settings.remote_login,
            "login": self.login_state if self.data.settings.remote_login else None,
            "login_targets": ([{"i": i, "name": t.name or f"{i + 1}번", "enabled": t.enabled}
                               for i, t in enumerate(self.data.logins)] if self.data.settings.remote_login else []),
            "remote_messenger": self.data.settings.remote_messenger,
            "messenger": ({"on": self.data.messenger.enabled, "ready": self.data.messenger.ready,
                           "request": self._last_messenger_id}
                          if self.data.settings.remote_messenger else None),
            "remote_closeall": self.data.settings.remote_closeall,
            "closeall": self.closeall_state if self.data.settings.remote_closeall else None,
            "remote_cover": self.data.settings.remote_cover,
            "cover": ({**self.cover_state, "emergency_at": self.emergency_at, "emergency_kind": self.emergency_kind}
                      if self.data.settings.remote_cover else None),
        }

    def send_status(self, force: bool = False, online: bool = True) -> bool:
        """PC 상태(켜짐·예약)를 apphelper-status 브랜치에 올린다. 바뀌었거나 60초가 지났을 때만."""
        from .core.remote import STATUS_BIN, STATUS_BRANCH, encrypt_json
        s = self.data.settings
        if not (s.remote_power or s.remote_macro or s.remote_login or s.remote_cover or s.remote_closeall or s.remote_messenger):
            return False
        publisher = self._publisher()
        if publisher is None:
            return False
        now = self.clock()
        version = (self.power.version, self._macro_rev)
        if not force and version == self._status_version and now - self._status_sent_at < self.HEARTBEAT_SECONDS:
            return False
        publisher.write_branch(STATUS_BRANCH, {},
                               {STATUS_BIN: encrypt_json(self.status_dict(online), publisher.key)})
        self._status_version, self._status_sent_at = version, now
        return True

    def go_offline(self, timeout: float = 6) -> None:
        """앱 종료·PC 종료 직전에 '꺼짐'으로 알린다 (최선 노력, timeout 초 안에)."""
        s = self.data.settings
        if not ((s.remote_power or s.remote_macro or s.remote_login or s.remote_cover or s.remote_closeall or s.remote_messenger) and s.github_ready):
            return
        t = threading.Thread(target=lambda: self._try(lambda: self.send_status(force=True, online=False)),
                             daemon=True)
        t.start()
        t.join(timeout)

    @staticmethod
    def _try(fn) -> None:
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            log.debug("실패: %s", e)

    def request_publish(self) -> None:
        """비동기 갱신 요청. 여러 요청이 겹치면 한 번으로 합친다."""
        if not self.data.settings.github_ready:
            return
        with self._request_lock:
            self._publish_pending.set()
            if self._worker_running:
                return
            self._worker_running = True
        threading.Thread(target=self._publish_worker, daemon=True, name="apphelper-publish").start()

    def _publish_worker(self) -> None:
        while True:
            with self._request_lock:
                if not self._publish_pending.is_set():
                    self._worker_running = False
                    return
                self._publish_pending.clear()
            wait = self._last_publish + self.MIN_PUBLISH_INTERVAL - time.monotonic()
            if wait > 0 and self._stop.wait(wait):
                with self._request_lock:
                    self._worker_running = False
                return
            self._last_publish = time.monotonic()
            try:
                self.publish_now()
            except Exception as e:  # noqa: BLE001 - 네트워크 오류로 앱이 멈추지 않게 한다
                log.debug("결과 갱신 실패: %s", e)
