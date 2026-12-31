"""Desktop UI on Qt (PySide6): the terminal UI's tabs, actions and keys in a window.

The data and the work on it are the Workbench (workbench.py) the terminal UI uses too, run on an asyncio loop in a
background thread; results come back to the Qt thread through a signal. Cells and the detail pane are the Rich text of
views.py and render.py, turned into HTML, so both UIs show the same thing from one place.
"""

import asyncio
import concurrent.futures
import html
import io
import logging
import logging.handlers
import sys
import time
import webbrowser
from collections.abc import Awaitable, Callable, Coroutine
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QPoint,
    QRectF,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QTimer,
    Signal,
    Slot,
)
from PySide6.QtGui import (
    QAbstractTextDocumentLayout,
    QAction,
    QColor,
    QIcon,
    QKeySequence,
    QPalette,
    QTextDocument,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTabBar,
    QTableView,
    QTextBrowser,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)
from rich.console import Console, Group, RenderableType
from rich.segment import Segment
from rich.terminal_theme import TerminalTheme
from rich.text import Text
from sparknh_reader import skill_install as skill
from sparknh_reader.qt import theme as gui_theme
from sparknh_reader.qt.asyncloop import AsyncLoop

from . import config, github, ops, pack, proc, render, views
from . import keys as keytable
from .config import Config
from .gui_settings import open_folder
from .models import CloneJob, PackEntry, RepoState, ReviewItem
from .views import (
    HEADER_SORT,
    PACK_COLUMNS,
    PR_VIEWS,
    REPO_COLUMNS,
    SORTS,
    TAB_GROUP_STARTS,
    TOOL_COLUMNS,
    TOOLS,
    VIEWS,
    action_shown,
    clone_choices,
    clone_list,
    compare_choices,
    compare_value,
    local_branch,
    mine_detail,
    org_detail,
    org_mark,
    org_shown,
    pack_detail,
    pr_matches,
    repo_actions,
    repo_cells,
    repo_detail,
    repo_for,
    review_detail,
    tool_status,
)
from .workbench import Workbench

log = logging.getLogger(__name__)

RESULT = REPO_COLUMNS.index("Result")
HTML_ROLE = Qt.ItemDataRole.UserRole + 1
SORT_ROLE = Qt.ItemDataRole.UserRole + 2
# Toolbar actions that answer to their letter (keytable.letters) on the tabs where they show, as in the terminal UI.
LETTER_ACTIONS = [
    "fetch",
    "pull",
    "to_main",
    "cleanup",
    "rescan",
    "reload_prs",
    "reload_org",
    "compare",
    "toggle_changed",
    "clone",
    "checkout",
    "toggle_team",
    "toggle_drafts",
    "pr_filters",
    "open_web",
    "open_ide",
]
ASC, DESC = Qt.SortOrder.AscendingOrder, Qt.SortOrder.DescendingOrder
PR_SORT_COLUMNS = {"updated": ("Updated", ASC), "small": ("Size", ASC), "large": ("Size", DESC), "repo": ("Repo", ASC)}
REPO_VIEWS = [key for key, (_, keep) in VIEWS.items() if keep is not None]
OPEN_WEB_TIP = "The PR of the line, a new one for a pushed branch without, or the GitHub page"
HISTORY_SIZE = 300  # messages kept for the status bar's history
VIEW_KEYS = list(VIEWS)  # the same tabs as the terminal UI, in the same order

# ANSI colors the Rich styles map to, picked to read well on a light or a dark window.
_DARK = (
    [(60, 60, 60), (239, 83, 80), (102, 187, 106), (255, 202, 40), (66, 165, 245), (206, 147, 216), (77, 208, 225)]
    + [(200, 200, 200)],
    [(130, 130, 130), (255, 138, 128), (165, 214, 167), (255, 224, 130), (144, 202, 249), (225, 190, 231)]
    + [(128, 222, 234), (255, 255, 255)],
)
_LIGHT = (
    [(0, 0, 0), (198, 40, 40), (46, 125, 50), (166, 110, 0), (21, 101, 192), (142, 36, 170), (0, 131, 143)]
    + [(90, 90, 90)],
    [(100, 100, 100), (229, 57, 53), (67, 160, 71), (190, 130, 0), (30, 136, 229), (171, 71, 188), (0, 151, 167)]
    + [(40, 40, 40)],
)
_MONO = "Consolas, 'Cascadia Mono', Menlo, 'DejaVu Sans Mono', monospace"


def _extra_sheet(name: str, size: int) -> str:
    """The main window's own widgets: a bigger cog, no arrow on the history button, the history list framed."""
    points = size or gui_theme.FONT_SIZE
    sheet = f"""
QToolButton#cog {{ font-size: {points * 1.6:.1f}pt; }}
QToolButton#history-button::menu-indicator {{ image: none; width: 0; }}
"""
    if c := gui_theme.colors(name):
        sheet += f"QListWidget#history {{ border: 1px solid {c['primary'].hex6}; padding: 4px; }}\n"
    return sheet


def apply_theme(app: QApplication, name: str, size: int = 0) -> None:
    """The theme and text size for the whole app, the main window's own style sheet included."""
    gui_theme.apply(app, name, size, extra_sheet=_extra_sheet(name, size))


def theme_for(palette: QPalette, name: str = "") -> TerminalTheme:
    """The colors Rich text is shown in. A Textual theme's own red, green and yellow, as the TUI shows them."""
    bg, fg = palette.color(QPalette.ColorRole.Base), palette.color(QPalette.ColorRole.Text)
    normal, bright = (list(colors) for colors in (_DARK if bg.lightness() < 128 else _LIGHT))
    themed = gui_theme.colors(name)
    if themed:
        for index, key in ((1, "error"), (2, "success"), (3, "warning")):
            normal[index] = bright[index] = themed[key].rgb
    return TerminalTheme(bg.getRgb()[:3], fg.getRgb()[:3], normal, bright)


_CELLS = Console(width=1000, color_system="truecolor", file=io.StringIO(), legacy_windows=False)


def _blend(a: tuple[int, int, int], b: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*((x + y) // 2 for x, y in zip(a, b, strict=True)))


def text_html(text: Text, theme: TerminalTheme) -> str:
    """One line of Rich text as Qt rich text (colors, bold, italic, dim)."""
    parts = []
    segments = list(text.render(_CELLS))
    if not text.spans and text.style:  # render() only applies the base style when there are spans
        segments = [Segment(text.plain, _CELLS.get_style(text.style))]
    for seg in segments:
        chunk = html.escape(seg.text).replace(" ", "&nbsp;")
        style = seg.style
        if not style or not chunk:
            parts.append(chunk)
            continue
        css = []
        fg = style.color.get_truecolor(theme) if style.color and not style.color.is_default else theme.foreground_color
        if style.dim:
            css.append(f"color:{_blend(tuple(fg), tuple(theme.background_color))}")
        elif style.color and not style.color.is_default:
            css.append(f"color:{fg.hex}")
        if style.bold:
            css.append("font-weight:600")
        if style.italic:
            css.append("font-style:italic")
        if style.strike:
            css.append("text-decoration:line-through")
        parts.append(f'<span style="{";".join(css)}">{chunk}</span>' if css else chunk)
    return "".join(parts)


def rich_html(renderable: RenderableType, theme: TerminalTheme, width: int, size: int = 0) -> str:
    """A Rich renderable (tables included) as preformatted HTML, for the detail pane. size: points, 0 the default."""
    console = Console(record=True, width=width, file=io.StringIO(), color_system="truecolor", legacy_windows=False)
    console.print(renderable)
    points = round((size or gui_theme.FONT_SIZE) * 1.1, 1)  # <pre> ignores the widget size; monospace reads smaller
    code_format = f'<pre style="font-family:{_MONO}; font-size:{points}pt; color:{{foreground}}">{{code}}</pre>'
    return console.export_html(theme=theme, inline_styles=True, code_format=code_format)


# --- the work, without any widget ---------------------------------------------


class Bridge(QObject):
    """Runs functions on the Qt thread when asked from any thread."""

    call = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self.call.connect(self._run)  # a slot of an object living on the Qt thread: queued from other threads

    @Slot(object)
    def _run(self, fn: Callable[[], None]) -> None:
        fn()


# --- the tables -----------------------------------------------------------------


def _runs(rows: list[int]) -> list[tuple[int, int]]:
    """Sorted row numbers as (first, last) runs of consecutive ones."""
    runs: list[tuple[int, int]] = []
    for row in rows:
        if runs and runs[-1][1] == row - 1:
            runs[-1] = (runs[-1][0], row)
        else:
            runs.append((row, row))
    return runs


class RichModel(QAbstractTableModel):
    """Rows of objects shown as Rich text cells; subclasses say how to render, key and sort them."""

    columns: tuple[str, ...] = ()

    def __init__(self, theme: TerminalTheme) -> None:
        super().__init__()
        self.theme = theme
        self.headers = list(self.columns)
        self.rows: list = []
        self._cells: list[list[tuple[str, str]]] = []  # (plain, html) per column

    def cells(self, obj) -> list[Text]:
        raise NotImplementedError

    def key(self, obj) -> object:
        raise NotImplementedError

    def sort_key(self, obj, column: str, plain: str) -> object:
        return plain.lower()

    def _render(self, obj) -> list[tuple[str, str]]:
        return [(t.plain, text_html(t, self.theme)) for t in self.cells(obj)]

    def set_rows(self, rows: list) -> None:
        """Update in place rather than reset, so the views keep their selection and scroll position.

        The order of the rows here does not matter: the views sort them.
        """
        new = {self.key(obj): obj for obj in rows}
        gone = [i for i, obj in enumerate(self.rows) if self.key(obj) not in new]
        for first, last in reversed(_runs(gone)):
            self.beginRemoveRows(QModelIndex(), first, last)
            del self.rows[first : last + 1], self._cells[first : last + 1]
            self.endRemoveRows()
        at = {self.key(obj): i for i, obj in enumerate(self.rows)}
        added = []
        for key, obj in new.items():
            if key in at:
                self.rows[at[key]], self._cells[at[key]] = obj, self._render(obj)
            else:
                added.append(obj)
        if self.rows:  # one signal for all: the views sort and filter the rows again
            self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows) - 1, len(self.columns) - 1))
        self._append(added)

    def set_headers(self, labels: dict[str, str]) -> None:
        self.headers = [labels.get(c, c) for c in self.columns]
        self.headerDataChanged.emit(Qt.Orientation.Horizontal, 0, len(self.columns) - 1)

    def update_rows(self, objs: list) -> None:
        """Change or add these rows and leave the others: one signal, so one repaint, for all of them."""
        at = {self.key(obj): i for i, obj in enumerate(self.rows)}
        changed, added = [], []
        for obj in objs:
            i = at.get(self.key(obj))
            if i is None:
                added.append(obj)
            else:
                self.rows[i], self._cells[i] = obj, self._render(obj)
                changed.append(i)
        if changed:
            self.dataChanged.emit(self.index(min(changed), 0), self.index(max(changed), len(self.columns) - 1))
        self._append(added)

    def _append(self, added: list) -> None:
        if added:
            self.beginInsertRows(QModelIndex(), len(self.rows), len(self.rows) + len(added) - 1)
            self.rows += added
            self._cells += [self._render(obj) for obj in added]
            self.endInsertRows()

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self.columns)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section]
        return None

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        obj = self.rows[index.row()]
        plain, rich = self._cells[index.row()][index.column()]
        if role in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return plain
        if role == HTML_ROLE:
            return rich
        if role == SORT_ROLE:
            return self.sort_key(obj, self.columns[index.column()], plain)
        if role == Qt.ItemDataRole.UserRole:
            return obj
        return None


class RepoModel(RichModel):
    columns = REPO_COLUMNS

    def __init__(self, theme: TerminalTheme) -> None:
        super().__init__(theme)
        self.pending: dict[Path, str] = {}  # repos a batch has not reached yet, and what it is doing

    def cells(self, st: RepoState) -> list[Text]:
        cells = repo_cells(st, render.NO_CLIP)
        if st.path in self.pending:
            cells[RESULT] = Text(f"{self.pending[st.path].lower()}...", "dim italic")
        return cells

    def key(self, st: RepoState) -> Path:
        return st.path

    def sort_key(self, st: RepoState, column: str, plain: str) -> object:
        key = HEADER_SORT.get(column)
        return SORTS[key][1](st) if key else plain.lower()

    def mark(self, paths: list[Path], label: str) -> None:
        """Show at once which repos a batch is about to work on."""
        self.pending = dict.fromkeys(paths, label)
        self._rerender()

    def unmark(self) -> None:
        if self.pending:
            self.pending = {}
            self._rerender()

    def _rerender(self) -> None:
        self._cells = [self._render(st) for st in self.rows]
        if self.rows:
            self.dataChanged.emit(self.index(0, RESULT), self.index(len(self.rows) - 1, RESULT))

    def update_rows(self, objs: list) -> None:
        for st in objs:
            self.pending.pop(st.path, None)
        super().update_rows(objs)


class PackModel(RichModel):
    columns = PACK_COLUMNS

    def cells(self, entry: PackEntry) -> list[Text]:
        return render.pack_row(entry, render.NO_CLIP)

    def key(self, entry: PackEntry) -> str:
        return entry.name


class PrModel(RichModel):
    """Pull requests in the order GitHub gives them (newest update first), sortable by size like the TUI."""

    def __init__(self, theme: TerminalTheme) -> None:
        super().__init__(theme)
        self.states: list[RepoState] = []  # the checkouts, for what a PR has here
        self.order: dict[str, int] = {}

    def set_rows(self, rows: list) -> None:
        self.order = {item.pr.url: i for i, item in enumerate(rows)}
        super().set_rows(rows)

    def key(self, item: ReviewItem) -> str:
        return item.pr.url

    def sort_key(self, item: ReviewItem, column: str, plain: str) -> object:
        if column == "Updated":
            return self.order.get(item.pr.url, 0)
        if column == "Size":
            return item.pr.size
        return plain.lower()


class MineModel(PrModel):
    """Your open PRs, with the local branch each one comes from."""

    columns = render.MINE_COLUMNS

    def cells(self, item: ReviewItem) -> list[Text]:
        local = local_branch(item, self.states)
        return render.mine_row(item, local[1] if local else "", render.NO_CLIP)


class ReviewModel(PrModel):
    """Open PRs waiting on your review, yours personally or through a team."""

    columns = render.REVIEW_COLUMNS

    def cells(self, item: ReviewItem) -> list[Text]:
        return render.review_row(item, render.NO_CLIP)


class ToolModel(RichModel):
    """The Tools tab: one line per tool, as in the terminal UI."""

    columns = TOOL_COLUMNS

    def cells(self, tool: tuple) -> list[Text]:
        return [Text(tool[1], "bold"), Text(tool[2])]

    def key(self, tool: tuple) -> str:
        return tool[0]


class OrgModel(PrModel):
    """Every open PR of the org, marked when you wrote it, are asked to review it, or reviewed it."""

    columns = render.ORG_COLUMNS

    def __init__(self, theme: TerminalTheme) -> None:
        super().__init__(theme)
        self.mark: Callable[[ReviewItem], str] = lambda item: ""

    def cells(self, item: ReviewItem) -> list[Text]:
        return render.org_row(item, self.mark(item), render.NO_CLIP)


class RichFilter(QSortFilterProxyModel):
    """Keeps the rows a tab and the name filter let through, and sorts by each model's own keys."""

    def __init__(self, accept: Callable[[object], bool]) -> None:
        super().__init__()
        self.accept = accept

    def refilter(self) -> None:
        self.beginFilterChange()
        self.endFilterChange()

    def filterAcceptsRow(self, row: int, parent: QModelIndex | QPersistentModelIndex) -> bool:
        return self.accept(self.sourceModel().rows[row])

    def lessThan(self, left: QModelIndex | QPersistentModelIndex, right: QModelIndex | QPersistentModelIndex) -> bool:
        return left.data(SORT_ROLE) < right.data(SORT_ROLE)


class RichDelegate(QStyledItemDelegate):
    """Paints a cell's HTML, so one cell can hold several colors like in the terminal UI."""

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._docs: dict[tuple[str, str], QTextDocument] = {}

    def _doc(self, rich: str, option: QStyleOptionViewItem) -> QTextDocument:
        key = (rich, option.font.key())
        doc = self._docs.get(key)
        if doc is None:
            if len(self._docs) > 4000:
                self._docs.clear()
            doc = QTextDocument()
            doc.setDocumentMargin(0)
            doc.setDefaultFont(option.font)
            doc.setHtml(rich)
            self._docs[key] = doc
        return doc

    def paint(self, painter, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> None:
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style() if opt.widget else QApplication.style()
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        doc = self._doc(index.data(HTML_ROLE) or "", option)
        rect = option.rect.adjusted(6, 0, -4, 0)
        ctx = QAbstractTextDocumentLayout.PaintContext()
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        role = QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Text
        group = QPalette.ColorGroup.Active  # the group the style painted the background with
        if not option.state & QStyle.StateFlag.State_Enabled:
            group = QPalette.ColorGroup.Disabled
        elif not option.state & QStyle.StateFlag.State_Active:
            group = QPalette.ColorGroup.Inactive
        ctx.palette.setColor(QPalette.ColorRole.Text, option.palette.color(group, role))
        ctx.clip = QRectF(0, 0, rect.width(), rect.height())
        painter.save()
        painter.translate(rect.left(), rect.top() + (rect.height() - doc.size().height()) / 2)
        painter.setClipRect(ctx.clip)
        doc.documentLayout().draw(painter, ctx)
        painter.restore()

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        doc = self._doc(index.data(HTML_ROLE) or "", option)
        return QSize(int(doc.idealWidth()) + 14, int(doc.size().height()) + 8)


class RichTable(QTableView):
    """A sortable, filterable table of a RichModel. Keys go to `on_key`, for the TUI's keys."""

    def __init__(
        self, model: RichModel, accept: Callable[[object], bool], row_height: int, sort_column: str = ""
    ) -> None:
        super().__init__()
        self.source = model
        self.dragged = False  # a column was sized by hand: the contents no longer size them
        self._fitting = False
        self.proxy = RichFilter(accept)
        self.proxy.setSourceModel(model)
        self.on_key: Callable[[str], bool] = lambda key: False  # a printable key, or tab, backtab, escape
        self.setModel(self.proxy)
        self.setItemDelegate(RichDelegate(self))
        self.setSortingEnabled(True)
        column = model.columns.index(sort_column) if sort_column in model.columns else 0
        self.sortByColumn(column, Qt.SortOrder.AscendingOrder)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(row_height)
        self.horizontalHeader().setStretchLastSection(True)
        self.horizontalHeader().setHighlightSections(False)
        self.horizontalHeader().setResizeContentsPrecision(-1)  # every row: a long name far down must fit too
        self.horizontalHeader().sectionResized.connect(self._resized)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

    def fit_columns(self) -> None:
        """Size the columns to their contents, the last one still taking the width that is left."""
        self._fitting = True
        try:
            self.resizeColumnsToContents()
            header = self.horizontalHeader()
            header.setStretchLastSection(False)  # sizing the last section turns its stretch off until set again
            header.setStretchLastSection(True)
        finally:
            self._fitting = False

    def _resized(self, section: int, old: int, new: int) -> None:
        # The last column follows the window's width, one that is hidden or shown again goes to or from 0 (Qt may say
        # so later); any other one changing outside fit_columns was dragged.
        if not self._fitting and old and new and section != len(self.source.columns) - 1:
            self.dragged = True

    def current(self) -> object | None:
        index = self.currentIndex()
        return index.data(Qt.ItemDataRole.UserRole) if index.isValid() else None

    def keyPressEvent(self, event) -> None:
        mods = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        if mods in (Qt.KeyboardModifier.NoModifier, Qt.KeyboardModifier.ShiftModifier):
            named = {Qt.Key.Key_Tab: "tab", Qt.Key.Key_Backtab: "backtab", Qt.Key.Key_Escape: "escape"}
            text = event.text()
            key = named.get(event.key()) or (text if text.isprintable() and text.strip() else "")
            if key and self.on_key(key):
                return
        super().keyPressEvent(event)


class FilterBox(QLineEdit):
    """The name filter: Esc clears it, Enter or Down goes back to the list, as in the terminal UI."""

    def __init__(self, leave: Callable[[], None]) -> None:
        super().__init__()
        self.leave = leave

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.clear()
            self.leave()
        elif event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Down):
            self.leave()
        else:
            super().keyPressEvent(event)


class KeyMenu(QMenu):
    """A menu whose entries also answer to their letter, like the terminal UI's menus."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.chosen: QAction | None = None

    def keyPressEvent(self, event) -> None:
        key = event.text().lower()
        for action in self.actions():
            if key and action.isEnabled() and action.shortcut().toString().lower() == key:
                self.chosen = action
                self.close()
                return
        super().keyPressEvent(event)


def pack_actions(entry: PackEntry, cfg: Config) -> list[tuple[str, str, str, str | None]]:
    """(key, id, label, reason it is unavailable) for a pack mod, with the TUI's Pack tab keys."""
    job = pack.clone_job(entry, cfg.root, cfg.clone_protocol)
    no_clone = None
    if entry.local:
        no_clone = "already checked out"
    elif entry.closed:
        no_clone = "closed source"
    elif not job:
        no_clone = "source repository unknown"
    elif job.dest.exists():
        no_clone = f"{job.dest.name} already exists"
    where = f"{entry.repo} @ {entry.branch}" if entry.branch else entry.repo or entry.name
    on_web = "Open on GitHub" if entry.host == "github.com" and entry.repo else "Open web page"
    return [
        ("c", "clone", f"Clone {where}", no_clone),
        ("w", "web", on_web, None if entry.web_url else "no web page known"),
        ("e", "folder", "Open in file manager", None if entry.local else "not checked out"),
        ("t", "terminal", "Open terminal here", None if entry.local else "not checked out"),
        ("o", "ide", "Open in IntelliJ", None if entry.local and not cfg.ide_off else "not checked out"),
        ("r", "refresh", "Download the pack data again", None),
    ]


def pr_actions(item: ReviewItem, st: RepoState | None, cfg: Config) -> list[tuple[str, str, str, str | None]]:
    """(key, id, label, reason it is unavailable) for a pull request, with the TUI's PR tab keys."""
    here = None if st else f"{item.repo} is not checked out here"
    no_checkout = here or (f"{st.name} has uncommitted changes" if st and st.dirty else None)
    return [
        ("w", "web", f"Open #{item.pr.number} in the browser", None),
        ("c", "checkout", f"Check out #{item.pr.number}" + (f" in {st.name}" if st else ""), no_checkout),
        ("o", "ide", "Open in IntelliJ", here or ("turned off in Settings" if cfg.ide_off else None)),
        ("e", "folder", "Open in file manager", here),
        ("t", "terminal", "Open terminal here", here),
    ]


class HistoryMenu(QMenu):
    """The status bar's earlier messages, newest first, as the History button's menu: a click elsewhere, on the
    button again or Esc closes it, as any menu. Ctrl+C copies the selected lines."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.list = QListWidget()
        self.list.setObjectName("history")  # framed, by the style sheet
        self.list.setWordWrap(True)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        holder = QWidgetAction(self)
        holder.setDefaultWidget(self.list)
        self.addAction(holder)
        self.anchor: QWidget | None = None  # opens above it, right edges lined up: the button sits in a corner

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if self.anchor is not None:  # Qt puts a button's menu below it, off the window from the status bar
            corner = self.anchor.mapToGlobal(QPoint(self.anchor.width(), 0))
            self.move(corner.x() - self.width(), corner.y() - self.height())

    def fill(self, messages: list[tuple[str, str, bool]], warning: str, size: QSize) -> None:
        self.list.clear()
        for when, text, warned in reversed(messages):
            item = QListWidgetItem(f"{when}  {text}")
            if warned:
                item.setForeground(QColor(warning))
            self.list.addItem(item)
        if not messages:
            item = QListWidgetItem("No messages yet")
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.list.addItem(item)
        self.list.setFixedSize(size)

    def keyPressEvent(self, event) -> None:
        if event.matches(QKeySequence.StandardKey.Copy):
            QApplication.clipboard().setText("\n".join(item.text() for item in self.list.selectedItems()))
        else:
            super().keyPressEvent(event)


class ConfirmDialog(QDialog):
    """Yes or no on a list (HTML), with an optional checkbox. No is the default: Enter alone never confirms."""

    def __init__(self, parent: QWidget, title: str, body: str, option: str = "", checked: bool = True) -> None:
        super().__init__(parent)
        self.setWindowTitle("NH Workbench")
        self.resize(820, 440)
        head = QLabel(title)
        head.setObjectName("title")  # bigger and bold, by the style sheet
        text = QTextBrowser()
        text.setHtml(body)
        self.option = QCheckBox(option)
        self.option.setChecked(checked)
        self.option.setVisible(bool(option))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Yes | QDialogButtonBox.StandardButton.No)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Yes).setAutoDefault(False)
        no = buttons.button(QDialogButtonBox.StandardButton.No)
        no.setDefault(True)
        no.setFocus()
        layout = QVBoxLayout(self)
        layout.addWidget(head)
        layout.addWidget(text, 1)
        layout.addWidget(self.option)
        layout.addWidget(buttons)

    def checked(self) -> bool:
        return self.option.isChecked()


class KeepDialog(QDialog):
    """Tick the branches of a repo that the cleanup must never delete."""

    def __init__(self, parent: QWidget, st: RepoState, kept: list[str]) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Protect branches of {st.name}")
        self.resize(460, 380)
        self.list = QListWidget()
        local = [b.name for b in st.branches]
        for name in local + [k for k in kept if k not in local]:
            item = QListWidgetItem(name if name in local else f"{name}  (no local branch)")
            item.setData(Qt.ItemDataRole.UserRole, name)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked if name in kept else Qt.CheckState.Unchecked)
            self.list.addItem(item)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Ticked branches are never deleted by the cleanup."))
        layout.addWidget(self.list, 1)
        layout.addWidget(buttons)

    def chosen(self) -> list[str]:
        items = [self.list.item(i) for i in range(self.list.count())]
        return [i.data(Qt.ItemDataRole.UserRole) for i in items if i.checkState() == Qt.CheckState.Checked]


# --- the window -----------------------------------------------------------------


class SparkHost:
    """What the spark window needs of this app (sparknh_reader.qt.host.Host).

    Its own object rather than MainWindow: the reader gives a host that has an open_settings method a ⚙ button
    calling it with the window, and MainWindow's open_settings is this app's own Settings."""

    title_suffix = " - NH Workbench"
    owns_updates = False  # updated with this app, through its lock file

    def __init__(self, main: "MainWindow") -> None:
        self.main = main

    @property
    def theme_name(self) -> str:
        return self.main.theme_name

    def submit(self, coro: Coroutine) -> concurrent.futures.Future:
        return self.main.loop.submit(coro)

    def post(self, fn: Callable[[], None]) -> None:
        self.main.post(fn)

    def key_letters(self) -> dict[str, str]:
        return keytable.letters(self.main.cfg)

    def icon(self) -> QIcon:
        return self.main.windowIcon()


class MainWindow(QMainWindow):
    def __init__(self, cfg: Config, root_override: Path | None = None) -> None:
        super().__init__()
        self.cfg = cfg
        self.root_override = root_override  # --root: wins over the config file until the folder is changed
        self.bridge = Bridge()
        self.loop = AsyncLoop("nhwb-async")
        self.theme_name = gui_theme.theme_name(cfg.theme)
        self.theme = theme_for(QApplication.palette(), self.theme_name)
        self.wb = Workbench(
            cfg,
            on_repo=self._later(self._repo_loaded),
            on_change=self._later(self._all_loaded),
            on_progress=self._later(self._progress),
            notify=self._later(lambda text, severity: self._notify(text, severity != "information")),
            name_of=lambda action: "Settings (⚙)" if action == "extras" else keytable.BY_ID[action].label,
        )
        self.setWindowTitle(f"NH Workbench - {cfg.root}")
        icon = Path(__file__).resolve().parents[2] / "nh-workbench.ico"  # in a checkout, not in a wheel
        if icon.is_file():
            self.setWindowIcon(QIcon(str(icon)))
        self._build()
        room = self.screen().availableGeometry().width()
        self.resize(min(max(1400, self.toolbar.sizeHint().width()), max(room, 1400)), 820)  # large text needs more
        self._warn_key_clashes()
        self.load: concurrent.futures.Future | None = None
        self._rescan()
        self.run(self.wb.check_tool())
        self.refresh_timer = QTimer(self)  # checked every minute, so a new interval applies without a restart
        self.refresh_timer.timeout.connect(self._auto_refresh)
        self.refresh_timer.start(60_000)

    def _build(self) -> None:
        self.running = ""  # label of the batch in progress
        self.rescan_next = False  # the repos, or their settings, changed during it
        self.progress_text = ""  # what the progress put in the status bar, replaced when it ends
        self.progress_done = 0
        # Repos scanned since they were last shown: hundreds come in within seconds, and each repaint takes a while.
        self.arrived: dict[Path, RepoState] = {}
        self.flush_timer = QTimer(self)
        self.flush_timer.setSingleShot(True)
        self.flush_timer.setInterval(100)
        self.flush_timer.timeout.connect(self._flush)
        self.last_loaded = 0.0  # time.monotonic() of the last rescan, for auto-refresh
        self.stop_button = QToolButton()  # beside the progress bar, while something runs
        self.stop_button.setAutoRaise(True)
        self.stop_button.clicked.connect(self._stop)
        self.stop_button.hide()
        bar = QToolBar("Actions")
        bar.setMovable(False)
        self.addToolBar(bar)
        # Named like the terminal UI's actions: action_shown() decides on which tabs each one appears.
        self.tab_actions: dict[str, QAction] = {}
        # Keys, and the labels and tooltips naming them: _apply_keys, from the config.
        self.labels: dict[str, str] = {}
        self.tips: dict[str, str] = {}
        for action_id, label, slot, tip in (
            ("fetch", "Fetch all", lambda: self._operate("Fetching", ops.fetch_repo), "Fetch every repo"),
            ("pull", "Pull safe", lambda: self._operate("Pulling", ops.pull_repo), "Fast-forward main if safe"),
            (
                "to_main",
                "To main",
                lambda: self._to_main_all(),
                "Switch repos parked on a merged PR branch back to main",
            ),
            ("cleanup", "Cleanup", lambda: self._cleanup(list(self.model.rows)), "Delete merged local branches"),
            ("rescan", "Rescan", lambda: self._rescan(), "Read every repo again"),
            ("reload_prs", "Refresh from GitHub", self._reload_prs, "Load your PRs and reviews again"),
            ("reload_org", "Search again", lambda: self.run(self.wb.reload_org()), "Search the org's PRs"),
            ("compare", "Compare with...", self._pick_compare, "The build the second version column shows"),
            ("toggle_changed", "Only changed", self._toggle_changed, "Only mods whose two versions differ"),
            ("clone", "Clone", lambda: self._act("clone"), "Clone the selected mod"),
            ("checkout", "Check out", lambda: self._act("checkout"), "Check out the selected PR"),
            ("toggle_team", "Team reviews", self._toggle_team, "Also requests made to your teams"),
            ("toggle_drafts", "Drafts", self._refresh_org, "Also list draft PRs"),
            ("pr_filters", "Show only...", self._pr_filters, "Only some of the org's PRs"),
            ("open_web", "Open in browser", lambda: self._act("web"), OPEN_WEB_TIP),
            ("open_ide", "Open in IntelliJ", lambda: self._act("ide"), "Open the checkout of the line"),
        ):
            action = QAction(label, self)
            self.labels[action_id], self.tips[action_id] = label, tip
            action.triggered.connect(slot)
            bar.addAction(action)
            self.tab_actions[action_id] = action
        self.toolbar = bar
        for key in ("toggle_team", "toggle_drafts", "toggle_changed"):
            self.tab_actions[key].setCheckable(True)
        batch = ("fetch", "pull", "to_main", "cleanup", "rescan", "reload_prs", "clone", "checkout", "toggle_team")
        self.batch_actions = [self.tab_actions[k] for k in batch]
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        bar.addWidget(spacer)
        self.filter = FilterBox(lambda: self.table.setFocus())
        self.filter.setClearButtonEnabled(True)
        self.filter.setFixedWidth(260)
        self.filter.textChanged.connect(lambda _: self._apply_view())
        self.filter_action = bar.addWidget(self.filter)
        self.cog = cog = QToolButton()
        cog.setText("⚙")
        cog.setObjectName("cog")  # bigger, by the style sheet
        cog.setAutoRaise(True)
        cog.clicked.connect(lambda: self.open_settings())
        bar.addWidget(cog)
        self.key_actions: dict[str, QAction] = {}  # rebindable shortcuts off the toolbar
        for key_id, slot in (
            ("filter", lambda: (self.filter.setFocus(), self.filter.selectAll())),
            ("stop", lambda: self._stop()),
            ("extras", lambda: self.open_settings()),
            ("open_files", lambda: self._act("folder")),
            ("open_terminal", lambda: self._act("terminal")),
            ("quit", self.close),
        ):
            shortcut = QAction(self)
            shortcut.triggered.connect(slot)
            self.addAction(shortcut)
            self.key_actions[key_id] = shortcut
        for keys, slot in (("Ctrl+Tab", lambda: self._cycle_view(1)), ("Ctrl+Shift+Tab", lambda: self._cycle_view(-1))):
            shortcut = QAction(self)
            shortcut.setShortcut(QKeySequence(keys))
            shortcut.triggered.connect(slot)
            self.addAction(shortcut)
        self._apply_keys()

        self.tabs = QTabBar()
        self.tabs.setDrawBase(False)
        self.tabs.setExpanding(False)
        for key in VIEW_KEYS:
            if key in TAB_GROUP_STARTS:  # a divider between the repo, PR and other tabs: a tab that cannot be picked
                self.tabs.setTabEnabled(self.tabs.addTab("│"), False)
            self.tabs.setTabData(self.tabs.addTab(VIEWS[key][0]), key)
        self.tabs.currentChanged.connect(lambda _: self._apply_view())

        height = gui_theme.row_height(self.cfg.font_size)
        self.repos = RichTable(RepoModel(self.theme), self._repo_shown, height)
        self.mine = RichTable(MineModel(self.theme), self._pr_shown, height, sort_column="Updated")
        self.reviews = RichTable(ReviewModel(self.theme), self._pr_shown, height, sort_column="Updated")
        self.org_urls: set[str] = set()  # the org PRs that pass the Drafts and Show only choices
        self.org = RichTable(OrgModel(self.theme), self._org_pr_shown, height, sort_column="Updated")
        self.org.source.mark = self._org_mark
        self.pack = RichTable(PackModel(self.theme), self._entry_shown, height)
        # Tabs with their own table; the repo tabs share one.
        self.tools = RichTable(ToolModel(self.theme), lambda tool: True, height)
        self.tools.source.set_rows(TOOLS)
        self.tools.setSortingEnabled(False)
        self.tools.proxy.sort(-1)  # back to the terminal UI's order
        self.tools.fit_columns()
        self.spark_window = None
        self.mirror_window = None
        self.tables = {"mine": self.mine, "reviews": self.reviews, "org": self.org, "pack": self.pack}
        self.tables["tools"] = self.tools
        for table in (self.repos, self.pack):
            table.horizontalHeader().setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            table.horizontalHeader().customContextMenuRequested.connect(lambda _: self._pick_compare())
        self._set_version_columns()
        self.stack = QStackedWidget()
        for table in (self.repos, *self.tables.values()):
            table.customContextMenuRequested.connect(lambda pos, t=table: self._menu(t.viewport().mapToGlobal(pos)))
            table.selectionModel().currentRowChanged.connect(lambda *_: self._update_detail())
            self.stack.addWidget(table)
        for table in (self.repos, *self.tables.values()):
            table.on_key = self._key
        self.repos.activated.connect(lambda _: self._menu())  # Enter or double click
        self.pack.activated.connect(lambda _: self._menu())
        self.tools.activated.connect(lambda _: self._open_tool(self._selected_tool()))  # as in the TUI: Enter runs it
        for key in PR_VIEWS:  # as in the terminal UI: Enter opens the PR
            self.tables[key].activated.connect(lambda _: self._act("web"))

        self.detail = QTextBrowser()
        self.detail.setOpenExternalLinks(True)
        self.detail.setPlaceholderText("Select a line")

        top = QWidget()
        layout = QVBoxLayout(top)
        layout.setContentsMargins(6, 4, 6, 0)
        layout.setSpacing(2)
        layout.addWidget(self.tabs)
        layout.addWidget(self.stack)
        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(top)
        split.addWidget(self.detail)
        split.setStretchFactor(0, 3)
        split.setStretchFactor(1, 1)
        self.setCentralWidget(split)

        self.message = QLabel()
        self.progress = QProgressBar()
        self.progress.setFixedWidth(240)
        self.progress.setFormat("%v/%m")
        self.progress.hide()
        self.statusBar().addWidget(self.message, 1)
        self.statusBar().addPermanentWidget(self.progress)
        self.statusBar().addPermanentWidget(self.stop_button)
        self.history: list[tuple[str, str, bool]] = []  # (time, text, warning), oldest first
        self.unseen_warnings = 0
        self.history_menu = HistoryMenu(self)
        self.history_menu.aboutToShow.connect(self._fill_history)
        self.history_button = QToolButton()
        self.history_button.setObjectName("history-button")  # no menu arrow, by the style sheet
        self.history_button.setAutoRaise(True)
        self.history_button.setToolTip("Earlier messages")
        self.history_button.setMenu(self.history_menu)
        self.history_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.history_menu.anchor = self.history_button
        self.statusBar().addPermanentWidget(self.history_button)
        self._update_history_button()
        self._show_actions()

    @property
    def model(self) -> RepoModel:
        return self.repos.source

    @property
    def table(self) -> RichTable:
        return self.tables.get(self._view(), self.repos)

    # --- plumbing between the two threads

    def post(self, fn: Callable[[], None]) -> None:
        """Run fn on the Qt thread, from any thread; dropped once the window is gone."""
        try:
            self.bridge.call.emit(fn)
        except RuntimeError:  # the window was closed while the work ran: nothing left to show it in
            pass

    def _later(self, fn: Callable) -> Callable:
        """Wrap fn so that calling it from the asyncio thread runs it on the Qt thread."""
        return lambda *args: self.post(lambda: fn(*args))

    def run(self, coro: Coroutine) -> concurrent.futures.Future:
        future = self.loop.submit(coro)

        def done(f: concurrent.futures.Future) -> None:
            if not f.cancelled() and f.exception():
                log.error("background task failed", exc_info=f.exception())
                self.post(lambda: self._notify(f"Failed: {f.exception()}", True))

        future.add_done_callback(done)
        return future

    def _then(self, coro: Coroutine, callback: Callable[[object], object]) -> None:
        """Run coro in the background, then callback with its result on the Qt thread."""

        async def chain() -> None:
            result = await coro
            self.post(lambda: callback(result))

        self.run(chain())

    def closeEvent(self, event) -> None:
        if self.spark_window is not None:  # a window of its own: it would outlive the loop it runs on
            self.spark_window.close()
        if not self.loop.stopping:  # not closed before
            self.hide()
            self.loop.submit(self._end_work()).result()
        self.loop.stop()
        super().closeEvent(event)

    async def _end_work(self) -> None:
        """Cancel what runs, but let git finish what it is writing: killed halfway it leaves the checkout stuck."""
        tasks = self.loop.tasks - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        if tasks:  # they stop their processes, and remove half a clone
            await asyncio.wait(tasks, timeout=10)
        while proc.writing:
            await asyncio.sleep(0.05)

    # --- results coming in

    def _repo_loaded(self, st: RepoState) -> None:
        self.arrived[st.path] = st
        if not self.flush_timer.isActive():
            self.flush_timer.start()

    def _flush(self) -> None:
        """Show the repos and the progress that came in since the last time."""
        self.flush_timer.stop()
        arrived, self.arrived = self.arrived, {}
        if arrived:
            self.model.update_rows(list(arrived.values()))
            self._count_tabs()
            if self._selected() and self._selected().path in arrived:
                self._update_detail()
        self.progress.setValue(self.progress_done)

    def _all_loaded(self, states: list[RepoState], entries: list[PackEntry], prs: dict[str, list[ReviewItem]]) -> None:
        self._flush()
        loaded = [(self.repos, states), (self.pack, entries)]
        for key in PR_VIEWS:
            self.tables[key].source.states = states
            loaded.append((self.tables[key], prs.get(key, [])))
        for table, rows in loaded:
            table.source.set_rows(rows)  # in place: the selected line stays selected unless it is gone
            if not table.currentIndex().isValid() and table.proxy.rowCount():
                table.selectRow(0)
        self._set_version_columns()
        self._refresh_org()
        for table, _ in loaded:
            # Sized to what they hold now (pack versions come after the repos), until a column is dragged.
            if not table.dragged and table.proxy.rowCount():
                table.fit_columns()

    def _set_version_columns(self) -> None:
        """Name the version columns after the builds they show, and hide the second one when it shows none."""
        hidden = self.cfg.compare == "none"
        for table in (self.repos, self.pack):
            table.source.set_headers(render.pack_labels(self.wb.pack_info, short=table is self.repos))
            table.setColumnHidden(table.source.columns.index("Compared"), hidden)
        changed = self.tab_actions["toggle_changed"]
        changed.setEnabled(not hidden)
        self.pack.proxy.refilter()

    def _progress(self, label: str, done: int, total: int) -> None:
        if not label:
            self._flush()
            self._busy(False)
            self.model.unmark()
            self.progress.hide()
            self.stop_button.hide()
            if self.progress_text and self.message.text() == self.progress_text:  # not a message shown since
                self.message.setText(f"{len(self.model.rows)} repos")
            self.progress_text = ""
            if self._view() == "tools":  # what a tool would act on may have changed
                self._update_detail()
            if self.rescan_next:
                self.rescan_next = False
                self._rescan()
            return
        self.progress_done = done
        if done and self.progress_text == f"{label}..." and self.progress.maximum() == total:
            if not self.flush_timer.isActive():
                self.flush_timer.start()
            return
        self.progress.setMaximum(total)
        self.progress.setValue(done)
        self.progress.show()
        if self.stop_button.isHidden():
            self.stop_button.setText(self.stop_label)
            self.stop_button.setEnabled(True)
            self.stop_button.show()
        self.progress_text = f"{label}..."
        self._show_message(self.progress_text)  # passing state, not kept in the history

    def warning_color(self) -> str:
        return gui_theme.warning_color(self.theme_name)

    def set_theme(self, name: str) -> None:
        """Switch the colors of the whole app, the Rich text in the tables and the detail pane included."""
        apply_theme(QApplication.instance(), name, self.cfg.font_size)
        self.theme_name = name
        self.theme = theme_for(QApplication.palette(), name)
        for table in (self.repos, *self.tables.values()):
            table.source.theme = self.theme
            table.source.set_rows(table.source.rows)  # rendered again, in place
        self._update_detail()
        if getattr(self, "spark_window", None) is not None:  # it follows the theme and text size
            self.spark_window.restyle()

    def set_font_size(self, size: int) -> None:
        """Change the text size everywhere, then size the rows and columns to it."""
        apply_theme(QApplication.instance(), self.theme_name, size)
        height = gui_theme.row_height(size)
        for table in (self.repos, *self.tables.values()):
            table.verticalHeader().setDefaultSectionSize(height)
            if not table.dragged:
                table.fit_columns()
        self._update_detail()
        if getattr(self, "spark_window", None) is not None:  # it follows the theme and text size
            self.spark_window.restyle()

    def _notify(self, text: str, warning: bool = False) -> None:
        """Show a message in the status bar and keep it in the history."""
        self._show_message(text, warning)
        self.history = [*self.history[-(HISTORY_SIZE - 1) :], (datetime.now().strftime("%H:%M:%S"), text, warning)]
        if warning:
            self.unseen_warnings += 1
        self._update_history_button()

    def _show_message(self, text: str, warning: bool = False) -> None:
        self.message.setText(text)
        self.message.setStyleSheet(f"color: {self.warning_color()};" if warning else "")

    def _update_history_button(self) -> None:
        n = self.unseen_warnings
        self.history_button.setText(f"History  ⚠ {n}" if n else "History")

    def _fill_history(self) -> None:
        """Just before the History menu opens: the messages as they are now, and the warnings counted as seen."""
        self.unseen_warnings = 0
        self._update_history_button()
        self.history_menu.fill(self.history, self.warning_color(), QSize(min(820, self.width() - 40), 340))

    # --- view

    def _view(self) -> str:
        return self.tabs.tabData(self.tabs.currentIndex()) or "all"

    def tab_index(self, key: str) -> int:
        return next(i for i in range(self.tabs.count()) if self.tabs.tabData(i) == key)

    def select_view(self, key: str) -> None:
        self.tabs.setCurrentIndex(self.tab_index(key))

    def _needle(self) -> str:
        return self.filter.text().lower()

    def _repo_shown(self, st: RepoState) -> bool:
        keep = VIEWS.get(self._view(), ("", None))[1]
        return bool(keep and keep(st)) and self._needle() in st.name.lower()

    def _entry_shown(self, entry: PackEntry) -> bool:
        action = self.tab_actions["toggle_changed"]
        only_changed = action.isChecked() and action.isEnabled()
        return self._needle() in entry.name.lower() and (entry.changed or not only_changed)

    def _pr_shown(self, item: ReviewItem) -> bool:
        return pr_matches(item, self._needle())

    def _org_pr_shown(self, item: ReviewItem) -> bool:
        return item.pr.url in self.org_urls and pr_matches(item, self._needle())

    def _org_mark(self, item: ReviewItem) -> str:
        reviewed = self.wb.org.reviewed if self.wb.org else set()
        return org_mark(item, self.mine.source.rows, self.reviews.source.rows, reviewed)

    def _refresh_org(self) -> None:
        """Apply the Drafts and Show only choices to the org PRs, by the terminal UI's rule."""
        drafts = self.tab_actions["toggle_drafts"].isChecked()
        states, entries = self.model.rows, self.pack.source.rows
        shown = org_shown(self.org.source.rows, drafts, self.cfg.pr_filters, states, entries)
        self.org_urls = {i.pr.url for i in shown}
        self.org.proxy.refilter()
        if self.org.current() is None and self.org.proxy.rowCount():
            self.org.selectRow(0)
        self._count_tabs()
        self._update_detail()

    def _show_actions(self) -> None:
        """Keep the toolbar to what works on the current tab, by the terminal UI's own rule."""
        view = self._view()
        item = self._selected_pr()
        # Only asked on PR tabs: there, no selected PR means no checkout to open (as in the TUI).
        has_repo = item is not None and repo_for(item, self.model.rows) is not None
        for action_id, action in self.tab_actions.items():
            action.setVisible(action_shown(action_id, view, self.cfg.ide_off, has_repo))
        self.filter_action.setVisible(action_shown("filter", view))

    def _apply_view(self) -> None:
        if self._view() == "org":
            self.run(self.wb.open_org())
        self._show_actions()
        table = self.table
        self.stack.setCurrentWidget(table)
        table.proxy.refilter()
        if table.current() is None and table.proxy.rowCount():
            table.selectRow(0)
        self._update_detail()

    def _count_tabs(self) -> None:
        for key in VIEW_KEYS:
            label, keep = VIEWS[key]
            if key == "reviews":  # as in the terminal UI: only the requests made to you personally
                n = sum(1 for item in self.reviews.source.rows if item.direct)
            elif key == "org":
                n = len(self.org_urls) if self.wb.org else None  # not searched yet
            elif key == "tools":
                n = None
            elif key in self.tables:
                n = len(self.tables[key].source.rows)
            else:
                n = sum(1 for st in self.model.rows if keep and keep(st))
            self.tabs.setTabText(self.tab_index(key), label if n is None else f"{label}  {n}")

    def _selected(self) -> RepoState | None:
        return self.repos.current() if self._view() in REPO_VIEWS else None

    def _selected_pr(self) -> ReviewItem | None:
        return self.tables[self._view()].current() if self._view() in PR_VIEWS else None

    def _selected_entry(self) -> PackEntry | None:
        return self.pack.current() if self._view() == "pack" else None

    def _selected_tool(self) -> str | None:
        tool = self.tools.current() if self._view() == "tools" else None
        return tool[0] if tool else None

    def _update_detail(self) -> None:
        self._show_actions()  # Open in IntelliJ on a PR depends on its repo being here
        st, entry, item = self._selected(), self._selected_entry(), self._selected_pr()
        if item and self._view() == "mine":
            content = mine_detail(item, local_branch(item, self.model.rows), self.letters)
        elif item and self._view() == "org":
            content = org_detail(item, self._org_mark(item), repo_for(item, self.model.rows), self.letters)
        elif item:
            content = review_detail(item, repo_for(item, self.model.rows), self.letters)
        elif st:
            content = repo_detail(st, self.wb.pack_info)
        elif entry and self.wb.pack_info:
            content = pack_detail(entry, self.wb.pack_info, self.letters)
        elif self._selected_tool():
            tool = self.tools.current()
            status = tool_status(tool[0], self.cfg, self.pack.source.rows, self.model.rows)
            content = Group(Text(tool[3]), Text(status, "bold"))
        elif self._view() in PR_VIEWS and self.wb.gh_problem:
            content = Text(views.gh_problem_text(self.wb.gh_problem), "yellow")
        else:
            self.detail.clear()
            return
        width = max(60, self.detail.viewport().width() // max(1, self.detail.fontMetrics().horizontalAdvance("M")))
        self.detail.setHtml(rich_html(content, self.theme, width, self.cfg.font_size))

    # --- actions

    def _busy(self, busy: bool) -> None:
        if not busy:
            self.running = ""
        for action in self.batch_actions:
            action.setEnabled(not busy)

    def _start(self, label: str, paths: list[Path] | None) -> list[Path] | None:
        """Show the batch right away: a fetch only reports its first repo after a network round trip.

        Returns the paths to work on, or None when another batch is still running.
        """
        if self.running:  # set here, not in the worker, so two quick clicks cannot both get through
            self._notify(f"{self.running} is still running", True)
            return None
        paths = paths if paths is not None else ops.discover(self.cfg)
        self.running = label
        self._busy(True)
        self.model.mark(paths, label)
        self._progress(label, 0, len(paths))
        return paths

    def _stop(self) -> None:
        if not self.stop_button.isEnabled() or self.stop_button.isHidden():
            return
        self.stop_button.setEnabled(False)
        self.stop_button.setText("Stopping...")

        async def stop() -> bool:
            return self.wb.stop()

        def done(stopped: bool) -> None:
            if not stopped:  # pressed before the job had started: it can be pressed again
                self.stop_button.setText(self.stop_label)
                self.stop_button.setEnabled(True)

        self._then(stop(), done)

    def _operate(self, label: str, worker: Callable[[Config, Path], Awaitable[RepoState]], st=None) -> None:
        paths = self._start(label, [st.path] if st else None)
        if paths is not None:
            self.run(self.wb.batch(label, lambda p: worker(self.cfg, p), paths))

    def _rescan(self, fetch: bool = False) -> None:
        if self._start("Fetching" if fetch else "Scanning", None) is not None:
            self.last_loaded = time.monotonic()
            if self.load is not None:  # it may still be asking GitHub about what was there before
                self.load.cancel()
            self.load = self.run(self.wb.load(fetch))

    def _auto_refresh(self) -> None:
        """Rescan like Rescan does once the interval has passed, unless something else is going on."""
        minutes = self.cfg.refresh_minutes
        if not minutes or self.running or QApplication.activeModalWidget() or QApplication.activePopupWidget():
            return
        if time.monotonic() - self.last_loaded >= minutes * 60:
            self._rescan(fetch=self.cfg.refresh_fetch)

    # --- settings

    def _apply_keys(self) -> None:
        """Shortcuts, letters, and the toolbar labels and tooltips naming them, from the config."""
        self.letters = keytable.letters(self.cfg)
        if getattr(self, "spark_window", None) is not None:  # its hint and buttons name the spark keys
            self.spark_window._show_keys()
        shortcuts = keytable.shortcuts(self.cfg)
        for action_id, action in (self.tab_actions | self.key_actions).items():
            action.setShortcut(QKeySequence(shortcuts[action_id]))
        for action_id, tip in self.tips.items():
            letter = self.letters[action_id]
            key = (letter or shortcuts[action_id]).replace("&", "&&")  # a lone & underlines the next character
            self.tab_actions[action_id].setText(self.labels[action_id] + (f" ({key})" if key else ""))
            if action_id in ("fetch", "pull"):
                letter += f"; {self.letters[action_id + '_one']}: the selected one"
            keys = ", ".join(k for k in (letter, shortcuts[action_id]) if k)
            self.tab_actions[action_id].setToolTip(f"{tip} ({keys})")
        stop = self.letters["stop"] or shortcuts["stop"]
        self.stop_label = f"■ Stop ({stop})" if stop else "■ Stop"
        self.stop_button.setText(self.stop_label)
        keys = ", ".join(k for k in (self.letters["stop"], shortcuts["stop"]) if k)
        self.stop_button.setToolTip(f"Start nothing more; git finishes the repos it is on ({keys})")
        find = shortcuts["filter"]
        self.filter.setPlaceholderText(f"Filter by name ({find})" if find else "Filter by name")
        self.cog.setToolTip(f"Settings ({', '.join(k for k in (self.letters['extras'], shortcuts['extras']) if k)})")

    def _warn_key_clashes(self) -> None:
        """Keys edited by hand in the config file can clash; the Keys dialog does not let them."""
        for a, b in keytable.clashes(self.letters) + keytable.clashes(keytable.shortcuts(self.cfg)):
            label = f"{keytable.BY_ID[a].label} and {keytable.BY_ID[b].label}"
            self._notify(f"{label} share a key: Settings → Keys", warning=True)

    def open_settings(self, focus: str = "") -> None:
        from .gui_settings import SettingsDialog

        SettingsDialog(self, focus).exec()

    def apply_settings(self, changes: list) -> bool:
        """Write the Settings dialog's changes to the config file and reload it. False when that failed."""
        if not changes:
            return True
        new_root = any(keys == ("root",) for keys, _ in changes)
        try:
            for keys, value in changes:
                path = config.save_setting(keys, value)
            cfg = config.load(None if new_root else self.root_override)
        except config.ConfigError as e:
            QMessageBox.warning(self, "Settings", str(e))
            return False
        if new_root:
            self.root_override = None
        self.cfg = self.wb.cfg = cfg
        self.setWindowTitle(f"NH Workbench - {cfg.root}")
        self._show_actions()
        if gui_theme.theme_name(cfg.theme) != self.theme_name:
            self.set_theme(gui_theme.theme_name(cfg.theme))
        if any(keys == ("font_size",) for keys, _ in changes):
            self.set_font_size(cfg.font_size)
        self._notify(f"Saved to {path}")
        if any(keys[0] in ("keys", "shortcuts") for keys, _ in changes):
            self._apply_keys()
            self._update_detail()
        if any(keys[0] in ("root", "repos") for keys, _ in changes):  # other repos, or other settings for them
            if self.running:
                self.rescan_next = True
            else:
                self._rescan()
        elif any(keys == ("compare",) for keys, _ in changes):
            self.run(self.wb.compare())
        if any(keys == ("spark_reader",) for keys, _ in changes):
            self._notify(views.READER_CHANGED)
        return True

    def open_tool_folder(self, which: str) -> None:
        if error := open_folder(which):
            self._notify(error, True)

    def refresh_pack(self) -> None:
        if self._start("Downloading the pack data", []) is not None:
            self.run(self.wb.refresh_pack())

    def update_tool(self) -> None:
        if self._start("Updating NH Workbench", []) is not None:
            self.run(self.wb.update_tool())

    def update_reader(self) -> None:
        if self._start("Updating the spark tool", []) is not None:
            self.run(self.wb.update_reader())

    def _line(self) -> tuple[str, list[tuple[str, str, str, str | None]], Callable[[str], None]] | None:
        """The selected line's name, its actions, and what runs one: the menu, toolbar and letters all use it."""
        st, entry, item, tool = self._selected(), self._selected_entry(), self._selected_pr(), self._selected_tool()
        if tool:
            name = self.tools.current()[1]
            return name, [("o", "open", f"Open {name}", None)], lambda a: self._open_tool(tool)
        if item:
            local = repo_for(item, self.model.rows)
            title = f"{item.repo} #{item.pr.number}"
            return title, pr_actions(item, local, self.cfg), lambda a: self._pr_action(a, item, local)
        if entry:
            return entry.name, pack_actions(entry, self.cfg), lambda a: self._pack_action(a, entry)
        if st and not st.error:
            return st.name, repo_actions(st, self.cfg.ide_off, self.cfg.org), lambda a: self._repo_action(a, st)
        return None

    def _menu(self, where=None) -> None:
        """The menu of the selected line: Enter, double click or right click."""
        line = self._line()
        if line:
            title, actions, run = line
            chosen = self._ask(title, actions, where)
            if chosen:
                run(chosen)

    def _ask(self, title: str, actions: list[tuple[str, str, str, str | None]], where=None) -> str | None:
        menu = KeyMenu(self)
        menu.addSection(title)
        for key, action_id, label, reason in actions:
            action = menu.addAction(f"{label}  ({reason})" if reason else label)
            action.setShortcut(QKeySequence(key))
            action.setEnabled(reason is None)
            action.setData(action_id)
        if where is None:
            rect = self.table.visualRect(self.table.currentIndex())
            where = self.table.viewport().mapToGlobal(rect.bottomLeft())
        chosen = menu.exec(where) or menu.chosen
        return chosen.data() if chosen else None

    def _key(self, key: str) -> bool:
        """The terminal UI's keys, on every tab. True when the key was taken."""
        view = self._view()
        if key in ("tab", "backtab"):
            self._cycle_view(-1 if key == "backtab" else 1)
            return True
        if key == "escape":
            if not self.filter.text():
                return False
            self.filter.clear()
            return True
        letters = self.letters
        anywhere = {
            letters["filter"]: ("filter", lambda: (self.filter.setFocus(), self.filter.selectAll())),
            letters["sort"]: ("sort", self._cycle_sort),
            letters["stop"]: ("", self._stop),
            letters["extras"]: ("", self.open_settings),
            letters["open_config"]: ("", lambda: self.open_tool_folder("config")),
            letters["open_logs"]: ("", lambda: self.open_tool_folder("logs")),
            letters["open_files"]: ("open_files", lambda: self._act("folder")),
            letters["open_terminal"]: ("open_terminal", lambda: self._act("terminal")),
            letters["quit"]: ("", self.close),
        }
        if key in anywhere:
            shown_as, run = anywhere[key]
            if not shown_as or action_shown(shown_as, view):
                run()
                return True
        one = {letters["fetch_one"]: "fetch", letters["pull_one"]: "pull"}
        if key in one and view in REPO_VIEWS:  # the selected repo only
            st = self._selected()
            if st:
                self._repo_action(one[key], st)
            return True
        return self._letter(key)

    def _cycle_view(self, step: int) -> None:
        keys = VIEW_KEYS
        self.select_view(keys[(keys.index(self._view()) + step) % len(keys)])  # over the dividers
        self.table.setFocus()

    def _cycle_sort(self) -> None:
        """s: the terminal UI's sort orders in turn. A click on a header picks one too."""
        if self._view() in PR_VIEWS:
            cycle = [(*PR_SORT_COLUMNS[key], label) for key, (label, _) in render.PR_SORTS.items()]
        else:
            by_key = {key: column for column, key in HEADER_SORT.items()}
            cycle = [(by_key[key], ASC, label) for key, (label, _) in SORTS.items()]
        table = self.table
        header, columns = table.horizontalHeader(), table.source.columns
        section = header.sortIndicatorSection()
        now = (columns[section], header.sortIndicatorOrder()) if 0 <= section < len(columns) else None
        at = next((i for i, (column, order, _) in enumerate(cycle) if (column, order) == now), -1)
        column, order, label = cycle[(at + 1) % len(cycle)]
        table.sortByColumn(columns.index(column), order)
        self._notify(f"Sorted by {label}")

    def _letter(self, key: str) -> bool:
        """A toolbar action's letter; on the Pack and PR tabs, also the selected line's (c, w, e...) at once."""
        for action_id in LETTER_ACTIONS:
            action = self.tab_actions[action_id]
            if key == self.letters[action_id] and action.isVisible():
                if action.isEnabled():
                    action.trigger()
                return True
        if self._view() in REPO_VIEWS:  # as in the terminal UI: the repo menu's other letters only in the menu
            return False
        line = self._line()
        action_id = next((i for k, i, _, _ in line[1] if k == key), None) if line else None
        if action_id:
            self._act(action_id)
        return action_id is not None

    def _confirm(self, title: str, text: str, details: str = "") -> bool:
        box = QMessageBox(QMessageBox.Icon.Question, "NH Workbench", title, parent=self)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        box.setInformativeText(text)
        if details:
            box.setDetailedText(details)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _open_tool(self, key: str | None) -> None:
        if key == "spark":
            from sparknh_reader.qt.window import SparkWindow

            if self.spark_window is None:
                self.spark_window = SparkWindow(SparkHost(self))
            self.spark_window.show()
            self.spark_window.raise_()
            self.spark_window.activateWindow()
        elif key == "clone":
            self._tool_clone()
        elif key == "jars":
            if self._start("Downloading closed-source jars", []) is not None:
                self.run(self.wb.download_jars())
        elif key == "mirror":
            self._tool_mirror()
        elif key == "clean":
            self._tool_clean()
        elif key == "skill":
            self._tool_skill()
        elif key == "setup":
            self._tool_setup()

    def _tool_setup(self) -> None:
        if self._start("Checking the setup", []) is not None:
            self._then(self.wb.check_setup(), self._show_setup)

    def _show_setup(self, checks: list | None) -> None:
        if checks is None:  # stopped
            return
        box = QMessageBox(QMessageBox.Icon.NoIcon, "Setup", "", parent=self)
        box.setTextFormat(Qt.TextFormat.RichText)
        box.setText(rich_html(views.setup_report(checks), self.theme, 110, self.cfg.font_size))
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)  # the commands to run
        again = box.addButton("Check again", QMessageBox.ButtonRole.ActionRole)
        https = None
        if self.cfg.clone_protocol == "ssh" and not all(c.ok for c in checks if "SSH" in c.name):
            https = box.addButton("Clone over HTTPS", QMessageBox.ButtonRole.ActionRole)
        box.setDefaultButton(box.addButton(QMessageBox.StandardButton.Close))
        box.exec()
        if https is not None and box.clickedButton() is https:
            self.apply_settings([(("clone_protocol",), "https")])
        elif box.clickedButton() is again:
            self._tool_setup()

    def _tool_mirror(self) -> None:
        from .gui_mirror import MirrorWindow

        first = self.mirror_window is None
        if first:
            self.mirror_window = MirrorWindow(self)
        self.mirror_window.show()
        self.mirror_window.raise_()
        self.mirror_window.activateWindow()
        if first and self.cfg.mirror_root is None:  # first use: the folder before anything else
            self.mirror_window.choose_folder()

    def _tool_clone(self) -> None:
        protocol, org = self.cfg.clone_protocol, self.cfg.org
        actions, picks = clone_choices(self.cfg, self.wb.pack_info)
        choice = self._ask(f"Clone missing repos into {self.cfg.root} over {protocol.upper()}", actions)
        if choice in picks:
            self._confirm_clone(*picks[choice])
        elif choice == "org":
            self._then(self.wb.org_jobs(), lambda jobs: jobs is not None and self._confirm_clone(jobs, f"{org} repos"))

    def _confirm_clone(self, jobs: list[CloneJob], what: str) -> None:
        if not jobs:
            self._notify(f"Every one of the {what} is checked out already")
            return
        text = "Folders that already exist are skipped."
        if self._confirm(f"Clone {len(jobs)} {what}?", text, clone_list(jobs)):
            if self._start(f"Cloning {len(jobs)} {what}", []) is not None:
                self.run(self.wb.clone_many(jobs))

    def _tool_clean(self) -> None:
        found = ops.built_jars(self.model.rows, self.cfg.org)
        if not found:
            self._notify(f"No built jars in build/libs of {self.cfg.org} repos")
            return
        files = [p for _, jars in found for p in jars]
        total = render.megabytes(sum(ops.file_size(p) for p in files))
        sizes = [(st, jars, render.megabytes(sum(map(ops.file_size, jars)))) for st, jars in found]
        lines = [f"{st.name}  {len(jars)} jars, {size}" for st, jars, size in sizes]
        title = f"Delete {len(files)} built jars ({total}) in {len(found)} repos?"
        text = "Deleted for good, not to the recycle bin. The next build makes them again."
        if self._confirm(title, text, "\n".join(lines)) and self._start("Deleting built jars", []) is not None:
            self.run(self.wb.delete_jars(files))

    def _tool_skill(self) -> None:
        actions = []
        for key, (agent, label) in zip("123", skill.AGENTS.items(), strict=True):
            state = "update" if skill.installed(agent) else "install"
            actions.append((key, agent, f"{label}: {state} in {skill.skills_dir(agent) / skill.SKILL}", None))
        actions.append(("a", "all", "All", None))
        choice = self._ask("Install the spark-profile skill", actions)
        if choice and self._start("Installing the skill", []) is not None:
            self.run(self.wb.install_skill(list(skill.AGENTS) if choice == "all" else [choice]))

    def _cleanup(self, states: list[RepoState]) -> None:
        """Delete merged branches, after saying which: d in the terminal UI (all repos) or its repo menu (one)."""
        if self._start("Looking for merged branches", []) is not None:
            self._then(self.wb.find_cleanup(states), lambda found: found and self._confirm_cleanup(*found))

    def _confirm_cleanup(self, safe: list, unpushed: list) -> None:
        if not safe:
            self._notify(views.no_cleanup_note(unpushed, self.wb.prs_error), bool(self.wb.prs_error))
            return
        parked = {st.path: st for st, br in safe if br.name == st.head}  # checked out: needs a switch to main
        option = f"Switch {len(parked)} repos to main first (unticked: keep their branch)" if parked else ""
        body = rich_html(views.cleanup_body(safe, parked), self.theme, 120, self.cfg.font_size)
        title = f"Delete {len(safe)} merged local branches?"
        dialog = ConfirmDialog(self, title, body, option, self.cfg.cleanup_to_main)
        if not dialog.exec():
            return
        switch = bool(parked) and dialog.checked()
        if parked and dialog.checked() != self.cfg.cleanup_to_main:
            self.cfg.cleanup_to_main = dialog.checked()
            try:
                config.save_setting(("cleanup_to_main",), dialog.checked())
            except config.ConfigError as e:
                self._notify(str(e), True)
        if self._start("Cleaning up", list({st.path for st, _ in safe})) is not None:
            self.run(self.wb.cleanup(safe, parked, switch))

    def _to_main_all(self) -> None:
        if self._start("Looking for parked repos", []) is not None:
            self._then(self.wb.find_to_main(), self._confirm_to_main)

    def _confirm_to_main(self, candidates: dict[Path, RepoState] | None) -> None:
        if candidates is None:  # stopped
            return
        if not candidates:
            self._notify(views.no_to_main_note(self.wb.prs_error), bool(self.wb.prs_error))
            return
        body = rich_html(views.to_main_body(candidates.values()), self.theme, 120, self.cfg.font_size)
        if not ConfirmDialog(self, f"Switch {len(candidates)} repos back to main?", body).exec():
            return
        if self._start("Switching", list(candidates)) is not None:
            self.run(self.wb.to_main_many(candidates))

    def _repo_setting(self, action_id: str, st: RepoState) -> None:
        """The repo menu entries that change the config file for one repo."""
        repo = self.cfg.repo(st.name)
        if action_id == "keep":
            kept = ops.kept_branches(self.cfg, st)
            dialog = KeepDialog(self, st, kept)
            if dialog.exec() and sorted(dialog.chosen()) != sorted(kept):
                self.apply_settings(ops.keep_settings(self.cfg, st, dialog.chosen(), self.model.rows))
        elif action_id == "main_branch":
            current = repo.tracked_branch or ""
            names = ["", *(b.name for b in st.branches)]
            if current not in names:
                names.append(current)
            label = "Branch to keep up to date (empty: the automatic choice)"
            branch, ok = QInputDialog.getItem(
                self, f"Main branch for {st.name}", label, names, names.index(current), True
            )
            branch = branch.strip()
            if (
                ok
                and branch != current
                and self.apply_settings([(("repos", st.name, "tracked_branch"), branch or None)])
            ):
                if branch and st.branch(branch) is None:
                    self._notify(f"No local branch {branch} yet: pull will say so until it exists", True)
        elif action_id == "group":
            groups = sorted({s.group for s in self.model.rows} | {st.group})
            label = "Group (empty: the automatic one)"
            group, ok = QInputDialog.getItem(self, f"Group for {st.name}", label, groups, groups.index(st.group), True)
            if ok and group.strip() != st.group:
                self.apply_settings([(("repos", st.name, "group"), group.strip() or None)])
        elif action_id == "hide":
            text = f"Adds ignore = true for {st.name} to the config file. Settings can show it again."
            if self._confirm(f"Hide {st.name} from the tool?", text):
                self.apply_settings([(("repos", st.name, "ignore"), True)])

    def _reload_prs(self) -> None:
        if self._start("Refreshing from GitHub", []) is not None:
            self.run(self.wb.reload_prs())

    def _pr_filters(self) -> None:
        """Pick which org PRs to list, as v does in the terminal UI. Saved in the config file."""
        wanted = set(self.cfg.pr_filters)
        menu = KeyMenu(self)
        menu.addSection("All PRs: show only")
        for (key, label), letter in zip(github.PR_FILTERS.items(), "lpus", strict=True):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(key in wanted)
            action.setShortcut(QKeySequence(letter))
            action.setData(key)
        everything = menu.addAction("Show all" if wanted else "Show all  (nothing filtered)")
        everything.setShortcut(QKeySequence("n"))
        everything.setEnabled(bool(wanted))
        everything.setData("none")
        button = self.toolbar.widgetForAction(self.tab_actions["pr_filters"])
        chosen = menu.exec(button.mapToGlobal(button.rect().bottomLeft())) or menu.chosen
        if not chosen:
            return
        choice = chosen.data()
        wanted = set() if choice == "none" else wanted ^ {choice}
        if choice == "unreviewed" and self.wb.org and any(i.pr.reviews is None for i in self.wb.org.items):
            self._notify("Review counts come with the next search; until then no PR is left out for it")
        picked = [f for f in github.PR_FILTERS if f in wanted]
        try:
            config.save_setting(("pr_filters",), picked or None)
        except config.ConfigError as e:
            self._notify(str(e), True)
            return
        self.cfg.pr_filters = tuple(picked)
        self._refresh_org()

    def _pick_compare(self) -> None:
        """Pick the build the second version column shows, as b does in the terminal UI."""
        now = compare_value(self.wb.pack_info, self.cfg)
        menu = KeyMenu(self)
        menu.addSection("Compare the daily with")
        for letter, value, label in compare_choices(self.wb.pack_info, self.cfg):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(value == now)
            action.setShortcut(QKeySequence(letter))
            action.setData(value)
        header = self.table.horizontalHeader()
        at = self.table.source.columns.index("Compared")
        x = 0 if self.table.isColumnHidden(at) else max(header.sectionViewportPosition(at), 0)
        chosen = menu.exec(header.mapToGlobal(QPoint(x, header.height()))) or menu.chosen  # under the column it changes
        if chosen and chosen.data() != now:
            self.set_compare(chosen.data())

    def set_compare(self, value: str) -> None:
        self.apply_settings([(("compare",), None if value == "release" else value)])

    def _toggle_changed(self) -> None:
        self.pack.proxy.refilter()
        if self.pack.current() is None and self.pack.proxy.rowCount():
            self.pack.selectRow(0)
        self._update_detail()

    def _toggle_team(self) -> None:
        on = self.tab_actions["toggle_team"].isChecked()
        label = "Loading team review requests, this takes a few seconds" if on else "Loading review requests"
        if self._start(label, []) is None:
            self.tab_actions["toggle_team"].setChecked(not on)  # another batch is running: nothing changed
            return
        self.run(self.wb.toggle_team(on))

    def _act(self, action_id: str) -> None:
        """Run an action on the selected line, from the toolbar or a letter key; say why when it cannot."""
        line = self._line()
        if not line:
            return
        title, actions, run = line
        reason = next((r for _, i, _, r in actions if i == action_id), "not for this line")
        if reason:
            self._notify(f"{title}: {reason}", True)
        else:
            run(action_id)

    def _pr_action(self, action_id: str, item: ReviewItem, st: RepoState | None) -> None:
        if action_id == "web":
            webbrowser.open(item.pr.url)
        elif action_id == "checkout" and st:
            if self._start(f"Checking out #{item.pr.number}", [st.path]) is not None:
                self.run(self.wb.checkout(item, st))
        elif st:  # folder, terminal, IDE: the same as for the checkout
            self._repo_action(action_id, st)

    def _pack_action(self, action_id: str, entry: PackEntry) -> None:
        if action_id == "clone":
            if self._start(f"Cloning {entry.repo}", []) is not None:
                self.run(self.wb.clone(entry))
        elif action_id == "web":
            if entry.web_url:
                webbrowser.open(entry.web_url)
        elif action_id == "refresh":
            self.refresh_pack()
        elif entry.local:  # folder, terminal, IDE: the same as for the checkout
            self._repo_action(action_id, entry.local)

    def _repo_action(self, action_id: str, st: RepoState) -> None:
        if action_id == "fetch":
            self._operate("Fetching", ops.fetch_repo, st)
        elif action_id == "pull":
            self._operate("Pulling", ops.pull_repo, st)
        elif action_id == "main":
            if self._start("Switching", [st.path]) is not None:
                self.run(self.wb.batch("Switching", lambda p: ops.to_main(self.cfg, st), [st.path]))
        elif action_id == "web":
            url = views.web_page(st, self.cfg.org)[1]
            if url:
                webbrowser.open(url)
        elif action_id == "repo_page":
            webbrowser.open(views.repo_page(st))
        elif action_id == "folder":
            if error := proc.open_path(st.path):
                self._notify(error, True)
        elif action_id == "terminal":
            try:
                proc.open_terminal(st.path)
            except OSError as e:
                self._notify(f"Could not open a terminal: {e}", True)
        elif action_id == "cleanup":
            self._cleanup([st])
        elif action_id in ("keep", "main_branch", "group", "hide"):
            self._repo_setting(action_id, st)
        elif action_id == "ide":
            ide = config.find_ide(self.cfg)
            if not ide or not config.runnable(ide):
                why = f"{ide} cannot be found." if ide else "No IntelliJ launcher found (Toolbox script, idea on PATH)."
                box = QMessageBox(QMessageBox.Icon.Warning, "NH Workbench", why, parent=self)
                box.setInformativeText("Set it in Settings, or turn the IDE actions off there.")
                go = box.addButton("Open Settings", QMessageBox.ButtonRole.AcceptRole)
                box.addButton(QMessageBox.StandardButton.Cancel)
                box.exec()
                if box.clickedButton() is go:
                    self.open_settings(focus="ide")
                return
            try:
                proc.launch(ide, str(st.path))
            except OSError as e:
                self._notify(f"Could not start {ide}: {e}", True)
                return
            self._notify(f"Opening {st.name}")


def ask_root(missing: Path) -> Path | None:
    """The folder with the checkouts on a first start, the likely one offered first as the terminal UI does."""
    guess = config.suggest_root()
    if guess:
        box = QMessageBox(QMessageBox.Icon.Question, "NH Workbench", f'"{missing}" does not exist.')
        box.setInformativeText(f"Use {guess} as the folder with your checkouts (one repo per subfolder)?")
        use = box.addButton(f"Use {guess.name}", QMessageBox.ButtonRole.AcceptRole)
        other = box.addButton("Choose another...", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(use)
        box.exec()
        if box.clickedButton() is use:
            return guess
        if box.clickedButton() is not other:
            return None
    folder = QFileDialog.getExistingDirectory(None, "Folder with your checkouts", str(guess or Path.home()))
    return Path(folder) if folder else None


def setup_logging(verbose: bool = False) -> Path:
    """Log to gui.log in the cache folder: warnings and errors, everything with -v. Started from a launcher, the
    desktop UI has no console, so errors would be lost otherwise, unhandled ones included."""
    folder = config.cache_dir()
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / "gui.log"
    handler = logging.handlers.RotatingFileHandler(path, maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    handler.setLevel(logging.DEBUG if verbose else logging.WARNING)
    root = logging.getLogger()
    root.addHandler(handler)
    if verbose:
        root.setLevel(logging.DEBUG)

    def unhandled(kind, error, trace) -> None:
        log.critical("unhandled error", exc_info=(kind, error, trace))
        sys.__excepthook__(kind, error, trace)  # and on the console too, when there is one

    sys.excepthook = unhandled  # also what PySide6 calls for an error in a slot
    return path


def run(cfg: Config, root_override: Path | None = None, verbose: bool = False) -> int:
    setup_logging(verbose)
    if sys.platform == "win32":  # its own taskbar entry and icon, not Python's
        import ctypes

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("NHWorkbench.Desktop")
    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("NH Workbench")
    app.setStyle("Fusion")  # looks the same on Windows, Linux and macOS
    apply_theme(app, gui_theme.theme_name(cfg.theme), cfg.font_size)
    if not cfg.root.is_dir():
        folder = ask_root(cfg.root)
        if not folder:
            return 1
        cfg.root = root_override = folder
        try:
            config.save_setting(("root",), str(folder))
            root_override = None  # in the config file from now on
        except config.ConfigError as e:
            QMessageBox.warning(None, "NH Workbench", f"Could not save the folder, it is asked again next time: {e}")
    window = MainWindow(cfg, root_override)
    window.show()
    return app.exec()


def main() -> None:
    """Entry point of nh-workbench-desktop and the desktop launchers: errors show in a window, not a console."""
    if config.move_old_dirs():  # as the CLI does: the tool was called gtnh-devenv-tools before
        skill.refresh_outdated()
    config.move_spark_cache()
    try:
        cfg = config.load()
    except config.ConfigError as e:
        app = QApplication.instance() or QApplication(sys.argv)
        QMessageBox.critical(None, "NH Workbench", str(e))
        app.quit()
        raise SystemExit(2) from e
    raise SystemExit(run(cfg))


if __name__ == "__main__":  # python -m nh_workbench.gui, as the desktop launchers start it
    main()
