from collections import Counter
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt, QTimer, QItemSelectionModel
from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLineEdit, QMenu, QMessageBox,
                               QProgressBar, QVBoxLayout, QWidget)

from mediaforge.ui.i18n import NAV, STATUS
from mediaforge.ui.widgets import button, cell, label, size_text, table


def local_time(value):
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%m-%d %H:%M")
    except (TypeError, ValueError):
        return "—"


def sizes(record):
    before, after = record.get("input_bytes"), record.get("output_bytes")
    if not before or after is None:
        return ""
    change = (after / before - 1) * 100
    return f"{size_text(before)} → {size_text(after)}  ·  {change:+.1f}%"


class QueuePage(QWidget):
    PAGE_SIZE = 50

    def __init__(self, window, history=False):
        super().__init__()
        self.window = window
        self.history_mode = history
        self.records = []
        self.rows = {}
        self.counts = Counter()
        self.retried = set()
        self.retryable = set()
        self.known_progress = 0
        self.percent = 0
        self.page = 0
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(label("转换历史" if history else "转换任务", "title"))
        actions = QHBoxLayout()
        if history:
            self.search = QLineEdit()
            self.search.setPlaceholderText("搜索文件名、路径或目标格式")
            self.search.setClearButtonEnabled(True)
            self.search_timer = QTimer(self, interval=200, singleShot=True)
            self.search_timer.timeout.connect(self.reset_page)
            self.search.textChanged.connect(lambda: self.search_timer.start())
            actions.addWidget(self.search, 1)
            self.category = QComboBox()
            self.category.addItem("全部类型", "")
            for key, title in NAV[1:6]:
                self.category.addItem(title, key)
            self.status = QComboBox()
            self.status.addItem("全部状态", "")
            for key in ("completed", "failed", "cancelled", "skipped"):
                self.status.addItem(STATUS[key], key)
            for field in (self.category, self.status):
                field.currentIndexChanged.connect(self.reset_page)
                actions.addWidget(field)
            refresh = button("刷新", "refresh")
            refresh.clicked.connect(self.refresh)
            actions.addWidget(refresh)
            clear = button("清空历史", "delete")
            clear.clicked.connect(self.clear_history)
            actions.addWidget(clear)
        else:
            self.start = button("开始队列", "play", True)
            self.start.clicked.connect(self.start_queue)
            self.cancel = button("取消任务")
            self.cancel.clicked.connect(self.cancel_selected)
            self.retry = button("重试")
            self.retry.clicked.connect(self.retry_selected)
            self.retry_all = button("重试全部失败")
            self.retry_all.clicked.connect(self.retry_failed)
            self.remove = button("移除")
            self.remove.clicked.connect(self.remove_selected)
            for control in (self.start, self.cancel, self.retry, self.retry_all, self.remove):
                actions.addWidget(control)
            actions.addStretch()
        layout.addLayout(actions)
        self.summary = label("", "status", True)
        layout.addWidget(self.summary)
        if not history:
            self.overall = QProgressBar()
            self.overall.setTextVisible(False)
            self.overall.setRange(0, 1000)
            layout.addWidget(self.overall)
        self.table = table(["任务 / 输入文件", "目标", "状态", "时间" if history else "进度", "结果 / 用时"])
        for column, width in enumerate((66, 76, 130, 158), 1):
            self.table.setColumnWidth(column, width)
        self.table.itemSelectionChanged.connect(self.selection_changed)
        self.table.cellDoubleClicked.connect(lambda *_: self.open_selected_output())
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.show_menu)
        layout.addWidget(self.table, 1)
        self.empty = label("没有符合条件的历史记录。" if history else "队列为空，请先添加转换任务。", "muted", True)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.empty)
        self.detail = label("", "notice", True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.detail.setMinimumHeight(80)
        layout.addWidget(self.detail)
        bottom = QHBoxLayout()
        if history:
            self.prev = button("上一页")
            self.next = button("下一页")
            self.pages = label("", "muted")
            self.prev.clicked.connect(lambda: self.turn(-1))
            self.next.clicked.connect(lambda: self.turn(1))
            for item in (self.prev, self.pages, self.next):
                bottom.addWidget(item)
        else:
            bottom.addWidget(label("退出时保留未完成任务，重新打开后可从头开始。", "muted", True), 1)
        bottom.addStretch()
        self.open_output = button("输出目录", "folder")
        self.open_output.clicked.connect(self.open_selected_output)
        self.open_log = button("查看日志", "log")
        self.open_log.clicked.connect(self.open_selected_log)
        bottom.addWidget(self.open_output)
        bottom.addWidget(self.open_log)
        layout.addLayout(bottom)
        self.selection_changed()

    def selected(self):
        return [self.records[index.row()] for index in self.table.selectionModel().selectedRows()
                if index.row() < len(self.records)]

    def show_menu(self, point):
        index = self.table.indexAt(point)
        if not index.isValid():
            return
        if not self.table.selectionModel().isRowSelected(index.row()):
            self.table.selectRow(index.row())
        menu = QMenu(self)
        controls = [self.open_output, self.open_log]
        if not self.history_mode:
            controls.extend([self.cancel, self.retry, self.remove])
        for control in controls:
            action = menu.addAction(control.text())
            action.setEnabled(control.isEnabled())
            action.triggered.connect(control.click)
        menu.exec(self.table.viewport().mapToGlobal(point))
        menu.deleteLater()

    def reset_page(self):
        self.page = 0
        self.refresh()

    def turn(self, delta):
        self.page += delta
        self.refresh()

    def clear_history(self):
        if QMessageBox.question(self, "清空全部历史", "将清空所有历史记录，包括筛选之外的记录。输出文件、任务和日志会保留。确定继续？",
                                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes:
            try:
                self.window.history.clear()
                self.reset_page()
                self.window.pages["home"].refresh()
            except Exception as exc:
                self.window.show_error(str(exc))

    def refresh(self):
        try:
            if self.history_mode:
                records, total, self.page = self.window.history.page(
                    self.search.text(), self.status.currentData(), self.category.currentData(), self.page, self.PAGE_SIZE)
                pages = max(1, (total + self.PAGE_SIZE - 1) // self.PAGE_SIZE)
                self.pages.setText(f"{self.page + 1} / {pages}")
                self.prev.setEnabled(self.page > 0)
                self.next.setEnabled(self.page + 1 < pages)
                self.summary.setText(f"共 {total} 条匹配记录  ·  每页 {self.PAGE_SIZE} 条")
            else:
                records = [j.to_dict() for j in self.window.manager.jobs()]
        except Exception as exc:
            self.window.statusBar().showMessage(f"读取记录失败：{exc}", 6000)
            return
        selected = {r["id"] for r in self.selected()}
        self.table.setUpdatesEnabled(False)
        self.table.blockSignals(True)
        try:
            self.table.clearSelection()
            self.table.setRowCount(len(records))
            self.rows.clear()
            self.records = records
            self.counts.clear()
            self.retryable.clear()
            self.percent = self.known_progress = 0
            for row, record in enumerate(records):
                self.rows[record["id"]] = row
                self._count(record, 1)
                self._paint(row, record, True)
                if record["id"] in selected:
                    flags = QItemSelectionModel.SelectionFlag
                    self.table.selectionModel().select(self.table.model().index(row, 0), flags.Rows | flags.Select)
        finally:
            self.table.blockSignals(False)
            self.table.setUpdatesEnabled(True)
        self._summary()

    def _count(self, record, delta):
        self.counts[record["status"]] += delta
        if record["status"] == "failed" and record["id"] not in self.retried:
            if delta > 0:
                self.retryable.add(record["id"])
            else:
                self.retryable.discard(record["id"])
        if record["status"] == "running" and record["progress"] is not None:
            self.known_progress += delta
            self.percent += delta * record["progress"]

    def update_jobs(self, jobs):
        # Only mutate changed rows. A queued signal may outlive a removed job.
        for job in jobs:
            row = self.rows.get(job.id)
            if row is None:
                continue
            old = self.records[row]
            record = job.to_dict()
            self._count(old, -1)
            self._count(record, 1)
            self.records[row] = record
            self._paint(row, record, False)
        self._summary()

    def _paint(self, row, record, full):
        if full:
            paths = record["inputs"]
            title = Path(paths[0]).name if paths else "未命名任务"
            if len(paths) > 1:
                title += f" 等 {len(paths)} 个文件"
            self.table.setItem(row, 0, cell(title, "\n".join(paths)))
            self.table.setItem(row, 1, cell(record["target_format"].upper()))
        status, progress = record["status"], record.get("progress")
        self.table.setItem(row, 2, cell(STATUS.get(status, status)))
        if self.history_mode:
            self.table.setItem(row, 3, cell(local_time(record.get("finished_at") or record.get("created_at"))))
        else:
            widget = self.table.cellWidget(row, 3)
            if widget is None:
                widget = QWidget()
                vertical = QVBoxLayout(widget)
                vertical.setContentsMargins(10, 6, 10, 6)
                vertical.setSpacing(2)
                widget.caption = label("", "muted")
                widget.bar = QProgressBar()
                widget.bar.setTextVisible(False)
                vertical.addWidget(widget.caption)
                vertical.addWidget(widget.bar)
                self.table.setCellWidget(row, 3, widget)
            busy = progress is None and status == "running"
            widget.caption.setText("处理中" if busy else STATUS[status] if status in {"failed", "cancelled", "skipped"}
                                   else f"{float(progress or 0):.0f}%")
            widget.bar.setRange(0, 0 if busy else 100)
            if not busy:
                widget.bar.setValue(round(progress or 0))
        result = record.get("error") or record.get("message", "")
        if status == "completed":
            result = f"{len(record['output_paths'])} 个输出 · {record['elapsed']:.1f} 秒"
        self.table.setItem(row, 4, cell(result, sizes(record) or result))

    def _summary(self):
        self.empty.setVisible(not self.records)
        if not self.history_mode:
            c, total = self.counts, len(self.records)
            left = c["running"] + c["pending"]
            done = total - left
            self.overall.setValue(round((done + self.percent / 100) * 1000 / max(total, 1)))
            more = " · 部分进度未知" if c["running"] > self.known_progress else ""
            self.summary.setText(f"已结束 {done}/{total}  ·  剩余 {left}  ·  处理中 {c['running']}  ·  成功 {c['completed']}  ·  失败 {c['failed']}{more}")
            self.overall.setToolTip("各任务等权计入总体进度。取消、跳过和失败计为已结束。")
        self.selection_changed()

    def selection_changed(self):
        records = self.selected()
        record = records[0] if records else None
        self.open_output.setEnabled(bool(record and record.get("output_paths")))
        self.open_log.setEnabled(bool(record and record.get("log_path") and Path(record["log_path"]).is_file()))
        if not self.history_mode:
            self.start.setEnabled(bool(self.counts["pending"]))
            self.retry_all.setEnabled(bool(self.retryable))
            self.cancel.setEnabled(any(r["status"] in {"pending", "running"} for r in records))
            self.retry.setEnabled(any(r["status"] in {"failed", "cancelled", "skipped"} for r in records))
            self.remove.setEnabled(bool(records) and all(r["status"] != "running" for r in records))
        if record:
            text = record.get("error") or record.get("message") or STATUS.get(record["status"], "")
            if sizes(record):
                text += "  ·  " + sizes(record)
            text += f"\n输出目录：{record['output_dir']}"
            if record.get("output_paths"):
                text += "\n输出文件：" + "、".join(Path(p).name for p in record["output_paths"][:6])
            self.detail.setText(text[:1200])
        else:
            self.detail.setText("选择任务查看文件大小变化和输出信息，右键可打开常用操作。")

    def start_queue(self):
        try:
            self.window.manager.start()
        except Exception as exc:
            self.window.show_error(str(exc))

    def cancel_selected(self):
        for record in self.selected():
            if record["status"] in {"pending", "running"}:
                self.window.manager.cancel(record["id"])

    def _retry(self, records):
        ids = [r["id"] for r in records if r["status"] in {"failed", "cancelled", "skipped"}]
        if not ids:
            return
        try:
            batch = self.window.manager.retry_many(ids)
            self.retried.update(ids)
            self.window.refresh_queue()
            self.window.manager.start(j.id for j in batch)
        except Exception as exc:
            self.window.show_error(str(exc))

    def retry_selected(self):
        self._retry(self.selected())

    def retry_failed(self):
        self._retry([r for r in self.records if r["id"] in self.retryable])

    def remove_selected(self):
        try:
            self.window.manager.remove_many(r["id"] for r in self.selected())
            self.window.refresh_queue()
        except Exception as exc:
            self.window.show_error(str(exc))

    def open_selected_output(self):
        for record in self.selected()[:1]:
            paths = record.get("output_paths", [])
            if paths:
                self.window.open_path(Path(paths[0]).parent)

    def open_selected_log(self):
        for record in self.selected()[:1]:
            if record.get("log_path"):
                self.window.open_path(Path(record["log_path"]))
