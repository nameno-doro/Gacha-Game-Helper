"""Standalone Bilibili video AI analyzer.

This is intentionally a thin desktop shell around the guide-library services.
It reuses the project's existing Bilibili cookie and AI credential stores,
without asking the user to paste secrets into the tool.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtGui import QDesktopServices, QFont, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QPlainTextEdit,
    QSpinBox,
    QStatusBar,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

import ai_analyzer
from bili_content_gateway import BiliContentGateway, GatewayError
from bili_guide_service import GuideDiscoveryService
from guide_ai_service import GuideAiAnalysisService, GuideAnalysis


PROJECT_DIR = Path(__file__).resolve().parent
LOCAL_DATA_ROOT = Path(
    os.environ.get("LOCALAPPDATA")
    or (Path.home() / "AppData" / "Local")
) / "BilibiliVideoAnalyzer"
# Keep standalone-tool analysis cache separate from the game's guide library.
# ai_analyzer still reads provider/model/key settings from the project module;
# only GuideAiAnalysisService's cache root is redirected here.
STANDALONE_SERVICE_ROOT = LOCAL_DATA_ROOT / "service"
BV_RE = re.compile(r"(?i)(BV[0-9A-Za-z]{6,})")
AV_RE = re.compile(r"(?i)(?:[/?]av|aid=)(\d+)")


@dataclass
class StandaloneVideo:
    """Candidate shape expected by GuideAiAnalysisService."""

    candidate_id: str
    bvid: str
    source_id: str
    source_url: str
    query_text: str = ""
    analysis_page: int = 1
    video_title: str = ""
    author_name: str = ""
    duration: int = 0
    pages: list[dict[str, Any]] | None = None


def parse_video_reference(raw: str) -> tuple[str, str]:
    """Return (bvid, canonical_url), accepting BV and av links/IDs."""
    value = str(raw or "").strip()
    if not value:
        raise ValueError("请输入 B站视频链接或 BV 号")
    bvid_match = BV_RE.search(value)
    if bvid_match:
        bvid = bvid_match.group(1)
        return bvid, f"https://www.bilibili.com/video/{bvid}"
    if re.fullmatch(r"(?i)av\d+", value):
        aid = value[2:]
        return f"av{aid}", f"https://www.bilibili.com/video/av{aid}"
    av_match = AV_RE.search(value)
    if av_match:
        aid = av_match.group(1)
        return f"av{aid}", f"https://www.bilibili.com/video/av{aid}"
    if value.isdigit():
        return f"av{value}", f"https://www.bilibili.com/video/av{value}"
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("请输入 bilibili.com 视频链接，或 BV 号")
    raise ValueError("没有识别到有效的 BV 号或 av 号；短链请先展开后再粘贴")


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value or default)
    except (TypeError, ValueError):
        return default


def _format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds or 0))
    return f"{seconds // 60:02d}:{seconds % 60:02d}"


def _metadata_value(info: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for key in keys:
        value = info.get(key)
        if value not in (None, ""):
            return value
    return default


class StandaloneAnalysisIndex:
    """Small local JSON index for browsing standalone analysis history."""

    def __init__(self) -> None:
        self.root = LOCAL_DATA_ROOT.resolve()
        self.path = self.root / "index.json"
        self.records = self._read()

    def _read(self) -> list[dict[str, Any]]:
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return []
        if not isinstance(value, dict) or not isinstance(value.get("records"), list):
            return []
        return [item for item in value["records"] if isinstance(item, dict)]

    def _write(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text(
            json.dumps({"version": 1, "records": self.records}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(temp, self.path)

    @staticmethod
    def _cache_path(result: GuideAnalysis) -> Path:
        service = GuideAiAnalysisService(STANDALONE_SERVICE_ROOT)
        return service._cache_path(result)

    def upsert(self, candidate: StandaloneVideo, result: GuideAnalysis) -> None:
        cache_path = self._cache_path(result).resolve()
        try:
            cache_file = str(cache_path.relative_to(self.root))
        except ValueError:
            return
        key = f"{candidate.bvid}:{candidate.analysis_page}"
        record = {
            "key": key,
            "bvid": candidate.bvid,
            "page": candidate.analysis_page,
            "title": candidate.video_title or candidate.query_text or candidate.bvid,
            "author_name": candidate.author_name,
            "duration": candidate.duration,
            "source_url": candidate.source_url,
            "generated_at": result.generated_at,
            "provider": result.provider,
            "model": result.model,
            "prompt_version": result.prompt_version,
            "cache_file": cache_file,
        }
        self.records = [item for item in self.records if str(item.get("key", "")) != key]
        self.records.insert(0, record)
        self.records = self.records[:100]
        self._write()

    def load_result(self, record: dict[str, Any]) -> GuideAnalysis | None:
        raw_path = str(record.get("cache_file") or "")
        if not raw_path:
            return None
        path = (self.root / raw_path).resolve()
        if self.root not in path.parents or not path.is_file():
            return None
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
        return GuideAnalysis.from_dict(value) if isinstance(value, dict) else None


class AnalyzerWorker(QThread):
    progress = Signal(str)
    finished = Signal(object, object, object)

    def __init__(self, raw_reference: str, page: int, force_refresh: bool, parent=None) -> None:
        super().__init__(parent)
        self.raw_reference = raw_reference
        self.page = page
        self.force_refresh = force_refresh

    def run(self) -> None:
        try:
            reference_id, canonical_url = parse_video_reference(self.raw_reference)
            credential = GuideDiscoveryService._load_bili_credential()
            gateway = BiliContentGateway(credential=credential, request_interval_ms=1000)
            self.progress.emit("正在读取视频信息…")
            info = asyncio.run(gateway.fetch_video_info(reference_id))
            bvid = str(_metadata_value(info, "bvid", "BV", default="")).strip()
            if not bvid and reference_id.upper().startswith("BV"):
                bvid = reference_id
            if not bvid:
                raise GatewayError("无法从视频信息中确认 BV 号，请改用 BV 链接重试", code="video_id_missing")
            title = str(_metadata_value(info, "title", "name", default=bvid)).strip() or bvid
            author = str(_metadata_value(info, "owner_name", "author", "author_name", default="")).strip()
            duration = _safe_int(_metadata_value(info, "duration", "length", default=0))
            candidate_id = hashlib.sha256(f"standalone:{bvid}:{self.page}".encode()).hexdigest()[:24]
            candidate = StandaloneVideo(
                candidate_id=candidate_id,
                bvid=bvid,
                source_id=bvid,
                source_url=canonical_url,
                query_text=title,
                analysis_page=self.page,
                video_title=title,
                author_name=author,
                duration=duration,
            )
            self.progress.emit("正在读取 B站 AI 摘要、提纲和字幕…")
            service = GuideAiAnalysisService(
                STANDALONE_SERVICE_ROOT,
                gateway=gateway,
                analysis_fn=ai_analyzer.analyze_video_content,
                prompt_version=ai_analyzer.VIDEO_ANALYSIS_PROMPT_VERSION,
            )
            result = asyncio.run(service.analyze_candidate(candidate, force_refresh=self.force_refresh))
            self.finished.emit(result, candidate, info)
        except (ValueError, GatewayError) as exc:
            self.finished.emit(None, None, {"error": str(exc)})
        except Exception as exc:
            self.finished.emit(None, None, {"error": f"分析任务失败：{str(exc)[:220]}"})


class AnalyzerWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.worker: AnalyzerWorker | None = None
        self.current_candidate: StandaloneVideo | None = None
        self.analysis_index = StandaloneAnalysisIndex()
        self.setWindowTitle("B站视频 AI 分析")
        self.setMinimumSize(820, 580)
        self.resize(960, 680)
        self._build_ui()
        self._refresh_credential_status()
        self._refresh_history()

    def _build_ui(self) -> None:
        self.setStyleSheet(
            "QMainWindow { background: #f5f7fb; }"
            "QFrame#Card { background: white; border: 1px solid #e4e8f0; border-radius: 12px; }"
            "QLabel#Title { color: #172033; font-size: 25px; font-weight: 700; }"
            "QLabel#SubTitle { color: #6f7b8f; font-size: 13px; }"
            "QLabel#Section { color: #26334a; font-size: 15px; font-weight: 700; }"
            "QLabel#Muted { color: #7a869a; }"
            "QLineEdit, QSpinBox, QComboBox { color: #243047; padding: 8px 10px; border: 1px solid #d7deea; border-radius: 7px; background: white; }"
            "QComboBox QAbstractItemView { color: #243047; background: white; border: 1px solid #d7deea; selection-color: white; selection-background-color: #4d83ff; }"
            "QLineEdit:focus, QSpinBox:focus, QComboBox:focus { border: 1px solid #4d83ff; }"
            "QPushButton { color: #243047; padding: 8px 16px; border-radius: 7px; border: 1px solid #d7deea; background: white; }"
            "QPushButton:hover { background: #edf4ff; }"
            "QPushButton#Primary { color: white; background: #3468e8; border: 1px solid #3468e8; font-weight: 700; }"
            "QPushButton#Primary:hover { background: #2558d1; }"
            "QPushButton#Primary:disabled, QPushButton:disabled { color: #a6afbd; background: #edf0f5; border-color: #e1e5ec; }"
            "QTextBrowser { color: #243047; background: #fbfcfe; border: 1px solid #e4e8f0; border-radius: 8px; padding: 12px; selection-color: #ffffff; selection-background-color: #4d83ff; }"
            "QPlainTextEdit { background: #202632; color: #e9eef8; border: 0; border-radius: 8px; padding: 12px; }"
        )
        root = QWidget(self)
        self.setCentralWidget(root)
        outer = QVBoxLayout(root)
        outer.setContentsMargins(20, 18, 20, 12)
        outer.setSpacing(10)

        title = QLabel("B站视频 AI 分析", root)
        title.setObjectName("Title")
        outer.addWidget(title)
        subtitle = QLabel("输入任意 B站视频，复用项目当前的 B站登录凭据和 AI 配置，生成可读的内容分析。", root)
        subtitle.setObjectName("SubTitle")
        outer.addWidget(subtitle)

        input_card = QFrame(root)
        input_card.setObjectName("Card")
        input_layout = QVBoxLayout(input_card)
        input_layout.setContentsMargins(14, 12, 14, 12)
        input_layout.setSpacing(7)
        input_layout.addWidget(self._section_label("分析对象", input_card))
        row = QHBoxLayout()
        self.url_input = QLineEdit(input_card)
        self.url_input.setPlaceholderText("粘贴 B站视频链接，例如 https://www.bilibili.com/video/BV…")
        self.url_input.returnPressed.connect(lambda: self._start_analysis(False))
        row.addWidget(self.url_input, 1)
        row.addWidget(QLabel("分P", input_card))
        self.page_input = QSpinBox(input_card)
        self.page_input.setRange(1, 999)
        self.page_input.setValue(1)
        self.page_input.setFixedWidth(80)
        row.addWidget(self.page_input)
        self.analyze_button = QPushButton("开始分析", input_card)
        self.analyze_button.setObjectName("Primary")
        self.analyze_button.clicked.connect(lambda: self._start_analysis(False))
        row.addWidget(self.analyze_button)
        self.refresh_button = QPushButton("重新分析", input_card)
        self.refresh_button.clicked.connect(lambda: self._start_analysis(True))
        row.addWidget(self.refresh_button)
        input_layout.addLayout(row)
        self.credential_label = QLabel("正在检测项目凭据…", input_card)
        self.credential_label.setObjectName("Muted")
        input_layout.addWidget(self.credential_label)
        history_row = QHBoxLayout()
        history_row.addWidget(QLabel("历史分析", input_card))
        self.history_combo = QComboBox(input_card)
        self.history_combo.setMinimumWidth(260)
        self.history_combo.currentIndexChanged.connect(self._on_history_selected)
        history_row.addWidget(self.history_combo, 1)
        input_layout.addLayout(history_row)
        outer.addWidget(input_card)

        content_row = QHBoxLayout()
        content_row.setSpacing(12)
        info_card = QFrame(root)
        info_card.setObjectName("Card")
        info_card.setFixedWidth(210)
        info_layout = QVBoxLayout(info_card)
        info_layout.setContentsMargins(14, 12, 14, 12)
        info_layout.setSpacing(8)
        info_layout.addWidget(self._section_label("视频信息", info_card))
        self.info_label = QLabel("尚未读取视频\n\n分析后会显示标题、UP主、BV号和时长。", info_card)
        self.info_label.setObjectName("Muted")
        self.info_label.setWordWrap(True)
        info_layout.addWidget(self.info_label)
        info_layout.addStretch(1)
        self.open_button = QPushButton("在浏览器打开原视频", info_card)
        self.open_button.setEnabled(False)
        self.open_button.clicked.connect(self._open_source)
        info_layout.addWidget(self.open_button)
        content_row.addWidget(info_card, 0)

        result_card = QFrame(root)
        result_card.setObjectName("Card")
        result_card.setMinimumWidth(540)
        result_layout = QVBoxLayout(result_card)
        result_layout.setContentsMargins(14, 12, 14, 12)
        result_layout.setSpacing(8)
        result_layout.addWidget(self._section_label("AI 分析结果", result_card))
        self.result_browser = QTextBrowser(result_card)
        self.result_browser.setOpenExternalLinks(True)
        self.result_browser.setPlaceholderText("分析结果会显示在这里")
        self.result_browser.setFont(QFont("Microsoft YaHei UI", 11))
        result_layout.addWidget(self.result_browser, 1)
        self.copy_button = QPushButton("复制分析结果", result_card)
        self.copy_button.setEnabled(False)
        self.copy_button.clicked.connect(self._copy_result)
        result_layout.addWidget(self.copy_button, 0, Qt.AlignmentFlag.AlignRight)
        content_row.addWidget(result_card, 3)
        outer.addLayout(content_row, 1)

        self.log_view = QPlainTextEdit(root)
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumHeight(58)
        self.log_view.setPlaceholderText("运行状态")
        outer.addWidget(self.log_view)
        self.setStatusBar(QStatusBar(self))
        self.statusBar().showMessage("就绪")

    @staticmethod
    def _section_label(text: str, parent: QWidget) -> QLabel:
        label = QLabel(text, parent)
        label.setObjectName("Section")
        return label

    def _refresh_credential_status(self) -> None:
        provider = ai_analyzer._get_provider()
        model = ai_analyzer._get_model()
        ai_ready = bool(ai_analyzer._get_api_key())
        try:
            bili_ready = GuideDiscoveryService._load_bili_credential() is not None
        except Exception:
            bili_ready = False
        ai_text = f"AI：{provider} / {model}（{'已检测到凭据' if ai_ready else '未检测到凭据'}）"
        bili_text = f"B站登录：{'已检测到项目 Cookie' if bili_ready else '未检测到项目 Cookie，仍可尝试读取公开内容'}"
        self.credential_label.setText(f"{ai_text}　　{bili_text}")

    def _refresh_history(self, selected_key: str = "") -> None:
        self.history_combo.blockSignals(True)
        self.history_combo.clear()
        self.history_combo.addItem("选择已缓存的视频分析…", None)
        for record in self.analysis_index.records:
            title = str(record.get("title") or record.get("bvid") or "未知视频")
            page = int(record.get("page") or 1)
            generated_at = str(record.get("generated_at") or "")
            stamp = generated_at.replace("T", " ")[:16]
            label = f"{title} · P{page}"
            if stamp:
                label += f" · {stamp}"
            self.history_combo.addItem(label, record)
        if selected_key:
            for index in range(1, self.history_combo.count()):
                item = self.history_combo.itemData(index)
                if isinstance(item, dict) and item.get("key") == selected_key:
                    self.history_combo.setCurrentIndex(index)
                    break
        self.history_combo.blockSignals(False)

    def _on_history_selected(self, index: int) -> None:
        record = self.history_combo.itemData(index)
        if not isinstance(record, dict):
            return
        result = self.analysis_index.load_result(record)
        if result is None:
            self.statusBar().showMessage("历史缓存文件不存在，无法打开")
            QMessageBox.warning(self, "缓存不存在", "索引记录还在，但对应的分析缓存文件已经不存在。")
            return
        candidate = StandaloneVideo(
            candidate_id=str(record.get("key") or ""),
            bvid=str(record.get("bvid") or result.bvid),
            source_id=str(record.get("bvid") or result.bvid),
            source_url=str(record.get("source_url") or ""),
            query_text=str(record.get("title") or result.bvid),
            analysis_page=max(1, int(record.get("page") or result.page)),
            video_title=str(record.get("title") or result.bvid),
            author_name=str(record.get("author_name") or ""),
            duration=_safe_int(record.get("duration")),
        )
        self.current_candidate = candidate
        self.url_input.setText(candidate.source_url or candidate.bvid)
        self.page_input.setValue(candidate.analysis_page)
        self._render_candidate_info(candidate)
        self.result_browser.setMarkdown(result.content or result.error or "没有可显示的分析内容")
        self.open_button.setEnabled(bool(candidate.source_url))
        self.copy_button.setEnabled(bool(result.content))
        self.statusBar().showMessage("已打开历史分析")

    def _render_candidate_info(self, candidate: StandaloneVideo) -> None:
        self.info_label.setText(
            f"标题：{candidate.video_title}\n\n"
            f"UP主：{candidate.author_name or '未知'}\n"
            f"BV号：{candidate.bvid}\n"
            f"分P：{candidate.analysis_page}\n"
            f"时长：{_format_duration(candidate.duration) if candidate.duration else '未知'}"
        )

    def _start_analysis(self, force_refresh: bool) -> None:
        if self.worker is not None and self.worker.isRunning():
            return
        raw = self.url_input.text().strip()
        if not raw:
            QMessageBox.warning(self, "缺少视频链接", "请先粘贴一个 B站视频链接或 BV 号。")
            self.url_input.setFocus()
            return
        try:
            parse_video_reference(raw)
        except ValueError as exc:
            QMessageBox.warning(self, "链接格式不正确", str(exc))
            return
        self.analyze_button.setEnabled(False)
        self.refresh_button.setEnabled(False)
        self.open_button.setEnabled(False)
        self.copy_button.setEnabled(False)
        self.result_browser.clear()
        self.info_label.setText("正在读取视频信息…")
        self.log_view.clear()
        self._append_log("任务已启动")
        self.statusBar().showMessage("分析中…")
        self.worker = AnalyzerWorker(raw, self.page_input.value(), force_refresh, self)
        self.worker.progress.connect(self._append_log)
        self.worker.finished.connect(self._on_finished)
        self.worker.finished.connect(self._clear_worker)
        self.worker.start()

    def _clear_worker(self, *_args: object) -> None:
        worker = self.worker
        self.worker = None
        if worker is not None:
            worker.deleteLater()

    def _append_log(self, text: str) -> None:
        self.log_view.appendPlainText(text)

    def _on_finished(self, result: object, candidate: object, details: object) -> None:
        self.analyze_button.setEnabled(True)
        self.refresh_button.setEnabled(True)
        details_dict = details if isinstance(details, dict) else {}
        if not isinstance(candidate, StandaloneVideo):
            message = str(details_dict.get("error") or "分析失败")
            self._append_log(message)
            self.info_label.setText(message)
            self.statusBar().showMessage("失败")
            QMessageBox.warning(self, "分析失败", message)
            return
        self.current_candidate = candidate
        if isinstance(result, GuideAnalysis) and result.status == "success" and result.content:
            self.analysis_index.upsert(candidate, result)
            self._refresh_history(selected_key=f"{candidate.bvid}:{candidate.analysis_page}")
        self.open_button.setEnabled(True)
        self._render_candidate_info(candidate)
        if not isinstance(result, GuideAnalysis):
            message = str(details_dict.get("error") or "分析失败")
            self._append_log(message)
            self.result_browser.setPlainText(message)
            self.statusBar().showMessage("失败")
            QMessageBox.warning(self, "分析失败", message)
            return
        if result.status == "success" and result.content:
            self.result_browser.setMarkdown(result.content)
            self.copy_button.setEnabled(True)
            cached = "（已使用缓存）" if not self.refresh_button.isEnabled() else ""
            self._append_log(f"分析完成：{result.provider} / {result.model} {cached}")
            self.statusBar().showMessage("分析完成")
        else:
            error = result.error or "没有得到可用分析结果"
            self.result_browser.setPlainText(error)
            self._append_log(error)
            self.statusBar().showMessage("未生成分析")

    def _open_source(self) -> None:
        if self.current_candidate:
            QDesktopServices.openUrl(self.current_candidate.source_url)

    def _copy_result(self) -> None:
        text = self.result_browser.toPlainText().strip()
        if text:
            QApplication.clipboard().setText(text)
            self.statusBar().showMessage("分析结果已复制", 2500)

    def closeEvent(self, event) -> None:
        if self.worker is not None and self.worker.isRunning():
            self.worker.requestInterruption()
            self.worker.quit()
            self.worker.wait(1500)
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    app.setApplicationName("B站视频 AI 分析")
    icon_path = PROJECT_DIR / "assets" / "gacha-game-helper.ico"
    if icon_path.exists():
        app.setWindowIcon(QIcon(str(icon_path)))
    window = AnalyzerWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
