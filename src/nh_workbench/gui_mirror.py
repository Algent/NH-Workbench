"""The source mirror's window: its folder, what a sync includes, and the sync with its own progress bar."""

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
)
from rich.console import Group
from rich.text import Text

from . import config, mirror, mirror_agents, mirror_extra, proc, views

if TYPE_CHECKING:
    from .gui import MainWindow


class MirrorWindow(QDialog):
    """Not modal: the main window stays usable during a sync, and closing this one only hides it."""

    def __init__(self, owner: "MainWindow") -> None:
        super().__init__(owner)
        self.owner = owner
        self.adopt = False  # the folder holds repos never synced, and taking them over was confirmed
        self.running = False
        self.setWindowTitle("Source mirror - NH Workbench")
        self.resize(900, 620)

        head = QLabel("Source mirror")
        head.setObjectName("title")
        about = QLabel(
            "A read-only copy of every repo the daily ships, on the pack's branches, for searching and for AI"
            " agents. Each sync resets the repos to GitHub: never work in it."
        )
        about.setWordWrap(True)
        self.folder = QLabel()
        self.folder.setWordWrap(True)
        self.change = QPushButton("Change folder...")
        self.change.clicked.connect(self.choose_folder)
        self.open = QPushButton("Open folder")
        self.open.clicked.connect(self._open_folder)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(self.change)
        folder_row.addWidget(self.open)

        self.closed = QCheckBox(f"Closed-source jars ({mirror_extra.CLOSED})")
        self.closed.setChecked(True)
        self.minecraft = QCheckBox(f"Minecraft and Forge sources ({mirror_extra.MINECRAFT}), needs a JDK")
        self.minecraft.setChecked(True)
        self.refresh = QCheckBox(f"Make {mirror_extra.MINECRAFT} again, even when current")
        self.prune = QCheckBox(f"Move repos the daily no longer ships to {mirror.REMOVED}")
        self.options = (self.closed, self.minecraft, self.refresh, self.prune)

        self.step = QLabel()
        self.step.setWordWrap(True)
        self.bar = QProgressBar()
        self.bar.hide()
        self.log = QTextBrowser()

        self.sync = QPushButton("Sync")
        self.sync.setDefault(True)
        self.sync.clicked.connect(self.start)
        self.stop = QPushButton("Stop")
        self.stop.setToolTip("Finish the repos in progress and leave the rest for the next sync")
        self.stop.clicked.connect(self._stop)
        self.agents = QPushButton("Let AI agents read it...")
        self.agents.setToolTip(views.MIRROR_AGENTS_INFO)
        self.agents.clicked.connect(self._setup_agents)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        buttons = QHBoxLayout()
        buttons.addWidget(self.sync)
        buttons.addWidget(self.stop)
        buttons.addWidget(self.agents)
        buttons.addStretch(1)
        buttons.addWidget(close)

        layout = QVBoxLayout(self)
        layout.addWidget(head)
        layout.addWidget(about)
        layout.addLayout(folder_row)
        for box in self.options:
            layout.addWidget(box)
        layout.addWidget(self.step)
        layout.addWidget(self.bar)
        layout.addWidget(self.log, 1)
        layout.addLayout(buttons)
        self.stop.setEnabled(False)
        self._show_folder()

    @property
    def root(self) -> Path | None:
        return self.owner.cfg.mirror_root

    def _show_folder(self) -> None:
        root = self.root
        if root is None:
            self.folder.setText("No folder yet.")
        else:
            self.folder.setText(f"{root}  ({mirror.sync_state(root)})")
        self.open.setEnabled(root is not None and root.is_dir())
        self.agents.setEnabled(root is not None and mirror.is_mirror(root) and not self.running)
        self.sync.setText("Choose a folder and sync" if root is None else "Sync")

    def choose_folder(self) -> bool:
        """Ask for the folder until it can hold the mirror, then save it in the config. False when cancelled."""
        start = views.suggest_mirror_root(self.owner.cfg)
        while True:
            title = "Folder for the source mirror (a new empty one; not the folder with your checkouts)"
            picked = QFileDialog.getExistingDirectory(self, title, str(start if start.is_dir() else start.parent))
            if not picked:
                return False
            folder = Path(picked)
            problem = views.mirror_folder_problem(self.owner.cfg, folder)
            if problem:
                QMessageBox.warning(self, "Source mirror", problem)
                start = folder
                continue
            adopt = mirror.needs_adopt(folder)
            if adopt and not self._confirm_adopt(folder):
                start = folder
                continue
            break
        self.adopt = adopt
        self.owner.cfg.mirror_root = folder
        try:
            config.save_setting(("mirror_root",), str(folder))
        except config.ConfigError as e:
            QMessageBox.warning(self, "Source mirror", f"Could not save the folder, it is asked again next time: {e}")
        self._show_folder()
        return True

    def _confirm_adopt(self, folder: Path) -> bool:
        box = QMessageBox(QMessageBox.Icon.Warning, "Source mirror", f'"{folder}"', parent=self)
        box.setInformativeText(views.ADOPT_TEXT)
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        return box.exec() == QMessageBox.StandardButton.Yes

    def start(self) -> None:
        if self.running or (self.root is None and not self.choose_folder()):
            return
        opts = mirror.Options(
            prune=self.prune.isChecked(),
            adopt=self.adopt,
            closed=self.closed.isChecked(),
            minecraft=self.minecraft.isChecked(),
            refresh_minecraft=self.refresh.isChecked(),
        )
        self._set_running(True)
        self.log.clear()
        self._step("Starting", 0, 0)
        on_step = self.owner._later(self._step)
        self.owner._then(self.owner.wb.sync_mirror(self.root, opts, on_step), self._done)

    def _set_running(self, running: bool) -> None:
        self.running = running
        for widget in (self.sync, self.change, *self.options):
            widget.setEnabled(not running)
        self.bar.setVisible(running)
        self.stop.setEnabled(running)
        self.stop.setText("Stop")
        self._show_folder()

    def _stop(self) -> None:
        self.stop.setEnabled(False)
        self.stop.setText("Stopping...")

        async def stop() -> bool:
            return self.owner.wb.stop_mirror()

        self.owner.run(stop())

    def _step(self, label: str, done: int, total: int) -> None:
        self.step.setText(f"{label}..." + (f"  {done}/{total}" if total else ""))
        self.bar.setRange(0, total)  # 0 to 0: a busy bar, for the steps without a count
        self.bar.setValue(done)

    def _done(self, outcome: mirror.Outcome | None) -> None:
        self._set_running(False)
        if outcome is None:  # one was running already: its own window shows it
            self.step.setText("")
            return
        if not outcome.failed:
            self.adopt = False
        self.step.setText(("Done with failures: " if outcome.failed else "Done: ") + outcome.summary)
        lines = [Text(text, colour) for colour, text in outcome.lines] or [Text("Nothing changed.", "dim")]
        self._show(Group(*lines))
        if self.owner._view() == "tools":
            self.owner._update_detail()

    def _show(self, renderable) -> None:
        from .gui import rich_html

        self.log.setHtml(rich_html(renderable, self.owner.theme, 140, self.owner.cfg.font_size))

    def _open_folder(self) -> None:
        if self.root is not None:
            if error := proc.open_path(self.root):
                self.owner._notify(error, True)

    def _setup_agents(self) -> None:
        where = self.agents.mapToGlobal(self.agents.rect().bottomLeft())
        choice = self.owner._ask("Let these agents read the mirror", views.mirror_agent_actions(), where)
        if not choice:
            return
        agents = views.mirror_agents_for(choice)
        self.owner._then(mirror_agents.setup_many(self.root, agents), self._agents_done)

    def _agents_done(self, lines: list[tuple[str, str]]) -> None:
        texts = [Text(text, colour) for colour, text in lines]
        self._show(Group(*texts, Text("New sessions pick it up.", "dim")))
