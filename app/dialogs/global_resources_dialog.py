from __future__ import annotations

import shutil
from pathlib import Path

from PySide6 import QtWidgets as QW
from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QColor

from ..core.model import Project
from ..widgets.icons import app_icon as _icon


class GlobalResourcesDialog(QW.QDialog):
    def __init__(self, project: Project, parent: QW.QWidget | None = None):
        super().__init__(parent)

        self.project = project

        self.setWindowTitle("Project-global resources")
        self.setWindowIcon(_icon("globals"))
        self.resize(720, 560)

        v = QW.QVBoxLayout(self)

        v.addWidget(QW.QLabel(
            "Files here are visible to every node as fallbacks. Resolution "
            "order: node folder -> parents -> globals."
        ))

        # ---- always-on global folder ----

        g1 = QW.QGroupBox(f"Default folder:  {project.global_dir()}/")
        g1l = QW.QVBoxLayout(g1)

        self._tree = QW.QTreeWidget()
        self._tree.setHeaderLabels(["File", "ID", "From"])
        self._tree.setColumnWidth(0, 260)
        self._tree.setColumnWidth(1, 140)
        self._tree.setSelectionMode(QW.QAbstractItemView.ExtendedSelection)
        g1l.addWidget(self._tree)

        b_row = QW.QHBoxLayout()

        b_add = QW.QPushButton("Add files...")
        b_add.clicked.connect(self._on_add_files_to_global)

        b_open = QW.QPushButton("Open folder")
        b_open.clicked.connect(self._on_open_global)

        b_rename = QW.QPushButton("Rename file...")
        b_rename.setToolTip(
            "Rename the selected file on disk. Useful for making it "
            "match a File ID rule's glob pattern."
        )
        b_rename.clicked.connect(self._on_rename)

        b_del = QW.QPushButton("Delete selected")
        b_del.clicked.connect(self._on_delete)

        b_row.addWidget(b_add)
        b_row.addWidget(b_open)
        b_row.addWidget(b_rename)
        b_row.addWidget(b_del)
        b_row.addStretch()
        g1l.addLayout(b_row)
        v.addWidget(g1, 2)

        # ---- extra paths ----

        g2 = QW.QGroupBox("Extra paths (folders or single files contributed as globals)")
        g2l = QW.QVBoxLayout(g2)

        self._paths_list = QW.QListWidget()
        self._paths_list.setSelectionMode(QW.QAbstractItemView.ExtendedSelection)
        g2l.addWidget(self._paths_list)

        b2_row = QW.QHBoxLayout()

        b_add_dir = QW.QPushButton("Add folder...")
        b_add_dir.clicked.connect(self._on_add_folder)

        b_add_file = QW.QPushButton("Add file...")
        b_add_file.clicked.connect(self._on_add_file_path)

        b_rm_path = QW.QPushButton("Remove selected")
        b_rm_path.clicked.connect(self._on_rm_path)

        b2_row.addWidget(b_add_dir)
        b2_row.addWidget(b_add_file)
        b2_row.addWidget(b_rm_path)
        b2_row.addStretch()
        g2l.addLayout(b2_row)
        v.addWidget(g2, 1)

        # ---- bottom buttons ----

        bottom = QW.QHBoxLayout()
        bottom.addStretch()

        b_close = QW.QPushButton("Close")
        b_close.setDefault(True)
        b_close.clicked.connect(self.accept)
        bottom.addWidget(b_close)
        v.addLayout(bottom)

        self.setAcceptDrops(True)
        self._refresh()

    # ---- drag & drop ----

    def dragEnterEvent(self, e: QG.QDragEnterEvent):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e: QG.QDropEvent):
        urls = e.mimeData().urls()

        files = [Path(u.toLocalFile()) for u in urls if u.toLocalFile()]
        files = [f for f in files if f.exists() and f.is_file()]

        if files:
            self._copy_to_global([str(f) for f in files])

    # ---- refresh ----

    def _refresh(self) -> None:
        self._tree.clear()

        gd = self.project.global_dir()
        gd.mkdir(parents=True, exist_ok=True)

        gd_label = self.project.global_dir_override or self.project.GLOBAL_DIR_NAME
        if gd.exists():
            for f in sorted(gd.iterdir()):
                if f.is_file():
                    it = QW.QTreeWidgetItem([f.name, self._ids_for(f.name), f"{gd_label}/"])
                    it.setData(0, Qt.UserRole, str(f))
                    self._tree.addTopLevelItem(it)

        for raw in self.project.global_paths:
            p = Path(raw)
            if not p.is_absolute():
                p = (self.project.root / p).resolve()

            if p.is_file() and p.exists():
                it = QW.QTreeWidgetItem([p.name, self._ids_for(p.name), str(p)])
                it.setData(0, Qt.UserRole, str(p))
                it.setForeground(0, QColor("#a39d92"))
                self._tree.addTopLevelItem(it)
            elif p.is_dir() and p.exists():
                for child in sorted(p.iterdir()):
                    if child.is_file():
                        it = QW.QTreeWidgetItem(
                            [child.name, self._ids_for(child.name), str(p) + "/"]
                        )
                        it.setData(0, Qt.UserRole, str(child))
                        it.setForeground(0, QColor("#a39d92"))
                        self._tree.addTopLevelItem(it)

        self._paths_list.clear()
        for raw in self.project.global_paths:
            QW.QListWidgetItem(raw, self._paths_list)

    def _ids_for(self, filename: str) -> str:
        ids = [rule.id for rule in self.project.file_ids.values() if rule.matches(filename)]
        return ", ".join(sorted(ids))

    # ---- _global/ folder ops ----

    def _on_add_files_to_global(self) -> None:
        paths, _ = QW.QFileDialog.getOpenFileNames(self, "Add files to global folder")

        if paths:
            self._copy_to_global(paths)

    def _copy_to_global(self, paths: list[str]) -> None:
        gd = self.project.global_dir()
        gd.mkdir(parents=True, exist_ok=True)

        errors = []
        for p in paths:
            src = Path(p)
            try:
                shutil.copy2(src, gd / src.name)
            except Exception as e:
                errors.append(f"{src.name}: {e}")

        if errors:
            QW.QMessageBox.warning(self, "Some failed", "\n".join(errors))

        self._refresh()

    def _on_rename(self) -> None:
        items = self._tree.selectedItems()

        if not items:
            QW.QMessageBox.information(self, "Rename", "Select exactly one file to rename.")
            return
        if len(items) > 1:
            QW.QMessageBox.information(
                self, "Rename", "Pick a single file - rename works one at a time."
            )
            return

        path = Path(items[0].data(0, Qt.UserRole))
        if not path.is_file():
            QW.QMessageBox.warning(self, "Rename", f"'{path}' isn't a file (or is gone).")
            return

        new_name, ok = QW.QInputDialog.getText(
            self, "Rename file", f"New name for '{path.name}':", text=path.name
        )

        new_name = (new_name or "").strip()
        if not ok or not new_name or new_name == path.name:
            return

        bad = set('<>:"/\\|?*')
        if any(c in bad for c in new_name):
            QW.QMessageBox.warning(self, "Invalid name", "Name cannot contain: <>:\"/\\|?*")
            return

        new_path = path.with_name(new_name)
        if new_path.exists():
            QW.QMessageBox.warning(
                self, "Already exists", f"'{new_name}' already exists in this folder."
            )
            return

        try:
            path.rename(new_path)
        except OSError as e:
            QW.QMessageBox.warning(self, "Rename failed", str(e))
            return

        # if the file was registered as an explicit extra path, point that entry at the new name
        try:
            for i, raw in enumerate(self.project.global_paths):
                rp = Path(raw)
                if not rp.is_absolute():
                    rp = (self.project.root / rp).resolve()
                if rp == path.resolve():
                    self.project.global_paths[i] = str(new_path.resolve())
                    self.project.save()
                    break
        except (OSError, ValueError):
            pass

        self._refresh()

    def _on_open_global(self) -> None:
        gd = self.project.global_dir()
        gd.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(gd.resolve())))

    def _on_delete(self) -> None:
        items = self._tree.selectedItems()

        if not items:
            return

        gd = self.project.global_dir().resolve()
        deletable = []
        skipped = 0

        for it in items:
            p = Path(it.data(0, Qt.UserRole))
            try:
                p.resolve().relative_to(gd)
                deletable.append(p)
            except ValueError:
                skipped += 1

        if not deletable:
            QW.QMessageBox.information(
                self,
                "Nothing to delete",
                "Selected items are not inside the default _global/ folder. "
                "Files contributed via extra paths are managed at their source.",
            )
            return

        confirmed = QW.QMessageBox.question(
            self,
            "Delete",
            f"Delete {len(deletable)} file(s) from _global/?"
            + (f"\n\n({skipped} extra-path entries skipped)" if skipped else ""),
        )
        if confirmed != QW.QMessageBox.Yes:
            return

        for p in deletable:
            try:
                p.unlink()
            except Exception as e:
                QW.QMessageBox.warning(self, "Delete failed", f"{p.name}: {e}")

        self._refresh()

    # ---- extra paths ----

    def _on_add_folder(self) -> None:
        d = QW.QFileDialog.getExistingDirectory(self, "Add folder as global path")

        if d:
            self.project.global_paths.append(d)
            self.project.save()
            self._refresh()

    def _on_add_file_path(self) -> None:
        files, _ = QW.QFileDialog.getOpenFileNames(self, "Add files as global")

        if not files:
            return

        for f in files:
            if f and f not in self.project.global_paths:
                self.project.global_paths.append(f)

        self.project.save()
        self._refresh()

    def _on_rm_path(self) -> None:
        for it in self._paths_list.selectedItems():
            try:
                self.project.global_paths.remove(it.text())
            except ValueError:
                pass

        self.project.save()
        self._refresh()
