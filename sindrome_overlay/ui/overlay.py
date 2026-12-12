from __future__ import annotations

import logging
import queue
import sys
import threading
import time
from collections import deque

from PySide6.QtCore import QEvent, QObject, QPoint, QProcess, Qt, QTimer, QUrl
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDesktopServices,
    QIcon,
    QKeySequence,
    QMouseEvent,
    QShortcut,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QAbstractScrollArea,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QSizeGrip,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from .. import __version__
from ..events import ProviderEvent
from ..filters import should_display
from ..i18n import tr
from ..models import ChatMessage
from ..providers import TwitchProvider, YouTubeProvider
from ..providers.base import BaseProvider
from ..provider_event_queue import ProviderEventQueue
from ..settings import Settings, SettingsStore
from ..sounds import NotificationSoundPlayer, bundled_assets_dir
from ..updates import (
    UpdateChecker,
    UpdateCheckResult,
    UpdateDownloader,
    UpdateDownloadResult,
    UpdateInfo,
)
from ..win32 import VK_F10, WindowsGlobalHotkey, WindowsOverlayController, native_message_values
from .settings_dialog import SettingsDialog
from .theme import build_stylesheet
from .twitch_assets import TwitchAssetCache


class DragHeader(QFrame):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._offset: QPoint | None = None

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.LeftButton:
            window = self.window()
            self._offset = event.globalPosition().toPoint() - window.pos()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._offset is not None and event.buttons() & Qt.LeftButton:
            self.window().move(event.globalPosition().toPoint() - self._offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        self._offset = None
        super().mouseReleaseEvent(event)


class OverlayShell(QMainWindow):
    """Window chrome and lifecycle shared by every overlay implementation.

    The shell owns the header, statuses, tray, hotkeys, click-through,
    providers, the update flow, the settings pipeline and the message
    bookkeeping (dedup, trimming, expiry, sounds). How messages are actually
    rendered is delegated to four hooks that subclasses must implement:
    ``_build_message_area``, ``_append_card``, ``_detach_message`` and
    ``_replace_feed``. Subclasses never tear down widgets built by the shell.
    """

    def __init__(
        self,
        settings: Settings,
        store: SettingsStore,
        logger: logging.Logger,
    ) -> None:
        super().__init__()
        self.settings = settings
        self.store = store
        self.log = logger
        self.notification_sounds = NotificationSoundPlayer(
            logger,
            fallback_beep=QApplication.beep,
        )
        self.twitch_assets = TwitchAssetCache(logger, self)
        self.events: queue.Queue[ProviderEvent] = ProviderEventQueue()
        self.providers: list[BaseProvider] = []
        self.messages: list[ChatMessage] = []
        self._created_monotonic: list[float] = []
        # Platform identifiers are independent: equal Twitch/YouTube IDs are distinct.
        self.seen_ids: set[tuple[str, str]] = set()
        self.seen_order: deque[tuple[str, str]] = deque(maxlen=5_000)
        self.status_labels: dict[str, QLabel] = {}
        self.youtube_connection_mode = (
            "official_configured" if settings.youtube_api_key else "compatibility"
        )
        self._shutting_down = False
        self._first_lock_notice = True
        self.global_hotkey = WindowsGlobalHotkey(
            self.toggle_click_through, logger, fallback_virtual_key=VK_F10
        )
        self.native_window = WindowsOverlayController(logger)
        self._fallback_shortcut: QShortcut | None = None
        self._hotkey_warning_shown = False
        self.update_results: queue.Queue[UpdateCheckResult | UpdateDownloadResult] = queue.Queue()
        self.update_checker: UpdateChecker | None = None
        self.update_downloader: UpdateDownloader | None = None
        self.update_progress: QProgressDialog | None = None
        self._update_check_started = False
        self._update_prompted = False

        flags = Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint
        if settings.always_on_top and sys.platform != "win32":
            flags |= Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setMinimumSize(300, 240)
        self.setWindowTitle("Sindrome Chat Overlay")
        assets = bundled_assets_dir()
        icon_path = assets / "icon.png"
        if not icon_path.exists():
            icon_path = assets / "icon.svg"
        icon = QIcon(str(icon_path))
        self.setWindowIcon(icon)

        # Set by the subclass as soon as its scroll area exists; the eventFilter
        # may fire during widget construction (synchronous layout events on
        # Windows), long before the legacy `self.scroll` alias is assigned.
        self._message_scroll: QAbstractScrollArea | None = None
        self._build_ui()
        self._build_tray(icon)
        self._retranslate_ui(reset_statuses=True)
        self._restore_geometry()
        self._apply_visual_settings()

        self.event_timer = QTimer(self)
        self.event_timer.setInterval(60)
        self.event_timer.timeout.connect(self._drain_events)
        self.event_timer.start()

        self.expiry_timer = QTimer(self)
        self.expiry_timer.setInterval(1_000)
        self.expiry_timer.timeout.connect(self._expire_messages)
        self.expiry_timer.start()

        self.native_state_timer = QTimer(self)
        self.native_state_timer.setInterval(2_500)
        self.native_state_timer.timeout.connect(self._recover_topmost)
        self.native_state_timer.start()

        self.update_result_timer = QTimer(self)
        self.update_result_timer.setInterval(250)
        self.update_result_timer.timeout.connect(self._drain_update_results)

        QTimer.singleShot(0, self._restore_native_state)
        if self.settings.check_for_updates:
            QTimer.singleShot(2_500, self._start_update_check)

        self._restart_providers()
        QTimer.singleShot(150, lambda: self.set_click_through(self.settings.click_through))

    # --- Message-rendering hooks (implemented by concrete overlays) --------

    def _build_message_area(self, layout: QVBoxLayout) -> None:
        raise NotImplementedError

    def _append_card(self, message: ChatMessage) -> None:
        raise NotImplementedError

    def _detach_message(self, index: int) -> None:
        raise NotImplementedError

    def _replace_feed(self, messages: list[ChatMessage]) -> None:
        raise NotImplementedError

    def _update_empty_state(self) -> None:
        raise NotImplementedError

    def _register_global_hotkey(self) -> None:
        if self._shutting_down:
            return
        previous_key = self.global_hotkey.active_virtual_key
        if sys.platform == "win32" and self.global_hotkey.register(int(self.winId())):
            if self._fallback_shortcut is not None:
                self._fallback_shortcut.setEnabled(False)
                self._fallback_shortcut.deleteLater()
                self._fallback_shortcut = None
            self._hotkey_warning_shown = False
            if self.global_hotkey.active_virtual_key != previous_key:
                self._retranslate_ui()
            return
        if previous_key is not None:
            self._retranslate_ui()
        if self._fallback_shortcut is None:
            shortcut = QShortcut(QKeySequence("Ctrl+Shift+O"), self)
            shortcut.setContext(Qt.ApplicationShortcut)
            shortcut.activated.connect(self.toggle_click_through)
            self._fallback_shortcut = shortcut
        if (
            sys.platform == "win32"
            and self.tray is not None
            and not self._hotkey_warning_shown
        ):
            self.tray.showMessage(
                self._text("hotkey_unavailable_title"),
                self._text("hotkey_unavailable_message"),
                QSystemTrayIcon.Warning,
                6_000,
            )
            self._hotkey_warning_shown = True

    def _restore_native_state(self) -> None:
        if self._shutting_down:
            return
        self._register_global_hotkey()
        self._apply_native_window_state()

    def _apply_native_window_state(self) -> None:
        if sys.platform != "win32" or self._shutting_down:
            return
        self.native_window.apply(
            int(self.winId()),
            always_on_top=self.settings.always_on_top,
            click_through=self.settings.click_through,
        )

    def _recover_topmost(self) -> None:
        if (
            sys.platform == "win32"
            and self.settings.always_on_top
            and self.isVisible()
            and not self.isMinimized()
            and not self._shutting_down
        ):
            self._apply_native_window_state()

    def _start_update_check(self) -> None:
        if (
            self._shutting_down
            or not self.settings.check_for_updates
            or self._update_check_started
        ):
            return
        self._update_check_started = True
        self.update_results = queue.Queue()
        self.update_checker = UpdateChecker(self.update_results, __version__)
        self.update_checker.start()
        self.update_result_timer.start()

    def _drain_update_results(self) -> None:
        while True:
            try:
                result = self.update_results.get_nowait()
            except queue.Empty:
                break
            if isinstance(result, UpdateCheckResult):
                if result.status == "update" and result.update is not None:
                    self._show_update_prompt(result.update)
                elif result.status == "error":
                    self.log.debug("Automatic update check failed: %s", result.error)
            else:
                self._handle_update_download_result(result)

        checker = self.update_checker
        if checker is None or not checker.is_alive():
            self.update_checker = None
        downloader = self.update_downloader
        if downloader is None or not downloader.is_alive():
            self.update_downloader = None
        if self.update_checker is None and self.update_downloader is None:
            self.update_result_timer.stop()

    def _show_update_prompt(self, update: UpdateInfo) -> None:
        if self._shutting_down or self._update_prompted:
            return
        self._update_prompted = True
        prompt = QMessageBox(self)
        prompt.setIcon(QMessageBox.Information)
        prompt.setWindowTitle(self._text("update_available_title"))
        prompt.setText(
            self._text(
                "update_available_message",
                version=update.version,
                current=__version__,
            )
        )
        prompt.setInformativeText(self._text("update_available_details"))
        download_button = prompt.addButton(
            self._text("download_update"),
            QMessageBox.AcceptRole,
        )
        prompt.addButton(self._text("later"), QMessageBox.RejectRole)
        prompt.setDefaultButton(download_button)
        prompt.exec()
        if prompt.clickedButton() is download_button:
            self._start_update_download(update)

    def _start_update_download(self, update: UpdateInfo) -> None:
        if self._shutting_down or self.update_downloader is not None:
            return
        progress = QProgressDialog(
            self._text("update_downloading"),
            self._text("cancel"),
            0,
            100,
            self,
        )
        progress.setWindowTitle(self._text("update_downloading_title"))
        progress.setWindowModality(Qt.WindowModal)
        progress.setAutoClose(False)
        progress.setAutoReset(False)
        progress.setMinimumDuration(0)
        progress.setValue(0)
        progress.canceled.connect(self._cancel_update_download)
        self.update_progress = progress
        self.update_downloader = UpdateDownloader(self.update_results, update)
        self.update_downloader.start()
        self.update_result_timer.start()
        progress.show()

    def _cancel_update_download(self) -> None:
        downloader = self.update_downloader
        if downloader is not None:
            downloader.stop()

    def _handle_update_download_result(self, result: UpdateDownloadResult) -> None:
        if self._shutting_down:
            return
        if result.status == "progress":
            progress = self.update_progress
            if progress is not None:
                progress.setValue(result.progress)
                if result.progress >= 90:
                    progress.setLabelText(self._text("update_verifying"))
            return

        self._close_update_progress()
        if result.status == "ready" and result.installer_path is not None:
            self._show_install_prompt(result)
        elif result.status == "error":
            self.log.warning(
                "Automatic update was blocked (%s, %s).",
                result.error_code,
                result.error,
            )
            self._show_update_failure(result)

    def _close_update_progress(self) -> None:
        progress = self.update_progress
        self.update_progress = None
        if progress is None:
            return
        try:
            progress.canceled.disconnect(self._cancel_update_download)
        except (RuntimeError, TypeError):
            pass
        progress.close()
        progress.deleteLater()

    def _show_install_prompt(self, result: UpdateDownloadResult) -> None:
        installer_path = result.installer_path
        # The worker thread hash-verified these exact bytes right before
        # publishing the result; re-hashing here would freeze the UI reading
        # up to 250 MB from disk.
        if installer_path is None or not result.verified:
            self._show_update_failure(
                UpdateDownloadResult(
                    status="error",
                    update=result.update,
                    error_code="installer_changed",
                )
            )
            return

        prompt = QMessageBox(self)
        prompt.setIcon(QMessageBox.Information)
        prompt.setWindowTitle(self._text("update_ready_title"))
        prompt.setText(self._text("update_ready_message", version=result.update.version))
        prompt.setInformativeText(self._text("update_ready_details"))
        install_button = prompt.addButton(self._text("install_update"), QMessageBox.AcceptRole)
        prompt.addButton(self._text("later"), QMessageBox.RejectRole)
        prompt.setDefaultButton(install_button)
        prompt.exec()
        if prompt.clickedButton() is not install_button:
            return
        # Cheap change detection before launch: the download was
        # hash-verified in the worker, so a size/mtime mismatch means the
        # file was touched after the verified snapshot and must not launch.
        if not self._installer_unchanged_since_download(installer_path, result):
            self._show_update_failure(
                UpdateDownloadResult(
                    status="error",
                    update=result.update,
                    error_code="installer_changed",
                )
            )
            return

        launched = QProcess.startDetached(
            str(installer_path),
            [],
            str(installer_path.parent),
        )
        started = launched[0] if isinstance(launched, tuple) else bool(launched)
        if not started:
            QMessageBox.warning(
                self,
                self._text("update_launch_failed_title"),
                self._text("update_launch_failed_message"),
            )
            return
        QTimer.singleShot(0, self.close)

    @staticmethod
    def _installer_unchanged_since_download(installer_path, result: UpdateDownloadResult) -> bool:
        try:
            stat = installer_path.stat()
        except OSError:
            return False
        return (
            stat.st_size == result.file_size
            and stat.st_mtime_ns == result.file_mtime_ns
        )

    def _show_update_failure(self, result: UpdateDownloadResult) -> None:
        error_keys = {
            "network": "update_download_failed",
            "storage": "update_storage_failed",
            "checksum_manifest": "update_integrity_failed",
            "checksum_mismatch": "update_integrity_failed",
            "download_size": "update_integrity_failed",
            "untrusted_download": "update_integrity_failed",
            "installer_changed": "update_changed_failed",
        }
        prompt = QMessageBox(self)
        prompt.setIcon(QMessageBox.Warning)
        prompt.setWindowTitle(self._text("update_failed_title"))
        prompt.setText(self._text(error_keys.get(result.error_code, "update_unknown_failed")))
        open_button = prompt.addButton(self._text("open_update_page"), QMessageBox.ActionRole)
        prompt.addButton(QMessageBox.Close)
        prompt.exec()
        if prompt.clickedButton() is open_button:
            self._open_release_page(result.update)

    def _open_release_page(self, update: UpdateInfo) -> None:
        if not QDesktopServices.openUrl(QUrl(update.release_url)):
            QMessageBox.warning(
                self,
                self._text("update_open_failed_title"),
                self._text("update_open_failed_message"),
            )

    def _stop_update_checker(self) -> None:
        self.update_result_timer.stop()
        self._update_check_started = False
        checker = self.update_checker
        self.update_checker = None
        if checker is not None:
            checker.stop()
            if checker.is_alive():
                checker.join(timeout=0.5)
        downloader = self.update_downloader
        self.update_downloader = None
        if downloader is not None:
            downloader.stop()
            if downloader.is_alive():
                downloader.join(timeout=0.5)
        self._close_update_progress()

    def nativeEvent(self, event_type, message):
        if sys.platform == "win32":
            try:
                message_id, wparam = native_message_values(message)
                if self.global_hotkey.dispatch(message_id, wparam):
                    return True, 0
            except (TypeError, ValueError, OSError):
                pass
        return super().nativeEvent(event_type, message)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        QTimer.singleShot(0, self._restore_native_state)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and not self.isMinimized():
            QTimer.singleShot(0, self._restore_native_state)

    def _build_ui(self) -> None:
        root = QFrame()
        root.setObjectName("OverlayRoot")
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.header = DragHeader()
        self.header.setObjectName("Header")
        self.header.setCursor(Qt.SizeAllCursor)
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(10, 7, 7, 7)
        header_layout.setSpacing(6)

        title_area = QVBoxLayout()
        title_area.setSpacing(1)
        title_row = QHBoxLayout()
        title_row.setSpacing(6)
        self.title_label = QLabel("Sindrome Chat Overlay")
        self.title_label.setObjectName("AppTitle")
        title_row.addWidget(self.title_label)
        self.drag_indicator = QLabel("⋮⋮")
        self.drag_indicator.setObjectName("DragHandle")
        self.drag_indicator.setAlignment(Qt.AlignCenter)
        self.drag_indicator.setCursor(Qt.SizeAllCursor)
        title_row.addWidget(self.drag_indicator)
        title_row.addStretch(1)
        title_area.addLayout(title_row)

        statuses = QHBoxLayout()
        statuses.setSpacing(9)
        for platform, label in (("twitch", "Twitch"), ("youtube", "YouTube")):
            status = QLabel(f"● {label}")
            status.setObjectName("StatusLabel")
            self.status_labels[platform] = status
            statuses.addWidget(status)
        statuses.addStretch(1)
        title_area.addLayout(statuses)
        header_layout.addLayout(title_area, 1)

        self.clear_button = self._header_button("⌫", "")
        self.clear_button.clicked.connect(self.clear_messages)
        header_layout.addWidget(self.clear_button)

        self.settings_button = self._header_button("⚙", "")
        self.settings_button.clicked.connect(self.open_settings)
        header_layout.addWidget(self.settings_button)

        self.lock_button = self._header_button("🔓", "")
        self.lock_button.clicked.connect(self.toggle_click_through)
        header_layout.addWidget(self.lock_button)

        self.close_button = QPushButton("×")
        self.close_button.setObjectName("CloseButton")
        self.close_button.setCursor(Qt.ArrowCursor)
        self.close_button.clicked.connect(self.close)
        header_layout.addWidget(self.close_button)
        layout.addWidget(self.header)

        # The concrete overlay inserts its message feed here (stretched).
        self._build_message_area(layout)

        grip_row = QHBoxLayout()
        grip_row.setContentsMargins(0, 0, 3, 3)
        grip_row.addStretch(1)
        self.size_grip = QSizeGrip(root)
        grip_row.addWidget(self.size_grip)
        layout.addLayout(grip_row)

    @staticmethod
    def _header_button(text: str, tooltip: str) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName("HeaderButton")
        button.setToolTip(tooltip)
        button.setCursor(Qt.ArrowCursor)
        return button

    def _build_tray(self, icon: QIcon) -> None:
        self.tray: QSystemTrayIcon | None = None
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip("Sindrome Chat Overlay")
        menu = QMenu()

        self.show_action = QAction(self)
        self.show_action.triggered.connect(self.toggle_visibility)
        menu.addAction(self.show_action)

        self.tray_lock_action = QAction(self)
        self.tray_lock_action.triggered.connect(self.toggle_click_through)
        menu.addAction(self.tray_lock_action)

        self.settings_action = QAction(self)
        self.settings_action.triggered.connect(self._settings_from_tray)
        menu.addAction(self.settings_action)
        menu.addSeparator()

        self.quit_action = QAction(self)
        self.quit_action.triggered.connect(self.close)
        menu.addAction(self.quit_action)

        tray.setContextMenu(menu)
        tray.activated.connect(
            lambda reason: (
                self.toggle_visibility() if reason == QSystemTrayIcon.DoubleClick else None
            )
        )
        tray.show()
        self.tray = tray

    def _text(self, key: str, **values) -> str:
        if key in {"empty_state", "lock_clicks", "unlock_clicks", "locked_message"}:
            values["shortcut"] = (
                "Ctrl + Shift + F10"
                if self.global_hotkey.active_virtual_key == VK_F10
                else "Ctrl + Shift + O"
            )
        return tr(self.settings.language, key, **values)

    def _retranslate_ui(self, *, reset_statuses: bool = False) -> None:
        self.clear_button.setToolTip(self._text("clear_messages"))
        self.settings_button.setToolTip(self._text("open_settings"))
        self.close_button.setToolTip(self._text("close"))
        self.header.setToolTip(self._text("drag_overlay_hint"))
        self.drag_indicator.setToolTip(self._text("drag_overlay_hint"))
        self.empty_state.setText(self._text("empty_state"))
        lock_key = "unlock_clicks" if self.settings.click_through else "lock_clicks"
        self.lock_button.setToolTip(self._text(lock_key))

        if reset_statuses:
            for platform in ("twitch", "youtube"):
                self._set_status(platform, "connecting", self._text("initializing"))

        if self.tray is not None:
            self.tray.setToolTip("Sindrome Chat Overlay")
            self.show_action.setText(self._text("show_hide"))
            self.settings_action.setText(self._text("settings"))
            self.quit_action.setText(self._text("quit"))
            self.tray_lock_action.setText(
                self._text("unlock_clicks")
                if self.settings.click_through
                else self._text("lock_clicks")
            )

    def _restore_geometry(self) -> None:
        self.resize(self.settings.window_width, self.settings.window_height)
        self.move(self.settings.window_x, self.settings.window_y)
        visible = any(
            screen.availableGeometry()
            .adjusted(-80, -80, 80, 80)
            .contains(self.frameGeometry().center())
            for screen in QApplication.screens()
        )
        if not visible:
            screen = QApplication.primaryScreen()
            if screen:
                area = screen.availableGeometry()
                self.move(area.left() + 30, area.top() + 60)

    def _remember_geometry(self) -> None:
        if self.isMaximized() or self.isMinimized():
            return
        self.settings.window_x = self.x()
        self.settings.window_y = self.y()
        self.settings.window_width = self.width()
        self.settings.window_height = self.height()

    def _restart_providers(self) -> None:
        self._stop_providers()
        # Old workers keep their old queue, so late shutdown events cannot overwrite new status.
        self.events = ProviderEventQueue()

        if self.settings.twitch_enabled:
            provider: TwitchProvider | YouTubeProvider = TwitchProvider(
                self.events,
                self.settings.twitch_channel,
                self.settings.language,
                third_party_emotes=self.settings.third_party_emotes,
            )
            self.providers.append(provider)
            provider.start()
        else:
            self._set_status("twitch", "disabled", self._text("disabled"))

        if self.settings.youtube_enabled:
            self.youtube_connection_mode = (
                "official_configured"
                if self.settings.youtube_api_key
                else "compatibility"
            )
            provider = YouTubeProvider(
                self.events,
                self.settings.youtube_input,
                self.settings.youtube_api_key,
                self.settings.language,
            )
            self.providers.append(provider)
            provider.start()
        else:
            self.youtube_connection_mode = "disabled"
            self._set_status("youtube", "disabled", self._text("disabled"))

    def _stop_providers(self) -> None:
        old_providers = list(self.providers)
        self.providers.clear()
        for provider in old_providers:
            provider.stop()
        # A control-only backlog can block producers waiting for space.
        # Release them before abandoning this queue during restart/shutdown.
        if isinstance(self.events, ProviderEventQueue):
            self.events.close()
        if old_providers:
            # join() can block for seconds on a provider stuck in a network
            # read; reap them on a daemon thread instead of freezing the UI.
            # Old workers keep their old queue, so any late events they emit
            # go to a queue nobody reads and cannot corrupt the new state.
            threading.Thread(
                target=self._reap_providers,
                args=(old_providers,),
                name="sindrome-provider-reaper",
                daemon=True,
            ).start()

    @staticmethod
    def _reap_providers(providers: list[BaseProvider]) -> None:
        for provider in providers:
            provider.join(timeout=5.0)
            if provider.is_alive():
                logging.getLogger("sindrome_overlay.overlay").warning(
                    "%s provider did not stop within five seconds.", provider.platform
                )

    def _drain_events(self) -> None:
        for _ in range(100):
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if event.kind == "message" and event.message is not None:
                self.add_message(event.message)
            elif event.kind == "status":
                if event.platform == "youtube" and event.mode:
                    self.youtube_connection_mode = event.mode
                self._set_status(event.platform, event.state, event.text)
            elif event.kind == "delete" and event.message_id:
                self._remove_message_id(event.message_id, event.platform)
            elif event.kind == "delete_author" and event.author_id:
                self._remove_author_id(event.author_id, event.platform)
            elif event.kind == "clear":
                self.clear_messages(event.platform)

    def add_message(self, message: ChatMessage) -> None:
        if not should_display(message, self.settings):
            return
        if message.message_id:
            identity = (message.platform, message.message_id)
            if identity in self.seen_ids:
                return
            if len(self.seen_order) == self.seen_order.maxlen:
                oldest = self.seen_order.popleft()
                self.seen_ids.discard(oldest)
            self.seen_order.append(identity)
            self.seen_ids.add(identity)
        self.messages.append(message)
        self._created_monotonic.append(time.monotonic())
        self._append_card(message)
        self._trim_messages()
        self._play_message_sound(message.platform, message)

    def remove_at(self, index: int) -> None:
        """Drop one message: view-side detach first, then shell bookkeeping."""
        if index < 0 or index >= len(self.messages):
            return
        self._detach_message(index)
        self.messages.pop(index)
        self._created_monotonic.pop(index)
        self._update_empty_state()

    def _trim_messages(self) -> None:
        while len(self.messages) > self.settings.max_messages:
            self.remove_at(0)

    def _expire_messages(self) -> None:
        lifetime = self.settings.message_lifetime_seconds
        if lifetime <= 0:
            return
        now = time.monotonic()
        while self._created_monotonic and now - self._created_monotonic[0] >= lifetime:
            self.remove_at(0)

    def _remove_message_id(self, message_id: str, platform: str = "") -> None:
        # Remote moderation must not erase an unrelated platform's matching ID.
        for index, message in enumerate(self.messages):
            if message.message_id == message_id and (
                not platform or message.platform == platform
            ):
                self.remove_at(index)
                return

    def _remove_author_id(self, author_id: str, platform: str = "") -> None:
        # Ban/timeout: limit remote actions to the account's own platform.
        for index in range(len(self.messages) - 1, -1, -1):
            message = self.messages[index]
            if message.author_id == author_id and (
                not platform or message.platform == platform
            ):
                self.remove_at(index)

    def clear_messages(self, platform: str = "") -> None:
        self._clear_feed(platform)
        if not platform:
            self.messages.clear()
            self._created_monotonic.clear()
            self._update_empty_state()
            return
        for index in range(len(self.messages) - 1, -1, -1):
            if self.messages[index].platform == platform:
                self.remove_at(index)

    def _clear_feed(self, platform: str) -> None:
        raise NotImplementedError

    def _rebuild_cards(self) -> None:
        filtered = [
            message
            for message in self.messages[-self.settings.max_messages :]
            if should_display(message, self.settings)
        ]
        # Both current feeds re-stamp creation times when the feed is rebuilt,
        # so resetting the shell clock keeps expiry behaviour unchanged.
        now = time.monotonic()
        self.messages[:] = filtered
        self._created_monotonic[:] = [now] * len(filtered)
        self._replace_feed(filtered)
        self._update_empty_state()

    def _play_message_sound(self, platform: str, message: ChatMessage | None = None) -> None:
        # High-value events must always be audible and get their own presets so
        # they stand out from the regular per-platform chat sound.
        kind = message.kind if message is not None else "message"
        if kind in {"paid", "bits"}:
            self.notification_sounds.play(
                "bell",
                enabled=self.settings.sound_enabled,
                volume=self.settings.sound_volume,
                twitch_sound="bell",
                youtube_sound="bell",
                min_interval_ms=0,
                bypass_limit=True,
            )
            return
        if kind == "membership":
            self.notification_sounds.play(
                "chime",
                enabled=self.settings.sound_enabled,
                volume=self.settings.sound_volume,
                twitch_sound="chime",
                youtube_sound="chime",
                min_interval_ms=0,
                bypass_limit=True,
            )
            return
        self.notification_sounds.play(
            platform,
            enabled=self.settings.sound_enabled,
            volume=self.settings.sound_volume,
            twitch_sound=self.settings.twitch_sound,
            youtube_sound=self.settings.youtube_sound,
            min_interval_ms=self.settings.sound_min_interval_ms,
        )

    def _set_status(self, platform: str, state: str, text: str) -> None:
        label = self.status_labels.get(platform)
        if label is None:
            return
        names = {"twitch": "Twitch", "youtube": "YouTube"}
        colours = {
            "connected": "#4BE09A",
            "connecting": "#F5C451",
            "waiting": "#F5C451",
            "error": "#FF6477",
            "stopped": "#7D899E",
            "disabled": "#7D899E",
        }
        colour = colours.get(state, "#AAB5CB")
        label.setText(f"● {names.get(platform, platform)}: {text}")
        label.setStyleSheet(f"color: {colour}; font-size: 11px;")

    def open_settings(self) -> None:
        if self.settings.click_through:
            self.set_click_through(False)
        self._before_settings_dialog()
        dialog_cls = self._settings_dialog_class()
        dialog = dialog_cls(
            self.settings,
            self,
            youtube_connection_mode=self.youtube_connection_mode,
            **self._settings_dialog_extras(),
        )
        self._connect_settings_dialog(dialog)
        dialog.setStyleSheet(build_stylesheet(self.settings))
        if dialog.exec() != SettingsDialog.Accepted:
            return
        self._remember_geometry()
        updated = dialog.settings()
        self._apply_settings(updated)

    # --- Settings-flow hooks (overridden by the concrete overlay) ----------

    def _settings_dialog_class(self) -> type[SettingsDialog]:
        """Dialog class instantiated by open_settings; subclasses may swap it."""
        return SettingsDialog

    def _before_settings_dialog(self) -> None:
        return

    def _settings_dialog_extras(self) -> dict:
        return {}

    def _connect_settings_dialog(self, dialog: SettingsDialog) -> None:
        return

    def _apply_settings(self, updated: Settings) -> None:
        """Single accepted-settings pipeline shared by both overlays."""
        # _remember_geometry stored the current window geometry on
        # self.settings right before this call; both overlays want the dialog
        # result combined with that geometry.
        updated.window_x = self.settings.window_x
        updated.window_y = self.settings.window_y
        updated.window_width = self.settings.window_width
        updated.window_height = self.settings.window_height
        self.settings = updated
        try:
            self.store.save(self._settings_for_save())
        except (OSError, ValueError) as exc:
            self.log.warning("Unable to save settings: %s", exc)
        self.notification_sounds.reset_limit()
        if not self.settings.check_for_updates:
            self._stop_update_checker()
        else:
            self._start_update_check()
        self._apply_window_flags()
        self._apply_visual_settings()
        self._retranslate_ui(reset_statuses=True)
        self._rebuild_cards()
        self._restart_providers()
        self.set_click_through(self.settings.click_through)
        self._settings_applied()

    def _settings_for_save(self) -> Settings:
        return self.settings

    def _settings_applied(self) -> None:
        return

    def _settings_from_tray(self) -> None:
        if not self.isVisible():
            self.show()
        self.set_click_through(False)
        self.raise_()
        self.activateWindow()
        self.open_settings()

    def _apply_visual_settings(self) -> None:
        self.setStyleSheet(build_stylesheet(self.settings))

    def _apply_window_flags(self) -> None:
        if sys.platform == "win32":
            self._apply_native_window_state()
            return
        was_visible = self.isVisible()
        flags = self.windowFlags()
        if self.settings.always_on_top:
            flags |= Qt.WindowStaysOnTopHint
        else:
            flags &= ~Qt.WindowStaysOnTopHint
        self.setWindowFlags(flags)
        if was_visible:
            self.show()

    def toggle_click_through(self) -> None:
        self.set_click_through(not self.settings.click_through)

    def set_click_through(self, enabled: bool) -> None:
        self.settings.click_through = bool(enabled)
        self.header.setVisible(not enabled)
        self.size_grip.setVisible(not enabled)
        self.lock_button.setText("🔒" if enabled else "🔓")
        self.lock_button.setToolTip(
            self._text("unlock_clicks") if enabled else self._text("lock_clicks")
        )
        if hasattr(self, "tray_lock_action"):
            self.tray_lock_action.setText(
                self._text("unlock_clicks") if enabled else self._text("lock_clicks")
            )
        self._set_native_click_through(enabled)
        try:
            self._remember_geometry()
            self.store.save(self._settings_for_save())
        except OSError as exc:
            self.log.warning("Unable to save lock state: %s", exc)
        if enabled and self.tray and self._first_lock_notice:
            self.tray.showMessage(
                self._text("locked_title"),
                self._text("locked_message"),
                QSystemTrayIcon.Information,
                4_000,
            )
            self._first_lock_notice = False

    def _set_native_click_through(self, enabled: bool) -> None:
        if sys.platform != "win32":
            was_visible = self.isVisible()
            self.setWindowFlag(Qt.WindowTransparentForInput, enabled)
            if was_visible:
                self.show()
            return
        self._apply_native_window_state()

    def toggle_visibility(self) -> None:
        if self.isMinimized():
            self.showNormal()
            self._restore_native_state()
            if not self.settings.click_through:
                self.raise_()
                self.activateWindow()
        elif self.isVisible():
            self.hide()
        else:
            self.show()
            self._restore_native_state()
            if not self.settings.click_through:
                self.raise_()
                self.activateWindow()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        scroll_area = self._message_scroll
        if (
            scroll_area is not None
            and watched is scroll_area.viewport()
            and event.type() == QEvent.MouseButtonDblClick
        ):
            self.toggle_click_through()
            return True
        return super().eventFilter(watched, event)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._shutting_down:
            event.accept()
            return
        self._shutting_down = True
        self.event_timer.stop()
        self.expiry_timer.stop()
        self.native_state_timer.stop()
        self._stop_update_checker()
        self.global_hotkey.unregister()
        if self._fallback_shortcut is not None:
            self._fallback_shortcut.setEnabled(False)
        self._remember_geometry()
        try:
            self.store.save(self._settings_for_save())
        except OSError as exc:
            self.log.warning("Unable to save settings on close: %s", exc)
        self._stop_providers()
        self.events = ProviderEventQueue()
        if self.tray:
            self.tray.hide()
        event.accept()
        app = QApplication.instance()
        if app:
            QTimer.singleShot(0, app.quit)
