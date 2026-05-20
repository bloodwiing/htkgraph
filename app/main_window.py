from __future__ import annotations

import shutil
import time as _time
import traceback
from pathlib import Path
from typing import Any, Callable, Optional

from PySide6 import QtCore as QC
from PySide6 import QtGui as QG
from PySide6 import QtWidgets as QW
from PySide6.QtCore import (
    Qt,
    QPointF,
    QSettings,
    QSize,
    QTimer,
    QUrl,
)

from . import theme as _T
from .core import run_history
from .core.history import History, FuncCommand
from .core.model import (
    Project,
    Node,
    Comment,
    CommandSet,
    is_ran,
    is_active,
    is_build_active,
    is_test_active,
    parse_accuracy,
    BuildState,
    Interpreter,
    NodeKind,
    TestState,
)
from .core import project_lock
from .core.project_archive import rollback_apply, apply_import
from .core.run_history import _trim as _trim_run_history
from .core.runner import CommandRunner
from .core.scheduler import RunPlan, get_ready_nodes, collect_unran_ancestors
from .core.win_taskbar import WinTaskbar, TBPF_NORMAL, TBPF_ERROR
from .core.shell_launcher import (
    launch_cmd_with_env,
    launch_node_shell,
    launch_wsl_with_env,
)
from .dialogs.bulk_rename_dialog import BulkRenameDialog
from .dialogs.cleanup_dialog import CleanupDialog
from .dialogs.command_sets_dialog import CommandSetsDialog
from .dialogs.convert_to_build_dialog import ConvertToBuildDialog
from .dialogs.file_ids_dialog import FileIDsDialog
from .dialogs.find_node_dialog import FindNodeDialog
from .dialogs.global_resources_dialog import GlobalResourcesDialog
from .dialogs.group_picker_dialog import GroupPickerDialog
from .dialogs.groups_dialog import GroupsDialog
from .dialogs.import_export_dialogs import (
    run_export,
    run_import_new,
    run_import_into_current,
)
from .dialogs.new_node_dialog import NewNodeDialog
from .dialogs.project_settings_dialog import (
    ProjectSettingsDialog,
    count_broken_path_appends,
)
from .dialogs.quick_picker_dialog import QuickPickerDialog
from .dialogs.quick_set_picker_dialog import QuickSetPickerDialog
from .dialogs.time_machine_dialog import TimeMachineDialog
from .dialogs.welcome_dialog import WelcomeDialog
from .widgets.graph_canvas import (
    GraphCanvas,
    MiniMap,
    NodeItem,
    EdgeItem,
    CommentItem,
)
from .widgets.icons import app_icon
from .widgets.inspector import InspectorPanel
from .widgets.state_events import StateEventsView


_ICON_DIR: Path = Path(__file__).resolve().parent / "resources"

# ---- module-level constants ---------------------------------------------

# tab-indicator dots
_INDICATOR_WHITE: str = "#ffffff"  # white = unread / activity
_INDICATOR_ERROR: str = "#ff5e66"  # red = error event since last view
_RUNNING_TEST_COLOR: str = "#c89030"  # amber-orange "test is running"

# build / test state -> dot colour for per-node tab indicators
_BUILD_STATE_PALETTE: dict[str, str] = {
    BuildState.NEW:      _T.STATUS_NEW,
    BuildState.QUEUED:   _T.STATUS_QUEUED,
    BuildState.RUNNING:  _T.STATUS_RUNNING,
    BuildState.OK:       _T.STATUS_OK,
    BuildState.OK_STALE: _T.STATUS_OK_STALE,
    BuildState.FAILED:   _T.STATUS_FAILED,
    BuildState.MANUAL:   _T.STATUS_MANUAL,
}
_TEST_STATE_PALETTE: dict[str, str] = {
    TestState.QUEUED:  _T.STATUS_TEST_QUEUED,
    TestState.RUNNING: _RUNNING_TEST_COLOR,
    TestState.OK:      _T.STATUS_OK,
    TestState.FAILED:  _T.STATUS_TEST_FAILED,
}

# Node-state tab's unread indicator
_STATE_EVENTS_PALETTE: dict[str, str] = {
    "error": _INDICATOR_ERROR,
    "activity": _INDICATOR_WHITE,
    "idle": _T.FG_MUTED,
}


def _icon(name: str) -> QG.QIcon:
    return app_icon(name)


def _icon_size() -> QSize:
    # bigger than Qt's default so SVGs render crisply on hi-DPI
    return QSize(20, 20)


def _attach_tooltip(action: QG.QAction) -> None:
    # text usually ends in "…" to mark a dialog - strip for the tooltip
    label = action.text().replace("&", "").rstrip("…").strip()
    sc = action.shortcut().toString()

    if sc:
        action.setToolTip(f"{label}  ({sc})")

    else:
        action.setToolTip(label)


def _icon_confirm(
    parent: QW.QWidget | None,
    title: str,
    text: str,
    icon_name: str,
    *,
    confirm_label: str = "Yes",
    cancel_label: str = "Cancel",
    informative: str = "",
    destructive: bool = False,
) -> bool:
    """Yes/No popup with a meaningful left-side icon instead of Qt's generic '?'."""
    box = QW.QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(text)

    if informative:
        box.setInformativeText(informative)

    icon = _icon(icon_name)
    pix = icon.pixmap(48, 48)

    if not pix.isNull():
        box.setIconPixmap(pix)

    # else taskbar / Alt-Tab inherits the parent icon
    if not icon.isNull():
        box.setWindowIcon(icon)

    role = (
        QW.QMessageBox.DestructiveRole
        if destructive
        else QW.QMessageBox.AcceptRole
    )

    yes = box.addButton(confirm_label, role)
    cancel_btn = box.addButton(cancel_label, QW.QMessageBox.RejectRole)
    _T.style_cancel_button(cancel_btn)
    box.setDefaultButton(yes)
    box.exec()

    return box.clickedButton() is yes


class MainWindow(QW.QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("HTK Graph")
        # set once - child dialogs / message boxes inherit via parent
        self.setWindowIcon(_icon("dependencies"))
        self.resize(1500, 900)
        self.setStyleSheet(_T.app_qss())

        self.settings: QSettings = QSettings()
        self.project: Optional[Project] = None
        self._runners: dict[str, CommandRunner] = {}
        self._history: Optional[History] = None
        # post-run diff against this credits the run's "generated" files
        self._pre_run_snapshots: dict[str, set[str]] = {}
        # node_id -> "command" | "test"
        self._runner_kinds: dict[str, str] = {}
        # cap from project.parallel_test_limit
        self._test_queue: list[str] = []
        self._tests_running: set[str] = set()
        # callables that resume _run_node when a build slot opens
        self._build_queue: list[str] = []
        # lock_name -> node_ids holding it (build or test). Gated runs
        # sit in _lock_pending_* until the holder releases.
        self._held_locks: dict[str, set[str]] = {}
        self._lock_pending_builds: list[str] = []
        self._lock_pending_tests: list[str] = []
        # plans coexist; each node id is in at most one at a time
        self._run_plans: list[RunPlan] = []
        self._node_clipboard: list[dict[str, Any]] = []
        # counts node-phases completed since the last idle moment - drives the
        # taskbar progress bar so single runs and post-hoc queue additions show up too
        self._progress_completed_in_session: int = 0

        # populated by _build_workspace / _build_central; None before that
        self.canvas: Optional[GraphCanvas] = None
        self.inspector: Optional[InspectorPanel] = None
        self.output: Optional[QW.QPlainTextEdit] = None
        self.minimap: Optional[MiniMap] = None
        self._state_events: Optional[StateEventsView] = None
        self._output_wrap: Optional[QW.QWidget] = None
        self._output_tabs: Optional[QW.QTabWidget] = None
        self._canvas_wrap: Optional[QW.QWidget] = None
        self._close_overlay: Optional[QW.QLabel] = None
        self._node_log_views: dict[str, QW.QPlainTextEdit] = {}
        self._node_output_font: QG.QFont = QG.QFont()
        self._output_buffer: list[str] = []
        self._node_output_buffers: dict[str, list[str]] = {}
        # flushed to .htkgraph_log.txt on run-finished
        self._node_output_full: dict[str, list[str]] = {}
        self._global_has_unread: bool = False
        self._prev_output_tab_idx: Optional[int] = None
        self._quit_overlay_done: bool = False
        self._indicator_icon_cache: dict[str, QG.QIcon] = {}

        self._build_menu()
        self._build_central()

        sb = QW.QStatusBar()
        # strip Qt's white separators (read as bright stripes on dark);
        # size grip off cleans the bottom-right resize artefact
        sb.setStyleSheet(
            f"QStatusBar {{ border-top: 1px solid {_T.BORDER_SOFT}; }}"
            f"QStatusBar::item {{ border: 0; }}"
        )
        sb.setSizeGripEnabled(False)

        # persistent so transient showMessage() doesn't clear it
        self._last_action_label = QW.QLabel("")
        self._last_action_label.setStyleSheet(
            f"color: {_T.FG_SECONDARY}; padding: 0 8px;"
        )
        sb.addWidget(self._last_action_label, 1)

        self._status_summary_label = QW.QLabel("")
        self._status_summary_label.setTextFormat(Qt.RichText)
        self._status_summary_label.setStyleSheet(
            f"color: {_T.FG_SECONDARY}; padding: 0 10px;"
        )
        sb.addPermanentWidget(self._status_summary_label)

        self.setStatusBar(sb)

        # picks up live elapsed timers without every mutation refreshing
        self._status_refresh_timer = QTimer(self)
        self._status_refresh_timer.timeout.connect(self._refresh_status_summary)
        self._status_refresh_timer.start(1000)
        self._refresh_status_summary()

        self._tray_icon: Optional[QW.QSystemTrayIcon] = None
        self._init_tray_icon()

        self._win_taskbar = WinTaskbar()

        # deferred so the main window paints underneath the splash first
        self._show_welcome()
        QTimer.singleShot(0, self._maybe_show_splash_on_launch)

    # ---- menu / toolbar ----

    def _build_menu(self) -> None:
        mb = self.menuBar()
        m_file = mb.addMenu("&File")

        a_new_proj = QG.QAction(_icon("new_project"), "&New project…", self)
        a_new_proj.setShortcut(QG.QKeySequence.New)
        a_new_proj.triggered.connect(self._on_new_project)
        m_file.addAction(a_new_proj)

        a_open_proj = QG.QAction(_icon("open_project"), "&Open project…", self)
        a_open_proj.setShortcut(QG.QKeySequence.Open)
        a_open_proj.triggered.connect(self._on_open_project)
        m_file.addAction(a_open_proj)

        # aboutToShow rebuilds so entries match the live QSettings list
        self._m_recent = m_file.addMenu(_icon("recent_project"), "Open &recent project")
        self._m_recent.aboutToShow.connect(self._refresh_recent_menu)
        # seed before first hover so "Clear recent" / "no entries" appear
        self._refresh_recent_menu()

        m_file.addSeparator()

        # gating handled by click handlers - menu items always show
        self._a_export_proj = QG.QAction(_icon("outgoing"), "&Export project…", self)
        self._a_export_proj.triggered.connect(self._on_export_project)
        m_file.addAction(self._a_export_proj)

        # _refresh_selection_actions flips this with the live selection
        self._a_export_selected = QG.QAction(_icon("outgoing_packed"), "Export &selected…", self)
        self._a_export_selected.setEnabled(False)
        self._a_export_selected.triggered.connect(self._on_export_selected)
        m_file.addAction(self._a_export_selected)

        self._a_import_new_proj = QG.QAction(_icon("incoming"), "&Import new project…", self)
        self._a_import_new_proj.triggered.connect(self._on_import_new_project)
        m_file.addAction(self._a_import_new_proj)

        self._a_import_into_proj = QG.QAction(_icon("incoming_boxed"), "Import &into current project…", self)
        self._a_import_into_proj.triggered.connect(self._on_import_into_current_project)
        m_file.addAction(self._a_import_into_proj)

        m_file.addSeparator()
        self._a_close_proj = QG.QAction(_icon("close_project"), "&Close project", self)
        self._a_close_proj.setShortcut("Ctrl+W")
        self._a_close_proj.triggered.connect(self._on_close_project)
        m_file.addAction(self._a_close_proj)

        m_file.addSeparator()
        a_quit = QG.QAction(_icon("quit"), "&Quit", self)
        a_quit.setShortcut(QG.QKeySequence.Quit)
        a_quit.triggered.connect(self.close)
        m_file.addAction(a_quit)

        m_edit = mb.addMenu("&Edit")

        self._a_undo = QG.QAction(_icon("undo"), "&Undo", self)
        self._a_undo.setShortcut(QG.QKeySequence.Undo)
        # else child widgets (inspector comment, code editor) swallow Ctrl+Z
        self._a_undo.setShortcutContext(Qt.ApplicationShortcut)
        self._a_undo.triggered.connect(self._on_undo)
        m_edit.addAction(self._a_undo)

        self._a_redo = QG.QAction(_icon("redo"), "&Redo", self)
        self._a_redo.setShortcut(QG.QKeySequence.Redo)
        self._a_redo.setShortcutContext(Qt.ApplicationShortcut)
        self._a_redo.triggered.connect(self._on_redo)
        m_edit.addAction(self._a_redo)

        m_edit.addSeparator()

        self._a_copy = QG.QAction(_icon("copy"), "&Copy node(s)", self)
        self._a_copy.setShortcut(QG.QKeySequence.Copy)
        self._a_copy.triggered.connect(self._on_copy_nodes)
        m_edit.addAction(self._a_copy)

        self._a_paste = QG.QAction(_icon("paste"), "&Paste node(s)", self)
        self._a_paste.setShortcut(QG.QKeySequence.Paste)
        self._a_paste.triggered.connect(self._on_paste_nodes_under_cursor)
        m_edit.addAction(self._a_paste)

        self._a_paste_group = QG.QAction(_icon("paste_group"), "Paste node(s) as &group", self)
        self._a_paste_group.setShortcut("Ctrl+Shift+V")
        # drop QG.QAction's checked bool - downstream first arg is scene_pos
        # (None or QPointF) and the bool would crash on .x()
        self._a_paste_group.triggered.connect(
            lambda _checked=False: self._on_paste_as_group_under_cursor()
        )
        m_edit.addAction(self._a_paste_group)

        self._a_dup = QG.QAction(_icon("duplicate"), "&Duplicate node(s)", self)
        self._a_dup.setShortcut("Ctrl+D")
        self._a_dup.triggered.connect(self._on_duplicate_nodes)
        m_edit.addAction(self._a_dup)

        m_edit.addSeparator()

        # else inspector code editor / output console swallow Ctrl+F
        self._a_find_node = QG.QAction(_icon("search"), "&Find node…", self)
        self._a_find_node.setShortcut(QG.QKeySequence.Find)
        self._a_find_node.setShortcutContext(Qt.ApplicationShortcut)
        self._a_find_node.triggered.connect(self._on_find_node)
        m_edit.addAction(self._a_find_node)

        self._a_bulk_rename = QG.QAction(_icon("replace"), "Bulk &rename selected…", self)
        self._a_bulk_rename.setEnabled(False)
        self._a_bulk_rename.triggered.connect(self._on_bulk_rename_selected)
        m_edit.addAction(self._a_bulk_rename)

        m_node = mb.addMenu("&Node")

        a_new = QG.QAction(_icon("new"), "New &build node…", self)
        a_new.setShortcut("Ctrl+Shift+N")
        a_new.triggered.connect(self._on_new_node)
        m_node.addAction(a_new)

        # reuses the build-node dialog with kind locked to NodeKind.SCRIPT
        a_new_script = QG.QAction(_icon("new_script"), "New &script node…", self)
        a_new_script.setShortcut("Ctrl+Shift+S")
        a_new_script.triggered.connect(self._on_new_script_node)
        m_node.addAction(a_new_script)

        a_new_group = QG.QAction(_icon("new_group"), "New &group resource node…", self)
        a_new_group.setShortcut("Ctrl+Shift+G")
        a_new_group.triggered.connect(self._on_new_group_output_node)
        m_node.addAction(a_new_group)

        m_node.addSeparator()

        a_run = QG.QAction(_icon("run"), "&Run selected node(s)", self)
        a_run.setShortcut("F5")
        a_run.triggered.connect(self._on_run_selected)
        m_node.addAction(a_run)

        a_test = QG.QAction(_icon("test"), "&Test selected node(s)", self)
        a_test.setShortcut("Shift+F5")
        a_test.triggered.connect(self._on_test_selected)
        m_node.addAction(a_test)

        a_stop = QG.QAction(_icon("cancel"), "Sto&p selected node(s)", self)
        a_stop.triggered.connect(self._on_stop_selected)
        m_node.addAction(a_stop)

        a_reset = QG.QAction(_icon("reset"), "R&eset selected node(s)", self)
        a_reset.triggered.connect(self._on_reset_selected)
        m_node.addAction(a_reset)

        self._a_pick_build_set = QG.QAction(
            _icon("build_sets"), "Set &build set on selected…", self,
        )
        self._a_pick_build_set.setShortcut("Ctrl+Shift+E")
        self._a_pick_build_set.setShortcutContext(Qt.ApplicationShortcut)
        self._a_pick_build_set.setEnabled(False)
        self._a_pick_build_set.triggered.connect(self._on_quick_pick_build_set)
        m_node.addAction(self._a_pick_build_set)

        self._a_pick_test_set = QG.QAction(
            _icon("test_sets"), "Set &test set on selected…", self,
        )
        self._a_pick_test_set.setShortcut("Ctrl+Shift+T")
        self._a_pick_test_set.setShortcutContext(Qt.ApplicationShortcut)
        self._a_pick_test_set.setEnabled(False)
        self._a_pick_test_set.triggered.connect(self._on_quick_pick_test_set)
        m_node.addAction(self._a_pick_test_set)

        a_del = QG.QAction(_icon("delete"), "&Delete selected node(s)…", self)
        a_del.setShortcut("Del")
        a_del.triggered.connect(self._on_delete_node)
        m_node.addAction(a_del)

        m_node.addSeparator()

        # project-wide run actions - menu and toolbar both
        self._a_run_all_unran = QG.QAction(_icon("run_unran"), "Run all unran nodes", self)
        self._a_run_all_unran.triggered.connect(self._on_run_all_unran)
        m_node.addAction(self._a_run_all_unran)

        self._a_run_all = QG.QAction(_icon("run_all"), "Run all nodes (force)", self)
        self._a_run_all.triggered.connect(self._on_run_all)
        m_node.addAction(self._a_run_all)

        self._a_test_all = QG.QAction(_icon("test_all"), "Test all eligible nodes", self)
        self._a_test_all.triggered.connect(self._on_test_all)
        m_node.addAction(self._a_test_all)

        self._a_stop_all = QG.QAction(_icon("stop_all"), "Stop all running nodes", self)
        self._a_stop_all.triggered.connect(self._on_stop_all)
        m_node.addAction(self._a_stop_all)

        self._a_time = QG.QAction(_icon("time_machine"), "Time &machine…", self)
        self._a_time.setShortcut("Ctrl+H")
        # else Qt routes Ctrl+H to the focus widget (some line edits read it as Backspace)
        self._a_time.setShortcutContext(Qt.ApplicationShortcut)
        self._a_time.triggered.connect(self._on_time_machine)
        self._a_time.setEnabled(False)
        m_node.addAction(self._a_time)

        m_proj = mb.addMenu("&Project")

        a_ids = QG.QAction(_icon("file_ids"), "File &ID rules…", self)
        a_ids.triggered.connect(self._on_edit_file_ids)
        m_proj.addAction(a_ids)

        a_cmds = QG.QAction(_icon("build_sets"), "&Build sets…", self)
        a_cmds.triggered.connect(self._on_edit_command_sets)
        m_proj.addAction(a_cmds)

        a_tests = QG.QAction(_icon("test_sets"), "&Test sets…", self)
        a_tests.triggered.connect(self._on_edit_test_sets)
        m_proj.addAction(a_tests)

        a_groups = QG.QAction(_icon("groups"), "Gr&oups…", self)
        a_groups.triggered.connect(self._on_edit_groups)
        m_proj.addAction(a_groups)

        a_globals = QG.QAction(_icon("globals"), "&Global resources…", self)
        a_globals.triggered.connect(self._on_edit_globals)
        m_proj.addAction(a_globals)

        a_shared = QG.QAction(_icon("shared_folder"), "Open &shared folder…", self)
        a_shared.triggered.connect(self._on_open_shared_folder)
        m_proj.addAction(a_shared)

        m_proj.addSeparator()

        a_settings = QG.QAction(_icon("settings"), "&Project settings…", self)
        a_settings.triggered.connect(self._on_edit_project_settings)
        m_proj.addAction(a_settings)

        a_open_root = QG.QAction(_icon("open_folder"), "&Open project folder", self)
        a_open_root.triggered.connect(self._on_open_project_folder)
        m_proj.addAction(a_open_root)

        a_cleanup = QG.QAction(_icon("cleanup"), "&Cleanup && Purge…", self)
        a_cleanup.triggered.connect(self._on_open_cleanup)
        m_proj.addAction(a_cleanup)

        m_view = mb.addMenu("&View")

        a_fit = QG.QAction(_icon("fit"), "&Fit graph", self)
        # WidgetShortcut so typing F in a text field doesn't trigger;
        # canvas keyPressEvent handles F when it has focus
        a_fit.setShortcut("F")
        a_fit.setShortcutContext(Qt.WidgetShortcut)
        a_fit.triggered.connect(lambda: self.canvas.fit_all() if self.canvas else None)
        m_view.addAction(a_fit)

        a_layout = QG.QAction(_icon("layout"), "&Auto-layout", self)
        a_layout.triggered.connect(self._on_auto_layout)
        m_view.addAction(a_layout)

        self._a_toggle_sidebar = QG.QAction(_icon("sidebar"), "Toggle &sidebar", self)
        self._a_toggle_sidebar.setShortcut("Ctrl+B")
        self._a_toggle_sidebar.setCheckable(True)
        self._a_toggle_sidebar.setChecked(True)
        self._a_toggle_sidebar.triggered.connect(self._on_toggle_sidebar)
        m_view.addAction(self._a_toggle_sidebar)

        self._a_toggle_output = QG.QAction(_icon("console"), "Toggle &output console", self)
        self._a_toggle_output.setShortcut("Ctrl+J")
        self._a_toggle_output.setCheckable(True)
        self._a_toggle_output.setChecked(True)
        self._a_toggle_output.triggered.connect(self._on_toggle_output)
        m_view.addAction(self._a_toggle_output)

        self._a_toggle_minimap = QG.QAction(_icon("minimap"), "Toggle &minimap", self)
        self._a_toggle_minimap.setShortcut("Ctrl+M")
        self._a_toggle_minimap.setCheckable(True)
        self._a_toggle_minimap.setChecked(True)
        self._a_toggle_minimap.triggered.connect(self._on_toggle_minimap)
        m_view.addAction(self._a_toggle_minimap)

        m_view.addSeparator()

        a_show_all_gen = QG.QAction(_icon("generated"), "Show output previews on every node", self)
        a_show_all_gen.triggered.connect(
            lambda _c=False: self._on_toggle_all_generated_previews(True)
        )
        m_view.addAction(a_show_all_gen)

        a_hide_all_gen = QG.QAction(_icon("no_file"), "Hide output previews on every node", self)
        a_hide_all_gen.triggered.connect(
            lambda _c=False: self._on_toggle_all_generated_previews(False)
        )
        m_view.addAction(a_hide_all_gen)

        # ---- Debug menu --------------------------------------------------
        # read-only playground shells - no edit-history touch
        m_debug = mb.addMenu("&Debug")

        a_dbg_cmd = QG.QAction(_icon("console"), "Launch &Windows CMD with environment", self)
        a_dbg_cmd.triggered.connect(self._on_debug_launch_cmd)
        m_debug.addAction(a_dbg_cmd)

        a_dbg_wsl = QG.QAction(_icon("console"), "Launch W&SL bash with environment", self)
        a_dbg_wsl.triggered.connect(self._on_debug_launch_wsl)
        m_debug.addAction(a_dbg_wsl)

        m_debug.addSeparator()

        # selection-driven launches; gated by _refresh_selection_actions
        self._a_dbg_node_build = QG.QAction(_icon("run"), "Launch node's &Build/Script shell", self)
        self._a_dbg_node_build.triggered.connect(self._on_debug_launch_node_build)
        m_debug.addAction(self._a_dbg_node_build)

        self._a_dbg_node_test = QG.QAction(_icon("test"), "Launch node's &Test shell", self)
        self._a_dbg_node_test.triggered.connect(self._on_debug_launch_node_test)
        m_debug.addAction(self._a_dbg_node_test)

        # named toolbar so the right-click "show toolbar" menu reads
        # meaningfully (Qt uses windowTitle as the label)
        tb = QW.QToolBar("Main toolbar", self)
        tb.setObjectName("main_toolbar")
        tb.toggleViewAction().setText("Show main toolbar")
        tb.setMovable(False)
        tb.setIconSize(_icon_size())
        tb.setToolButtonStyle(Qt.ToolButtonIconOnly)
        self.addToolBar(tb)

        self._a_new = a_new
        self._a_new_script = a_new_script
        self._a_new_group = a_new_group
        self._a_run = a_run
        self._a_test_one = a_test
        self._a_stop = a_stop
        self._a_reset = a_reset
        self._a_del = a_del

        for act in (a_new, a_new_script, a_new_group):
            _attach_tooltip(act)
            tb.addAction(act)

        tb.addSeparator()

        for act in (a_run, a_test, a_stop, a_reset, a_del):
            _attach_tooltip(act)
            tb.addAction(act)

        tb.addSeparator()

        # explicit tooltips so "unran" vs "all" reads from icons alone
        self._a_run_all_unran.setToolTip(
            "Run every node that hasn't been built yet (in dependency order)"
        )
        self._a_run_all.setToolTip(
            "Re-run every node — even ones already built (forced)"
        )
        self._a_test_all.setToolTip(
            "Run the test set on every built node that has one"
        )
        # _refresh_selection_actions rebuilds this with a live count
        self._a_stop_all.setToolTip("Cancel every running / queued node")

        for act in (
            self._a_run_all_unran,
            self._a_run_all,
            self._a_test_all,
            self._a_stop_all,
        ):
            tb.addAction(act)

        tb.addSeparator()

        for act in (self._a_undo, self._a_redo):
            _attach_tooltip(act)
            tb.addAction(act)

        tb.addSeparator()

        for act in (
            a_fit,
            a_layout,
            self._a_toggle_sidebar,
            self._a_toggle_output,
            self._a_toggle_minimap,
        ):
            _attach_tooltip(act)
            tb.addAction(act)

        # _set_project_ui_enabled flips this batch on project open/close
        self._always_enabled_actions: list[QG.QAction] = [
            a_new_proj, a_open_proj, self._a_import_new_proj,
            a_quit,
        ]
        self._project_actions: list[QG.QAction] = [
            self._a_export_proj, self._a_export_selected,
            self._a_import_into_proj,
            self._a_close_proj,
            self._a_find_node, self._a_bulk_rename,
            self._a_undo, self._a_redo,
            self._a_copy, self._a_paste, self._a_dup,
            a_new, a_new_script, a_new_group,
            a_run, a_test, a_stop, a_reset, a_del,
            self._a_run_all_unran, self._a_run_all,
            self._a_test_all, self._a_stop_all,
            self._a_time,
            a_ids, a_cmds, a_tests, a_globals, a_shared,
            a_settings, a_open_root,
            a_fit, a_layout,
            self._a_toggle_sidebar, self._a_toggle_output,
            self._a_toggle_minimap,
            a_show_all_gen, a_hide_all_gen,
            a_dbg_cmd, a_dbg_wsl,
            self._a_dbg_node_build, self._a_dbg_node_test,
        ]

    # ---- central area ----

    def _build_central(self) -> None:
        self._central_placeholder: QW.QLabel = QW.QLabel("Open or create a project (File → New project…)")
        self._central_placeholder.setAlignment(Qt.AlignCenter)
        self._central_placeholder.setStyleSheet("font-size: 16px; color: #94a3b8;")
        self.setCentralWidget(self._central_placeholder)

        # canvas / inspector / output / minimap already declared in __init__
        self.canvas = None
        self.inspector = None
        self.output = None
        self.minimap = None

    def _build_workspace(self) -> None:
        # [ canvas (overlay minimap) | inspector ]
        # [ output console                       ]
        outer = QW.QSplitter(Qt.Vertical)

        top = QW.QSplitter(Qt.Horizontal)

        canvas_wrap = QW.QWidget()
        cw_layout = QW.QVBoxLayout(canvas_wrap)
        cw_layout.setContentsMargins(0, 0, 0, 0)
        self.canvas = GraphCanvas(self.project)
        cw_layout.addWidget(self.canvas)

        # bottom-right overlay positioned via the resizeEvent hook
        self.minimap = MiniMap(self.canvas, canvas_wrap)
        canvas_wrap.installEventFilter(self)
        self._canvas_wrap = canvas_wrap
        top.addWidget(canvas_wrap)

        self.inspector = InspectorPanel(self.project)
        top.addWidget(self.inspector)

        # resize extras go to canvas; inspector keeps width unless dragged
        top.setStretchFactor(0, 1)
        top.setStretchFactor(1, 0)
        top.setChildrenCollapsible(False)
        top.setSizes([900, 500])
        outer.addWidget(top)

        out_wrap = QW.QWidget()
        # object-name-scoped so descendants aren't tinted
        out_wrap.setObjectName("output_panel_wrap")
        out_wrap.setStyleSheet(
            f"QWidget#output_panel_wrap {{ background: {_T.BG_INPUT}; "
            f"border-top: 1px solid {_T.BORDER_SOFT}; }}"
        )
        ol = QW.QVBoxLayout(out_wrap)
        ol.setContentsMargins(4, 4, 4, 4)

        bar = QW.QHBoxLayout()
        bar.setSpacing(8)
        bar.setContentsMargins(8, 0, 0, 0)

        out_icon = QW.QLabel()
        out_icon.setFixedSize(18, 18)
        out_icon.setPixmap(_icon("console").pixmap(QSize(18, 18)))
        bar.addWidget(out_icon)

        self._out_label = QW.QLabel("Output")
        self._out_label.setStyleSheet("font-weight: bold;")
        bar.addWidget(self._out_label)
        bar.addStretch()

        b_clear = QW.QPushButton("Clear")
        b_clear.clicked.connect(self._clear_active_output)
        bar.addWidget(b_clear)
        ol.addLayout(bar)

        self._output_tabs = QW.QTabWidget()
        self._output_tabs.setDocumentMode(True)
        # closable except for the structural tabs (close-button stripped below)
        self._output_tabs.setTabsClosable(True)
        # X-button padding so it never butts the tab edge; bar-level inheritance
        self._output_tabs.setStyleSheet(
            f"QTabBar::tab:top {{ margin-right: -10px; margin-left: 10px; padding: 5px 10px 5px 10px; }}"
            f"QTabBar::tab:top:first {{ margin-left: 0px; }}"
        )
        self._output_tabs.tabCloseRequested.connect(self._on_close_output_tab)
        # drives the Global unread dot
        self._global_has_unread = False
        self._output_tabs.currentChanged.connect(
            self._on_output_tab_current_changed
        )
        # _on_tab_moved re-pins Global at index 0 after every drop
        self._output_tabs.setMovable(True)
        self._output_tabs.tabBar().tabMoved.connect(self._on_tab_moved)
        self._output_tabs.tabBarDoubleClicked.connect(
            self._on_output_tab_double_clicked
        )
        # CustomContextMenu so we resolve which tab from the global pos
        self._output_tabs.tabBar().setContextMenuPolicy(Qt.CustomContextMenu)
        self._output_tabs.tabBar().customContextMenuRequested.connect(
            self._on_output_tab_context_menu
        )

        f = QG.QFont()
        f.setFamilies(["Cascadia Mono", "Consolas", "monospace"])
        f.setPointSize(9)

        # left of Global so the eye lands on project state first
        self._state_events = StateEventsView()
        self._state_events.set_project(self.project)
        self._state_events.node_focus_requested.connect(self._on_focus_node)
        self._output_tabs.addTab(self._state_events, "Node state")

        self.output = QW.QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setFont(f)
        self._output_tabs.addTab(self.output, "Global")

        try:
            tb = self._output_tabs.tabBar()
            # strip X on the anchor tabs; per-node tabs stay closeable
            for idx in (0, 1):
                for side in (QW.QTabBar.RightSide, QW.QTabBar.LeftSide):
                    btn = tb.tabButton(idx, side)

                    if btn is not None:
                        btn.resize(0, 0)
                        btn.hide()

        except Exception:
            pass

        self._refresh_tab_indicators()
        # selection changes only ADD or refocus per-node tabs, never remove
        self._node_log_views = {}
        self._node_output_font = f
        ol.addWidget(self._output_tabs, 1)

        self._output_wrap = out_wrap
        outer.addWidget(out_wrap)

        # resize grows canvas pane; output keeps its height
        outer.setStretchFactor(0, 1)
        outer.setStretchFactor(1, 0)
        outer.setChildrenCollapsible(False)
        outer.setSizes([600, 300])

        self.setCentralWidget(outer)

        self.canvas.selection_ids_changed.connect(self._on_selection_ids_changed)
        self.canvas.node_double_clicked.connect(self._on_node_double_clicked)
        self.canvas.files_dropped_on_node.connect(self._on_files_dropped_on_node)
        self.canvas.files_dropped_on_empty.connect(self._on_files_dropped_on_empty)
        self.canvas.request_create_node_at.connect(self._on_create_node_at)
        self.canvas.request_run_node.connect(self._run_node)
        self.canvas.request_test_node.connect(self._on_test_only)
        self.canvas.request_cancel_node.connect(self._cancel_node)
        self.canvas.request_reset_node.connect(self._on_ctx_reset_node)
        self.canvas.request_time_machine.connect(self._on_time_machine_for)
        self.canvas.request_run_with_parents.connect(self._on_run_with_parents)
        self.canvas.request_run_parents_only.connect(self._on_run_parents_only)
        self.canvas.request_run_group_parents.connect(self._on_run_group_parents)
        self.canvas.request_paste_nodes.connect(self._on_paste_nodes_at)
        self.canvas.request_paste_as_group.connect(
            self._on_paste_as_group_under_cursor
        )
        self.canvas.request_duplicate_drag.connect(
            self._on_duplicate_drag,
        )
        self.canvas.request_test_nodes.connect(self._on_test_nodes_batch)
        self.canvas.request_run_nodes.connect(self._on_run_nodes_batch)
        self.canvas.request_reset_nodes.connect(self._on_reset_nodes_batch)
        self.canvas.request_delete_nodes.connect(self._on_delete_nodes_batch)
        self.canvas.request_bulk_rename.connect(self._on_bulk_rename)
        self.canvas.request_open_folder.connect(self._on_ctx_open_folder)
        self.canvas.request_add_files_to.connect(self._on_ctx_add_files)
        self.canvas.request_edit_build_set.connect(self._on_ctx_edit_build_set)
        self.canvas.request_set_build_set.connect(self._on_ctx_set_build_set)
        self.canvas.request_new_build_set.connect(self._on_ctx_new_build_set)
        self.canvas.request_pick_build_set.connect(self._on_ctx_pick_build_set)
        self.canvas.request_edit_test_set.connect(self._on_ctx_edit_test_set)
        self.canvas.request_set_test_set.connect(self._on_ctx_set_test_set)
        self.canvas.request_new_test_set.connect(self._on_ctx_new_test_set)
        self.canvas.request_pick_test_set.connect(self._on_ctx_pick_test_set)
        self.canvas.request_set_label.connect(self._on_ctx_set_label)
        self.canvas.request_new_label_for_nodes.connect(
            self._on_ctx_new_label_for_nodes
        )
        self.canvas.request_add_dependency.connect(self._on_ctx_add_dependency)
        self.canvas.request_remove_dependency.connect(self._on_ctx_remove_dependency)
        self.canvas.request_delete_node.connect(self._on_ctx_delete_node)
        self.canvas.request_rename_node.connect(self._on_rename_node)
        self.canvas.request_edit_test_set_for.connect(
            self._on_ctx_edit_test_set
        )
        self.canvas.request_popout_script.connect(
            self._on_ctx_popout_script
        )
        self.canvas.request_view_script_output.connect(
            self._on_ctx_view_script_output
        )
        self.canvas.request_toggle_generated_preview.connect(
            self._on_toggle_generated_preview
        )
        self.canvas.request_toggle_script_output.connect(
            self._on_toggle_script_output
        )
        self.canvas.request_convert_to_script.connect(
            self._on_convert_to_script
        )
        self.canvas.request_convert_to_build.connect(
            self._on_convert_to_build
        )
        self.canvas.request_toggle_disabled.connect(
            self._on_toggle_disabled
        )
        self.canvas.request_set_disabled_many.connect(
            self._on_set_disabled_many
        )
        self.canvas.request_auto_layout.connect(self._on_auto_layout)
        self.canvas.waypoints_committed.connect(
            self._on_waypoints_committed
        )
        self.canvas.dependency_drawn.connect(self._on_ctx_add_dependency)
        self.canvas.dependencies_delete_requested.connect(
            self._on_dependencies_delete_requested
        )
        self.canvas.request_create_comment_at.connect(
            self._on_create_comment_at
        )
        self.canvas.request_create_comment_rect.connect(
            self._on_create_comment_rect
        )
        self.canvas.comments_delete_requested.connect(
            self._on_comments_delete_requested
        )
        self.canvas.comment_resized.connect(lambda _id: self.project.save())
        self.canvas.comment_edited.connect(self._on_comment_edited)
        self.canvas.comment_text_committed.connect(self._on_comment_text_committed)
        self.canvas.comment_position_committed.connect(self._on_comment_moved)
        self.canvas.comment_geometry_committed.connect(self._on_comment_resized)
        self.canvas.comment_selection_changed.connect(
            self._on_comment_selection_changed
        )

        self.inspector.comment_modified.connect(self._on_inspector_comment_modified)
        self.inspector.comment_edit_committed.connect(self._on_comment_edit_committed)
        self.inspector.comment_deleted.connect(
            lambda cid: self._on_comments_delete_requested([cid])
        )

        self.canvas.node_position_committed.connect(self._on_node_moved)
        # emitted only on real transitions (not idempotent repaints)
        self.canvas.node_state_changed.connect(
            self._on_node_state_changed_for_log
        )

        self.inspector.request_run.connect(self._run_node)
        self.inspector.request_test.connect(self._on_test_only)
        self.inspector.request_cancel.connect(self._cancel_node)
        self.inspector.request_time_machine.connect(self._on_time_machine_for)
        self.inspector.request_delete.connect(self._on_inspector_delete)
        # last OK build no longer reflects live inputs - demote to stale
        self.inspector.self_files_changed.connect(self._mark_stale_with_self)
        self.inspector.request_focus_node.connect(self._on_focus_node)
        self.inspector.request_edit_build_set.connect(
            self._on_ctx_edit_build_set
        )
        self.inspector.node_modified.connect(self._on_node_modified)
        self.inspector.parents_modified.connect(self._on_parents_modified)
        self.inspector.edit_committed.connect(self._on_inspector_edit)
        # all three entry points (canvas single / multi, inspector)
        # share one propagation rule
        self.inspector.disabled_toggle_requested.connect(
            self._on_set_disabled_many
        )
        self.inspector.begin_edit_group.connect(self._on_begin_edit_group)
        self.inspector.end_edit_group.connect(self._on_end_edit_group)

        # group N drag-move commits into one Undo via first/last
        self.canvas.batch_move_started.connect(self._on_begin_edit_group)
        self.canvas.batch_move_finished.connect(self._on_end_edit_group)

        # initial sync - else Copy/Duplicate/Paste look enabled till the
        # next selection change or 1 s status tick catches up
        self._refresh_selection_actions()
        self.canvas.set_clipboard_has_content(False)

        # external folder changes -> refresh inspector files view
        self._fs_timer = QTimer(self)
        self._fs_timer.timeout.connect(self._refresh_inspector_files_only)
        self._fs_timer.start(2000)

        self._pos_save_timer = QTimer(self)
        self._pos_save_timer.timeout.connect(self._save_positions)
        self._pos_save_timer.start(3000)

        # drain at a steady rate - else cross-thread chunk floods on a
        # busy run starve paint events and the console only repaints
        # once the run finishes
        self._output_buffer = []
        self._node_output_buffers = {}
        # flushed to .htkgraph_log.txt on run-finished
        self._node_output_full = {}

        self._output_flush_timer = QTimer(self)
        self._output_flush_timer.timeout.connect(self._flush_output_buffer)
        self._output_flush_timer.start(70)

        QTimer.singleShot(0, self._reposition_minimap)

    def _reposition_minimap(self) -> None:
        if not self.minimap or not self._canvas_wrap:
            return

        w = self._canvas_wrap
        mm = self.minimap
        margin = 10
        mm.move(
            w.width() - mm.width() - margin,
            w.height() - mm.height() - margin,
        )
        mm.raise_()

    def _on_toggle_sidebar(self) -> None:
        if not self.inspector:
            return

        visible = not self.inspector.isVisible()
        self.inspector.setVisible(visible)
        self._a_toggle_sidebar.setChecked(visible)

    def _on_toggle_output(self) -> None:
        out = getattr(self, "_output_wrap", None)

        if out is None:
            return

        visible = not out.isVisible()
        out.setVisible(visible)
        self._a_toggle_output.setChecked(visible)

    def _on_toggle_minimap(self) -> None:
        if self.minimap is None:
            return

        visible = not self.minimap.isVisible()
        self.minimap.setVisible(visible)
        self._a_toggle_minimap.setChecked(visible)

        if visible:
            self._reposition_minimap()

    def eventFilter(self, obj: QC.QObject, event: QC.QEvent) -> bool:
        if obj is getattr(self, "_canvas_wrap", None) and event.type().name == "Resize":
            self._reposition_minimap()

        return super().eventFilter(obj, event)

    def resizeEvent(self, e: QG.QResizeEvent) -> None:
        super().resizeEvent(e)
        self._reposition_minimap()

    # ---- welcome ----

    def _set_project_ui_enabled(self, enabled: bool) -> None:
        actions = getattr(self, "_project_actions", None)

        if actions:
            for act in actions:
                try:
                    act.setEnabled(enabled)

                except Exception:
                    pass

        for w in (
            getattr(self, "inspector", None),
            getattr(self, "_output_wrap", None),
            getattr(self, "canvas", None),
        ):
            if w is not None:
                try:
                    w.setEnabled(enabled)

                except Exception:
                    pass

    def _show_welcome(self) -> None:
        self._central_placeholder = QW.QLabel(
            "Open or create a project\n\nFile → New project…   or   File → Open project…"
        )
        self._central_placeholder.setAlignment(Qt.AlignCenter)
        self._central_placeholder.setStyleSheet("font-size: 16px; color: #94a3b8;")
        self.setCentralWidget(self._central_placeholder)

        self._set_project_ui_enabled(False)

    def _maybe_show_splash_on_launch(self) -> None:
        if self.project is not None:
            return

        self.show_welcome_dialog(initial=True)

    def show_welcome_dialog(self, *, initial: bool = False) -> None:
        # Quit always closes - initial is kept for callers but no-ops now
        dlg = WelcomeDialog(self._recent_projects(), self)
        result = dlg.exec()

        if result != WelcomeDialog.Accepted:
            QTimer.singleShot(0, self.close)
            return

        action = dlg.chosen_action()

        if action == WelcomeDialog.ACTION_IMPORT:
            # defer so the welcome dialog finishes tearing down before
            # the import flow opens its own modal pickers
            def _go_import() -> None:
                self._on_import_new_project()
                self._maybe_return_to_welcome()

            QTimer.singleShot(0, _go_import)
            return

        path = dlg.selected_path()

        if path is None:
            return

        self._open_project(path)

    # ---- project actions ----

    def _on_new_project(self) -> None:
        d = QW.QFileDialog.getExistingDirectory(self, "Choose empty project folder")

        if not d:
            return

        path = Path(d)

        if any(path.iterdir()):
            if QW.QMessageBox.question(
                self,
                "Folder not empty",
                """This folder is not empty. Use it as a project anyway?\n\n(A project.json will be created here; existing files are left alone.)""",
            ) != QW.QMessageBox.Yes:
                return

        self._open_project(path)

    def _on_open_project(self) -> None:
        d = QW.QFileDialog.getExistingDirectory(self, "Choose project folder")

        if not d:
            return

        self._open_project(Path(d))

    def _confirm_cancel_active_runs(
        self,
        *,
        title: str,
        accept_label: str,
        reject_label: str,
    ) -> bool:
        """Prompt before cancelling in-flight runs. Returns True if the user opted to proceed (active runs cancelled); False to abort."""
        active_ids = list(self._runners.keys())

        if not active_ids:
            return True

        names = []

        for nid in active_ids[:8]:
            n = self.project.nodes.get(nid) if self.project else None
            names.append(n.name if n else f"<{nid}>")

        extra = "" if len(active_ids) <= 8 else f" (+{len(active_ids) - 8} more)"

        box = QW.QMessageBox(self)
        box.setWindowTitle(title)
        box.setText(
            f"{len(active_ids)} node(s) are still running:\n  • "
            + "\n  • ".join(names) + extra
        )
        box.setInformativeText(
            "Closing will cancel them. Their generated files may be incomplete."
        )
        yes = box.addButton(accept_label, QW.QMessageBox.AcceptRole)
        box.addButton(reject_label, QW.QMessageBox.RejectRole)
        _T.style_danger_button(yes)
        box.exec()

        if box.clickedButton() is not yes:
            return False

        for nid in active_ids:
            try:
                self._cancel_node(nid)

            except Exception:
                pass

        return True

    def _on_close_project(self) -> None:
        if self.project is None:
            return

        if not self._confirm_cancel_active_runs(
            title="Close project while nodes are running?",
            accept_label="Cancel runs && close",
            reject_label="Don't close",
        ):
            return

        # processEvents forces a paint pass so the overlay shows
        # before the synchronous teardown
        self._show_cleanly_finishing_overlay()
        QW.QApplication.processEvents()

        # capture + persist before teardown - canvas/inspector still alive
        self._save_view_state()

        try:
            self._capture_project_preview()

        except Exception:
            pass

        try:
            self.project.save()

        except Exception:
            pass

        project_lock.release(self.project.root)

        proj_name = self.project.root.name
        # defer teardown so the overlay sits over the live project view -
        # inline teardown would expose the placeholder under the dim

        def _finish_close() -> None:
            self._teardown_workspace()
            self._log_action(f"closed project '{proj_name}'")
            self.show_welcome_dialog(initial=False)
            self._hide_cleanly_finishing_overlay()

        # 90 ms - enough for the eye to register a deliberate transition
        QTimer.singleShot(90, _finish_close)

    # purely-visual "Cleanly finishing" dim - saves happen instantly as
    # the user edits, but the cue blocks the "did I lose changes?" reaction
    def _show_cleanly_finishing_overlay(self) -> None:
        overlay = getattr(self, "_close_overlay", None)

        if overlay is None:
            overlay = QW.QLabel(self)
            overlay.setAlignment(Qt.AlignCenter)
            overlay.setText(
                """
                <div style='font-size:20px; font-weight:600;'>Cleanly finishing…</div>
                <div style='font-size:12px; color:#94a3b8; margin-top:6px;'>Saving project state.</div>
                """
            )

            # alpha 160/255 ≈ 63% darkening - 110 was too sheer
            overlay.setStyleSheet(
                """
                QLabel {
                  background-color: rgba(15, 14, 18, 160);
                  color: #f0ecdf;
                }
                """
            )
            overlay.setAttribute(Qt.WA_TransparentForMouseEvents, False)

            self._close_overlay = overlay

        overlay.setGeometry(self.rect())
        overlay.raise_()
        overlay.show()

    def _hide_cleanly_finishing_overlay(self) -> None:
        overlay = getattr(self, "_close_overlay", None)

        if overlay is not None:
            overlay.hide()

    def _teardown_workspace(self) -> None:
        # else they'd fire onto a torn-down workspace
        for attr in ("_fs_timer", "_pos_save_timer", "_output_flush_timer"):
            t = getattr(self, attr, None)

            if t is not None:
                try:
                    t.stop()

                except Exception:
                    pass

        self.project = None
        self._history = None
        self._runners.clear()
        self._runner_kinds.clear()
        self._test_queue.clear()
        self._tests_running.clear()
        self._build_queue.clear()
        self._held_locks.clear()
        self._lock_pending_builds.clear()
        self._lock_pending_tests.clear()
        self._run_plans.clear()
        self._progress_completed_in_session = 0
        self._node_clipboard.clear()
        self._node_log_views.clear()

        if hasattr(self, "_output_buffer"):
            self._output_buffer.clear()

        if hasattr(self, "_node_output_buffers"):
            self._node_output_buffers.clear()

        if hasattr(self, "_node_output_full"):
            self._node_output_full.clear()

        self.canvas = None
        self.inspector = None
        self.output = None
        self.minimap = None
        self._state_events = None
        self._output_wrap = None
        self._output_tabs = None

        self.setWindowTitle("HTK Graph")
        self._show_welcome()
        self._refresh_status_summary()

    # ---- recent projects ----

    RECENT_PROJECTS_KEY: str = "recent_projects"
    RECENT_PROJECTS_LIMIT: int = 10

    def _recent_projects(self) -> list[str]:
        # most-recent first, missing folders dropped, capped at the limit
        raw = self.settings.value(self.RECENT_PROJECTS_KEY, [])

        # some QSettings backends deserialise a 1-element list as a bare string
        if isinstance(raw, str):
            raw = [raw]

        if not isinstance(raw, list):
            raw = []

        seen: set[str] = set()
        clean: list[str] = []

        for item in raw:
            try:
                p = str(item)

            except Exception:
                continue

            if not p or p in seen:
                continue

            seen.add(p)

            if Path(p).exists():
                clean.append(p)

            if len(clean) >= self.RECENT_PROJECTS_LIMIT:
                break

        return clean

    def _record_recent_project(self, root: Path) -> None:
        try:
            new = str(root.resolve())

        except Exception:
            new = str(root)

        existing = self._recent_projects()
        existing = [p for p in existing if Path(p).resolve(strict=False)
                    != Path(new)]
        existing.insert(0, new)
        existing = existing[: self.RECENT_PROJECTS_LIMIT]

        self.settings.setValue(self.RECENT_PROJECTS_KEY, existing)
        self._refresh_recent_menu()

    def _refresh_recent_menu(self) -> None:
        m = getattr(self, "_m_recent", None)

        if m is None:
            return

        m.clear()
        recents = self._recent_projects()

        if not recents:
            placeholder = QG.QAction("(no recent projects)", self)
            placeholder.setEnabled(False)
            m.addAction(placeholder)
            return

        for path in recents:
            name = Path(path).name or path
            act = QG.QAction(_icon("recent_project"), f"{name}    {path}", self)
            act.triggered.connect(
                lambda _checked=False, p=path: self._open_project(Path(p))
            )
            m.addAction(act)

        m.addSeparator()

        clear_act = QG.QAction("Clear recent projects", self)
        clear_act.triggered.connect(self._on_clear_recent_projects)
        m.addAction(clear_act)

    def _on_clear_recent_projects(self) -> None:
        if QW.QMessageBox.question(
            self, "Clear recent projects",
            "Clear the entire recent projects list?",
        ) != QW.QMessageBox.Yes:
            return

        self.settings.setValue(self.RECENT_PROJECTS_KEY, [])
        self._refresh_recent_menu()

    def _open_project(self, root: Path) -> None:
        if not self._check_and_claim_project_lock(root):
            self._maybe_return_to_welcome()
            return

        # persist the previous project first - else the next restore
        # reads from the last 3 s autosave, not the live view state
        if self.project is not None:
            try:
                self._save_view_state()
                self._capture_project_preview()
                self.project.save()

            except Exception:
                pass

            project_lock.release(self.project.root)

        try:
            self.project = Project.load(root)

        except Exception as e:
            project_lock.release(root)
            QW.QMessageBox.critical(self, "Open failed", str(e))
            self._maybe_return_to_welcome()
            return

        self.settings.setValue("last_project", str(root.resolve()))
        self._record_recent_project(root)
        self.setWindowTitle(f"HTK Graph — {root.name}")

        self._history = History(
            max_depth=self.project.edit_history_depth,
            on_change=self._refresh_history_actions,
        )

        self._build_workspace()
        self._set_project_ui_enabled(True)
        self._refresh_history_actions()
        self._refresh_status_summary()
        self._log_action(f"opened project '{root.name}'")

        # fit-all on first open (no captured zoom yet)
        def _restore_view() -> None:
            if not self.canvas:
                return

            if self.project.view_zoom is None:
                self.canvas.fit_all()

            else:
                self.canvas.apply_view_state(
                    self.project.view_center_x,
                    self.project.view_center_y,
                    self.project.view_zoom,
                )

        QTimer.singleShot(50, _restore_view)
        # deferred so the modal lands after the workspace paints
        QTimer.singleShot(0, self._maybe_warn_broken_path_appends)

    def _maybe_return_to_welcome(self) -> None:
        """re-show the welcome dialog when an open attempt aborted with no project loaded."""
        if self.project is not None:
            return

        QTimer.singleShot(0, lambda: self.show_welcome_dialog(initial=False))

    def _check_and_claim_project_lock(self, root: Path) -> bool:
        """
        returns True if it's safe to proceed with opening `root`. acquires the
        lock as a side effect, after the user has acknowledged any stale lock.
        """
        prior = project_lock.read_lock(root)

        if prior.is_active and prior.info is not None:
            host = prior.info.host or "another machine"
            pid = prior.info.pid

            QW.QMessageBox.critical(
                self,
                "Project already open",
                f"This project is already open in another HTK Graph instance "
                f"(host: {host}, pid: {pid}).\n\n"
                f"Close that instance, or wait for it to finish, then try again.",
            )
            return False

        if prior.is_stale and prior.info is not None:
            host = prior.info.host or "(unknown host)"
            pid = prior.info.pid

            choice = QW.QMessageBox.warning(
                self,
                "Previous session ended unexpectedly",
                f"This project has a stale lock from a prior session "
                f"(host: {host}, pid: {pid}) that did not shut down cleanly.\n\n"
                f"Open it anyway?",
                QW.QMessageBox.Yes | QW.QMessageBox.No,
                QW.QMessageBox.Yes,
            )

            if choice != QW.QMessageBox.Yes:
                return False

        project_lock.acquire(root)
        return True

    # ---- Export / import (compressed archives) ----

    def _on_export_project(self) -> None:
        self._launch_export_dialog(subset=False)

    def _on_export_selected(self) -> None:
        # guard catches keyboard / scripted bypasses of the disable gate
        sel_nodes, sel_comments = self._selected_graph_objects()

        if not sel_nodes and not sel_comments:
            QW.QMessageBox.information(
                self,
                "Nothing selected",
                """Select one or more nodes or comments on the canvas first, then choose File ▸ Export selected.""",
            )
            return

        self._launch_export_dialog(subset=True)

    def _selected_graph_objects(self) -> tuple[list[str], list[str]]:
        if self.canvas is None:
            return [], []

        try:
            sel_nodes = self._selected_node_ids()

        except Exception:
            sel_nodes = []

        sel_comments: list[str] = []

        try:
            sel_comments = [
                it.comment.id
                for it in self.canvas.scene().selectedItems()
                if isinstance(it, CommentItem)
            ]

        except Exception:
            sel_comments = []

        return sel_nodes, sel_comments

    def _launch_export_dialog(self, *, subset: bool) -> None:
        if not self.project:
            QW.QMessageBox.information(
                self,
                "No project loaded",
                "Open or create a project before exporting.",
            )
            return

        if subset:
            sel_nodes, sel_comments = self._selected_graph_objects()

        else:
            sel_nodes, sel_comments = [], []

        zip_path = run_export(
            self.project, self,
            selected_node_ids=sel_nodes,
            selected_comment_ids=sel_comments,
        )

        if zip_path is None:
            return

        self.statusBar().showMessage(
            f"Exported to {zip_path}", 5000,
        )
        self._log_action(f"exported project to '{Path(zip_path).name}'")

    def _on_import_new_project(self) -> None:
        dest = run_import_new(self)

        if dest is None:
            return

        self._open_project(dest)

        self.statusBar().showMessage(
            f"Imported project '{dest.name}'", 5000,
        )
        self._log_action(f"imported project '{dest.name}'")

    def _on_import_into_current_project(self) -> None:
        if not self.project:
            QW.QMessageBox.information(
                self,
                "No project loaded",
                "Open or create a project before importing into it.",
            )
            return

        session = run_import_into_current(self.project, self)

        if session is None:
            return

        res = session.result

        try:
            self.project.save()

        except OSError as e:
            QW.QMessageBox.critical(self, "Save failed", str(e))
            return

        if self.canvas:
            self.canvas.rebuild()

        if self.inspector:
            self.inspector.refresh()

        self._refresh_status_summary()

        if res.is_irreversible:
            if self._history is not None:
                self._history.clear()

            msg = "Import applied (irreversible). Undo history cleared."

            if res.merged_comment_count:
                msg += f" {res.merged_comment_count} comment(s) merged with existing ones."

            self.statusBar().showMessage(msg, 7000)
            self._log_action("imported into current project (irreversible)")

        else:
            # latest_res held in a one-cell list so undo always reverses
            # the most recent redo's apply (new UUIDs each time)
            if self._history is not None:
                project = self.project
                latest_res = [res]

                # snapshot locally so the closures don't see mutable dialog state
                info = session.info
                cats = session.cats
                report = session.report

                def _refresh() -> None:
                    try:
                        project.save()

                    except OSError:
                        pass

                    if self.canvas:
                        self.canvas.rebuild()

                    if self.inspector:
                        self.inspector.refresh()

                    self._refresh_status_summary()

                def _redo() -> None:
                    new_res = apply_import(project, info, cats, report)
                    latest_res[0] = new_res
                    _refresh()

                def _undo() -> None:
                    rollback_apply(project, latest_res[0])
                    _refresh()

                self._history.push_done(
                    FuncCommand("import into project", _redo, _undo)
                )

            msg = "Imported into current project (undoable)."

            if res.merged_comment_count:
                msg += f" {res.merged_comment_count} comment(s) merged with existing ones."

            self.statusBar().showMessage(msg, 7000)
            self._log_action("imported into current project")

    def _maybe_warn_broken_path_appends(self) -> None:
        # one-shot popup if any saved PATH entries no longer resolve;
        # buttons: Dismiss or Open Project Settings (jumps to the tab)
        if not self.project:
            return

        n = count_broken_path_appends(self.project)

        if n <= 0:
            return

        box = QW.QMessageBox(self)
        box.setIcon(QW.QMessageBox.Warning)
        box.setWindowTitle("Broken PATH entries")
        box.setText(
            f"""{n} Append-to-PATH {'entry' if n == 1 else 'entries'} no longer {'points' if n == 1 else 'point'} at a real folder."""
        )
        box.setInformativeText(
            """Broken entries are kept in your settings (flagged amber with a warning icon) but skipped at run time. Open Project settings → Run environment to repoint or remove them."""
        )

        b_open = box.addButton("Open Project Settings", QW.QMessageBox.AcceptRole)
        box.addButton("Dismiss", QW.QMessageBox.RejectRole)
        box.exec()

        if box.clickedButton() is b_open:
            dlg = ProjectSettingsDialog(
                self.project,
                self,
                initial_tab=ProjectSettingsDialog.TAB_RUN_ENV,
            )

            if dlg.exec() == ProjectSettingsDialog.Accepted:
                if self.canvas:
                    self.canvas.rebuild()

                if self.inspector:
                    self.inspector.refresh()

    # ---- node actions ----

    def _on_new_node(self) -> None:
        self._open_new_node_dialog(NodeKind.BUILD)

    def _on_new_group_output_node(self) -> None:
        if not self.project:
            return

        if not self.project.labels:
            QW.QMessageBox.information(
                self,
                "No groups",
                """Group resource nodes need a group. Create one in Project Settings → Groups first.""",
            )
            return

        self._open_new_node_dialog(NodeKind.GROUP_OUTPUT)

    def _on_new_script_node(self) -> None:
        self._open_new_node_dialog(NodeKind.SCRIPT)

    def _open_new_node_dialog(self, kind: str, scene_pos: QPointF | None = None) -> None:
        if not self.project:
            return

        # selection on the canvas becomes a parent suggestion
        preselected = []

        if self.canvas:
            for it in self.canvas.scene().selectedItems():
                if isinstance(it, NodeItem):
                    preselected.append(it.node.id)

        dlg = NewNodeDialog(
            self.project,
            self,
            preselected_parent_ids=preselected,
            kind=kind,
        )

        if dlg.exec() != NewNodeDialog.Accepted:
            return

        node = dlg.created_node()

        if scene_pos is not None:
            node.x, node.y = float(scene_pos.x()), float(scene_pos.y())

        try:
            self.project.add_node(node)

        except Exception as e:
            QW.QMessageBox.warning(self, "Add failed", str(e))
            return

        self.project.save()

        if self.canvas:
            self.canvas.add_node_item(node)
            self.canvas.select_node(node.id)

        if dlg.should_run():
            self._run_node(node.id)

    def _on_delete_node(self) -> None:
        if not self.canvas:
            return

        sel_ids = self._selected_node_ids()

        if not sel_ids:
            # DEL also works on dependency arrows / comments
            edges = [it for it in self.canvas.scene().selectedItems()
                     if isinstance(it, EdgeItem)]
            comments = [it for it in self.canvas.scene().selectedItems()
                        if isinstance(it, CommentItem)]

            if edges:
                pairs = [(e.dst.node.id, e.src.node.id) for e in edges]
                self._on_dependencies_delete_requested(pairs)

            if comments:
                self._on_comments_delete_requested(
                    [c.comment.id for c in comments]
                )

            return

        # batch handler so multi-select gets one confirmation
        if len(sel_ids) > 1:
            self._on_delete_nodes_batch(sel_ids)
            return

        sel_id = sel_ids[0]
        node = self.project.nodes.get(sel_id)

        if not node:
            return

        # group-output has no folder - skip the keep/delete dialog so
        # a stray click can't take out the project root
        if node.kind == NodeKind.GROUP_OUTPUT:
            if not _icon_confirm(
                self, "Delete group resource",
                f"Delete group resource node '{node.name}'?",
                "delete",
                confirm_label="Delete",
                destructive=True,
            ):
                return

            node_name = node.name

            self.project.remove_node(sel_id, delete_folder=False)
            self.project.save()
            self.canvas.rebuild()
            self.inspector.set_node(None)
            self._prune_orphaned_node_log_tabs()
            self._log_action(f"deleted group resource '{node_name}'")
            return

        box = QW.QMessageBox(self)
        box.setWindowTitle("Delete node")
        box.setText(f"Delete node '{node.name}'?")
        box.setInformativeText(
            """The node will be removed from the graph.\nWhat should happen to its folder on disk?"""
        )

        del_icon = _icon("delete")
        del_pix = del_icon.pixmap(48, 48)

        if not del_pix.isNull():
            box.setIconPixmap(del_pix)

        if not del_icon.isNull():
            box.setWindowIcon(del_icon)

        keep_btn = box.addButton("Delete node, keep folder", QW.QMessageBox.AcceptRole)
        del_btn = box.addButton("Delete node and folder", QW.QMessageBox.DestructiveRole)
        cancel_btn = box.addButton("Cancel", QW.QMessageBox.RejectRole)
        _T.style_cancel_button(cancel_btn)
        box.exec()

        clicked = box.clickedButton()

        if clicked is cancel_btn:
            return

        delete_folder = clicked is del_btn
        node_name = node.name

        self.project.remove_node(sel_id, delete_folder=delete_folder)
        self.project.save()

        # rebuild - edges into/out-of others may have changed
        self.canvas.rebuild()
        self.inspector.set_node(None)
        self._prune_orphaned_node_log_tabs()
        self._log_action(
            f"deleted node '{node_name}'"
            + (" (and folder)" if delete_folder else "")
        )

    # ---- Debug menu launches ------------------------------------------
    # read-only spawns - status-bar log only, no edit-history touch

    def _on_debug_launch_cmd(self) -> None:
        if not self.project:
            return

        try:
            label = launch_cmd_with_env(self.project)

        except Exception as e:
            QW.QMessageBox.warning(
                self,
                "Launch failed",
                f"Could not open Windows CMD: {type(e).__name__}: {e}",
            )
            return

        self._log_action(f"launched {label}")

    def _on_debug_launch_wsl(self) -> None:
        if not self.project:
            return

        try:
            label = launch_wsl_with_env(self.project)

        except Exception as e:
            QW.QMessageBox.warning(
                self,
                "Launch failed",
                f"Could not open WSL bash: {type(e).__name__}: {e}",
            )
            return

        self._log_action(f"launched {label}")

    def _on_debug_launch_node_build(self) -> None:
        self._launch_node_shell_for_phase("build")

    def _on_debug_launch_node_test(self) -> None:
        self._launch_node_shell_for_phase("test")

    def _launch_node_shell_for_phase(self, phase: str) -> None:
        if not self.project:
            return

        ids = self._selected_node_ids()

        if len(ids) != 1:
            QW.QMessageBox.information(
                self,
                "Select a node",
                """Pick a single node first — the debug shell pre-loads that node's File IDs and per-node env.""",
            )
            return

        n = self.project.nodes.get(ids[0])

        if n is None:
            return

        try:
            label = launch_node_shell(self.project, n, phase=phase)

        except ValueError as e:
            QW.QMessageBox.information(self, "Nothing to launch", str(e))
            return

        except Exception as e:
            QW.QMessageBox.warning(
                self,
                "Launch failed",
                f"Could not open shell: {type(e).__name__}: {e}",
            )
            return

        self._log_action(f"launched {label}")

    def _on_run_selected(self) -> None:
        # batch handler aggregates unran-parent / rerun warnings
        ids = self._selected_node_ids()

        if not ids:
            return

        if len(ids) == 1:
            self._run_node(ids[0])
            return

        self._on_run_nodes_batch(ids)

    def _on_stop_selected(self) -> None:
        if not self.project:
            return

        ids = self._selected_node_ids()

        if not ids:
            return

        for nid in ids:
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            if is_active(n):
                self._cancel_node(nid)

    def _active_node_ids(self) -> list[str]:
        if not self.project:
            return []

        return [n.id for n in self.project.nodes.values() if is_active(n)]

    def _on_stop_all(self) -> None:
        if not self.project:
            return

        ids = self._active_node_ids()

        if not ids:
            return

        # bucket so the confirmation surfaces what's interrupted
        building, testing, queued = [], [], []

        for nid in ids:
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            if n.build_state == BuildState.RUNNING:
                building.append(n.name)

            elif n.test_state == TestState.RUNNING:
                testing.append(n.name)

            else:
                queued.append(n.name)

        bullets: list[str] = []

        if building:
            bullets.append(
                f"{len(building)} building: " + ", ".join(building[:6])
                + (f"  (+{len(building) - 6} more)" if len(building) > 6 else "")
            )

        if testing:
            bullets.append(
                f"{len(testing)} testing: " + ", ".join(testing[:6])
                + (f"  (+{len(testing) - 6} more)" if len(testing) > 6 else "")
            )

        if queued:
            bullets.append(
                f"{len(queued)} queued: " + ", ".join(queued[:6])
                + (f"  (+{len(queued) - 6} more)" if len(queued) > 6 else "")
            )

        box = QW.QMessageBox(self)
        box.setWindowTitle("Stop all")
        box.setText(f"Cancel {len(ids)} active node(s)?")
        box.setInformativeText(
            "\n".join(bullets)
            + """\n\nIn-flight processes will receive a cancel signal and any pending queue entries will be dropped."""
        )

        # mirror the toolbar icon - both left-side and title-bar
        stop_icon = _icon("stop_all")
        pix = stop_icon.pixmap(48, 48)

        if not pix.isNull():
            box.setIconPixmap(pix)

        box.setWindowIcon(stop_icon)

        yes = box.addButton(f"Stop {len(ids)} node(s)", QW.QMessageBox.DestructiveRole)
        keep_btn = box.addButton("Keep running", QW.QMessageBox.RejectRole)
        _T.style_cancel_button(keep_btn)
        box.setDefaultButton(yes)
        box.exec()

        if box.clickedButton() is not yes:
            return

        for nid in list(ids):
            try:
                self._cancel_node(nid)

            except Exception:
                # one node's failure shouldn't block the rest
                continue

        self._log_action(f"stop-all cancelled {len(ids)} node(s)")

    def _on_reset_selected(self) -> None:
        if not self.project:
            return

        ids = self._selected_node_ids()

        if not ids:
            return

        if len(ids) == 1:
            self._on_ctx_reset_node(ids[0])
            return

        self._on_reset_nodes_batch(ids)

    def _runnable_node_ids(self) -> list[str]:
        # build needs a set, script needs a non-empty body;
        # group-output and manual-without-set are skipped
        if not self.project:
            return []

        out = []

        for n in self.project.nodes.values():
            if n.kind == NodeKind.BUILD:
                if not n.command_set:
                    continue

            elif n.kind == NodeKind.SCRIPT:
                if not (n.script or "").strip():
                    continue

            else:
                continue

            out.append(n.id)

        return out

    def _on_run_all_unran(self) -> None:
        if not self.project:
            return

        targets: list[str] = []

        for nid in self._runnable_node_ids():
            n = self.project.nodes[nid]

            if not is_ran(n):
                targets.append(nid)

        if not targets:
            QW.QMessageBox.information(
                self, "Run all unran",
                "Every runnable node has already been built."
            )
            return

        plan = RunPlan(planned=set(targets))
        self._run_plans.append(plan)
        self._mark_queued(plan)
        self._dispatch_plan(plan)

        self._refresh_status_summary()
        self._log_action(f"queued {len(targets)} unran node(s)")

    def _on_run_all(self) -> None:
        if not self.project:
            return

        targets = self._runnable_node_ids()

        if not targets:
            QW.QMessageBox.information(
                self,
                "Run all",
                """There are no runnable nodes (every node is manual or lacks a build set).""",
            )
            return

        if QW.QMessageBox.question(
            self,
            "Run all nodes?",
            f"""Re-run every runnable node ({len(targets)})? Each one's previously generated files will be deleted before it runs.""",
        ) != QW.QMessageBox.Yes:
            return

        plan = RunPlan(planned=set(targets))
        self._run_plans.append(plan)
        self._mark_queued(plan)
        self._dispatch_plan(plan)

        self._refresh_status_summary()
        self._log_action(f"forced re-run of {len(targets)} node(s)")

    def _on_test_all(self) -> None:
        if not self.project:
            return

        eligible = [
            n.id for n in self.project.nodes.values()
            if n.kind == NodeKind.BUILD
            and n.test_set
            and n.test_set in self.project.test_sets
            and is_ran(n)
            and not is_active(n)
        ]

        if not eligible:
            QW.QMessageBox.information(
                self,
                "Test all",
                """No node is ready to test — they need a configured test set and a successful build (or be manual).""",
            )
            return

        for nid in eligible:
            self._enqueue_test(nid)

        self._refresh_status_summary()
        self._log_action(f"queued tests for {len(eligible)} node(s)")

    def _on_run_nodes_batch(self, ids: list[str]) -> None:
        # one plan, one dialog for unran parents + previously-ran combined
        if not self.project or not ids:
            return

        # drop disabled / blocked nodes up front; single status message
        # lists who got skipped
        original_ids = list(ids)
        ids = []
        skipped_disabled: list[str] = []

        for nid in original_ids:
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            if self._node_blocked_by_disabled(n):
                skipped_disabled.append(n.name)
                continue

            ids.append(nid)

        if skipped_disabled:
            shown = ", ".join(skipped_disabled[:8])

            if len(skipped_disabled) > 8:
                shown += f" (+{len(skipped_disabled) - 8} more)"

            self.statusBar().showMessage(
                f"Skipped {len(skipped_disabled)} disabled/blocked "
                f"node(s): {shown}", 6000,
            )
            self._append_output(
                f"[disabled] skipped {len(skipped_disabled)} node(s): "
                f"{shown}\n"
            )

        if not ids:
            return

        sel_set = set(ids)
        outside_unran: set[str] = set()

        for nid in ids:
            for pid in self._unran_parent_ids(nid, exclude=sel_set):
                outside_unran.add(pid)

        # roll the per-node "rerun?" popups into one confirmation
        previously_ran_ids: list[str] = []

        for nid in ids:
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            if (
                n.last_exit_code is not None
                or bool(n.generated_files)
                or n.last_accuracy is not None
            ):
                previously_ran_ids.append(nid)

        if outside_unran or previously_ran_ids:
            blocks: list[str] = []

            if outside_unran:
                names = []

                for pid in outside_unran:
                    p = self.project.nodes.get(pid)
                    names.append(p.name if p else f"<missing {pid}>")

                bullet = "\n".join(f"  • {n}" for n in names[:10])

                if len(names) > 10:
                    bullet += f"\n  • … (+{len(names) - 10} more)"

                blocks.append(
                    """Some parents not in the selection have not been run yet:\n"""
                    + bullet
                )

            if previously_ran_ids:
                names = []

                for pid in previously_ran_ids:
                    p = self.project.nodes.get(pid)
                    names.append(p.name if p else f"<missing {pid}>")

                bullet = "\n".join(f"  • {n}" for n in names[:10])

                if len(names) > 10:
                    bullet += f"\n  • … (+{len(names) - 10} more)"

                blocks.append(
                    f"""{len(previously_ran_ids)} node(s) have already been run; their generated files will be deleted:\n"""
                    + bullet
                )

            text = "\n\n".join(blocks) + "\n\nProceed?"

            if QW.QMessageBox.question(self, "Run selected nodes", text) != QW.QMessageBox.Yes:
                return

        plan = RunPlan(planned=set(ids))
        self._run_plans.append(plan)
        self._mark_queued(plan)
        self._dispatch_plan(plan)

    def _selected_node_id(self) -> Optional[str]:
        ids = self._selected_node_ids()

        return ids[0] if ids else None

    def _selected_node_ids(self) -> list[str]:
        if not self.canvas:
            return []

        return [
            it.node.id for it in self.canvas.scene().selectedItems()
            if isinstance(it, NodeItem)
        ]

    def _on_selection_ids_changed(self, node_ids: list[str]) -> None:
        if self.inspector:
            self.inspector.set_nodes(list(node_ids))

        # per-node log tab opens / refocuses on single-node selection;
        # multi and zero leave existing tabs alone (user closes via X)
        if len(node_ids) == 1:
            self._set_node_log_tab(node_ids[0])

        self._refresh_selection_actions()

    def _refresh_selection_actions(self) -> None:
        if not getattr(self, "_a_run", None):
            return

        ids: list[str] = []

        if self.canvas is not None:
            try:
                ids = self._selected_node_ids()

            except Exception:
                ids = []

        has_sel = bool(ids)

        # multi-select still enables Run/Delete - toolbar handlers
        # route through the batch wrappers internally
        self._a_run.setEnabled(has_sel)
        self._a_del.setEnabled(has_sel)

        if hasattr(self, "_a_pick_build_set"):
            # scripts don't carry build/test sets; any script in the selection
            # disables the action so the shortcut is a hard no-op
            any_script = False

            if has_sel and self.project is not None:
                for nid in ids:
                    n = self.project.nodes.get(nid)

                    if n is not None and n.kind == NodeKind.SCRIPT:
                        any_script = True
                        break

            set_picker_ok = has_sel and not any_script

            self._a_pick_build_set.setEnabled(set_picker_ok)
            self._a_pick_test_set.setEnabled(set_picker_ok)

        # gate needs SOME viable target; batch path filters the rest
        can_test = False

        if has_sel and self.project is not None:
            for nid in ids:
                n = self.project.nodes.get(nid)

                if (
                    n is not None
                    and n.kind == NodeKind.BUILD
                    and is_ran(n)
                    and n.test_set
                    and n.test_set in self.project.test_sets
                    and not is_active(n)
                ):
                    can_test = True
                    break

        self._a_test_one.setEnabled(can_test)

        # Reset matters for any idle build node (generated files to wipe);
        # group-output has nothing to reset
        any_active = False
        any_resettable = False

        if has_sel and self.project is not None:
            for nid in ids:
                n = self.project.nodes.get(nid)

                if n is None:
                    continue

                if is_active(n):
                    any_active = True

                if n.kind == NodeKind.BUILD and not is_active(n):
                    any_resettable = True

        if hasattr(self, "_a_stop"):
            self._a_stop.setEnabled(any_active)

        if hasattr(self, "_a_reset"):
            self._a_reset.setEnabled(any_resettable)

        # stop-all is project-wide, not selection-driven
        if hasattr(self, "_a_stop_all"):
            active_total = len(self._active_node_ids())
            self._a_stop_all.setEnabled(active_total > 0)

            if active_total:
                self._a_stop_all.setToolTip(
                    f"Cancel every running / queued node ({active_total} active)"
                )

            else:
                self._a_stop_all.setToolTip(
                    "Cancel every running / queued node"
                )

        if hasattr(self, "_a_time"):
            can_time = False

            if len(ids) == 1 and self.project is not None:
                n = self.project.nodes.get(ids[0])

                if (
                    n is not None
                    and n.kind == NodeKind.BUILD
                    and not is_active(n)
                ):
                    can_time = True

            self._a_time.setEnabled(can_time)

        # enabled on any node OR comment selection - dialog subsets either
        if hasattr(self, "_a_export_selected"):
            sel_nodes, sel_comments = self._selected_graph_objects()
            has_any = bool(sel_nodes or sel_comments)
            self._a_export_selected.setEnabled(has_any)

            if has_any:
                bits = []

                if sel_nodes:
                    bits.append(
                        f"{len(sel_nodes)} node"
                        f"{'s' if len(sel_nodes) != 1 else ''}"
                    )

                if sel_comments:
                    bits.append(
                        f"{len(sel_comments)} comment"
                        f"{'s' if len(sel_comments) != 1 else ''}"
                    )

                self._a_export_selected.setToolTip(
                    "Export selected (" + " + ".join(bits) + ")"
                )

            else:
                self._a_export_selected.setToolTip(
                    """Export only the canvas's current selection (disabled — nothing selected)"""
                )

        if hasattr(self, "_a_copy"):
            self._a_copy.setEnabled(has_sel)

        if hasattr(self, "_a_dup"):
            self._a_dup.setEnabled(has_sel)

        if hasattr(self, "_a_paste"):
            self._a_paste.setEnabled(bool(self._node_clipboard))

        if hasattr(self, "_a_paste_group"):
            self._a_paste_group.setEnabled(bool(self._node_clipboard))

        # bulk rename blocked while any selected node is active
        if hasattr(self, "_a_bulk_rename"):
            can_rename = bool(ids)

            if can_rename and self.project is not None:
                for nid in ids:
                    n = self.project.nodes.get(nid)

                    if n is not None and is_active(n):
                        can_rename = False
                        break

            self._a_bulk_rename.setEnabled(can_rename)

        # debug shells: single selection + something to launch
        single_node = None

        if len(ids) == 1 and self.project is not None:
            single_node = self.project.nodes.get(ids[0])

        if hasattr(self, "_a_dbg_node_build"):
            can_build = False

            if single_node is not None:
                if single_node.kind == NodeKind.SCRIPT:
                    can_build = bool((single_node.script or "").strip())

                elif single_node.kind == NodeKind.BUILD:
                    can_build = bool(
                        single_node.command_set
                        and single_node.command_set in self.project.command_sets
                    )

            self._a_dbg_node_build.setEnabled(can_build)

        if hasattr(self, "_a_dbg_node_test"):
            can_test_dbg = False

            if (
                single_node is not None
                and single_node.kind == NodeKind.BUILD
                and single_node.test_set
                and single_node.test_set in self.project.test_sets
            ):
                can_test_dbg = True

            self._a_dbg_node_test.setEnabled(can_test_dbg)

    def _on_test_selected(self) -> None:
        ids = self._selected_node_ids()

        if not ids:
            return

        if len(ids) == 1:
            self._on_test_only(ids[0])
            return

        self._on_test_nodes_batch(ids)

    def _on_node_double_clicked(self, node_id: str) -> None:
        if self.inspector:
            self.inspector.set_node(node_id)

    def _on_node_modified(self, node_id: str) -> None:
        if self.canvas:
            self.canvas.update_node_item(node_id)

    def _on_parents_modified(self, node_id: str) -> None:
        if self.canvas:
            self.canvas.refresh_edges_for_node(node_id)

    def _refresh_inspector_files_only(self) -> None:
        if self.inspector:
            # narrow refresh - full set_nodes() would clobber live typing
            self.inspector.refresh_files_only()

        # drop generated-files preview caches; next paint disk-walks once
        if self.canvas:
            self.canvas.invalidate_preview_caches()

    def _save_positions(self) -> None:
        if self.project:
            self._save_view_state()
            self.project.save()

    # ---- editors ----

    def _on_edit_file_ids(self) -> None:
        if not self.project:
            return

        dlg = FileIDsDialog(self.project, self)

        if dlg.exec() == FileIDsDialog.Accepted:
            if self.inspector:
                self.inspector.refresh()

    def _on_edit_command_sets(self) -> None:
        if not self.project:
            return

        dlg = CommandSetsDialog(
            self.project, self, kind="command",
            history_pusher=self._push_sets_dialog_change,
        )

        if dlg.exec() == CommandSetsDialog.Accepted:
            if self.inspector:
                self.inspector.refresh_command_sets()
                self.inspector.refresh()

            if self.canvas:
                self.canvas.rebuild()

    def _on_edit_test_sets(self) -> None:
        if not self.project:
            return

        dlg = CommandSetsDialog(
            self.project, self, kind="test",
            history_pusher=self._push_sets_dialog_change,
        )

        if dlg.exec() == CommandSetsDialog.Accepted:
            if self.inspector:
                self.inspector.refresh_command_sets()
                self.inspector.refresh()

            if self.canvas:
                self.canvas.rebuild()

    def _push_sets_dialog_change(self, label: str, do_fn: Callable[[], None], undo_fn: Callable[[], None]) -> None:
        # else an undo restoring a deleted set wouldn't repaint
        # inspector dropdowns / canvas pills until the next selection change
        def _do() -> None:
            do_fn()
            self._refresh_after_sets_change()

        def _undo() -> None:
            undo_fn()
            self._refresh_after_sets_change()

        self._push_history(label, do_fn=_do, undo_fn=_undo)

    def _refresh_after_sets_change(self) -> None:
        if self.canvas:
            self.canvas.rebuild()

        if self.inspector:
            try:
                self.inspector.refresh_command_sets()
                self.inspector.refresh()

            except Exception:
                pass

    def _on_edit_globals(self) -> None:
        if not self.project:
            return

        dlg = GlobalResourcesDialog(self.project, self)
        dlg.exec()

        if self.inspector:
            self.inspector.refresh()

    def _on_edit_groups(self) -> None:
        # commits per-action; delete may have dropped group-output nodes
        if not self.project:
            return

        dlg = GroupsDialog(self.project, self)
        dlg.exec()

        if self.canvas:
            self.canvas.rebuild()

        if self.inspector:
            self.inspector.refresh()

        sv = getattr(self, "_state_events", None)

        if sv is not None:
            try:
                sv.refresh_status()

            except Exception:
                pass

    def _on_open_shared_folder(self) -> None:
        if not self.project:
            return

        gd = self.project.shared_dir()
        gd.mkdir(parents=True, exist_ok=True)
        QG.QDesktopServices.openUrl(QUrl.fromLocalFile(str(gd.resolve())))

    def _on_open_project_folder(self) -> None:
        if not self.project:
            return

        root = self.project.root

        try:
            root.mkdir(parents=True, exist_ok=True)

        except OSError:
            pass

        QG.QDesktopServices.openUrl(QUrl.fromLocalFile(str(root.resolve())))

    def _on_open_cleanup(self) -> None:
        if not self.project:
            return

        dlg = CleanupDialog(self.project, self)
        dlg.exec()

        # cleanup may have nuked generated_files / comments / set refs - refresh everything
        if self.canvas:
            self.canvas.rebuild()

        if self.inspector:
            self.inspector.refresh()

    def _on_edit_project_settings(self) -> None:
        if not self.project:
            return

        dlg = ProjectSettingsDialog(self.project, self)

        if dlg.exec() == ProjectSettingsDialog.Accepted:
            # group deletion may have dropped group-output nodes
            if self.canvas:
                self.canvas.rebuild()

            if self.inspector:
                self.inspector.refresh()

            # propagate edit-history depth without restarting
            if self._history is not None:
                self._history.set_max_depth(self.project.edit_history_depth)

            # trim run-history past the new cap
            try:
                for n in self.project.nodes.values():
                    _trim_run_history(self.project, n, int(self.project.run_history_depth))

            except Exception:
                pass

    # ---- drag & drop handlers ----

    def _mark_stale_with_self(self, node_id: str) -> None:
        # node + descendants demoted to OK_STALE on structural input
        # change (parents, self files) - last OK build no longer matches
        if self.project is None:
            return

        try:
            changed = self.project.mark_self_and_descendants_stale(node_id)

        except Exception:
            return

        if not changed:
            return

        if self.canvas:
            for cid in changed:
                self.canvas.update_node_item(cid)

        if self.inspector and any(
            cid in self.inspector._current_ids for cid in changed
        ):
            self.inspector.refresh()

    def _on_files_dropped_on_node(self, node_id: str, paths: list[str]) -> None:
        if not self.project:
            return

        node = self.project.nodes.get(node_id)

        if not node:
            return

        dest = self.project.node_dir(node)
        dest.mkdir(parents=True, exist_ok=True)
        errors = []

        for p in paths:
            src = Path(p)

            try:
                shutil.copy2(src, dest / src.name)

            except Exception as e:
                errors.append(f"{src.name}: {e}")

        if errors:
            QW.QMessageBox.warning(
                self,
                "Some files failed",
                "\n".join(errors),
            )

        self.statusBar().showMessage(
            f"Copied {len(paths) - len(errors)} file(s) into '{node.name}'", 3000
        )

        if self.inspector and node_id in self.inspector._current_ids:
            self.inspector.refresh()

        # invalidate the on-canvas preview cache so dropped files appear
        if self.canvas:
            self.canvas.update_node_item(node_id)

        # OK build no longer reflects on-disk inputs
        self._mark_stale_with_self(node_id)

    def _on_files_dropped_on_empty(self, paths: list[str]) -> None:
        if not self.project:
            return

        suggestion = Path(paths[0]).stem if paths else "new_node"
        name, ok = QW.QInputDialog.getText(
            self, "Create node from files",
            f"{len(paths)} file(s) dropped. New node name:",
            text=suggestion
        )

        if not ok or not name.strip():
            return

        name = name.strip()

        if any(n.name == name for n in self.project.nodes.values()):
            QW.QMessageBox.warning(self, "Exists", f"Node '{name}' already exists.")
            return

        node = Node(name=name, build_state=BuildState.MANUAL)

        try:
            self.project.add_node(node)

        except Exception as e:
            QW.QMessageBox.warning(self, "Add failed", str(e))
            return

        dest = self.project.node_dir(node)

        for p in paths:
            try:
                shutil.copy2(Path(p), dest / Path(p).name)

            except Exception:
                pass

        self.project.save()

        if self.canvas:
            self.canvas.add_node_item(node)
            self.canvas.select_node(node.id)

    # ---- edit history ----

    def _refresh_history_actions(self) -> None:
        h = self._history

        if h is None:
            self._a_undo.setEnabled(False); self._a_redo.setEnabled(False)
            self._a_undo.setText("Undo"); self._a_redo.setText("Redo")
            return

        self._a_undo.setEnabled(h.can_undo())
        self._a_redo.setEnabled(h.can_redo())
        self._a_undo.setText(
            f"Undo {h.next_undo_label()}" if h.can_undo() else "Undo"
        )
        self._a_redo.setText(
            f"Redo {h.next_redo_label()}" if h.can_redo() else "Redo"
        )

    def _on_undo(self) -> None:
        if self._history is None:
            return

        label = self._history.next_undo_label() or "edit"
        cmd = self._history.undo()

        if cmd is not None:
            self._log_action(f"undo: {label}")

    def _on_redo(self) -> None:
        if self._history is None:
            return

        label = self._history.next_redo_label() or "edit"
        cmd = self._history.redo()

        if cmd is not None:
            self._log_action(f"redo: {label}")

    def _push_history(self, label: str, do_fn: Callable[[], Any], undo_fn: Callable[[], Any]) -> None:
        # skipped while an undo/redo is in flight - else we'd capture
        # our own replay as a new edit
        if self._history is None or self._history.is_suspended():
            return

        self._history.push_done(FuncCommand(label, do_fn, undo_fn))
        self._log_action(label)

    def _on_begin_edit_group(self, label: str) -> None:
        if self._history is not None:
            self._history.begin_group(label)

    def _on_end_edit_group(self) -> None:
        if self._history is not None:
            self._history.end_group()

    def _on_inspector_edit(self, payload: dict[str, Any]) -> None:
        # payload shapes:
        #   attribute: {kind, node_id, label, old, new}
        #   parent:    {kind: "add_parent"|"remove_parent", node_id, parent_id, label}
        kind = payload.get("kind")
        nid = payload.get("node_id")

        if not kind or not nid or self.project is None:
            return

        label = payload.get("label") or kind

        if kind == "reorder_parents":
            old = list(payload.get("old", []))
            new = list(payload.get("new", []))

            def apply(order: list[str]) -> None:
                n = self.project.nodes.get(nid)

                if n is None:
                    return

                # filter to live ids - a parent may have been deleted
                # between capture and replay
                n.parent_ids = [p for p in order if p in self.project.nodes]
                self.project.save()

                if self.canvas:
                    self.canvas.refresh_edges_for_node(nid)

                if self.inspector and nid in self.inspector._current_ids:
                    self.inspector.refresh()

            self._push_history(
                label,
                do_fn=lambda v=new: apply(v),
                undo_fn=lambda v=old: apply(v),
            )
            # reorder shifts which parent wins for shared file IDs
            self._mark_stale_with_self(nid)
            return

        if kind in ("add_parent", "remove_parent"):
            parent_id = payload.get("parent_id")

            if not parent_id:
                return

            wp_key = f"{parent_id}->{nid}"
            # snapshot waypoints for removal so undo restores them; adds
            # don't need a snapshot (no waypoints on a fresh edge)
            wp_snapshot: list[list[float]] = []

            if kind == "remove_parent":
                wp_snapshot = [
                    list(p) for p in
                    self.project.edge_waypoints.get(wp_key, [])
                ]
                # inspector already dropped the parent_ids entry; mirror
                # the cleanup on edge_waypoints
                self.project.edge_waypoints.pop(wp_key, None)
                self.project.save()

            def add() -> None:
                n = self.project.nodes.get(nid)

                if n is None or parent_id in n.parent_ids:
                    return

                n.parent_ids.append(parent_id)

                if wp_snapshot:
                    self.project.edge_waypoints[wp_key] = [
                        list(p) for p in wp_snapshot
                    ]

                self.project.save()

                if self.canvas:
                    self.canvas.refresh_edges_for_node(nid)

                if self.inspector and nid in self.inspector._current_ids:
                    self.inspector.refresh()

            def remove() -> None:
                n = self.project.nodes.get(nid)

                if n is None or parent_id not in n.parent_ids:
                    return

                n.parent_ids = [p for p in n.parent_ids if p != parent_id]
                self.project.edge_waypoints.pop(wp_key, None)
                self.project.save()

                if self.canvas:
                    self.canvas.refresh_edges_for_node(nid)

                if self.inspector and nid in self.inspector._current_ids:
                    self.inspector.refresh()

            if kind == "add_parent":
                self._push_history(label, do_fn=add, undo_fn=remove)

            else:
                self._push_history(label, do_fn=remove, undo_fn=add)

            # parent set changed - cached OK build no longer reflects deps
            self._mark_stale_with_self(nid)
            return

        old = payload.get("old")
        new = payload.get("new")

        def apply_attr(value: Any) -> None:
            n = self.project.nodes.get(nid)

            if n is None:
                return

            if kind == "name":
                try:
                    self.project.rename_node(nid, value)

                except Exception:
                    return

                if self.canvas:
                    self.canvas.update_node_item(nid)

                if self.inspector:
                    self.inspector.refresh()

                self._sync_node_tab_title(nid)
                return

            if kind == "label":
                try:
                    self.project.set_node_label(nid, value)

                except Exception:
                    return

                # group changes can carry a side-effect rename - dest
                # already had a same-bare-name sibling, so set_node_label
                # retried with <old_label>_<bare>. Apply explicitly so
                # the on-disk folder lands where the model expects.
                target_name = (
                    payload.get("new_name") if value == new
                    else payload.get("old_name")
                )
                cur = self.project.nodes.get(nid)

                if (
                    target_name
                    and cur is not None
                    and cur.name != target_name
                ):
                    try:
                        self.project.rename_node(nid, target_name)

                    except Exception:
                        pass

                if self.canvas:
                    self.canvas.update_node_item(nid)

                if self.inspector:
                    self.inspector.refresh()

                self._sync_node_tab_title(nid)
                return

            setattr(n, kind, value)

            if self.canvas:
                self.canvas.update_node_item(nid)

            if self.inspector:
                self.inspector.refresh()

        self._push_history(
            label,
            do_fn=lambda v=new: (apply_attr(v), self.project.save()),
            undo_fn=lambda v=old: (apply_attr(v), self.project.save()),
        )

    def _on_node_moved(self, node_id: str, old_pos: QPointF, new_pos: QPointF) -> None:
        if self.project is None or node_id not in self.project.nodes:
            return

        def apply(p: QPointF) -> None:
            n = self.project.nodes.get(node_id)

            if n is None:
                return

            n.x, n.y = float(p.x()), float(p.y())
            item = self.canvas._node_items.get(node_id) if self.canvas else None

            if item is not None:
                # setPos shouldn't itself enqueue another commit
                item.setPos(n.x, n.y)

            if self.canvas:
                self.canvas.update_edges_for(node_id)

        self._push_history(
            "move node",
            do_fn=lambda p=new_pos: apply(p),
            undo_fn=lambda p=old_pos: apply(p),
        )

    # ---- run / cancel ----

    # ---- context-menu handlers (right-click on graph) ----

    def _on_create_node_at(self, scene_pos: QPointF, kind: str = NodeKind.BUILD) -> None:
        if not self.project:
            return

        if kind == NodeKind.GROUP_OUTPUT and not self.project.labels:
            QW.QMessageBox.information(
                self,
                "No groups",
                """Group resource nodes need a group. Create one in Project Settings → Groups first.""",
            )
            return

        preselected = []

        if self.canvas:
            for it in self.canvas.scene().selectedItems():
                if isinstance(it, NodeItem):
                    preselected.append(it.node.id)

        dlg = NewNodeDialog(
            self.project,
            self,
            preselected_parent_ids=preselected,
            kind=kind,
        )

        if dlg.exec() != NewNodeDialog.Accepted:
            return

        node = dlg.created_node()
        node.x, node.y = float(scene_pos.x()), float(scene_pos.y())

        try:
            self.project.add_node(node)

        except Exception as e:
            QW.QMessageBox.warning(self, "Add failed", str(e))
            return

        self.project.save()

        if self.canvas:
            self.canvas.add_node_item(node)
            # user clicked the exact spot - don't yank the viewport
            self.canvas.select_node(node.id, center=False)

        snapshot = {
            "name": node.name, "id": node.id,
            "x": node.x, "y": node.y,
            "comment": node.comment,
            "command_set": node.command_set,
            "test_set": node.test_set,
            "build_state": node.build_state,
            "test_state": node.test_state,
            "parent_ids": list(node.parent_ids),
            "passthrough": node.passthrough,
            "label": node.label,
            "kind": node.kind,
            # script-only fields - build/group ignore them on recreate
            "script": getattr(node, "script", ""),
            "script_interpreter": getattr(node, "script_interpreter", ""),
            "script_lock": getattr(node, "script_lock", ""),
        }
        self._push_history(
            f"add node '{node.path}'",
            do_fn=lambda s=snapshot: self._do_recreate_node(s),
            undo_fn=lambda i=node.id: self._do_remove_node(i),
        )

        if dlg.should_run():
            self._run_node(node.id)

    def _do_recreate_node(self, snap: dict[str, Any]) -> None:
        if self.project is None or snap["id"] in self.project.nodes:
            return

        n = Node(
            name=snap["name"], id=snap["id"], x=snap["x"], y=snap["y"],
            comment=snap["comment"], command_set=snap["command_set"],
            test_set=snap["test_set"],
            build_state=snap.get("build_state", BuildState.NEW),
            test_state=snap.get("test_state", TestState.NONE),
            parent_ids=list(snap["parent_ids"]),
            passthrough=snap["passthrough"], label=snap["label"],
            kind=snap.get("kind", NodeKind.BUILD),
            script=snap.get("script", ""),
            script_interpreter=snap.get("script_interpreter", ""),
            script_lock=snap.get("script_lock", ""),
        )

        try:
            self.project.add_node(n)

        except Exception:
            return

        self.project.save()

        if self.canvas:
            self.canvas.add_node_item(n)

    def _do_remove_node(self, node_id: str) -> None:
        if self.project is None:
            return

        # only called as the UNDO path of an "add" (dialog, paste, dup) -
        # must wipe the on-disk folder too, else undoing a duplicate
        # leaves orphan folders the next paste would collide with
        self.project.remove_node(node_id, delete_folder=True)
        self.project.save()

        if self.canvas:
            self.canvas.rebuild()

        if self.inspector:
            self.inspector.set_node(None)

        self._prune_orphaned_node_log_tabs()

    def _on_auto_layout(self) -> None:
        if not self.project or not self.canvas:
            return

        n_nodes = len(self.project.nodes)

        if n_nodes == 0:
            return

        if QW.QMessageBox.question(
            self, "Auto-layout?",
            f"Auto-layout will reposition <b>all {n_nodes} node(s)</b> "
            f"in the graph based on dependency depth.\n\n"
            f"This is undoable, but every node will move at once.\n\n"
            f"Continue?"
        ) != QW.QMessageBox.Yes:
            return

        # snapshot positions so the whole batch folds into one Undo
        old_positions = {
            nid: QPointF(n.x, n.y)
            for nid, n in self.project.nodes.items()
        }

        self.canvas.auto_layout()

        new_positions = {
            nid: QPointF(n.x, n.y)
            for nid, n in self.project.nodes.items()
        }

        if old_positions == new_positions:
            return

        if self._history is not None:
            self._history.begin_group(f"auto-layout ({n_nodes} nodes)")

        try:
            for nid, old_pos in old_positions.items():
                new_pos = new_positions.get(nid)

                if new_pos is None or old_pos == new_pos:
                    continue

                self._on_node_moved(nid, old_pos, new_pos)

        finally:
            if self._history is not None:
                self._history.end_group()

        self._log_action(f"auto-layout repositioned {n_nodes} node(s)")

    def _on_toggle_all_generated_previews(self, show: bool) -> None:
        # one undo group; group-resource nodes have no generated files
        if not self.project:
            return

        targets: list[str] = []

        for n in self.project.nodes.values():
            if n.kind == NodeKind.GROUP_OUTPUT:
                continue

            if bool(getattr(n, "show_generated_preview", False)) != show:
                targets.append(n.id)

        if not targets:
            return

        if self._history is not None:
            self._history.begin_group(
                f"{'show' if show else 'hide'} generated previews "
                f"({len(targets)} nodes)"
            )

        try:
            for nid in targets:
                self._on_toggle_generated_preview(nid)

        finally:
            if self._history is not None:
                self._history.end_group()

        self._log_action(
            f"{'showed' if show else 'hid'} generated previews "
            f"on {len(targets)} node(s)"
        )

    def _on_toggle_generated_preview(self, node_id: str) -> None:
        # NOT in the undo stack - a Ctrl+Z reversing a rename shouldn't
        # flicker the preview band as a side effect
        if not self.project:
            return

        n = self.project.nodes.get(node_id)

        if n is None or n.kind == NodeKind.GROUP_OUTPUT:
            return

        new_value = not bool(getattr(n, "show_generated_preview", False))
        n.show_generated_preview = new_value
        self.project.save()

        if self.canvas:
            self.canvas.update_node_item(node_id)

        verb = "showing" if new_value else "hiding"

        self._log_action(
            f"{verb} output files preview on '{n.name}'"
        )

    def _on_toggle_script_output(self, node_id: str) -> None:
        # same rationale as the generated-files toggle - not in undo
        if not self.project:
            return

        n = self.project.nodes.get(node_id)

        if n is None or n.kind != NodeKind.SCRIPT:
            return

        new_value = not bool(getattr(n, "show_script_output", True))
        n.show_script_output = new_value
        self.project.save()

        if self.canvas:
            self.canvas.update_node_item(node_id)

        verb = "showing" if new_value else "hiding"

        self._log_action(f"{verb} script output on '{n.name}'")

    def _on_ctx_open_folder(self, node_id: str) -> None:
        if not self.project:
            return

        n = self.project.nodes.get(node_id)

        if not n:
            return

        d = self.project.node_dir(n)
        d.mkdir(parents=True, exist_ok=True)
        QG.QDesktopServices.openUrl(QUrl.fromLocalFile(str(d.resolve())))

    def _on_ctx_add_files(self, node_id: str) -> None:
        if not self.project:
            return

        paths, _ = QW.QFileDialog.getOpenFileNames(self, "Add files to node")

        if paths:
            self._on_files_dropped_on_node(node_id, paths)

    def _on_ctx_edit_build_set(self, node_id: str) -> None:
        if not self.project:
            return

        n = self.project.nodes.get(node_id)
        target = n.command_set if n else None

        dlg = CommandSetsDialog(
            self.project, self, kind="command", select_id=target,
            history_pusher=self._push_sets_dialog_change,
        )

        if dlg.exec() == CommandSetsDialog.Accepted:
            if self.inspector:
                self.inspector.refresh_command_sets()
                self.inspector.refresh()

            if self.canvas:
                self.canvas.rebuild()

    def _on_ctx_set_build_set(self, node_id: str, set_id: str) -> None:
        if self.project is None:
            return

        n = self.project.nodes.get(node_id)

        if n is None:
            return

        old = n.command_set
        new = set_id or None

        if old == new:
            return

        n.command_set = new
        self.project.save()

        if self.canvas:
            self.canvas.update_node_item(node_id)

        if self.inspector and node_id in self.inspector._current_ids:
            self.inspector.refresh()

        def apply(v: Optional[str]) -> None:
            nn = self.project.nodes.get(node_id)

            if nn is None:
                return

            nn.command_set = v
            self.project.save()

            if self.canvas:
                self.canvas.update_node_item(node_id)

            if self.inspector and node_id in self.inspector._current_ids:
                self.inspector.refresh()

        self._push_history(
            "change build set",
            do_fn=lambda v=new: apply(v),
            undo_fn=lambda v=old: apply(v),
        )

    def _on_ctx_edit_test_set(self, node_id: str) -> None:
        if not self.project:
            return

        n = self.project.nodes.get(node_id)
        target = n.test_set if n else None

        dlg = CommandSetsDialog(
            self.project, self, kind="test", select_id=target,
            history_pusher=self._push_sets_dialog_change,
        )

        if dlg.exec() == CommandSetsDialog.Accepted:
            if self.inspector:
                self.inspector.refresh_command_sets()
                self.inspector.refresh()

            if self.canvas:
                self.canvas.rebuild()

    # ---- Add new build / test set (canvas right-click) ----------------
    # ask for name -> create empty set -> assign -> open editor; single-node only

    def _on_ctx_new_build_set(self, node_id: str) -> None:
        self._create_and_assign_set(node_id, kind="command")

    def _on_ctx_new_test_set(self, node_id: str) -> None:
        self._create_and_assign_set(node_id, kind="test")

    def _create_and_assign_set(self, node_id: str, *, kind: str) -> None:
        if not self.project:
            return

        n = self.project.nodes.get(node_id)

        if n is None:
            return

        target_dict = (
            self.project.test_sets if kind == "test"
            else self.project.command_sets
        )
        title = "New test set" if kind == "test" else "New build set"

        name, ok = QW.QInputDialog.getText(self, title, "Name:")

        if not ok:
            return

        name = (name or "").strip()

        if not name:
            return

        # mirrors CommandSetsDialog's existing-name validation
        existing = {cs.name for cs in target_dict.values()}

        if name in existing:
            QW.QMessageBox.warning(
                self,
                "Already exists",
                f"""A {'test' if kind == 'test' else 'build'} set named '{name}' already exists.""",
            )
            return

        cs = CommandSet(name=name, body="")
        target_dict[cs.id] = cs
        old_attr_value = (n.test_set if kind == "test" else n.command_set)

        if kind == "test":
            n.test_set = cs.id

        else:
            n.command_set = cs.id

        self.project.save()

        if self.canvas:
            self.canvas.update_node_item(node_id)

        if self.inspector:
            self.inspector.refresh_command_sets()

            if node_id in self.inspector._current_ids:
                self.inspector.refresh()

        def apply_assignment(value: Optional[str]) -> None:
            nn = self.project.nodes.get(node_id)

            if nn is None:
                return

            if kind == "test":
                nn.test_set = value

            else:
                nn.command_set = value

            self.project.save()

            if self.canvas:
                self.canvas.update_node_item(node_id)

            if self.inspector and node_id in self.inspector._current_ids:
                self.inspector.refresh()

        # history records the assignment only - undoing the creation
        # too would discard the body the user is about to write
        self._push_history(
            f"change {'test' if kind == 'test' else 'build'} set",
            do_fn=lambda v=cs.id: apply_assignment(v),
            undo_fn=lambda v=old_attr_value: apply_assignment(v),
        )

        dlg = CommandSetsDialog(
            self.project, self, kind=kind, select_id=cs.id
        )

        if dlg.exec() == CommandSetsDialog.Accepted:
            if self.inspector:
                self.inspector.refresh_command_sets()
                self.inspector.refresh()

    # ---- Fuzzy pickers (click on Build set / Test set parent) ---------

    def _on_ctx_pick_build_set(self, node_id: str) -> None:
        self._pick_set_for_node(node_id, kind="command")

    def _on_ctx_pick_test_set(self, node_id: str) -> None:
        self._pick_set_for_node(node_id, kind="test")

    def _pick_set_for_node(self, node_id: str, *, kind: str) -> None:
        if not self.project:
            return

        n = self.project.nodes.get(node_id)

        if n is None:
            return

        target_dict = (
            self.project.test_sets if kind == "test"
            else self.project.command_sets
        )

        # "(none)" sentinel - clear via the same list
        items: list[tuple[str, str]] = [("(none)", "")]
        items.extend(
            (cs.name, cs.id)
            for cs in sorted(
                target_dict.values(),
                key=lambda c: c.name.lower(),
            )
        )

        title = (
            "Pick test set for " if kind == "test"
            else "Pick build set for "
        ) + n.name
        current = (n.test_set if kind == "test" else n.command_set) or ""

        chosen = QuickPickerDialog.pick(
            items,
            parent=self,
            title=title,
            placeholder="Type a set name…",
            initial_value=current,
        )

        if chosen is None:
            return

        # route via the submenu handler so history / save / refresh match
        if kind == "test":
            self._on_ctx_set_test_set(node_id, chosen)

        else:
            self._on_ctx_set_build_set(node_id, chosen)

    # ---- bulk picker: Ctrl+Shift+E / Ctrl+Shift+T ----

    def _on_quick_pick_build_set(self) -> None:
        self._quick_pick_set_for_selected(kind="command")

    def _on_quick_pick_test_set(self) -> None:
        self._quick_pick_set_for_selected(kind="test")

    def _quick_pick_set_for_selected(self, *, kind: str) -> None:
        if self.project is None:
            return

        sets_label = "test" if kind == "test" else "build"
        ids = self._selected_node_ids()

        if not ids:
            QW.QMessageBox.information(
                self,
                "No selection",
                f"Select one or more nodes first, then press the "
                f"shortcut to set their {sets_label} set.",
            )
            return

        # scripts have no build/test set field; refuse the whole batch when
        # any script is selected so the shortcut is a hard no-op for them
        if any(
            (n := self.project.nodes.get(nid)) is not None
            and n.kind == NodeKind.SCRIPT
            for nid in ids
        ):
            return

        # common current set across selection - None when they differ
        current_vals = {
            (n.test_set if kind == "test" else n.command_set) or ""
            for nid in ids
            for n in (self.project.nodes.get(nid),)
            if n is not None
        }
        common_current = (
            next(iter(current_vals)) if len(current_vals) == 1 else None
        )

        dlg = QuickSetPickerDialog(
            self.project,
            kind=kind,
            initial_id=common_current,
            selected_node_ids=ids,
            parent=self,
        )

        if dlg.exec() != QuickSetPickerDialog.Accepted:
            return

        chosen = dlg.chosen_id

        if chosen is None:
            return

        new_value: str | None = chosen or None
        sets_label = "test" if kind == "test" else "build"

        # snapshot per-node old values so undo restores them precisely
        snapshots: list[tuple[str, str | None]] = []

        for nid in ids:
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            old = (n.test_set if kind == "test" else n.command_set) or None

            if old == new_value:
                continue

            snapshots.append((nid, old))

        if not snapshots and dlg.created_id() is None:
            return

        def _apply(value: str | None) -> None:
            if self.project is None:
                return

            for nid, _ in snapshots:
                nn = self.project.nodes.get(nid)

                if nn is None:
                    continue

                if kind == "test":
                    nn.test_set = value
                else:
                    nn.command_set = value

            self.project.save()

            if self.canvas:
                for nid, _ in snapshots:
                    self.canvas.update_node_item(nid)

            if self.inspector:
                self.inspector.refresh_command_sets()
                self.inspector.refresh()

        def _restore() -> None:
            if self.project is None:
                return

            for nid, old in snapshots:
                nn = self.project.nodes.get(nid)

                if nn is None:
                    continue

                if kind == "test":
                    nn.test_set = old
                else:
                    nn.command_set = old

            self.project.save()

            if self.canvas:
                for nid, _ in snapshots:
                    self.canvas.update_node_item(nid)

            if self.inspector:
                self.inspector.refresh_command_sets()
                self.inspector.refresh()

        if snapshots:
            _apply(new_value)
            self._push_history(
                f"change {sets_label} set on {len(snapshots)} node(s)",
                do_fn=lambda v=new_value: _apply(v),
                undo_fn=_restore,
            )

        # newly-created set has an empty body; pop the full editor so the
        # user can fill it in immediately
        if dlg.created_id() is not None:
            self.project.save()

            if self.inspector:
                self.inspector.refresh_command_sets()

            ed = CommandSetsDialog(
                self.project, self, kind=kind, select_id=dlg.created_id(),
                history_pusher=self._push_sets_dialog_change,
            )

            if ed.exec() == CommandSetsDialog.Accepted:
                if self.inspector:
                    self.inspector.refresh_command_sets()
                    self.inspector.refresh()

    # ---- conversion state helpers ----

    # fields touched by any Build<->Script conversion - adding here
    # threads it through both directions via _snapshot_/_apply_state
    _CONVERSION_FIELDS: tuple[str, ...] = (
        "kind", "script", "script_interpreter", "script_lock",
        "command_set", "test_set",
        "env_vars", "script_vars",
        "build_state", "test_state",
        "last_exit_code", "last_test_exit_code", "last_accuracy",
        "generated_files", "test_generated_files",
    )

    def _snapshot_node_conversion_state(self, node: Node) -> dict[str, Any]:
        # dicts/lists deep-copied so the snapshot survives later mutation
        snap: dict[str, Any] = {}

        for key in self._CONVERSION_FIELDS:
            val = getattr(node, key)

            if isinstance(val, dict):
                snap[key] = dict(val)

            elif isinstance(val, list):
                snap[key] = list(val)

            else:
                snap[key] = val

        return snap

    def _apply_node_conversion_state(self, node_id: str, state: dict[str, Any]) -> None:
        if self.project is None:
            return

        node = self.project.nodes.get(node_id)

        if node is None:
            return

        for key in self._CONVERSION_FIELDS:
            if key in state:
                val = state[key]

                if isinstance(val, dict):
                    setattr(node, key, dict(val))

                elif isinstance(val, list):
                    setattr(node, key, list(val))

                else:
                    setattr(node, key, val)

        self.project.save()

        if self.canvas:
            self.canvas.update_node_item(node_id)
            # kind flip changes pill row count + silhouette - rebuild for fresh geometry
            self.canvas.rebuild()

        if self.inspector:
            self.inspector.set_node(node_id)

    def _prompt_lock_reconciliation(
        self,
        *,
        node_name: str,
        cs_name: str,
        script_lock: str,
        existing_lock: str,
    ) -> str:
        # returns: "keep_existing" | "use_script_lock" | "cancel"
        box = QW.QMessageBox(self)
        box.setWindowTitle("Lock mismatch")
        box.setIcon(QW.QMessageBox.Warning)
        box.setText(
            f"Script node <b>{node_name}</b> uses lock "
            f"<b>{script_lock or '(none)'}</b>, but the build set "
            f"<b>{cs_name}</b> uses "
            f"<b>{existing_lock or '(none)'}</b>."
        )
        # surface how many other nodes share this set so the user
        # knows whether overwriting is local or project-wide
        users = sum(1 for n in self.project.nodes.values()
                    if n.command_set is not None
                    and self.project.command_sets.get(n.command_set) is not None
                    and self.project.command_sets[n.command_set].name == cs_name)
        info_bits = [
            """Pick how the converted node should be locked. <i>Keep build set's lock</i> is usually right — it honours the existing pool the set is part of.""",
        ]

        if users > 1:
            info_bits.append(
                f"""<br><b>Note:</b> {users} node(s) already reference this build set; the <i>Use script's lock</i> option will change the lock on all of them."""
            )

        box.setInformativeText("<br>".join(info_bits))

        btn_keep = box.addButton(
            f"Keep build set's lock ({existing_lock or 'none'})",
            QW.QMessageBox.AcceptRole,
        )
        btn_overwrite = box.addButton(
            f"Use script's lock ({script_lock or 'none'})",
            QW.QMessageBox.ActionRole,
        )
        btn_cancel = box.addButton(
            "Cancel — pick a different build set",
            QW.QMessageBox.RejectRole,
        )
        _T.style_cancel_button(btn_cancel)
        box.setDefaultButton(btn_keep)
        box.exec()

        clicked = box.clickedButton()

        if clicked is btn_overwrite:
            return "use_script_lock"

        if clicked is btn_cancel:
            return "cancel"

        return "keep_existing"

    def _collect_descendants(self, root_id: str) -> list[str]:
        # BFS, excluding root and group-output nodes
        if self.project is None:
            return []

        out: list[str] = []
        seen: set[str] = {root_id}
        frontier: list[str] = [root_id]

        while frontier:
            cur = frontier.pop(0)

            for child in self.project.nodes.values():
                if child.kind == NodeKind.GROUP_OUTPUT:
                    continue

                if child.id in seen:
                    continue

                if cur in (getattr(child, "parent_ids", []) or []):
                    seen.add(child.id)
                    out.append(child.id)
                    frontier.append(child.id)

        return out

    def _collect_ancestors(self, root_id: str) -> list[str]:
        # used when enabling - a node can't usefully run while an
        # ancestor is still disabled
        if self.project is None:
            return []

        out: list[str] = []
        seen: set[str] = {root_id}
        frontier: list[str] = [root_id]

        while frontier:
            cur = frontier.pop(0)
            n = self.project.nodes.get(cur)

            if n is None:
                continue

            for pid in (getattr(n, "parent_ids", []) or []):
                if pid in seen:
                    continue

                p = self.project.nodes.get(pid)

                if p is None or p.kind == NodeKind.GROUP_OUTPUT:
                    continue

                seen.add(pid)
                out.append(pid)
                frontier.append(pid)

        return out

    def _on_toggle_disabled(self, node_id: str) -> None:
        # disable cascades to descendants, enable cascades back to
        # ancestors; whole cascade lands as one history group
        if self.project is None:
            return

        node = self.project.nodes.get(node_id)

        if node is None or node.kind == NodeKind.GROUP_OUTPUT:
            return

        if is_active(node):
            QW.QMessageBox.information(
                self, "Cannot toggle while running",
                f"Cancel '{node.name}' before changing its enabled state.",
            )
            return

        old = bool(getattr(node, "disabled", False))
        new = not old

        # snapshot each cascade node's prior state - an already-disabled
        # descendant should NOT come back enabled on undo
        if new:
            cascade_ids = self._collect_descendants(node_id)

        else:
            cascade_ids = self._collect_ancestors(node_id)

        # active nodes can't be safely toggled mid-run
        actively_running: list[str] = []
        ids_to_flip: list[tuple[str, bool]] = [(node_id, old)]

        for nid in cascade_ids:
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            if is_active(n):
                actively_running.append(n.name)
                continue

            cur = bool(getattr(n, "disabled", False))

            if cur != new:
                ids_to_flip.append((nid, cur))

        if actively_running:
            shown = ", ".join(actively_running[:6])

            if len(actively_running) > 6:
                shown += f" (+{len(actively_running) - 6} more)"

            self.statusBar().showMessage(
                f"Skipped {len(actively_running)} running node(s): "
                f"{shown}", 5000,
            )

        def apply_one(nid: str, value: bool) -> None:
            n = self.project.nodes.get(nid)

            if n is None or n.kind == NodeKind.GROUP_OUTPUT:
                return

            n.disabled = value

            if self.canvas:
                self.canvas.update_node_item(nid)
                # repaint edges so they pick up the source-disabled fade
                self.canvas.refresh_edges_for_node(nid)

        def apply_all(target_value: bool) -> None:
            for nid, _prev in ids_to_flip:
                apply_one(nid, target_value)

            self.project.save()

            if self.inspector:
                self.inspector.refresh()

        def undo_all() -> None:
            for nid, prev in ids_to_flip:
                apply_one(nid, prev)

            self.project.save()

            if self.inspector:
                self.inspector.refresh()

        apply_all(new)

        cascade_count = len(ids_to_flip) - 1
        verb = "disable" if new else "enable"

        if cascade_count > 0:
            label = (f"{verb} '{node.name}' "
                      f"(+{cascade_count} {'descendant' if new else 'ancestor'}"
                      f"{'s' if cascade_count != 1 else ''})")

        else:
            label = f"{verb} '{node.name}'"

        self._push_history(
            label,
            do_fn=lambda v=new: apply_all(v),
            undo_fn=undo_all,
        )

    def _on_set_disabled_many(self, node_ids: list[str], disabled: bool) -> None:
        # bulk version of _on_toggle_disabled - same cascade rules,
        # union'd across the selection, one history group
        if self.project is None or not node_ids:
            return

        target = bool(disabled)

        # union so a node referenced from multiple seeds flips once
        cascade_seen: set[str] = set()

        for nid in node_ids:
            n = self.project.nodes.get(nid)

            if n is None or n.kind == NodeKind.GROUP_OUTPUT:
                continue

            cascade_seen.add(nid)
            related = (self._collect_descendants(nid) if target
                        else self._collect_ancestors(nid))
            cascade_seen.update(related)

        # keep only nodes whose state must change; snapshot prior
        # value for undo; active nodes skipped with a status note
        ids_to_flip: list[tuple[str, bool]] = []
        actively_running: list[str] = []

        for nid in cascade_seen:
            n = self.project.nodes.get(nid)

            if n is None or n.kind == NodeKind.GROUP_OUTPUT:
                continue

            if is_active(n):
                actively_running.append(n.name)
                continue

            cur = bool(getattr(n, "disabled", False))

            if cur != target:
                ids_to_flip.append((nid, cur))

        if actively_running:
            shown = ", ".join(actively_running[:6])

            if len(actively_running) > 6:
                shown += f" (+{len(actively_running) - 6} more)"

            self.statusBar().showMessage(
                f"Skipped {len(actively_running)} running node(s): "
                f"{shown}", 5000,
            )

        if not ids_to_flip:
            return

        def apply_one(nid: str, value: bool) -> None:
            n = self.project.nodes.get(nid)

            if n is None or n.kind == NodeKind.GROUP_OUTPUT:
                return

            n.disabled = value

            if self.canvas:
                self.canvas.update_node_item(nid)
                self.canvas.refresh_edges_for_node(nid)

        def apply_all(target_value: bool) -> None:
            for nid, _prev in ids_to_flip:
                apply_one(nid, target_value)

            self.project.save()

            if self.inspector:
                self.inspector.refresh()

        def undo_all() -> None:
            for nid, prev in ids_to_flip:
                apply_one(nid, prev)

            self.project.save()

            if self.inspector:
                self.inspector.refresh()

        apply_all(target)

        # node_ids = selection size; ids_to_flip = what actually
        # changed (selection + cascade − skipped)
        verb = "disable" if target else "enable"
        cascade_extra = len(ids_to_flip) - len(
            [nid for nid in node_ids if nid in self.project.nodes
             and self.project.nodes[nid].kind != NodeKind.GROUP_OUTPUT]
        )
        label = (
            f"{verb} {len(node_ids)} node(s)"
            + (f" (+{cascade_extra} {'descendant' if target else 'ancestor'}"
                f"{'s' if cascade_extra != 1 else ''})"
                if cascade_extra > 0 else "")
        )

        self._push_history(
            label,
            do_fn=lambda v=target: apply_all(v),
            undo_fn=undo_all,
        )

    def _on_convert_to_script(self, node_id: str) -> None:
        """Bake the build-set body + env_vars + script_vars into an inline body. Expansion is one-shot."""
        if not self.project:
            return

        node = self.project.nodes.get(node_id)

        if node is None or node.kind != NodeKind.BUILD:
            return

        if is_active(node):
            return

        cs = (self.project.command_sets.get(node.command_set)
              if node.command_set else None)

        if cs is None:
            before = self._snapshot_node_conversion_state(node)
            after = dict(before)
            after.update({
                "kind": NodeKind.SCRIPT,
                "script": "",
                "script_interpreter": Interpreter.WSL_BASH,
                "script_lock": "",
                "command_set": None,
                "test_set": None,
                "env_vars": {},
                "script_vars": {},
                "build_state": BuildState.NEW,
                "test_state": TestState.NONE,
                "last_exit_code": None,
                "last_test_exit_code": None,
                "last_accuracy": None,
                "generated_files": [],
                "test_generated_files": [],
            })
            self._apply_node_conversion_state(node_id, after)
            self._push_history(
                f"convert '{node.name}' to script node",
                do_fn=lambda nid=node_id, s=after:
                    self._apply_node_conversion_state(nid, s),
                undo_fn=lambda nid=node_id, s=before:
                    self._apply_node_conversion_state(nid, s),
            )
            return

        if node.test_set:
            test_name = ""
            ts = self.project.test_sets.get(node.test_set)

            if ts is not None:
                test_name = ts.name

            msg = (
                f"This node currently has a test set"
                + (f" (<b>{test_name}</b>)" if test_name else "")
                + """. Script nodes don't have a test phase, so the test set will be cleared from this node during conversion.<br><br>Continue?"""
            )

            if not _icon_confirm(
                self,
                "Drop test set on convert?",
                msg,
                "new_script",
                confirm_label="Convert",
                destructive=True,
            ):
                return

        interpreter = cs.interpreter or Interpreter.WSL_BASH
        prefix_lines: list[str] = []

        if node.env_vars:
            for k in sorted(node.env_vars.keys()):
                v = node.env_vars[k]

                if interpreter == Interpreter.WINDOWS_CMD:
                    prefix_lines.append(f"set {k}={v}")

                else:
                    safe = v.replace("'", "'\\''")
                    prefix_lines.append(f"export {k}='{safe}'")

        body = cs.body or ""

        if node.script_vars:
            for k, v in node.script_vars.items():
                body = body.replace("{@" + k + "}", v)

        if prefix_lines:
            new_script = "\n".join(prefix_lines) + "\n\n" + body

        else:
            new_script = body

        before = self._snapshot_node_conversion_state(node)
        after = dict(before)
        after.update({
            "kind": NodeKind.SCRIPT,
            "script": new_script,
            "script_interpreter": interpreter,
            "script_lock": (getattr(cs, "lock", "") or ""),
            "command_set": None,
            "test_set": None,
            "env_vars": {},
            "script_vars": {},
            "build_state": BuildState.NEW,
            "test_state": TestState.NONE,
            "last_exit_code": None,
            "last_test_exit_code": None,
            "last_accuracy": None,
            "generated_files": [],
            "test_generated_files": [],
        })

        self._apply_node_conversion_state(node_id, after)
        self._push_history(
            f"convert '{node.name}' to script node",
            do_fn=lambda nid=node_id, s=after:
                self._apply_node_conversion_state(nid, s),
            undo_fn=lambda nid=node_id, s=before:
                self._apply_node_conversion_state(nid, s),
        )

    def _on_convert_to_build(self, node_id: str) -> None:
        if not self.project:
            return

        node = self.project.nodes.get(node_id)

        if node is None or node.kind != NodeKind.SCRIPT:
            return

        if is_active(node):
            return

        interpreter = node.script_interpreter or Interpreter.WSL_BASH

        if not (node.script or "").strip():
            before = self._snapshot_node_conversion_state(node)
            after = dict(before)
            after.update({
                "kind": NodeKind.BUILD,
                "command_set": None,
                "script": "",
                "script_lock": "",
                "build_state": BuildState.NEW,
                "test_state": TestState.NONE,
                "last_exit_code": None,
                "last_test_exit_code": None,
                "last_accuracy": None,
                "generated_files": [],
                "test_generated_files": [],
            })
            self._apply_node_conversion_state(node_id, after)
            self._push_history(
                f"convert '{node.name}' to build node",
                do_fn=lambda nid=node_id, s=after:
                    self._apply_node_conversion_state(nid, s),
                undo_fn=lambda nid=node_id, s=before:
                    self._apply_node_conversion_state(nid, s),
            )
            return

        candidates = [
            cs for cs in self.project.command_sets.values()
            if (cs.interpreter or Interpreter.WSL_BASH) == interpreter
        ]

        if not candidates:
            QW.QMessageBox.information(
                self,
                "No matching build sets",
                f"""There are no build sets configured for the <b>{interpreter}</b> interpreter — create one in Project ▸ Build sets first.""",
            )
            return

        dlg = ConvertToBuildDialog(self.project, node, candidates, self)

        # Shiboken raises AttributeError on instance lookup of class constants
        if dlg.exec() != QW.QDialog.Accepted:
            return

        chosen_id = dlg.chosen_command_set_id()

        if not chosen_id:
            return

        script_lock = (getattr(node, "script_lock", "") or "").strip()
        chosen_cs = self.project.command_sets.get(chosen_id)
        existing_lock = (getattr(chosen_cs, "lock", "") or "").strip() \
            if chosen_cs is not None else ""

        if chosen_cs is not None and script_lock != existing_lock:
            decision = self._prompt_lock_reconciliation(
                node_name=node.name,
                cs_name=chosen_cs.name,
                script_lock=script_lock,
                existing_lock=existing_lock,
            )

            if decision == "cancel":
                return self._on_convert_to_build(node_id)

            if decision == "use_script_lock":
                chosen_cs.lock = script_lock

                if (
                    script_lock
                    and script_lock not in self.project.locks
                ):
                    self.project.locks.append(script_lock)

        before = self._snapshot_node_conversion_state(node)
        after = dict(before)
        after.update({
            "kind": NodeKind.BUILD,
            "command_set": chosen_id,
            "script": "",
            "script_lock": "",
            "build_state": BuildState.NEW,
            "test_state": TestState.NONE,
            "last_exit_code": None,
            "last_test_exit_code": None,
            "last_accuracy": None,
            "generated_files": [],
            "test_generated_files": [],
        })

        chosen = self.project.command_sets.get(chosen_id)
        label = (f"convert '{node.name}' to build node"
                 + (f" using '{chosen.name}'" if chosen else ""))

        self._apply_node_conversion_state(node_id, after)
        self._push_history(
            label,
            do_fn=lambda nid=node_id, s=after:
                self._apply_node_conversion_state(nid, s),
            undo_fn=lambda nid=node_id, s=before:
                self._apply_node_conversion_state(nid, s),
        )

    def _on_ctx_popout_script(self, node_id: str) -> None:
        if not self.project or not self.canvas or not self.inspector:
            return

        n = self.project.nodes.get(node_id)

        if n is None or n.kind != NodeKind.SCRIPT:
            return

        self.canvas.select_node(node_id, center=False)
        self.inspector.set_node(node_id)
        self.inspector._on_script_popout()

    def _on_ctx_view_script_output(self, node_id: str) -> None:
        if not self.project or not self.inspector:
            return

        n = self.project.nodes.get(node_id)

        if n is None or n.kind != NodeKind.SCRIPT:
            return

        if self.canvas:
            self.canvas.select_node(node_id, center=False)

        self.inspector.set_node(node_id)
        self.inspector._on_open_script_output()

    def _on_ctx_set_test_set(self, node_id: str, set_id: str) -> None:
        if self.project is None:
            return

        n = self.project.nodes.get(node_id)

        if n is None:
            return

        old = n.test_set
        new = set_id or None

        if old == new:
            return

        n.test_set = new
        self.project.save()

        if self.canvas:
            self.canvas.update_node_item(node_id)

        if self.inspector and node_id in self.inspector._current_ids:
            self.inspector.refresh()

        def apply(v: Optional[str]) -> None:
            nn = self.project.nodes.get(node_id)

            if nn is None:
                return

            nn.test_set = v
            self.project.save()

            if self.canvas:
                self.canvas.update_node_item(node_id)

            if self.inspector and node_id in self.inspector._current_ids:
                self.inspector.refresh()

        self._push_history(
            "change test set",
            do_fn=lambda v=new: apply(v),
            undo_fn=lambda v=old: apply(v),
        )

    def _on_ctx_new_label_for_nodes(self, node_ids: list[str]) -> None:
        if self.project is None:
            return

        ids = [i for i in (node_ids or []) if i in self.project.nodes]

        if not ids:
            return

        name, ok = QW.QInputDialog.getText(
            self, "Add group",
            "Group prefix (letters, digits, underscores):",
        )

        if not ok:
            return

        name = (name or "").strip()

        if not name:
            return

        # validate up front so a bad name never half-lands in history
        if name in self.project.labels:
            existed_before = True

        else:
            existed_before = False

            try:
                self.project.validate_label(name)

            except ValueError as e:
                QW.QMessageBox.warning(self, "Cannot add group", str(e))
                return

        prior_labels: dict[str, str] = {}

        for nid in ids:
            n = self.project.nodes.get(nid)

            if n is not None:
                prior_labels[nid] = n.label

        if self._history is not None:
            self._history.begin_group(f"add group '{name}' and assign")

        try:
            if not existed_before:
                def _do_add(p: str = name) -> None:
                    if p not in self.project.labels:
                        try:
                            self.project.add_label(p)

                        except ValueError:
                            pass

                def _undo_add(p: str = name) -> None:
                    if p in self.project.labels:
                        try:
                            self.project.remove_label(p)

                        except (ValueError, OSError):
                            pass

                _do_add()
                self.project.save()
                self._push_history(
                    f"add group '{name}'",
                    do_fn=_do_add, undo_fn=_undo_add,
                )

            for nid in ids:
                if prior_labels.get(nid) != name:
                    self._on_ctx_set_label(nid, name)

        finally:
            if self._history is not None:
                self._history.end_group()

    def _on_ctx_set_label(self, node_id: str, label: str) -> None:
        if self.project is None:
            return

        n = self.project.nodes.get(node_id)

        if n is None or n.label == label:
            return

        old_label = n.label
        old_name = n.name

        try:
            self.project.set_node_label(node_id, label, auto_rename=True)

        except (ValueError, OSError) as e:
            QW.QMessageBox.warning(self, "Cannot apply label", str(e))
            return

        new_name = n.name
        self.project.save()

        if self.canvas:
            self.canvas.update_node_item(node_id)

        if self.inspector and node_id in self.inspector._current_ids:
            self.inspector.refresh()

        self._sync_node_tab_title(node_id)

        def apply(target_label: str, target_name: str) -> None:
            try:
                self.project.set_node_label(node_id, target_label)

            except (ValueError, OSError):
                return

            cur = self.project.nodes.get(node_id)

            if cur is not None and cur.name != target_name:
                try:
                    self.project.rename_node(node_id, target_name)

                except (ValueError, OSError):
                    pass

            self.project.save()

            if self.canvas:
                self.canvas.update_node_item(node_id)

            if self.inspector and node_id in self.inspector._current_ids:
                self.inspector.refresh()

            self._sync_node_tab_title(node_id)

        self._push_history(
            "change group",
            do_fn=lambda: apply(label, new_name),
            undo_fn=lambda: apply(old_label, old_name),
        )

    def _on_ctx_add_dependency(self, child_id: str, parent_id: str) -> None:
        if self.project is None:
            return

        child = self.project.nodes.get(child_id)

        if child is None or parent_id in child.parent_ids:
            return

        if self.project._would_create_cycle(child_id, parent_id):
            QW.QMessageBox.warning(
                self, "Cannot add parent",
                "That dependency would create a cycle."
            )
            return

        child.parent_ids.append(parent_id)
        self.project.save()

        if self.canvas:
            self.canvas.refresh_edges_for_node(child_id)

        if self.inspector and child_id in self.inspector._current_ids:
            self.inspector.refresh()

        self._mark_stale_with_self(child_id)

        def add() -> None:
            n = self.project.nodes.get(child_id)

            if n is None or parent_id in n.parent_ids:
                return

            n.parent_ids.append(parent_id)
            self.project.save()

            if self.canvas:
                self.canvas.refresh_edges_for_node(child_id)

        def remove() -> None:
            n = self.project.nodes.get(child_id)

            if n is None or parent_id not in n.parent_ids:
                return

            n.parent_ids = [p for p in n.parent_ids if p != parent_id]
            self.project.save()

            if self.canvas:
                self.canvas.refresh_edges_for_node(child_id)

        self._push_history("add dependency", do_fn=add, undo_fn=remove)

    def _on_dependencies_delete_requested(self, pairs: list[tuple[str, str]]) -> None:
        if self.project is None or not pairs:
            return

        if self._history is not None and len(pairs) > 1:
            self._history.begin_group(f"remove {len(pairs)} dependencies")

        try:
            for child_id, parent_id in pairs:
                self._on_ctx_remove_dependency(child_id, parent_id)

        finally:
            if self._history is not None and len(pairs) > 1:
                self._history.end_group()

    PLACEHOLDER_COMMENT_TEXT: str = "Your comment here..."

    def _on_create_comment_rect(self, rect: QC.QRectF) -> None:
        if self.project is None:
            return

        cmt = Comment(
            text=self.PLACEHOLDER_COMMENT_TEXT,
            x=float(rect.x()), y=float(rect.y()),
            w=float(rect.width()), h=float(rect.height()),
        )

        self.project.comments.append(cmt)
        self.project.save()

        if self.canvas:
            self.canvas.add_comment_item(cmt)
            self.canvas.start_edit_comment(cmt.id)

    def _on_create_comment_at(self, scene_pos: QPointF, as_zone: bool) -> None:
        if self.project is None:
            return

        text = self.PLACEHOLDER_COMMENT_TEXT

        if as_zone:
            cmt = Comment(text=text, x=float(scene_pos.x()),
                           y=float(scene_pos.y()),
                           w=240.0, h=160.0)

        else:
            cmt = Comment(text=text, x=float(scene_pos.x()),
                           y=float(scene_pos.y()))

        self.project.comments.append(cmt)
        self.project.save()

        if self.canvas:
            self.canvas.add_comment_item(cmt)
            self.canvas.start_edit_comment(cmt.id)

    def _on_comment_edited(self, comment_id: str) -> None:
        if self.project is None:
            return

        self.project.save()

        if self.inspector and getattr(
            self.inspector, "_current_comment_id", None
        ) == comment_id:
            self.inspector.set_comment(comment_id)

    def _on_comment_text_committed(
        self, comment_id: str, old: str, new: str,
    ) -> None:
        self._push_comment_edit(
            "edit comment", comment_id, "text", old, new,
        )

    def _on_comment_edit_committed(self, payload: dict[str, Any]) -> None:
        kind = payload.get("kind")
        cid = payload.get("comment_id")

        if not kind or not cid or self.project is None:
            return

        attr = "text" if kind == "comment_text" else "color"
        self._push_comment_edit(
            payload.get("label") or kind,
            cid, attr, payload.get("old"), payload.get("new"),
        )

    def _on_comment_moved(self, comment_id: str, old_pos: QPointF, new_pos: QPointF) -> None:
        if self.project is None:
            return

        def find() -> Optional[Comment]:
            for c in self.project.comments:
                if c.id == comment_id:
                    return c

            return None

        def apply(p: QPointF) -> None:
            c = find()

            if c is None:
                return

            c.x, c.y = float(p.x()), float(p.y())
            self.project.save()

            if self.canvas:
                it = self.canvas._comment_items.get(comment_id)

                if it is not None:
                    it.setPos(c.x, c.y)

        self._push_history(
            "move comment",
            do_fn=lambda p=new_pos: apply(p),
            undo_fn=lambda p=old_pos: apply(p),
        )

    def _on_comment_resized(self, comment_id: str, old_rect: QC.QRectF, new_rect: QC.QRectF) -> None:
        # rect carries pos + size so undo restores both
        if self.project is None:
            return

        def find() -> Optional[Comment]:
            for c in self.project.comments:
                if c.id == comment_id:
                    return c

            return None

        def apply(r: QC.QRectF) -> None:
            c = find()

            if c is None:
                return

            c.x, c.y = float(r.x()), float(r.y())
            c.w, c.h = float(r.width()), float(r.height())
            self.project.save()

            if self.canvas:
                it = self.canvas._comment_items.get(comment_id)

                if it is not None:
                    it.prepareGeometryChange()
                    it.setPos(c.x, c.y)
                    it.update()

        self._push_history(
            "resize comment",
            do_fn=lambda r=new_rect: apply(r),
            undo_fn=lambda r=old_rect: apply(r),
        )

    def _push_comment_edit(
        self, label: str, comment_id: str, attr: str, old: Any, new: Any,
    ) -> None:
        if self.project is None or old == new:
            return

        def find() -> Optional[Comment]:
            for c in self.project.comments:
                if c.id == comment_id:
                    return c

            return None

        def apply(value: Any) -> None:
            c = find()

            if c is None:
                return

            setattr(c, attr, value)
            self.project.save()

            if self.canvas:
                self.canvas.update_comment_item(comment_id)

            if self.inspector and getattr(
                self.inspector, "_current_comment_id", None
            ) == comment_id:
                self.inspector.set_comment(comment_id)

        self._push_history(
            label,
            do_fn=lambda v=new: apply(v),
            undo_fn=lambda v=old: apply(v),
        )

    def _on_comment_selection_changed(self, ids: list[str]) -> None:
        try:
            self._refresh_selection_actions()

        except Exception:
            pass

        if not self.inspector:
            return

        if len(ids) == 1:
            self.inspector.set_comment(ids[0])

        elif self.inspector._current_comment_id is not None:
            self.inspector.set_comment(None)

    def _on_inspector_comment_modified(self, comment_id: str) -> None:
        if self.canvas:
            self.canvas.update_comment_item(comment_id)

    def _on_comments_delete_requested(self, ids: list[str]) -> None:
        if self.project is None or not ids:
            return

        kept = []

        for c in self.project.comments:
            if c.id in ids:
                if self.canvas:
                    self.canvas.remove_comment_item(c.id)

            else:
                kept.append(c)

        self.project.comments = kept
        self.project.save()

    def _on_ctx_remove_dependency(self, child_id: str, parent_id: str) -> None:
        if self.project is None:
            return

        child = self.project.nodes.get(child_id)

        if child is None or parent_id not in child.parent_ids:
            return

        wp_key = f"{parent_id}->{child_id}"
        wp_snapshot = [list(p) for p in
                        self.project.edge_waypoints.get(wp_key, [])]

        child.parent_ids = [p for p in child.parent_ids if p != parent_id]
        self.project.edge_waypoints.pop(wp_key, None)
        self.project.save()

        if self.canvas:
            self.canvas.refresh_edges_for_node(child_id)

        if self.inspector and child_id in self.inspector._current_ids:
            self.inspector.refresh()

        self._mark_stale_with_self(child_id)

        def add() -> None:
            n = self.project.nodes.get(child_id)

            if n is None or parent_id in n.parent_ids:
                return

            n.parent_ids.append(parent_id)

            if wp_snapshot:
                self.project.edge_waypoints[wp_key] = [
                    list(p) for p in wp_snapshot
                ]

            self.project.save()

            if self.canvas:
                self.canvas.refresh_edges_for_node(child_id)

        def remove() -> None:
            n = self.project.nodes.get(child_id)

            if n is None or parent_id not in n.parent_ids:
                return

            n.parent_ids = [p for p in n.parent_ids if p != parent_id]
            self.project.edge_waypoints.pop(wp_key, None)
            self.project.save()

            if self.canvas:
                self.canvas.refresh_edges_for_node(child_id)

        self._push_history("remove dependency", do_fn=remove, undo_fn=add)

    def _on_waypoints_committed(self, key: str, old: list[list[float]], new: list[list[float]]) -> None:
        if self.project is None or self.canvas is None or self._history is None:
            return

        # closures must not see later list mutations
        old_copy = [list(p) for p in old]
        new_copy = [list(p) for p in new]

        if old_copy == new_copy:
            return

        if not old_copy:
            label = "add waypoint"

        elif not new_copy:
            label = "remove waypoint"

        else:
            label = "move waypoint"

        self._push_history(
            label,
            do_fn=lambda: self.canvas._apply_waypoints(key, new_copy),
            undo_fn=lambda: self.canvas._apply_waypoints(key, old_copy),
        )

    def _on_rename_node(self, node_id: str) -> None:
        if not self.project:
            return

        n = self.project.nodes.get(node_id)

        if n is None:
            return

        new_name, ok = QW.QInputDialog.getText(
            self, f"Rename '{n.path}'",
            "New name (letters, digits, underscores):",
            text=n.name,
        )

        if not ok:
            return

        new_name = new_name.strip()

        if not new_name or new_name == n.name:
            return

        old_name = n.name

        try:
            self.project.rename_node(node_id, new_name)

        except Exception as e:
            QW.QMessageBox.warning(self, "Rename failed", str(e))
            return

        self.project.save()

        if self.canvas:
            self.canvas.update_node_item(node_id)

        if self.inspector and node_id in self.inspector._current_ids:
            self.inspector.refresh()

        self._push_history(
            "rename node",
            do_fn=lambda: self._apply_rename(node_id, new_name),
            undo_fn=lambda: self._apply_rename(node_id, old_name),
        )

    def _apply_rename(self, node_id: str, name: str) -> None:
        if not self.project:
            return

        try:
            self.project.rename_node(node_id, name)

        except Exception:
            return

        self.project.save()

        if self.canvas:
            self.canvas.update_node_item(node_id)

        if self.inspector and node_id in self.inspector._current_ids:
            self.inspector.refresh()

        self._sync_node_tab_title(node_id)

    def _sync_node_tab_title(self, node_id: str) -> None:
        tabs = getattr(self, "_output_tabs", None)

        if tabs is None or self.project is None:
            return

        view = self._node_log_views.get(node_id)

        if view is None:
            return

        idx = tabs.indexOf(view)

        if idx < 0:
            return

        node = self.project.nodes.get(node_id)

        if node is None:
            return

        tabs.setTabText(idx, node.path)

    def _on_node_state_changed_for_log(
        self,
        node_id: str,
        old_b: str,
        old_t: str,
        new_b: str,
        new_t: str,
    ) -> None:
        sv = getattr(self, "_state_events", None)

        if sv is not None:
            sv.record_event(node_id, old_b, old_t, new_b, new_t)

        try:
            self._refresh_tab_indicators()

        except Exception:
            pass

    def _on_find_node(self) -> None:
        if not self.project or not self.canvas:
            return

        if not self.project.nodes:
            return

        dlg = FindNodeDialog(self.project, self)
        dlg.node_chosen.connect(self._on_focus_node)

        dlg.exec()

    def _on_focus_node(self, node_id: str) -> None:
        if not self.canvas or not self.project:
            return

        if node_id not in self.project.nodes:
            return

        self.canvas.focus_node(node_id)

    def _on_inspector_delete(self, node_id: str) -> None:
        self._on_ctx_delete_node(node_id)

    def _on_ctx_delete_node(self, node_id: str) -> None:
        if not self.canvas or not self.project:
            return

        sel_ids = self._selected_node_ids()

        if node_id in sel_ids and len(sel_ids) > 1:
            self._on_delete_nodes_batch(sel_ids)
            return

        self.canvas.select_node(node_id, center=False)
        self._on_delete_node()

    def _on_ctx_reset_node(self, node_id: str) -> None:
        if not self.project:
            return

        n = self.project.nodes.get(node_id)

        if not n:
            return

        if is_active(n):
            QW.QMessageBox.information(
                self, "Reset",
                "Wait until the node finishes (or cancel it) before resetting."
            )
            return

        if not _icon_confirm(
            self, "Reset",
            f"Reset '{n.name}'?",
            "reset",
            informative=(
                """Generated files will be deleted from disk and run state (status, accuracy, exit code) will be cleared."""
            ),
            confirm_label="Reset",
            destructive=True,
        ):
            return

        try:
            self.project.reset_node(node_id)

        except Exception as e:
            QW.QMessageBox.warning(self, "Reset failed", str(e))
            return

        self.project.save()

        if self.canvas:
            self.canvas.update_node_item(node_id)

        if self.inspector and node_id in self.inspector._current_ids:
            self.inspector.refresh()

        if self._history is not None:
            self._history.clear()

        self._log_action(f"reset '{n.name}'")

    # ---- run scheduling ----

    def _unran_parent_ids(self, node_id: str, *, exclude: set[str] | None = None) -> list[str]:
        if self.project is None:
            return []

        n = self.project.nodes.get(node_id)

        if n is None:
            return []

        excl = exclude or set()
        out = []

        for pid in n.parent_ids:
            if pid in excl:
                continue

            p = self.project.nodes.get(pid)

            if p is None:
                continue

            if not is_ran(p):
                out.append(pid)

        return out

    def _confirm_unran_parents(self, child_node: Node, missing_parent_ids: list[str]) -> bool:
        names = []

        for pid in missing_parent_ids:
            p = self.project.nodes.get(pid)
            names.append(p.name if p else f"<missing {pid}>")

        bullet = "\n".join(f"  • {n}" for n in names[:10])

        if len(names) > 10:
            bullet += f"\n  • … (+{len(names) - 10} more)"

        return _icon_confirm(
            self, "Run with unran parents?",
            f"'{child_node.name}' depends on parents that have not "
            f"been run yet.",
            "run",
            informative=(
                f"{bullet}\n\nRunning anyway may fail or "
                f"produce stale results."
            ),
            confirm_label="Run anyway",
        )

    def _on_test_nodes_batch(self, ids: list[str]) -> None:
        if not self.project:
            return

        eligible = []
        skipped = []

        for nid in ids:
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            if is_active(n):
                skipped.append(n.name)
                continue

            if self._node_blocked_by_disabled(n):
                skipped.append(n.name + " (disabled)")
                continue

            if not is_ran(n):
                skipped.append(n.name + " (not ran)")
                continue

            if not (n.test_set and n.test_set in self.project.test_sets):
                skipped.append(n.name + " (no test set)")
                continue

            eligible.append(nid)

        if not eligible:
            QW.QMessageBox.information(
                self, "Run tests",
                "None of the selected nodes are ready to test."
            )
            return

        if skipped and len(skipped) <= 8:
            self._append_output(
                "[batch test] skipping: " + ", ".join(skipped) + "\n"
            )

        for nid in eligible:
            self._enqueue_test(nid)

    def _on_reset_nodes_batch(self, ids: list[str]) -> None:
        if not self.project or not ids:
            return

        active = [
            self.project.nodes[i].name for i in ids
            if i in self.project.nodes
            and is_active(self.project.nodes[i])
        ]

        if active:
            QW.QMessageBox.information(
                self, "Reset",
                f"These selected nodes are active and were skipped:\n  "
                + "\n  ".join(active)
            )

        targets = [
            i for i in ids
            if i in self.project.nodes
            and not is_active(self.project.nodes[i])
        ]

        if not targets:
            return

        names = [self.project.nodes[i].name for i in targets[:8]]
        more = "" if len(targets) <= 8 else f" (+{len(targets) - 8} more)"

        if not _icon_confirm(
            self, "Reset",
            f"Reset {len(targets)} node(s)?",
            "reset",
            informative=(
                "  • " + "\n  • ".join(names) + more
                + """\n\nGenerated files will be deleted from disk and run state (status, accuracy, exit code) will be cleared."""
            ),
            confirm_label="Reset all",
            destructive=True,
        ):
            return

        total_removed = 0

        for nid in targets:
            try:
                total_removed += self.project.reset_node(nid)

            except Exception as e:
                QW.QMessageBox.warning(
                    self,
                    "Reset failed",
                    f"{self.project.nodes[nid].name}: {e}",
                )

        self.project.save()

        if self.canvas:
            for nid in targets:
                self.canvas.update_node_item(nid)

        if self.inspector:
            self.inspector.refresh()

        if self._history is not None:
            self._history.clear()

        self.statusBar().showMessage(
            f"Reset {len(targets)} node(s); removed {total_removed} file(s)",
            4000,
        )

        self._log_action(
            f"reset {len(targets)} node(s) "
            f"({total_removed} generated file(s) removed)"
        )

    def _on_bulk_rename_selected(self) -> None:
        if not self.canvas:
            return

        ids = self._selected_node_ids()

        if not ids:
            return

        self._on_bulk_rename(ids)

    def _on_bulk_rename(self, ids: list[str]) -> None:
        if not self.project:
            return

        live = [nid for nid in ids if nid in self.project.nodes]

        if len(live) < 1:
            return

        active_names = [
            self.project.nodes[nid].name for nid in live
            if is_active(self.project.nodes[nid])
        ]

        if active_names:
            QW.QMessageBox.information(
                self, "Nodes busy",
                "Cannot rename while these node(s) are running:\n  • "
                + "\n  • ".join(active_names[:8]),
            )
            return

        dlg = BulkRenameDialog(self.project, live, self)

        if dlg.exec() != QW.QDialog.Accepted:
            return

        plan = dlg.plan()

        if not plan:
            return

        # plan list already filters no-op rows
        before = [(nid, self.project.nodes[nid].name)
                  for nid in (p[0] for p in plan)]

        def _apply(rename_list: list[tuple[str, str]]) -> None:
            failures: list[str] = []

            for nid, new_name in rename_list:
                node = self.project.nodes.get(nid)

                if node is None:
                    continue

                if node.name == new_name:
                    continue

                try:
                    self.project.rename_node(nid, new_name)

                except Exception as e:
                    failures.append(f"{node.name}: {e}")

            self.project.save()

            if self.canvas:
                self.canvas.rebuild()

            if self.inspector:
                self.inspector.refresh()

            if failures:
                QW.QMessageBox.warning(
                    self, "Some renames failed",
                    "The following nodes could not be renamed:\n  • "
                    + "\n  • ".join(failures[:10]),
                )

        self._push_history(
            f"bulk rename {len(plan)} node(s)",
            do_fn=lambda v=list(plan): _apply(v),
            undo_fn=lambda v=list(before): _apply(v),
        )

        _apply(plan)

    def _on_delete_nodes_batch(self, ids: list[str]) -> None:
        if not self.project or not ids:
            return

        valid = [i for i in ids if i in self.project.nodes]

        if not valid:
            return

        group_ids = [i for i in valid
                     if self.project.nodes[i].kind == NodeKind.GROUP_OUTPUT]
        build_ids = [i for i in valid if i not in group_ids]
        names = [self.project.nodes[i].name for i in valid[:10]]
        more = "" if len(valid) <= 10 else f" (+{len(valid) - 10} more)"

        if not build_ids:
            if not _icon_confirm(
                self, "Delete group resource nodes",
                f"Delete {len(valid)} group resource node(s)?",
                "delete",
                informative="  • " + "\n  • ".join(names) + more,
                confirm_label="Delete",
                destructive=True,
            ):
                return

            for nid in valid:
                try:
                    self.project.remove_node(nid, delete_folder=False)

                except Exception as e:
                    QW.QMessageBox.warning(
                        self, "Delete failed",
                        f"{self.project.nodes[nid].name if nid in self.project.nodes else nid}: {e}"
                    )

            self.project.save()

            if self.canvas:
                self.canvas.rebuild()

            if self.inspector:
                self.inspector.set_node(None)

            self._prune_orphaned_node_log_tabs()
            return

        box = QW.QMessageBox(self)
        box.setWindowTitle("Delete nodes")
        box.setText(f"Delete {len(valid)} node(s)?")

        del_icon = _icon("delete")
        del_pix = del_icon.pixmap(48, 48)

        if not del_pix.isNull():
            box.setIconPixmap(del_pix)

        if not del_icon.isNull():
            box.setWindowIcon(del_icon)

        info = "\n  • " + "\n  • ".join(names) + more

        if group_ids:
            info += (
                f"""\n\n{len(group_ids)} of those are group resource node(s) — they have no folder; the choice below applies only to the other {len(build_ids)} build node(s)."""
            )

        info += "\n\nWhat should happen to their folders on disk?"
        box.setInformativeText(info)

        keep_btn = box.addButton(
            "Delete nodes, keep folders",
            QW.QMessageBox.AcceptRole,
        )
        del_btn = box.addButton(
            "Delete nodes and folders",
            QW.QMessageBox.DestructiveRole,
        )
        cancel_btn = box.addButton("Cancel", QW.QMessageBox.RejectRole)
        _T.style_cancel_button(cancel_btn)
        box.exec()

        clicked = box.clickedButton()

        if clicked is cancel_btn:
            return

        delete_folder = clicked is del_btn

        if delete_folder and self._history is not None:
            self._history.clear()

        for nid in valid:
            try:
                is_group = (nid in group_ids)
                self.project.remove_node(
                    nid,
                    delete_folder=(delete_folder and not is_group),
                )

            except Exception as e:
                QW.QMessageBox.warning(
                    self, "Delete failed",
                    f"{self.project.nodes[nid].name if nid in self.project.nodes else nid}: {e}"
                )

        self.project.save()

        if self.canvas:
            self.canvas.rebuild()

        if self.inspector:
            self.inspector.set_node(None)

        self._prune_orphaned_node_log_tabs()

        self._log_action(
            f"deleted {len(valid)} node(s)"
            + (" (and folders)" if delete_folder else "")
        )

    def _on_test_only(self, node_id: str) -> None:
        if not self.project:
            return

        node = self.project.nodes.get(node_id)

        if node is None:
            return

        if not is_ran(node):
            QW.QMessageBox.information(
                self,
                "Test only",
                """This node hasn't been built yet. Run the build first (or mark it manual) before invoking Test.""",
            )
            return

        if not node.test_set or node.test_set not in self.project.test_sets:
            QW.QMessageBox.information(
                self,
                "Test only",
                "This node has no configured test set.",
            )
            return

        if node_id in self._runners:
            QW.QMessageBox.information(
                self,
                "Already running",
                "This node is already running.",
            )
            return

        prior_ok = (node.test_state == TestState.OK
                    and node.last_accuracy is not None)

        if prior_ok:
            box = QW.QMessageBox(self)
            box.setWindowTitle("Re-run test?")
            box.setText(f"'{node.name}' already has a passing test result.")
            box.setInformativeText(
                f"""Last accuracy: {node.last_accuracy:.2f}%\n\nRe-running will delete the test-generated files (build outputs are kept) and clear the saved accuracy before running again."""
            )

            test_icon = _icon("test")
            test_pix = test_icon.pixmap(48, 48)

            if not test_pix.isNull():
                box.setIconPixmap(test_pix)

            if not test_icon.isNull():
                box.setWindowIcon(test_icon)

            yes = box.addButton("Re-run test", QW.QMessageBox.AcceptRole)
            cancel_btn = box.addButton("Cancel", QW.QMessageBox.RejectRole)
            _T.style_cancel_button(cancel_btn)
            box.setDefaultButton(yes)
            box.exec()

            if box.clickedButton() is not yes:
                return

        self._enqueue_test(node_id)

        self._log_action(f"queued test for '{node.name}'")

    def _on_run_group_parents(self, node_id: str) -> None:
        # group-output can't run itself - this runs every ancestor of
        # every group-output node sharing this tag
        if not self.project:
            return

        n = self.project.nodes.get(node_id)

        if n is None or n.kind != NodeKind.GROUP_OUTPUT or not n.label:
            return

        targets: set[str] = set()

        for g in self.project.nodes.values():
            if g.kind == NodeKind.GROUP_OUTPUT and g.label == n.label:
                targets.update(collect_unran_ancestors(
                    self.project, g.id,
                    force_all=False, exclude_target=True,
                ))

        if not targets:
            QW.QMessageBox.information(
                self, "Run group parents",
                f"Nothing to run — every parent feeding group "
                f"'{n.label}' is already up to date."
            )
            return

        plan = RunPlan(planned=targets)
        self._run_plans.append(plan)
        self._mark_queued(plan)
        self._dispatch_plan(plan)

    def _on_run_parents_only(self, node_id: str) -> None:
        """Run ancestors that need running, stop before the target itself."""
        if not self.project:
            return

        target = self.project.nodes.get(node_id)

        if (
            target is not None
            and self._node_blocked_by_disabled(target)
        ):
            self._notify_disabled_block(target)
            return

        ancestors = collect_unran_ancestors(
            self.project, node_id, force_all=False, exclude_target=True
        )

        if not ancestors:
            QW.QMessageBox.information(
                self,
                "Run parents",
                """Nothing to run — all parents are already up to date (or none of them have a build set).""",
            )
            return

        plan = RunPlan(planned=set(ancestors))
        self._run_plans.append(plan)
        self._mark_queued(plan)
        self._dispatch_plan(plan)

    def _on_run_with_parents(self, node_id: str, force_all: bool) -> None:
        if not self.project:
            return

        node = self.project.nodes.get(node_id)

        if node is None:
            return

        if self._node_blocked_by_disabled(node):
            self._notify_disabled_block(node)
            return

        ancestors = collect_unran_ancestors(
            self.project, node_id, force_all=force_all
        )

        if not ancestors:
            return

        if not force_all:
            target_in_plan = set(ancestors)
            outside_unran = self._unran_parent_ids(
                node_id, exclude=target_in_plan
            )

            if outside_unran:
                node = self.project.nodes.get(node_id)

                if node and not self._confirm_unran_parents(node, outside_unran):
                    return

        plan = RunPlan(planned=set(ancestors))
        self._run_plans.append(plan)
        self._mark_queued(plan)
        self._dispatch_plan(plan)

    def _mark_queued(self, plan: RunPlan) -> None:
        if self.project is None:
            return

        for nid in plan.planned:
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            if n.build_state in (BuildState.RUNNING, BuildState.QUEUED):
                continue

            if n.kind == NodeKind.SCRIPT:
                if not (n.script or "").strip():
                    continue

            elif not n.command_set:
                continue

            n.build_state = BuildState.QUEUED

            if self.canvas:
                self.canvas.update_node_item(nid)

        try:
            self._refresh_taskbar_progress()

        except Exception:
            pass

    def _dispatch_plan(self, plan: RunPlan) -> None:
        if self.project is None:
            return

        if plan.failed:
            # plan.inflight includes cap-queued nodes the dispatcher pre-marked;
            # demote them back so cancel_remaining() picks them up - else they
            # stay stranded inflight in the plan and a later drain dispatches them
            for nid in list(plan.inflight):
                if nid not in self._runners:
                    plan.inflight.discard(nid)

            cancelled = plan.cancel_remaining()

            for cid in cancelled:
                n = self.project.nodes.get(cid)

                if n is not None and n.build_state == BuildState.QUEUED:
                    n.build_state = BuildState.NEW

                    if self.canvas:
                        self.canvas.update_node_item(cid)

                    if self.inspector and cid in self.inspector._current_ids:
                        self.inspector.refresh()

                while cid in self._build_queue:
                    self._build_queue.remove(cid)

            if cancelled:
                names = ", ".join(
                    self.project.nodes[i].name for i in cancelled
                    if i in self.project.nodes
                )
                self._append_output(
                    f"\n[plan] cancelled remaining nodes after failure: "
                    f"{names}\n"
                )

            try:
                self._run_plans.remove(plan)

            except ValueError:
                pass

            self._drain_build_queue()
            return

        for nid in get_ready_nodes(self.project, plan):
            if nid in self._runners:
                plan.mark_inflight(nid)
                continue

            plan.mark_inflight(nid)
            self._run_node(nid, _bypass_unran_check=True)

    def _on_finished_for_plans(self, node_id: str, success: bool) -> None:
        for plan in list(self._run_plans):
            if node_id in plan.planned:
                plan.mark_finished(node_id, success)

                if plan.is_done():
                    self._run_plans.remove(plan)

                else:
                    self._dispatch_plan(plan)

        if success:
            stale_ids = self.project.mark_descendants_stale(node_id)

            if self.canvas:
                for sid in stale_ids:
                    self.canvas.update_node_item(sid)

    # ---- copy / paste / duplicate ----

    def _serialize_node(self, node: Node) -> dict[str, Any]:
        return {
            "id": node.id,
            "name": node.name,
            "comment": node.comment,
            "command_set": node.command_set,
            "test_set": node.test_set,
            "passthrough": bool(node.passthrough),
            "label": node.label,
            "kind": node.kind,
            "x": float(node.x), "y": float(node.y),
            "parent_ids": list(node.parent_ids),
            "script": getattr(node, "script", ""),
            "script_interpreter": getattr(node, "script_interpreter", ""),
            "script_lock": getattr(node, "script_lock", ""),
        }

    def _copy_selected_nodes(self) -> int:
        if not self.canvas or not self.project:
            return 0

        ids = self._selected_node_ids()

        if not ids:
            return 0

        nodes = [self.project.nodes[i] for i in ids if i in self.project.nodes]
        self._node_clipboard = [self._serialize_node(n) for n in nodes]
        self._refresh_selection_actions()

        if self.canvas:
            self.canvas.set_clipboard_has_content(bool(self._node_clipboard))

        return len(self._node_clipboard)

    def _on_copy_nodes(self) -> None:
        n = self._copy_selected_nodes()

        if n:
            self.statusBar().showMessage(f"Copied {n} node(s)", 2500)

    def _on_paste_nodes_under_cursor(self) -> None:
        # cursor pos -> scene coords; fall back to viewport centre
        if not self.canvas:
            return

        global_pt = QG.QCursor.pos()
        view_pt = self.canvas.mapFromGlobal(global_pt)

        if not self.canvas.viewport().rect().contains(view_pt):
            view_pt = self.canvas.viewport().rect().center()

        scene_pt = self.canvas.mapToScene(view_pt)
        self._on_paste_nodes_at(scene_pt)

    # chained _copy retries: bar -> bar_copy -> bar_copy_copy -> ...
    PASTE_COPY_SUFFIX_RETRIES: int = 5

    def _on_paste_nodes_at(
        self,
        scene_pos: QPointF,
        force_label: Optional[str] = None,
        copy_suffix_mode: str = "always",
    ) -> None:
        """Paste the clipboard at scene_pos. copy_suffix_mode is "always" (always _copy) or "on_collision" (rename-or-fail)."""
        if not self.project or not self.canvas or not self._node_clipboard:
            return

        orig_xs = [n["x"] for n in self._node_clipboard]
        orig_ys = [n["y"] for n in self._node_clipboard]
        cx = sum(orig_xs) / len(orig_xs)
        cy = sum(orig_ys) / len(orig_ys)
        dx = float(scene_pos.x()) - cx
        dy = float(scene_pos.y()) - cy

        used_pairs = {
            (n.label, n.name)
            for n in self.project.nodes.values()
        }

        if copy_suffix_mode == "on_collision":
            preflight_used: set[tuple[str, str]] = set(used_pairs)

            for spec in self._node_clipboard:
                base = spec["name"]
                target_label = (
                    force_label
                    if force_label is not None
                    else spec.get("label", "")
                )

                if (
                    spec.get("kind") == NodeKind.GROUP_OUTPUT
                    and not target_label
                ):
                    continue

                picked: Optional[str] = None
                candidates = [base] + [
                    base + "_copy" * i
                    for i in range(1, self.PASTE_COPY_SUFFIX_RETRIES + 1)
                ]

                for cand in candidates:
                    if (target_label, cand) not in preflight_used:
                        picked = cand
                        break

                if picked is None:
                    QW.QMessageBox.warning(
                        self, "Paste failed",
                        f"Cannot paste '{base}' into "
                        f"'{target_label or '(ungrouped)'}': every "
                        f"_copy retry up to "
                        f"{self.PASTE_COPY_SUFFIX_RETRIES} levels is "
                        f"already taken. Free up a name and try again."
                    )
                    return

                preflight_used.add((target_label, picked))

        new_ids: list[str] = []
        # two-pass create-then-link so a copied parent has its new id
        # before any copied child references it
        id_remap: dict[str, str] = {}

        for spec in self._node_clipboard:
            base = spec["name"]
            target_label = (
                force_label
                if force_label is not None
                else spec.get("label", "")
            )

            if (
                spec.get("kind") == NodeKind.GROUP_OUTPUT
                and not target_label
            ):
                continue

            if copy_suffix_mode == "on_collision":
                candidates = [base] + [
                    base + "_copy" * i
                    for i in range(1, self.PASTE_COPY_SUFFIX_RETRIES + 1)
                ]
                name = next(
                    cand for cand in candidates
                    if (target_label, cand) not in used_pairs
                )

            else:
                name = f"{base}_copy"
                i = 2

                while (target_label, name) in used_pairs:
                    name = f"{base}_copy_{i}"; i += 1

            used_pairs.add((target_label, name))
            n = Node(
                name=name,
                x=spec["x"] + dx, y=spec["y"] + dy,
                comment=spec.get("comment", ""),
                command_set=spec.get("command_set"),
                test_set=spec.get("test_set"),
                passthrough=bool(spec.get("passthrough", False)),
                label=target_label,
                kind=spec.get("kind", NodeKind.BUILD),
                script=spec.get("script", ""),
                script_interpreter=spec.get("script_interpreter", ""),
                script_lock=spec.get("script_lock", ""),
                build_state=(
                    BuildState.NEW
                    if (
                        spec.get("kind") == NodeKind.SCRIPT
                        or spec.get("command_set")
                    )
                    else BuildState.MANUAL
                ),
            )

            try:
                self.project.add_node(n)

            except Exception as e:
                QW.QMessageBox.warning(self, "Paste failed", str(e))
                continue

            new_ids.append(n.id)

            if "id" in spec:
                id_remap[spec["id"]] = n.id

            src_id = spec.get("id")
            src_node = (self.project.nodes.get(src_id)
                         if src_id else None)

            if (
                src_node is not None
                and src_node.id != n.id
                and n.kind != NodeKind.GROUP_OUTPUT
                and src_node.kind != NodeKind.GROUP_OUTPUT
            ):
                src_dir = self.project.node_dir(src_node)
                dst_dir = self.project.node_dir(n)

                if src_dir.exists() and dst_dir.exists():
                    try:
                        src_files = self.project.list_files(
                            src_node,
                            exclude_generated=True,
                        )

                    except Exception:
                        src_files = []

                    for src_path in src_files:
                        dst_path = dst_dir / src_path.name

                        if dst_path.exists():
                            continue

                        try:
                            shutil.copy2(src_path, dst_path)

                        except OSError:
                            pass

            if self.canvas:
                self.canvas.add_node_item(n)

        if id_remap:
            for spec in self._node_clipboard:
                src_old = spec.get("id")

                if src_old not in id_remap:
                    continue

                child = self.project.nodes.get(id_remap[src_old])

                if child is None:
                    continue

                kept: list[str] = []

                for old_pid in spec.get("parent_ids", []):
                    new_pid = id_remap.get(old_pid)

                    if new_pid is not None:
                        kept.append(new_pid)

                if kept:
                    child.parent_ids = kept

                    if self.canvas:
                        self.canvas.refresh_edges_for_node(child.id)

        if not new_ids:
            return

        self.project.save()
        self.canvas.scene().clearSelection()

        for it in self.canvas.scene().items():
            if isinstance(it, NodeItem) and it.node.id in new_ids:
                it.setSelected(True)

        snapshots = [
            {"name": self.project.nodes[i].name, "id": i,
             "x": self.project.nodes[i].x, "y": self.project.nodes[i].y,
             "comment": self.project.nodes[i].comment,
             "command_set": self.project.nodes[i].command_set,
             "test_set": self.project.nodes[i].test_set,
             "build_state": self.project.nodes[i].build_state,
             "test_state": self.project.nodes[i].test_state,
             "parent_ids": list(self.project.nodes[i].parent_ids),
             "passthrough": self.project.nodes[i].passthrough,
             "label": self.project.nodes[i].label,
             "kind": self.project.nodes[i].kind,
             "script": getattr(self.project.nodes[i], "script", ""),
             "script_interpreter": getattr(
                 self.project.nodes[i], "script_interpreter", ""
             )}
            for i in new_ids if i in self.project.nodes
        ]
        ids_for_undo = list(new_ids)

        def redo() -> None:
            for s in snapshots:
                self._do_recreate_node(s)

        def undo() -> None:
            for i in ids_for_undo:
                self._do_remove_node(i)

        if force_label is not None:
            hist_label = (
                f"paste {len(new_ids)} node(s) into "
                f"'{force_label or '(no group)'}'"
            )

        else:
            hist_label = f"paste {len(new_ids)} node(s)"

        self._push_history(hist_label, do_fn=redo, undo_fn=undo)

    def _on_paste_as_group_under_cursor(self, scene_pos: QPointF | None = None) -> None:
        if not self.project or not self.canvas or not self._node_clipboard:
            return

        if scene_pos is None:
            global_pt = QG.QCursor.pos()
            view_pt = self.canvas.mapFromGlobal(global_pt)

            if not self.canvas.viewport().rect().contains(view_pt):
                view_pt = self.canvas.viewport().rect().center()

            scene_pt = self.canvas.mapToScene(view_pt)

        else:
            scene_pt = scene_pos

        picker = GroupPickerDialog(
            self.project,
            self,
            initial="",
            allow_empty=True,
        )

        if picker.exec() != GroupPickerDialog.Accepted:
            return

        prefix = picker.result_prefix()

        if prefix is None:
            return

        prefix = (prefix or "").strip()

        will_create_group = bool(prefix) and prefix not in self.project.labels

        if will_create_group:
            try:
                self.project.validate_label(prefix)

            except ValueError as e:
                QW.QMessageBox.warning(self, "Cannot create group", str(e))
                return

            for n in self.project.nodes.values():
                if not n.label and n.name == prefix:
                    QW.QMessageBox.warning(
                        self, "Cannot create group",
                        f"An ungrouped node already has the name "
                        f"'{prefix}' — that would clash with the "
                        f"new group's folder. Rename the node or "
                        f"pick a different group prefix."
                    )
                    return

        if self._history is not None and will_create_group:
            self._history.begin_group(
                f"paste as new group '{prefix}'"
            )

        try:
            if will_create_group:
                created_prefix = prefix

                def _do_add_group(p: str = created_prefix) -> None:
                    if p not in self.project.labels:
                        try:
                            self.project.add_label(p)

                        except ValueError:
                            pass

                def _undo_add_group(p: str = created_prefix) -> None:
                    if p in self.project.labels:
                        try:
                            self.project.remove_label(p)

                        except (ValueError, OSError):
                            pass

                _do_add_group()
                self.project.save()
                self._push_history(
                    f"add group '{created_prefix}'",
                    do_fn=_do_add_group,
                    undo_fn=_undo_add_group,
                )

            self._on_paste_nodes_at(
                scene_pt, force_label=prefix,
                copy_suffix_mode="on_collision",
            )

        finally:
            if self._history is not None and will_create_group:
                self._history.end_group()

    def _on_duplicate_nodes(self) -> None:
        # copy + paste at +(40,40) so duplicates show next to originals
        copied = self._copy_selected_nodes()

        if not copied:
            return

        xs = [s["x"] for s in self._node_clipboard]
        ys = [s["y"] for s in self._node_clipboard]
        cx = sum(xs) / len(xs)
        cy = sum(ys) / len(ys)

        self._on_paste_nodes_at(QPointF(cx + 40.0, cy + 40.0))

    def _on_duplicate_drag(self, node_ids: list[str], dx: float, dy: float) -> None:
        # canvas Ctrl+drag - reuses the paste pipeline through a
        # transient clipboard so the user's real clipboard is intact
        if self.project is None or not node_ids:
            return

        live_nodes = [self.project.nodes[nid] for nid in node_ids
                      if nid in self.project.nodes]

        if not live_nodes:
            return

        # canvas drag threshold already swallows tiny moves; defensive
        # guard for programmatic emits (tests, future rebinds)
        if abs(dx) < 0.5 and abs(dy) < 0.5:
            return

        saved_clipboard = self._node_clipboard

        try:
            self._node_clipboard = [
                self._serialize_node(n) for n in live_nodes
            ]
            cx = sum(n.x for n in live_nodes) / len(live_nodes)
            cy = sum(n.y for n in live_nodes) / len(live_nodes)

            self._on_paste_nodes_at(QPointF(cx + dx, cy + dy))

        finally:
            self._node_clipboard = saved_clipboard

            if self.canvas:
                self.canvas.set_clipboard_has_content(
                    bool(self._node_clipboard),
                )

    # ---- time machine ----

    def _on_time_machine(self) -> None:
        nid = self._selected_node_id()

        if nid:
            self._on_time_machine_for(nid)

    def _on_time_machine_for(self, node_id: str) -> None:
        if self.project is None:
            return

        n = self.project.nodes.get(node_id)

        if n is None:
            return

        if is_active(n):
            QW.QMessageBox.information(
                self,
                "Time machine",
                """Wait until the node finishes (or cancel it) before rolling back.""",
            )
            return

        dlg = TimeMachineDialog(self.project, n, self)

        if dlg.exec() == TimeMachineDialog.Accepted and dlg.restored_rev():
            ok = (n.last_exit_code or 0) == 0
            n.build_state = BuildState.OK if ok else BuildState.FAILED

            if ok and n.test_set and n.last_accuracy is not None:
                n.test_state = TestState.OK

            else:
                n.test_state = TestState.NONE

            self.project.save()

            if self.canvas:
                self.canvas.update_node_item(node_id)

            if self.inspector and node_id in self.inspector._current_ids:
                self.inspector.refresh()

            self.statusBar().showMessage(
                f"Restored '{n.name}' from {dlg.restored_rev()}", 4000
            )

            if self._history is not None:
                self._history.clear()

    def _run_node(self, node_id: str, *, _bypass_unran_check: bool = False) -> None:
        if not self.project:
            return

        node = self.project.nodes.get(node_id)

        if not node:
            return

        if self._node_blocked_by_disabled(node):
            self._notify_disabled_block(node)
            return

        if node.kind == NodeKind.SCRIPT:
            if not (node.script or "").strip():
                QW.QMessageBox.warning(
                    self,
                    "Empty script",
                    """This script node has no body. Edit it in the inspector before running.""",
                )
                return

        elif not node.command_set:
            QW.QMessageBox.warning(
                self,
                "No build set",
                "This node has no build set selected.",
            )
            return

        cs = self.project.runtime_build_set_for(node)

        if cs is None:
            QW.QMessageBox.warning(
                self,
                "Missing",
                f"Build set '{node.command_set}' not found.",
            )
            return

        if node_id in self._runners:
            QW.QMessageBox.information(
                self,
                "Already running",
                "This node is already running.",
            )
            return

        # else a second Run creates a duplicate deferral plan that double-dispatches
        if (
            node.build_state == BuildState.QUEUED
            and not _bypass_unran_check
        ):
            self.statusBar().showMessage(
                f"""'{node.name}' is already queued — it'll start when its parents and a build slot are free.""",
                4000,
            )
            return

        if not _bypass_unran_check:
            scheduled_ids: set[str] = set()

            for plan in self._run_plans:
                scheduled_ids |= plan.planned

            # only BUILD-active parents block (test-active already has build outputs on disk)
            active_parents: list[str] = []
            inactive_unran: list[str] = []

            for pid in node.parent_ids:
                p = self.project.nodes.get(pid)

                if p is None:
                    continue

                if is_build_active(p):
                    active_parents.append(pid)

                elif not is_ran(p):
                    if pid in scheduled_ids:
                        active_parents.append(pid)

                    else:
                        inactive_unran.append(pid)

            if inactive_unran and not self._confirm_unran_parents(
                node, inactive_unran
            ):
                return

            if active_parents:
                plan = RunPlan(
                    planned={node_id} | set(active_parents)
                )

                for pid in active_parents:
                    plan.mark_inflight(pid)

                self._run_plans.append(plan)
                self._mark_queued(plan)
                self._append_output(
                    f"[queue] '{node.name}' will start once "
                    f"{len(active_parents)} active parent(s) finish.\n"
                )
                return

        # plan-driven dispatches have mark_inflight set; a Cancel here
        # would leave them stranded in the plan
        previously_ran = (
            node.last_exit_code is not None
            or bool(node.generated_files)
            or node.last_accuracy is not None
        )

        if previously_ran:
            if _bypass_unran_check:
                self.project.reset_node(node_id)

            else:
                box = QW.QMessageBox(self)
                box.setWindowTitle("Rerun node?")
                box.setText(f"'{node.name}' has already been run.")
                extra = []

                if node.last_exit_code is not None:
                    extra.append(f"Last exit code: {node.last_exit_code}")

                if node.generated_files:
                    extra.append(
                        f"{len(node.generated_files)} generated file(s) will be deleted."
                    )

                if node.last_accuracy is not None:
                    extra.append(
                        f"Last accuracy: {node.last_accuracy:.2f}% will be cleared."
                    )

                if extra:
                    box.setInformativeText("\n".join(extra))

                yes = box.addButton("Rerun", QW.QMessageBox.AcceptRole)
                cancel_btn = box.addButton("Cancel", QW.QMessageBox.RejectRole)
                _T.style_cancel_button(cancel_btn)
                box.exec()

                if box.clickedButton() is not yes:
                    return

                self.project.reset_node(node_id)

        if self._builds_in_flight() >= max(1, int(self.project.parallel_build_limit)):
            if node_id not in self._build_queue:
                self._build_queue.append(node_id)

            node.build_state = BuildState.QUEUED

            if self.canvas:
                self.canvas.update_node_item(node_id)

            self._append_output(
                f"[queue] '{node.name}' will start when a build slot is free.\n"
            )
            self._refresh_taskbar_progress()
            return

        build_lock = self._node_lock_for_phase(node, "build")

        if build_lock and not self._lock_is_free(build_lock):
            if node_id not in self._lock_pending_builds:
                self._lock_pending_builds.append(node_id)

            node.build_state = BuildState.QUEUED

            if self.canvas:
                self.canvas.update_node_item(node_id)

            self._append_output(
                f"[lock] '{node.name}' waits on lock '{build_lock}' "
                f"(held by another running node).\n"
            )
            self._refresh_taskbar_progress()
            return

        node.build_state = BuildState.RUNNING
        node.test_state = TestState.NONE
        node.last_stdout = ""
        node.last_stderr = ""
        node.last_exit_code = None
        node.last_test_exit_code = None
        node.last_accuracy = None
        node.last_build_duration = None
        node.last_test_duration = None

        if node.kind == NodeKind.SCRIPT:
            try:
                out_path = (self.project.node_dir(node)
                             / Project.SCRIPT_OUTPUT_FILE_NAME)

                if out_path.is_file():
                    out_path.unlink()

            except OSError:
                pass

        node.runtime_pid = None

        # monotonic so the elapsed pill survives wall-clock jumps
        node.runtime_started_at = _time.monotonic()
        snap = self.project.snapshot_filenames(node)
        self._pre_run_snapshots[node_id] = snap
        node.runtime_pre_snapshot = set(snap)

        node.runtime_phase = "build"
        self._runner_kinds[node_id] = "command"

        if self.canvas:
            self.canvas.update_node_item(node_id)

        if self.inspector:
            self.inspector.set_running(node_id, True)
            self.inspector.refresh()

        self._acquire_lock(build_lock, node_id)

        runner = CommandRunner(self.project, node, cs, self)
        self._runners[node_id] = runner

        self._node_output_full[node_id] = []
        self._append_output(
            f"\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"▶ {node.name}  ·  {cs.name}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n",
            node_id=node_id,
        )

        self._launch_runner(runner, node, node_id, error_label="runner")

        self._log_action(f"started build of '{node.name}'")
        self._refresh_taskbar_progress()

    # ---- disabled-state gating ---------------------------------------

    def _find_disabled_blocker(self, node: Optional[Node]) -> Optional[Node]:
        """Closest disabled node along node's parent chain (node itself counts), else None."""
        if self.project is None or node is None:
            return None

        if getattr(node, "disabled", False):
            return node

        seen: set[str] = set()
        stack = list(getattr(node, "parent_ids", []) or [])

        while stack:
            pid = stack.pop()

            if pid in seen:
                continue

            seen.add(pid)
            p = self.project.nodes.get(pid)

            if p is None:
                continue

            if getattr(p, "disabled", False):
                return p

            stack.extend(getattr(p, "parent_ids", []) or [])

        return None

    def _node_blocked_by_disabled(self, node: Optional[Node]) -> bool:
        return self._find_disabled_blocker(node) is not None

    def _notify_disabled_block(self, node: Node) -> None:
        blocker = self._find_disabled_blocker(node)

        if blocker is None:
            return

        if blocker is node:
            msg = (
                f"'{node.name}' is disabled. Enable it from the "
                f"right-click menu or the inspector before running."
            )

        else:
            msg = (
                f"'{node.name}' depends on the disabled node "
                f"'{blocker.name}'. Enable '{blocker.name}' (or "
                f"remove the dependency) before running."
            )

        # status bar over modal - chain runs hit this loop a lot
        self.statusBar().showMessage(msg, 5000)
        self._append_output(f"[disabled] {msg}\n")

    def _node_lock_for_phase(self, node: Optional[Node], phase: str) -> str:
        if self.project is None or node is None:
            return ""

        if (
            phase == "build"
            and getattr(node, "kind", "") == NodeKind.SCRIPT
        ):
            return (getattr(node, "script_lock", "") or "").strip()

        set_id = node.command_set if phase == "build" else node.test_set

        return self.project.lock_for_set(set_id)

    def _lock_is_free(self, lock: str, *, exclude_node_id: str = "") -> bool:
        if not lock:
            return True

        holders = self._held_locks.get(lock)

        if not holders:
            return True

        return holders.issubset({exclude_node_id} if exclude_node_id else set())

    def _acquire_lock(self, lock: str, node_id: str) -> None:
        if not lock:
            return

        self._held_locks.setdefault(lock, set()).add(node_id)

    def _release_lock(self, lock: str, node_id: str) -> None:
        if not lock:
            return

        holders = self._held_locks.get(lock)

        if not holders:
            return

        holders.discard(node_id)

        if not holders:
            self._held_locks.pop(lock, None)

    def _drain_lock_pending(self) -> None:
        if self.project is None:
            return

        still_blocked: list[str] = []

        for nid in list(self._lock_pending_builds):
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            lock = self._node_lock_for_phase(n, "build")

            if self._lock_is_free(lock):
                self._lock_pending_builds.remove(nid)

                # snap out of QUEUED so _run_node treats this as fresh
                if n.build_state == BuildState.QUEUED:
                    n.build_state = BuildState.NEW

                self._run_node(nid, _bypass_unran_check=True)

            else:
                still_blocked.append(nid)

        for nid in list(self._lock_pending_tests):
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            lock = self._node_lock_for_phase(n, "test")

            if self._lock_is_free(lock, exclude_node_id=nid):
                self._lock_pending_tests.remove(nid)
                self._enqueue_test(nid)

    # ---- build slot accounting (capped by parallel_build_limit) ------
    def _builds_in_flight(self) -> int:
        return sum(1 for nid, kind in self._runner_kinds.items()
                   if kind == "command" and nid in self._runners)

    def _drain_build_queue(self) -> None:
        if self.project is None:
            return

        limit = max(1, int(self.project.parallel_build_limit))

        while self._build_queue and self._builds_in_flight() < limit:
            nid = self._build_queue.pop(0)
            n = self.project.nodes.get(nid)

            if n is None:
                continue

            # snap out of QUEUED so _run_node treats this as fresh
            if n.build_state == BuildState.QUEUED:
                n.build_state = BuildState.NEW

            self._run_node(nid, _bypass_unran_check=True)

    # ---- test queue (capped by parallel_test_limit) -------------------
    def _enqueue_test(self, node_id: str) -> None:
        if self.project is not None:
            n = self.project.nodes.get(node_id)

            if n is not None and self._node_blocked_by_disabled(n):
                self._notify_disabled_block(n)
                return

        if node_id not in self._test_queue:
            self._test_queue.append(node_id)

        if self.project is not None:
            n = self.project.nodes.get(node_id)

            if (
                n is not None
                and n.test_state not in TestState.ACTIVE
            ):
                n.test_state = TestState.QUEUED

                if self.canvas:
                    self.canvas.update_node_item(node_id)

        self._refresh_taskbar_progress()
        self._maybe_run_next_test()

    def _maybe_run_next_test(self) -> None:
        if self.project is None:
            return

        limit = max(1, int(self.project.parallel_test_limit))

        while self._test_queue and len(self._tests_running) < limit:
            self._start_next_test()

    def _start_next_test(self) -> None:
        next_id = self._test_queue.pop(0)
        node = self.project.nodes.get(next_id) if self.project else None

        if node is None or not node.test_set:
            return

        ts = self.project.test_sets.get(node.test_set)

        if ts is None:
            self._append_output(
                f"[skip test] '{node.name}': test set '{node.test_set}' not found.\n"
            )
            return

        test_lock = self._node_lock_for_phase(node, "test")

        if test_lock and not self._lock_is_free(
            test_lock, exclude_node_id=next_id,
        ):
            if next_id not in self._lock_pending_tests:
                self._lock_pending_tests.append(next_id)

            node.test_state = TestState.QUEUED

            if self.canvas:
                self.canvas.update_node_item(next_id)

            self._append_output(
                f"[lock] test on '{node.name}' waits on lock "
                f"'{test_lock}' (held by another running node).\n"
            )
            self._refresh_taskbar_progress()
            return

        self._tests_running.add(next_id)
        self._acquire_lock(test_lock, next_id)

        # reset BEFORE flipping to RUNNING: reset clears test_state
        # to NONE, which would undo the RUNNING flag if done after
        try:
            self.project.reset_test_only(next_id)

        except Exception:
            pass

        node.test_state = TestState.RUNNING
        node.runtime_pid = None
        node.runtime_started_at = _time.monotonic()
        self._runner_kinds[next_id] = "test"

        # snapshot AFTER reset so prior test artefacts don't recount
        snap = self.project.snapshot_filenames(node)
        self._pre_run_snapshots[next_id] = snap
        node.runtime_pre_snapshot = set(snap)

        node.runtime_phase = "test"

        if self.canvas:
            self.canvas.update_node_item(next_id)

        if self.inspector and next_id in self.inspector._current_ids:
            self.inspector.refresh()

        self._append_output(
            f"\n── test: {node.name} · {ts.name} ──\n",
            node_id=next_id,
        )

        runner = CommandRunner(self.project, node, ts, self, phase="test")
        self._runners[next_id] = runner

        self._launch_runner(runner, node, next_id, error_label="test runner")
        self._refresh_taskbar_progress()

    def _launch_runner(
        self,
        runner: CommandRunner,
        node: Node,
        node_id: str,
        *,
        error_label: str,
    ) -> None:
        """Wire the runner's 6 signals and start it, routing start failures back through _on_run_finished."""
        runner.output.connect(lambda s, nid=node_id: self._append_output(s, nid))
        runner.stderr_chunk.connect(lambda s, n=node: self._accum(n, "err", s))
        runner.stdout_chunk.connect(lambda s, n=node: self._accum(n, "out", s))
        runner.error.connect(lambda s, nid=node_id: self._append_output(s, nid))
        runner.pid_known.connect(lambda pid, nid=node_id: self._on_pid_known(nid, pid))
        runner.finished.connect(lambda code, nid=node_id: self._on_run_finished(nid, code))

        try:
            runner.start()

        except Exception as e:
            self._append_output(
                f"\n[python error starting {error_label}] {type(e).__name__}: {e}\n"
                f"{traceback.format_exc()}\n"
            )
            self._runners.pop(node_id, None)
            self._on_run_finished(node_id, -1)

    def _accum(self, node: Node, kind: str, s: str) -> None:
        # trailing window: chatty subprocesses otherwise pin MBs on the live Node
        limit = Project.LIVE_OUTPUT_TAIL_LIMIT

        if kind == "err":
            combined = node.last_stderr + s
            node.last_stderr = combined if len(combined) <= limit else combined[-limit:]

        else:
            combined = node.last_stdout + s
            node.last_stdout = combined if len(combined) <= limit else combined[-limit:]

    def _on_pid_known(self, node_id: str, pid: int) -> None:
        node = self.project.nodes.get(node_id) if self.project else None

        if not node:
            return

        node.runtime_pid = pid

        if self.canvas:
            self.canvas.update_node_item(node_id)

        if self.inspector and node_id in self.inspector._current_ids:
            self.inspector.refresh()

        self._append_output(f"[pid {pid}]\n")

    def _on_run_finished(self, node_id: str, code: int) -> None:
        self._runners.pop(node_id, None)
        self._progress_completed_in_session += 1
        kind = self._runner_kinds.pop(node_id, "command")
        node = self.project.nodes.get(node_id) if self.project else None
        released_lock = ""

        if node is not None:
            phase = "test" if kind == "test" else "build"
            released_lock = self._node_lock_for_phase(node, phase)
            self._release_lock(released_lock, node_id)

        if not node:
            self._pre_run_snapshots.pop(node_id, None)

            if kind == "test":
                self._tests_running.discard(node_id)
                self._maybe_run_next_test()

            else:
                self._drain_build_queue()

            if released_lock:
                self._drain_lock_pending()

            return

        if kind == "test":
            node.last_test_exit_code = code

        else:
            node.last_exit_code = code

        started_at = getattr(node, "runtime_started_at", None)

        if started_at is not None:
            elapsed = max(0.0, _time.monotonic() - float(started_at))

            if kind == "test":
                node.last_test_duration = elapsed

            else:
                node.last_build_duration = elapsed

        node.runtime_pid = None
        node.runtime_started_at = None
        node.runtime_pre_snapshot = None
        node.runtime_phase = None

        self._append_output(f"\n[exit {code}]\n", node_id=node_id)

        pre = self._pre_run_snapshots.pop(node_id, set())
        post = self.project.snapshot_filenames(node)
        new_files = sorted(post - pre)

        if new_files:
            if kind == "test":
                existing = list(node.test_generated_files or [])
                build_set = set(node.generated_files or [])

                for nm in new_files:
                    if nm in existing or nm in build_set:
                        continue

                    existing.append(nm)

                node.test_generated_files = existing

            else:
                existing = list(node.generated_files or [])

                for nm in new_files:
                    if nm not in existing:
                        existing.append(nm)

                node.generated_files = existing

        if kind == "command":
            success = (code == 0)

            if success:
                node.build_state = BuildState.OK

            else:
                node.build_state = BuildState.FAILED
                node.test_state = TestState.NONE

            # AFTER build_state assignment so plans see the final state
            self._on_finished_for_plans(node_id, success)

            if success and node.test_set and node.test_set in self.project.test_sets:
                self.project.save()

                if self.canvas:
                    self.canvas.update_node_item(node_id)

                if self.inspector and node_id in self.inspector._current_ids:
                    self.inspector.set_running(node_id, False)
                    self.inspector.refresh()

                self._enqueue_test(node_id)
                return

        else:  # kind == "test"
            self._tests_running.discard(node_id)
            node.test_state = (TestState.OK if code == 0
                                else TestState.FAILED)
            acc_file = self.project.node_dir(node) / Project.ACCURACY_FILE_NAME

            if acc_file.is_file():
                try:
                    node.last_accuracy = parse_accuracy(
                        acc_file.read_text(encoding="utf-8")
                    )

                except OSError:
                    node.last_accuracy = None

            if node.last_accuracy is not None:
                self._append_output(
                    f"[accuracy] {node.last_accuracy:.2f}%\n",
                    node_id=node_id,
                )

            else:
                self._append_output(
                    f"[no accuracy reported — test should write "
                    f"{Project.ACCURACY_FILE_NAME}]\n",
                    node_id=node_id,
                )

        # persist log first - run_history.snapshot_run reads the file
        self._persist_node_log(node_id)

        try:
            run_history.snapshot_run(
                self.project, node,
                max_revs=int(self.project.run_history_depth),
            )

        except Exception as e:
            self._append_output(
                f"[time machine] snapshot skipped: {type(e).__name__}: {e}\n"
            )

        self.project.save()

        if self.canvas:
            self.canvas.update_node_item(node_id)

        if self.inspector and node_id in self.inspector._current_ids:
            self.inspector.set_running(node_id, False)
            self.inspector.refresh()

        if kind == "command":
            self.statusBar().showMessage(
                f"'{node.name}' finished with exit {code}", 4000
            )
            self._log_action(
                f"build of '{node.name}' "
                + ("ok" if code == 0 else f"failed (exit {code})")
            )

            self._drain_build_queue()

        else:
            self.statusBar().showMessage(
                f"'{node.name}' test finished with exit {code}", 4000
            )

            acc = node.last_accuracy

            if code == 0 and acc is not None:
                self._log_action(
                    f"test of '{node.name}' ok ({acc:.2f}%)"
                )

            elif code == 0:
                self._log_action(f"test of '{node.name}' ok")

            else:
                self._log_action(
                    f"test of '{node.name}' failed (exit {code})"
                )

            self._maybe_run_next_test()

        if released_lock:
            self._drain_lock_pending()

        self._refresh_status_summary()
        self._notify_all_done()

    def _cancel_node(self, node_id: str) -> None:
        runner = self._runners.get(node_id)

        if runner:
            runner.cancel()
            self._append_output(f"\n[cancel requested]\n")

            n = self.project.nodes.get(node_id) if self.project else None

            if n is not None:
                self._log_action(f"cancel requested for '{n.name}'")
            return

        if self.project is None:
            return

        n = self.project.nodes.get(node_id)

        if n is None:
            return

        was_test_queued = (n.test_state == TestState.QUEUED)
        was_build_queued = (n.build_state == BuildState.QUEUED)

        if not (was_test_queued or was_build_queued):
            return

        if node_id in self._test_queue:
            self._test_queue.remove(node_id)

        if node_id in self._build_queue:
            self._build_queue.remove(node_id)

        if node_id in self._lock_pending_builds:
            self._lock_pending_builds.remove(node_id)

        if node_id in self._lock_pending_tests:
            self._lock_pending_tests.remove(node_id)

        if was_test_queued:
            n.test_state = TestState.NONE

        if was_build_queued:
            for plan in list(self._run_plans):
                if node_id in plan.planned and node_id not in plan.finished:
                    plan.mark_finished(node_id, success=False)

                    if plan.is_done():
                        self._run_plans.remove(plan)

                    else:
                        self._dispatch_plan(plan)

            n.build_state = BuildState.NEW

        if self.canvas:
            self.canvas.update_node_item(node_id)

        if self.inspector and node_id in self.inspector._current_ids:
            self.inspector.refresh()

        if was_test_queued:
            self._append_output(f"[cancelled queued test: {n.name}]\n")
            self._maybe_run_next_test()

        if was_build_queued:
            self._append_output(f"[cancelled queued build: {n.name}]\n")
            self._drain_build_queue()

    def _append_output(self, text: str, node_id: Optional[str] = None) -> None:
        # drained on a flush timer - direct writes starve paint events under chunk floods
        if not hasattr(self, "_output_buffer") or self._output_buffer is None:
            self._output_buffer = []

        self._output_buffer.append(text)

        if node_id:
            self._node_output_buffers.setdefault(node_id, []).append(text)
            self._node_output_full.setdefault(node_id, []).append(text)

    def _flush_output_buffer(self) -> None:
        if not self.output:
            return

        buf = getattr(self, "_output_buffer", None)

        if buf:
            text = "".join(buf)
            buf.clear()
            self.output.moveCursor(QG.QTextCursor.MoveOperation.End)
            self.output.insertPlainText(text)
            self.output.moveCursor(QG.QTextCursor.MoveOperation.End)

            if (
                getattr(self, "_output_tabs", None) is not None
                and self._output_tabs.currentIndex() != self._global_tab_index()
            ):
                if not self._global_has_unread:
                    self._global_has_unread = True
                    self._refresh_tab_indicators()

        # closed tabs still buffer into _node_output_full for the eventual log file
        if not self._node_output_buffers:
            return

        for nid in list(self._node_output_buffers.keys()):
            nbuf = self._node_output_buffers.get(nid)

            if not nbuf:
                continue

            view = self._node_log_views.get(nid)

            if view is None:
                # no open tab - clear live buffer; full log still grows
                nbuf.clear()
                continue

            text = "".join(nbuf)
            nbuf.clear()
            view.moveCursor(QG.QTextCursor.MoveOperation.End)
            view.insertPlainText(text)
            view.moveCursor(QG.QTextCursor.MoveOperation.End)

    def _clear_active_output(self) -> None:
        cur = self._output_tabs.currentWidget()
        sv = getattr(self, "_state_events", None)

        if sv is not None and cur is sv:
            try:
                sv.clear_timeline()

            except Exception:
                pass
            return

        if isinstance(cur, QW.QPlainTextEdit):
            cur.clear()

    # ---- per-node output tab + log file ----

    def _set_node_log_tab(self, node_id: Optional[str]) -> None:
        if node_id is None or self.project is None:
            return

        node = self.project.nodes.get(node_id)

        if node is None:
            return

        existing = self._node_log_views.get(node_id)

        if existing is not None:
            idx = self._output_tabs.indexOf(existing)

            if idx >= 0:
                self._output_tabs.setCurrentIndex(idx)
            return

        view = QW.QPlainTextEdit()
        view.setReadOnly(True)
        view.setFont(self._node_output_font)

        log_path = self.project.node_dir(node) / Project.NODE_LOG_FILENAME
        seed = ""

        if log_path.is_file():
            try:
                seed = log_path.read_text(encoding="utf-8", errors="replace")

            except OSError:
                seed = ""

        live = "".join(self._node_output_full.get(node_id, []))
        view.setPlainText(live if live else seed)
        view.moveCursor(QG.QTextCursor.MoveOperation.End)

        idx = self._output_tabs.addTab(view, node.path)
        self._output_tabs.setCurrentIndex(idx)
        self._node_log_views[node_id] = view
        self._refresh_tab_indicators()

        # drain immediately or the next flush misses this view
        nbuf = self._node_output_buffers.get(node_id)

        if nbuf:
            view.insertPlainText("".join(nbuf))
            nbuf.clear()
            view.moveCursor(QG.QTextCursor.MoveOperation.End)

    def _make_indicator_icon(self, color_hex: str) -> QG.QIcon:
        cache = getattr(self, "_indicator_icon_cache", None)

        if cache is None:
            cache = {}
            self._indicator_icon_cache = cache

        if color_hex in cache:
            return cache[color_hex]

        pm = QG.QPixmap(14, 14)
        pm.fill(Qt.transparent)

        p = QG.QPainter(pm)
        p.setRenderHint(QG.QPainter.Antialiasing, True)
        p.setBrush(QG.QBrush(QG.QColor(color_hex)))
        p.setPen(Qt.NoPen)
        p.drawEllipse(2, 2, 10, 10)
        p.end()

        ic = QG.QIcon(pm)
        cache[color_hex] = ic

        return ic

    def _global_tab_index(self) -> int:
        tabs = getattr(self, "_output_tabs", None)

        if tabs is None or self.output is None:
            return -1

        for i in range(tabs.count()):
            if tabs.widget(i) is self.output:
                return i

        return -1

    def _refresh_tab_indicators(self) -> None:
        tabs = getattr(self, "_output_tabs", None)

        if tabs is None:
            return

        global_idx = self._global_tab_index()
        sv = getattr(self, "_state_events", None)
        sv_signal = "idle"

        if sv is not None:
            try:
                sv_signal = sv.unread_indicator()

            except Exception:
                sv_signal = "idle"

        sv_idx = -1

        for i in range(tabs.count()):
            if sv is not None and tabs.widget(i) is sv:
                sv_idx = i
                break

        if sv_idx >= 0 and tabs.currentIndex() == sv_idx:
            sv_signal = "idle"

        for i in range(tabs.count()):
            if i == global_idx:
                color = _INDICATOR_WHITE if self._global_has_unread else _T.FG_MUTED
                tabs.setTabIcon(i, self._make_indicator_icon(color))
                continue

            widget = tabs.widget(i)

            if sv is not None and widget is sv:
                color = _STATE_EVENTS_PALETTE.get(sv_signal, _T.FG_MUTED)
                tabs.setTabIcon(i, self._make_indicator_icon(color))
                continue

            node_id = next(
                (
                    nid for nid, v in self._node_log_views.items()
                    if v is widget
                ),
                None,
            )

            if node_id is None or self.project is None:
                tabs.setTabIcon(i, self._make_indicator_icon(_T.FG_MUTED))
                continue

            n = self.project.nodes.get(node_id)

            if n is None:
                tabs.setTabIcon(i, self._make_indicator_icon(_T.FG_MUTED))
                continue

            if n.test_state not in (TestState.NONE, TestState.OK):
                color = _TEST_STATE_PALETTE.get(n.test_state, _T.STATUS_NEW)

            else:
                color = _BUILD_STATE_PALETTE.get(n.build_state, _T.STATUS_NEW)

            tabs.setTabIcon(i, self._make_indicator_icon(color))

    def _on_output_tab_double_clicked(self, idx: int) -> None:
        if idx < 0 or self.canvas is None or self.project is None:
            return

        widget = self._output_tabs.widget(idx)

        if widget is None or widget is self.output:
            return

        if widget is getattr(self, "_state_events", None):
            return

        for nid, view in self._node_log_views.items():
            if view is widget:
                if nid in self.project.nodes:
                    self.canvas.focus_node(nid)
                return

    def _on_output_tab_current_changed(self, idx: int) -> None:
        if idx == self._global_tab_index() and self._global_has_unread:
            self._global_has_unread = False

        sv = getattr(self, "_state_events", None)

        if sv is not None:
            sv_idx = -1

            for i in range(self._output_tabs.count()):
                if self._output_tabs.widget(i) is sv:
                    sv_idx = i
                    break

            prev = getattr(self, "_prev_output_tab_idx", None)

            if (prev is not None and prev == sv_idx and idx != sv_idx):
                try:
                    sv.mark_left()

                except Exception:
                    pass

        self._prev_output_tab_idx = idx
        self._refresh_tab_indicators()

    def _prune_orphaned_node_log_tabs(self) -> None:
        tabs = getattr(self, "_output_tabs", None)

        if tabs is None or self.project is None:
            return

        live_ids = set(self.project.nodes.keys())
        orphans = [(nid, v) for nid, v in self._node_log_views.items()
                    if nid not in live_ids]

        for nid, widget in orphans:
            self._node_log_views.pop(nid, None)
            # else a late chunk writes into a removed tab
            self._node_output_buffers.pop(nid, None)

            for i in range(tabs.count()):
                if tabs.widget(i) is widget:
                    tabs.removeTab(i)
                    break

    def _on_close_output_tab(self, idx: int) -> None:
        widget = self._output_tabs.widget(idx)

        if widget is None or widget is self.output or widget is getattr(
                self, "_state_events", None):
            return

        for nid, v in list(self._node_log_views.items()):
            if v is widget:
                del self._node_log_views[nid]
                break

        self._output_tabs.removeTab(idx)

    def _on_tab_moved(self, from_idx: int, to_idx: int) -> None:
        bar = self._output_tabs.tabBar()
        sv = getattr(self, "_state_events", None)
        # else moveTab fires tabMoved -> infinite loop
        bar.blockSignals(True)

        try:
            if sv is not None:
                for i in range(self._output_tabs.count()):
                    if self._output_tabs.widget(i) is sv and i != 0:
                        bar.moveTab(i, 0)
                        break

            for i in range(self._output_tabs.count()):
                if self._output_tabs.widget(i) is self.output and i != 1:
                    bar.moveTab(i, 1)
                    break

        finally:
            bar.blockSignals(False)

    def _on_output_tab_context_menu(self, pos: QC.QPoint) -> None:
        # close-this / others / left / right / all; anchor tabs filtered
        bar = self._output_tabs.tabBar()
        idx = bar.tabAt(pos)

        if idx < 0:
            return

        widget = self._output_tabs.widget(idx)
        is_global = (widget is self.output
                      or widget is getattr(self, "_state_events", None))

        menu = QW.QMenu(self)

        a_close = menu.addAction("Close tab")
        a_close.setEnabled(not is_global)
        a_close.triggered.connect(
            lambda _c=False, i=idx: self._close_tabs([i])
        )

        a_close_others = menu.addAction("Close all except this")
        a_close_others.triggered.connect(
            lambda _c=False, i=idx: self._close_tabs(self._tab_indices_excluding(i))
        )

        menu.addSeparator()

        a_left = menu.addAction("Close all to the left")
        a_left.setEnabled(idx > 0)
        a_left.triggered.connect(
            lambda _c=False, i=idx: self._close_tabs(list(range(i)))
        )

        a_right = menu.addAction("Close all to the right")
        right_count = self._output_tabs.count() - idx - 1
        a_right.setEnabled(right_count > 0)
        a_right.triggered.connect(
            lambda _c=False, i=idx: self._close_tabs(
                list(range(i + 1, self._output_tabs.count()))
            )
        )

        menu.addSeparator()

        a_all = menu.addAction("Close all tabs")
        a_all.triggered.connect(
            lambda _c=False: self._close_tabs(
                list(range(self._output_tabs.count()))
            )
        )

        menu.exec(bar.mapToGlobal(pos))

    def _tab_indices_excluding(self, keep_idx: int) -> list[int]:
        return [i for i in range(self._output_tabs.count()) if i != keep_idx]

    def _close_tabs(self, indices: list[int]) -> None:
        # high->low so removeTab doesn't shift later indices
        targets = sorted(set(int(i) for i in indices), reverse=True)
        sv = getattr(self, "_state_events", None)

        for i in targets:
            if i < 0 or i >= self._output_tabs.count():
                continue

            w = self._output_tabs.widget(i)

            if w is self.output or w is sv:
                continue

            self._on_close_output_tab(i)

    def _persist_node_log(self, node_id: str) -> None:
        if self.project is None:
            return

        node = self.project.nodes.get(node_id)

        if node is None:
            return

        chunks = self._node_output_full.pop(node_id, None)

        if not chunks:
            return

        try:
            (self.project.node_dir(node) / Project.NODE_LOG_FILENAME).write_text(
                "".join(chunks),
                encoding="utf-8",
            )

        except OSError:
            pass

    # ---- status line ----

    def _active_run_counts(self) -> dict[str, int]:
        if not self.project:
            return {}

        running_builds = 0
        running_tests = 0
        queued_builds = 0
        queued_tests = 0
        ok = 0
        ok_stale = 0
        failed = 0
        manual = 0
        new_unran = 0

        for n in self.project.nodes.values():
            if n.kind == NodeKind.GROUP_OUTPUT:
                continue

            if n.build_state == BuildState.RUNNING:
                running_builds += 1

            elif n.build_state == BuildState.QUEUED:
                queued_builds += 1

            elif n.build_state == BuildState.OK:
                ok += 1

            elif n.build_state == BuildState.OK_STALE:
                ok_stale += 1

            elif n.build_state == BuildState.FAILED:
                failed += 1

            elif n.build_state == BuildState.MANUAL:
                manual += 1

            elif n.build_state == BuildState.NEW:
                new_unran += 1

            if n.test_state == TestState.RUNNING:
                running_tests += 1

            elif n.test_state == TestState.QUEUED:
                queued_tests += 1

        total = sum(1 for n in self.project.nodes.values()
                    if n.kind != NodeKind.GROUP_OUTPUT)

        return {
            "running_builds": running_builds,
            "running_tests": running_tests,
            "queued_builds": queued_builds,
            "queued_tests": queued_tests,
            "ok": ok,
            "ok_stale": ok_stale,
            "failed": failed,
            "manual": manual,
            "new": new_unran,
            "total": total,
        }

    def _init_tray_icon(self) -> None:
        if not QW.QSystemTrayIcon.isSystemTrayAvailable():
            return

        icon = _icon("dependencies")

        if icon.isNull():
            return

        self._tray_icon = QW.QSystemTrayIcon(icon, self)
        self._tray_icon.setToolTip("HTK Graph")
        self._tray_icon.activated.connect(self._on_tray_activated)
        self._tray_icon.show()

    def _on_tray_activated(self, reason: QW.QSystemTrayIcon.ActivationReason) -> None:
        if reason != QW.QSystemTrayIcon.Trigger:
            return

        if self.isMinimized():
            self.showNormal()

        self.activateWindow()
        self.raise_()

    def _has_active_work(self) -> bool:
        if self._runners:
            return True
        if self._test_queue:
            return True
        if self._build_queue:
            return True
        if self._run_plans:
            return True
        if self._lock_pending_builds:
            return True
        if self._lock_pending_tests:
            return True

        return False

    def _notify_all_done(self) -> None:
        if self._has_active_work():
            return
        if not self.project:
            return

        c = self._active_run_counts()
        bits: list[str] = []

        if c.get("ok"):
            bits.append(f"{c['ok']} ok")

        if c.get("failed"):
            bits.append(f"{c['failed']} failed")

        if c.get("ok_stale"):
            bits.append(f"{c['ok_stale']} stale")

        summary = ", ".join(bits) if bits else "no changes"
        proj_name = self.project.root.name if self.project.root else "project"

        if self._tray_icon:
            try:
                self._tray_icon.showMessage(
                    f"HTK Graph — {proj_name}",
                    f"All work finished ({summary}).",
                    QW.QSystemTrayIcon.Information,
                    5000,
                )

            except Exception:
                pass

        try:
            hwnd = int(self.winId())
            self._win_taskbar.flash(hwnd)

        except Exception:
            pass

        self._progress_completed_in_session = 0

        try:
            self._refresh_taskbar_progress()

        except Exception:
            pass

    def _refresh_taskbar_progress(self) -> None:
        tb = getattr(self, "_win_taskbar", None)

        if tb is None:
            return

        try:
            hwnd = int(self.winId())

        except Exception:
            return

        active = (
            len(self._runners)
            + len(self._build_queue)
            + len(self._test_queue)
            + len(self._lock_pending_builds)
            + len(self._lock_pending_tests)
        )

        plan_pending = 0

        for p in self._run_plans:
            plan_pending += max(0, len(p.planned) - len(p.finished) - len(p.inflight))

        pending = active + plan_pending
        total = pending + self._progress_completed_in_session
        done = self._progress_completed_in_session

        if total <= 0:
            tb.clear_progress(hwnd)
            return

        failed = any(p.failed for p in self._run_plans)
        state = TBPF_ERROR if failed else TBPF_NORMAL
        tb.set_progress(hwnd, done, total, state=state)

    def _log_action(self, text: str) -> None:
        if not getattr(self, "_last_action_label", None):
            return

        text = (text or "").strip()
        self._last_action_label.setText(text)

    def _refresh_status_summary(self) -> None:
        try:
            self._refresh_selection_actions()

        except Exception:
            pass

        try:
            self._refresh_tab_indicators()

        except Exception:
            pass

        try:
            self._prune_orphaned_node_log_tabs()

        except Exception:
            pass

        sv = getattr(self, "_state_events", None)

        if sv is not None:
            try:
                sv.refresh_status()

            except Exception:
                pass

        try:
            self._refresh_taskbar_progress()

        except Exception:
            pass

        if not getattr(self, "_status_summary_label", None):
            return

        c = self._active_run_counts()

        if not c:
            self._status_summary_label.setText("")
            return

        def chip(color: str, text: str) -> str:
            return (
                f"<span style='color:{color}; font-size:14px;'>●</span>"
                f"&nbsp;<span style='color:{_T.FG_PRIMARY};'>{text}</span>"
            )

        bits: list[str] = []
        bits.append(chip(
            _T.FG_MUTED,
            f"{c['total']} node{'s' if c['total'] != 1 else ''}"
        ))

        if c["running_builds"]:
            bits.append(chip(_T.STATUS_RUNNING, f"{c['running_builds']} running"))

        if c["running_tests"]:
            bits.append(chip(_RUNNING_TEST_COLOR, f"{c['running_tests']} testing"))

        if c["queued_builds"]:
            bits.append(chip(_T.STATUS_QUEUED, f"{c['queued_builds']} queued"))

        if c["queued_tests"]:
            bits.append(chip(_T.STATUS_TEST_QUEUED, f"{c['queued_tests']} test-queued"))

        if c["ok"]:
            bits.append(chip(_T.STATUS_OK, f"{c['ok']} ok"))

        if c["ok_stale"]:
            bits.append(chip(_T.STATUS_OK_STALE, f"{c['ok_stale']} stale"))

        if c["failed"]:
            bits.append(chip(_T.STATUS_FAILED, f"{c['failed']} failed"))

        if c["manual"]:
            bits.append(chip(_T.STATUS_MANUAL, f"{c['manual']} manual"))

        if c["new"]:
            bits.append(chip(_T.STATUS_NEW, f"{c['new']} new"))

        self._status_summary_label.setText(
            "&nbsp;&nbsp;&nbsp;&nbsp;".join(bits)
        )

    # ---- close ----

    def closeEvent(self, e: QG.QCloseEvent) -> None:
        # _quit_overlay_done re-entry guard: the deferred close()
        # lands back here; second pass skips prompt + save + overlay
        if getattr(self, "_quit_overlay_done", False):
            super().closeEvent(e)
            return

        if self.project and self._runners and not self._confirm_cancel_active_runs(
            title="Quit while nodes are running?",
            accept_label="Cancel runs && quit",
            reject_label="Don't quit",
        ):
            e.ignore()
            return

        # no project = nothing to "cleanly finish"; the dim would just delay the quit
        if not self.project:
            super().closeEvent(e)
            return

        self._save_view_state()

        try:
            self._capture_project_preview()

        except Exception:
            pass

        self.project.save()
        project_lock.release(self.project.root)

        self._show_cleanly_finishing_overlay()
        QW.QApplication.processEvents()

        def _resume_quit() -> None:
            self._quit_overlay_done = True
            self.close()

        QTimer.singleShot(90, _resume_quit)
        e.ignore()

    def _save_view_state(self) -> None:
        if not self.project or not self.canvas:
            return

        try:
            cx, cy, z = self.canvas.capture_view_state()

        except Exception:
            return

        self.project.view_center_x = cx
        self.project.view_center_y = cy
        self.project.view_zoom = z

    PREVIEW_FILE_NAME: str = ".htkgraph_preview.png"
    PREVIEW_W: int = 360
    PREVIEW_H: int = 200

    def _capture_project_preview(self) -> None:
        if not self.project or not self.canvas:
            return

        try:
            pm = self.canvas.render_thumbnail(
                self.PREVIEW_W,
                self.PREVIEW_H,
                from_viewport=True,
            )

        except Exception:
            return

        if pm is None or pm.isNull():
            return

        try:
            out = self.project.root / self.PREVIEW_FILE_NAME
            pm.save(str(out), "PNG")

        except Exception:
            pass
