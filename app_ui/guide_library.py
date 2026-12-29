"""First-phase local guide library widgets.

The widgets deliberately depend on the service's semantic review methods rather
than editing the index directly.  That keeps the second-phase asset/topic model
free to replace the storage behind this UI later.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path

from PySide6.QtCore import QEvent, QEasingCurve, QMimeData, QPropertyAnimation, QRect, QThread, QTimer, Qt, Signal, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QFont, QFontDatabase, QImage, QPainter, QPixmap, QTextDocument
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
    QInputDialog,
)
from qfluentwidgets import BodyLabel, CardWidget, FluentIcon, PrimaryPushButton, PushButton, StrongBodyLabel

from guide_ai_service import GuideAiAnalysisService, GuideAnalysis


STATUS_LABELS = {
    "candidate": "待验证",
    "confirmed": "已确认",
    "hidden": "已排除",
    "failed": "抓取失败",
}


def _status_style(status: str) -> str:
    return {
        "confirmed": "background:#e6f4ea;color:#107c10;border:1px solid #b7dfba;",
        "candidate": "background:#fff4ce;color:#9a6700;border:1px solid #f2c94c;",
        "failed": "background:#fde7e9;color:#c42b36;border:1px solid #f3b4b9;",
        "hidden": "background:#f1f1f1;color:#666;border:1px solid #d5d5d5;",
    }.get(status, "background:#f1f1f1;color:#666;border:1px solid #d5d5d5;")


def _tag_style() -> str:
    return "background:#f1f4f8;color:#586174;border:1px solid #e1e6ee;border-radius:5px;padding:2px 6px;"


def _load_pixmap(candidate, *, thumbnail: bool, width: int = 360, height: int = 180) -> QPixmap:
    path = getattr(candidate, "thumbnail_path", None) if thumbnail else getattr(candidate, "local_preview_path", None)
    if path and Path(str(path)).is_file():
        pixmap = QPixmap(str(path))
        if not pixmap.isNull():
            if thumbnail:
                return pixmap.scaled(width, height, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
            return pixmap
    return QPixmap()


def guide_tags(candidate) -> list[str]:
    """Expose guide intent as a tag without making it a first-phase filter."""
    source = " ".join([
        str(getattr(candidate, "guide_intent", "")),
        str(getattr(candidate, "query_text", "")),
        " ".join(str(item) for item in getattr(candidate, "match_reasons", []) or []),
    ])
    tags: list[str] = []
    for term in ("一图流", "配队", "武器", "版本活动", "抽取建议", "培养"):
        if term in source and term not in tags:
            tags.append(term)
    if not tags:
        tags.append("综合攻略")
    return tags[:3]


def candidate_title(candidate) -> str:
    subject = getattr(candidate, "primary_subject", "") or ((getattr(candidate, "subject_names", []) or [""])[0])
    tags = guide_tags(candidate)
    suffix = " · ".join(tags[:2])
    return f"{subject or '未分类'} {suffix}".strip()


def _share_text(candidate, game_name: str, analysis: GuideAnalysis | None) -> str:
    video_title = str(getattr(candidate, "video_title", "") or candidate_title(candidate)).strip()
    source_url = str(getattr(candidate, "source_url", "") or "").strip()
    author = str(getattr(candidate, "author_name", "") or "未知作者").strip()
    parts = [
        video_title,
        f"游戏：{game_name}",
        f"UP主：{author}",
    ]
    if source_url:
        parts.append(f"原视频：{source_url}")
    if analysis and analysis.status == "success" and str(analysis.content or "").strip():
        parts.extend(["", "AI辅助分析（仅供参考，以原视频为准）", str(analysis.content).strip()])
    return "\n".join(parts)


def _share_font_family() -> str:
    """Ensure a CJK-capable font is available to off-screen image rendering."""
    installed = set(QFontDatabase.families())
    for family in ("Microsoft YaHei UI", "Microsoft YaHei", "SimHei"):
        if family in installed:
            return family
    windows_root = Path(os.environ.get("WINDIR", "C:/Windows"))
    for filename in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf"):
        font_path = windows_root / "Fonts" / filename
        if not font_path.is_file():
            continue
        font_id = QFontDatabase.addApplicationFont(str(font_path))
        families = QFontDatabase.applicationFontFamilies(font_id) if font_id >= 0 else []
        if families:
            return families[0]
    return QApplication.font().family()


def _markdown_to_styled_html(markdown: str) -> str:
    """把 Markdown 转成 HTML，让 ``setDefaultStyleSheet()`` 能生效。

    :class:`QTextDocument` 的 ``setDefaultStyleSheet()`` **只对 ``setHtml()`` 生效**，
    对 ``setMarkdown()`` 无效。分享图是离屏渲染、底图固定白色，一旦样式表失效，
    文字颜色会退回 QApplication 调色板的文本色——在深色主题下是白色，
    于是画在白色底图上就是「白底白字」，内容完全看不见。

    这里先用一个临时文档把 Markdown 渲染成 HTML，再由调用方 ``setHtml()``
    并配好样式表，标题/正文的颜色与字号才能稳定生效，且不受当前主题影响。

    Args:
        markdown: 待渲染的 Markdown 文本。

    Returns:
        带完整 HTML 结构的字符串，可直接交给 ``setHtml()``。
    """
    renderer = QTextDocument()
    renderer.setMarkdown(markdown)
    return renderer.toHtml()


def _build_share_image(candidate, game_name: str, analysis: GuideAnalysis | None, output_path: Path) -> QImage:
    source_path = Path(str(getattr(candidate, "local_preview_path", "") or ""))
    source = QImage(str(source_path)) if source_path.is_file() else QImage()
    if source.isNull():
        fallback = Path(str(getattr(candidate, "thumbnail_path", "") or ""))
        source = QImage(str(fallback)) if fallback.is_file() else QImage()
    if source.isNull():
        raise ValueError("本地攻略图不存在，无法生成分享图片")

    canvas_width = min(1440, max(960, source.width()))
    if source.width() != canvas_width:
        source = source.scaledToWidth(canvas_width, Qt.TransformationMode.SmoothTransformation)

    padding = 48
    content_width = canvas_width - padding * 2
    font_family = _share_font_family()
    title = str(getattr(candidate, "video_title", "") or candidate_title(candidate)).strip()
    header_markdown = (
        f"# {title}\n\n"
        f"**{game_name}**　UP主：{getattr(candidate, 'author_name', '') or '未知作者'}"
    )
    header_doc = QTextDocument()
    header_doc.setDocumentMargin(0)
    header_doc.setDefaultFont(QFont(font_family, 16))
    header_doc.setDefaultStyleSheet(
        "h1{font-size:26px;color:#18202b;margin:0 0 10px 0;}"
        "p{font-size:15px;color:#596273;margin:0;} strong{color:#1677ff;}"
    )
    # 必须走 setHtml：setDefaultStyleSheet 对 setMarkdown 不生效，
    # 深色主题下文字会退成白色，画在白底上就是白底白字。
    header_doc.setHtml(_markdown_to_styled_html(header_markdown))
    header_doc.setTextWidth(content_width)
    header_height = int(header_doc.size().height()) + padding * 2

    analysis_content = ""
    if analysis and analysis.status == "success":
        analysis_content = str(analysis.content or "").strip()
    analysis_doc: QTextDocument | None = None
    analysis_height = 0
    if analysis_content:
        analysis_doc = QTextDocument()
        analysis_doc.setDocumentMargin(0)
        analysis_doc.setDefaultFont(QFont(font_family, 16))
        analysis_doc.setDefaultStyleSheet(
            "body{font-family:'Microsoft YaHei UI';font-size:16px;color:#26303d;}"
            "h1,h2,h3{color:#1677ff;margin:18px 0 8px 0;}"
            "p{margin:0 0 12px 0;} li{margin-bottom:5px;} strong{color:#111827;}"
        )
        # 同上：样式表只对 setHtml 生效，且显式换行以保留 Markdown 段落结构。
        analysis_markdown = "## AI辅助分析\n\n" + analysis_content + "\n\n---\n\n*仅供参考，最终以原视频为准。*"
        analysis_doc.setHtml(_markdown_to_styled_html(analysis_markdown))
        analysis_doc.setTextWidth(content_width)
        analysis_height = int(analysis_doc.size().height()) + padding * 2

    footer_height = 84
    total_height = header_height + source.height() + analysis_height + footer_height
    result = QImage(canvas_width, total_height, QImage.Format.Format_ARGB32)
    result.fill(QColor("#ffffff"))
    painter = QPainter(result)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    painter.save()
    painter.translate(padding, padding)
    header_doc.drawContents(painter)
    painter.restore()

    image_y = header_height
    painter.drawImage(0, image_y, source)
    next_y = image_y + source.height()
    if analysis_doc is not None:
        painter.fillRect(0, next_y, canvas_width, analysis_height, QColor("#f7f9fc"))
        painter.save()
        painter.translate(padding, next_y + padding)
        analysis_doc.drawContents(painter)
        painter.restore()
        next_y += analysis_height

    painter.fillRect(0, next_y, canvas_width, footer_height, QColor("#18202b"))
    painter.setPen(QColor("#d9e1ea"))
    painter.setFont(QFont(font_family, 12))
    source_url = str(getattr(candidate, "source_url", "") or "原视频链接不可用")
    painter.drawText(QRect(padding, next_y + 18, content_width, 50), Qt.TextFlag.TextWordWrap, f"来源：{source_url}")
    painter.end()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not result.save(str(output_path), "PNG"):
        raise OSError("分享图片保存失败")
    return result


class GuideCard(CardWidget):
    open_requested = Signal(object)
    BASE_HEIGHT = 405

    def __init__(self, candidate, game_name: str, parent=None) -> None:
        super().__init__(parent)
        self.candidate = candidate
        self.setObjectName("GuideCard")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumWidth(280)
        self.setFixedHeight(self.BASE_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setStyleSheet("#GuideCard { border:1px solid #e2e6ec; border-radius:8px; background:#ffffff; }")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        preview = QWidget(self)
        preview_layout = QVBoxLayout(preview)
        preview_layout.setContentsMargins(8, 8, 8, 0)
        preview_layout.setSpacing(6)
        status_row = QHBoxLayout()
        status_row.setSpacing(5)
        for tag in guide_tags(candidate):
            tag_label = QLabel(tag, preview)
            tag_label.setStyleSheet(_tag_style())
            status_row.addWidget(tag_label)
        status_row.addStretch(1)
        status = QLabel(STATUS_LABELS.get(candidate.status, candidate.status), preview)
        status.setStyleSheet(_status_style(candidate.status) + "border-radius:5px;padding:3px 7px;font-weight:600;")
        status_row.addWidget(status)
        preview_layout.addLayout(status_row)

        self.preview_label = QLabel(preview)
        self.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_label.setFixedHeight(228)
        self.preview_label.setStyleSheet("background:#f5f7fa;border-radius:5px;")
        pixmap = _load_pixmap(candidate, thumbnail=True)
        if pixmap.isNull():
            self.preview_label.setPixmap(FluentIcon.PHOTO.icon().pixmap(36, 36))
            self.preview_label.setText("本地预览已丢失")
            self.preview_label.setStyleSheet("background:#f5f7fa;color:#7a818c;border-radius:5px;")
        else:
            self.preview_label.setPixmap(pixmap)
        preview_layout.addWidget(self.preview_label)
        layout.addWidget(preview)

        info = QWidget(self)
        info.setStyleSheet("background:#ffffff;color:#202020;")
        info_layout = QVBoxLayout(info)
        info_layout.setContentsMargins(14, 10, 14, 12)
        info_layout.setSpacing(7)
        title = StrongBodyLabel(candidate_title(candidate), info)
        title.setStyleSheet("color:#202020;font-weight:600;")
        title.setWordWrap(True)
        info_layout.addWidget(title)

        video_title = BodyLabel(
            f"视频：{getattr(candidate, 'video_title', '') or '标题不可用'}",
            info,
        )
        video_title.setWordWrap(True)
        video_title.setMaximumHeight(58)
        video_title.setStyleSheet("color:#4f5968;")
        info_layout.addWidget(video_title)

        action_row = QHBoxLayout()
        meta = BodyLabel(
            f"作者：{getattr(candidate, 'author_name', '') or '未知作者'}  "
            f"匹配度 {float(getattr(candidate, 'score', 0) or 0):.0%}  "
            f"{getattr(candidate, 'published_at', None).strftime('%Y-%m-%d') if getattr(candidate, 'published_at', None) else '-'}",
            info,
        )
        meta.setStyleSheet("color:#687181;font-size:11px;")
        meta.setToolTip(meta.text())
        meta.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        action_row.addWidget(meta, 1)
        action_row.addStretch(1)
        view_button = PushButton("查看", info)
        view_button.setFixedWidth(72)
        view_button.setStyleSheet(
            "QPushButton { color:#1677ff; background:transparent; border:1px solid #1677ff; "
            "border-radius:5px; padding:4px 12px; }"
            "QPushButton:hover { background:#eaf3ff; }"
        )
        view_button.clicked.connect(lambda: self.open_requested.emit(self.candidate))
        action_row.addWidget(view_button)
        info_layout.addLayout(action_row)
        layout.addWidget(info)

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.open_requested.emit(self.candidate)
        super().mousePressEvent(event)


class _GuideAnalysisWorker(QThread):
    finished = Signal(object)

    def __init__(self, service: GuideAiAnalysisService, candidate, force_refresh: bool, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self.candidate = candidate
        self.force_refresh = force_refresh

    def run(self) -> None:
        try:
            result = asyncio.run(self.service.analyze_candidate(self.candidate, force_refresh=self.force_refresh))
        except Exception as exc:
            result = GuideAnalysis(
                candidate_id=str(getattr(self.candidate, "candidate_id", "") or ""),
                bvid=str(getattr(self.candidate, "source_id", "") or ""),
                page=1,
                status="failed",
                error=f"分析任务失败：{str(exc)[:180]}",
            )
        self.finished.emit(result)


class GuideDetailDialog(QDialog):
    updated = Signal()

    def __init__(self, candidate, service, game_name: str, parent=None) -> None:
        super().__init__(parent)
        self.candidate = candidate
        self.service = service
        self.game_name = game_name
        self.analysis_service = GuideAiAnalysisService(service.base_dir)
        self._analysis_worker: _GuideAnalysisWorker | None = None
        self._analysis_result: GuideAnalysis | None = None
        self._analysis_font_size = 10
        self._analysis_drawer_animation: QPropertyAnimation | None = None
        self.setWindowTitle("攻略图详情")
        self.resize(980, 720)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        header = QHBoxLayout()
        header.addWidget(StrongBodyLabel(candidate_title(candidate), self))
        header.addStretch(1)
        self.zoom_combo = QComboBox(self)
        # Guide images contain small text. Open the original at natural size
        # first; users can still switch to a compact fit-to-width preview.
        self.zoom_combo.addItems(["适合宽度", "50%", "75%", "100%", "150%", "200%"])
        self.zoom_combo.setCurrentText("适合宽度")
        self.zoom_combo.setToolTip("选择图片显示比例；图片区域支持 Ctrl+鼠标滚轮缩放和拖拽平移")
        header.addWidget(self.zoom_combo)
        root.addLayout(header)

        body = QHBoxLayout()
        self.image_scroll = QScrollArea(self)
        self.image_scroll.setWidgetResizable(False)
        self.image_scroll.setMinimumWidth(600)
        self.image_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.image_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.image_scroll.setStyleSheet("QScrollArea { border:1px solid #e2e6ec; background:#f5f7fa; }")
        self.image_label = QLabel(self.image_scroll)
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        self.image_label.setStyleSheet("background:#f5f7fa;color:#7a818c;")
        self.image_label.setCursor(Qt.CursorShape.OpenHandCursor)
        self.image_scroll.setWidget(self.image_label)
        self.image_scroll.viewport().installEventFilter(self)
        self.image_label.installEventFilter(self)
        self._dragging_image = False
        self._drag_origin = None
        self._drag_h_value = 0
        self._drag_v_value = 0
        body.addWidget(self.image_scroll, 3)

        details = QWidget(self)
        details_layout = QVBoxLayout(details)
        details_layout.setContentsMargins(16, 4, 4, 4)
        details_layout.setSpacing(10)
        details_layout.addWidget(StrongBodyLabel("来源与审核", details))
        info = BodyLabel(self._metadata_text(), details)
        info.setWordWrap(True)
        details_layout.addWidget(info)
        details_layout.addWidget(StrongBodyLabel("AI攻略分析", details))
        self.analysis_hint = BodyLabel("点击“AI分析”后从右侧展开分析结果", details)
        self.analysis_hint.setWordWrap(True)
        self.analysis_hint.setStyleSheet("color:#687181;")
        details_layout.addWidget(self.analysis_hint)
        analysis_actions = QHBoxLayout()
        self.analysis_button = PushButton(FluentIcon.SYNC, "AI分析", details)
        self.analysis_button.clicked.connect(lambda: self._open_analysis_drawer(False))
        self.reanalysis_button = PushButton(FluentIcon.SYNC, "重新分析", details)
        self.reanalysis_button.clicked.connect(lambda: self._open_analysis_drawer(True))
        analysis_actions.addWidget(self.analysis_button)
        analysis_actions.addWidget(self.reanalysis_button)
        details_layout.addLayout(analysis_actions)
        details_layout.addStretch(1)
        share_button = PrimaryPushButton("一键分享", details)
        share_button.setToolTip("生成包含攻略图和现有 AI 分析的分享长图，并复制到剪贴板")
        share_button.clicked.connect(self._share_guide)
        details_layout.addWidget(share_button)
        open_local = PushButton(FluentIcon.FOLDER, "打开本地原图", details)
        open_local.clicked.connect(self._open_local_preview)
        details_layout.addWidget(open_local)
        open_source = PushButton(FluentIcon.FOLDER, "打开来源", details)
        open_source.clicked.connect(self._open_source)
        details_layout.addWidget(open_source)
        body.addWidget(details, 1)
        root.addLayout(body, 1)

        actions = QHBoxLayout()
        self.confirm_button = PrimaryPushButton("确认好用", self)
        self.confirm_button.clicked.connect(self._confirm)
        self.hide_button = PushButton("排除", self)
        self.hide_button.clicked.connect(self._hide)
        self.restore_button = PushButton("恢复待验证", self)
        self.restore_button.clicked.connect(self._restore)
        actions.addWidget(self.confirm_button)
        actions.addWidget(self.hide_button)
        actions.addWidget(self.restore_button)
        actions.addStretch(1)
        close = PushButton("关闭", self)
        close.clicked.connect(self.reject)
        actions.addWidget(close)
        root.addLayout(actions)

        self._build_analysis_drawer()

        self.zoom_combo.currentTextChanged.connect(lambda _value: self._render_image(self.image_scroll.viewport().width()))
        QTimer.singleShot(0, self._render_image_to_viewport)
        self._sync_actions()
        self._load_cached_analysis()

    def _load_cached_analysis(self) -> None:
        if not self.analysis_service.extract_bvid(self.candidate):
            self.analysis_button.setEnabled(False)
            self.reanalysis_button.setEnabled(False)
            self.drawer_analysis_button.setEnabled(False)
            self.drawer_reanalysis_button.setEnabled(False)
            self.analysis_status.setText("当前攻略没有可分析的视频来源")
            return
        cached = self.analysis_service.load_cached(self.candidate)
        if cached is not None:
            self._analysis_result = cached
            self.analysis_hint.setText("已有缓存；点击“AI分析”从右侧展开查看")

    def _build_analysis_drawer(self) -> None:
        """Build the independent right-side drawer used for AI results."""
        self.analysis_drawer = QFrame(self)
        self.analysis_drawer.setObjectName("AnalysisDrawer")
        self.analysis_drawer.setStyleSheet(
            "#AnalysisDrawer { background:#242629; border-left:1px solid #4b5360; "
            "border-top:1px solid #3a4049; border-bottom:1px solid #3a4049; "
            "border-radius:10px 0 0 10px; }"
            "#AnalysisDrawer QLabel { color:#eef3f8; }"
            "#AnalysisDrawer QComboBox { color:#eef3f8; background:#30343a; "
            "border:1px solid #505965; border-radius:5px; padding:5px 8px; }"
            "#AnalysisDrawer QComboBox QAbstractItemView { color:#eef3f8; background:#30343a; "
            "selection-background-color:#1677ff; }"
        )
        drawer_layout = QVBoxLayout(self.analysis_drawer)
        drawer_layout.setContentsMargins(20, 16, 20, 18)
        drawer_layout.setSpacing(10)

        header = QHBoxLayout()
        header.setSpacing(8)
        title = StrongBodyLabel("AI攻略分析", self.analysis_drawer)
        title.setStyleSheet("color:#f5f7fa;font-size:18px;font-weight:700;")
        header.addWidget(title)
        header.addStretch(1)
        header.addWidget(BodyLabel("字号", self.analysis_drawer))
        self.analysis_font_combo = QComboBox(self.analysis_drawer)
        for label, size in (("标准 10 px", 10), ("大 12 px", 12), ("较大 14 px", 14), ("特大 16 px", 16), ("超大 18 px", 18), ("最大 20 px", 20)):
            self.analysis_font_combo.addItem(label, size)
        self.analysis_font_combo.setCurrentIndex(0)
        self.analysis_font_combo.currentIndexChanged.connect(
            lambda index: self._set_analysis_font_size(self.analysis_font_combo.itemData(index))
        )
        header.addWidget(self.analysis_font_combo)
        drawer_close = PushButton(FluentIcon.CLOSE, "", self.analysis_drawer)
        drawer_close.setToolTip("关闭 AI 分析侧栏")
        drawer_close.setFixedSize(34, 34)
        drawer_close.clicked.connect(self._close_analysis_drawer)
        header.addWidget(drawer_close)
        drawer_layout.addLayout(header)

        self.analysis_status = BodyLabel("尚未分析；原始字幕不会显示", self.analysis_drawer)
        self.analysis_status.setWordWrap(True)
        self.analysis_status.setStyleSheet("color:#9da8b7;")
        drawer_layout.addWidget(self.analysis_status)

        analysis_card = QFrame(self.analysis_drawer)
        analysis_card.setObjectName("AnalysisCard")
        analysis_card.setStyleSheet(
            "#AnalysisCard { background:#1d1f22; border:1px solid #4b5360; border-radius:8px; }"
        )
        card_layout = QVBoxLayout(analysis_card)
        card_layout.setContentsMargins(10, 10, 10, 10)
        self.analysis_browser = QTextBrowser(analysis_card)
        self.analysis_browser.setOpenExternalLinks(True)
        self.analysis_browser.setPlaceholderText("点击“AI分析”生成通用攻略总结")
        self.analysis_browser.setStyleSheet(
            "QTextBrowser { color:#eef3f8; background:#1d1f22; border:0; padding:8px; "
            "selection-background-color:#2f6da8; selection-color:#ffffff; }"
            "QTextBrowser QScrollBar:vertical { width:10px; background:#25282d; margin:2px; }"
            "QTextBrowser QScrollBar::handle:vertical { background:#657181; border-radius:5px; min-height:32px; }"
            "QTextBrowser QScrollBar::add-line:vertical, QTextBrowser QScrollBar::sub-line:vertical { height:0; }"
        )
        self.analysis_browser.installEventFilter(self)
        card_layout.addWidget(self.analysis_browser)
        drawer_layout.addWidget(analysis_card, 1)

        drawer_actions = QHBoxLayout()
        self.drawer_analysis_button = PushButton(FluentIcon.SYNC, "AI分析", self.analysis_drawer)
        self.drawer_analysis_button.clicked.connect(lambda: self._start_analysis(False))
        self.drawer_reanalysis_button = PushButton(FluentIcon.SYNC, "重新分析", self.analysis_drawer)
        self.drawer_reanalysis_button.clicked.connect(lambda: self._start_analysis(True))
        drawer_actions.addWidget(self.drawer_analysis_button)
        drawer_actions.addWidget(self.drawer_reanalysis_button)
        drawer_layout.addLayout(drawer_actions)

        drawer_close_button = PushButton("关闭", self.analysis_drawer)
        drawer_close_button.clicked.connect(self._close_analysis_drawer)
        drawer_layout.addWidget(drawer_close_button)
        self._set_analysis_font_size(self._analysis_font_size)
        self._position_analysis_drawer()
        self.analysis_drawer.hide()

    def _position_analysis_drawer(self) -> None:
        if not hasattr(self, "analysis_drawer"):
            return
        width = max(430, min(620, int(self.width() * 0.48)))
        self.analysis_drawer.setGeometry(self.width() - width, 0, width, self.height())

    def _open_analysis_drawer(self, force_refresh: bool) -> None:
        self._show_analysis_drawer()
        if force_refresh or not (self._analysis_result and self._analysis_result.status == "success" and self._analysis_result.content):
            self._start_analysis(force_refresh)
        else:
            self._show_analysis(self._analysis_result)

    def _show_analysis_drawer(self) -> None:
        if self.analysis_drawer.isVisible():
            self._position_analysis_drawer()
            self.analysis_drawer.raise_()
            return
        self._position_analysis_drawer()
        end_rect = self.analysis_drawer.geometry()
        start_rect = QRect(self.width(), end_rect.y(), end_rect.width(), end_rect.height())
        self.analysis_drawer.setGeometry(start_rect)
        self.analysis_drawer.show()
        self.analysis_drawer.raise_()
        self._analysis_drawer_animation = QPropertyAnimation(self.analysis_drawer, b"geometry", self)
        self._analysis_drawer_animation.setDuration(220)
        self._analysis_drawer_animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._analysis_drawer_animation.setStartValue(start_rect)
        self._analysis_drawer_animation.setEndValue(end_rect)
        self._analysis_drawer_animation.start()

    def _close_analysis_drawer(self) -> None:
        if not self.analysis_drawer.isVisible():
            return
        current = self.analysis_drawer.geometry()
        end_rect = QRect(self.width(), current.y(), current.width(), current.height())
        self._analysis_drawer_animation = QPropertyAnimation(self.analysis_drawer, b"geometry", self)
        self._analysis_drawer_animation.setDuration(180)
        self._analysis_drawer_animation.setEasingCurve(QEasingCurve.Type.InCubic)
        self._analysis_drawer_animation.setStartValue(current)
        self._analysis_drawer_animation.setEndValue(end_rect)
        self._analysis_drawer_animation.finished.connect(self.analysis_drawer.hide)
        self._analysis_drawer_animation.start()

    def _analysis_document_css(self) -> str:
        size = self._analysis_font_size
        return (
            f"body {{ color:#eef3f8; font-family:'Microsoft YaHei UI','Microsoft YaHei',sans-serif; font-size:{size}px; }}"
            "p { margin:0 0 12px 0; }"
            "h1, h2, h3 { color:#39d4ff; margin:14px 0 8px 0; }"
            "h1 { font-size:1.35em; } h2 { font-size:1.18em; } h3 { font-size:1.08em; }"
            "strong { color:#f5f7fa; } a { color:#64b5ff; }"
        )

    def _set_analysis_font_size(self, size) -> None:
        try:
            self._analysis_font_size = max(10, min(28, int(size)))
        except (TypeError, ValueError):
            return
        if not hasattr(self, "analysis_browser"):
            return
        self.analysis_browser.setFont(QFont("Microsoft YaHei UI", self._analysis_font_size))
        self.analysis_browser.document().setDefaultStyleSheet(self._analysis_document_css())
        self.analysis_browser.viewport().update()

    def _start_analysis(self, force_refresh: bool) -> None:
        if self._analysis_worker is not None and self._analysis_worker.isRunning():
            return
        self._show_analysis_drawer()
        self.analysis_button.setEnabled(False)
        self.reanalysis_button.setEnabled(False)
        self.drawer_analysis_button.setEnabled(False)
        self.drawer_reanalysis_button.setEnabled(False)
        self.analysis_status.setText("正在读取 B站 AI 内容并生成攻略分析…")
        self.analysis_browser.clear()
        self._analysis_worker = _GuideAnalysisWorker(self.analysis_service, self.candidate, force_refresh, self)
        self._analysis_worker.finished.connect(self._analysis_finished)
        self._analysis_worker.finished.connect(self._analysis_worker.deleteLater)
        self._analysis_worker.start()

    def _analysis_finished(self, result: object) -> None:
        if isinstance(result, GuideAnalysis):
            self._show_analysis(result)
        else:
            self.analysis_browser.setPlainText("AI分析未返回有效结果，请稍后重试。")
            self.analysis_status.setText("AI分析未返回结果")
        self.analysis_button.setEnabled(True)
        self.reanalysis_button.setEnabled(True)
        self.drawer_analysis_button.setEnabled(True)
        self.drawer_reanalysis_button.setEnabled(True)
        self._analysis_worker = None

    def _show_analysis(self, analysis: GuideAnalysis) -> None:
        self._analysis_result = analysis
        content = str(analysis.content or "").strip()
        if analysis.status == "success" and content:
            self.analysis_status.setText(f"已生成 · {analysis.provider}/{analysis.model} · 仅供参考，以原视频为准")
            self.analysis_browser.setMarkdown(content)
            # Qt's Markdown parser can fail silently for malformed/empty input
            # on some runtime versions. Keep the AI result readable as a plain
            # text fallback instead of leaving a blank reading area.
            if not self.analysis_browser.toPlainText().strip():
                self.analysis_browser.setPlainText(content)
            self._set_analysis_font_size(self._analysis_font_size)
            self.analysis_hint.setText("已有分析；点击“AI分析”从右侧展开查看")
            return
        self.analysis_browser.clear()
        error = str(analysis.error or "").strip()
        error = error or f"AI分析没有可展示内容（返回状态：{analysis.status or '未知'}）"
        self.analysis_browser.setPlainText(
            "暂无可展示的 AI 分析\n\n"
            f"{error}\n\n"
            f"来源视频：{analysis.bvid or '未知'}\n\n"
            "请点击“打开来源”核对视频，或选择已提供 B站 AI 摘要/字幕的视频。"
        )
        self._set_analysis_font_size(self._analysis_font_size)
        self.analysis_status.setText(error)
        self.analysis_hint.setText("暂未生成分析；点击“AI分析”从右侧展开")

    def _metadata_text(self) -> str:
        published = getattr(self.candidate, "published_at", None)
        return (
            f"游戏：{self.game_name}\n"
            f"主题：{getattr(self.candidate, 'primary_subject', '') or '未分类'}\n"
            f"来源类型：{getattr(self.candidate, 'source_type', '')}\n"
            f"UP 主：{getattr(self.candidate, 'author_name', '') or '未知作者'}\n"
            f"来源 ID：{getattr(self.candidate, 'source_id', '')}\n"
            f"发布时间：{published.strftime('%Y-%m-%d %H:%M') if published else '-'}\n"
            f"匹配分数：{float(getattr(self.candidate, 'score', 0) or 0):.1%}\n"
            f"审核状态：{STATUS_LABELS.get(getattr(self.candidate, 'status', ''), getattr(self.candidate, 'status', ''))}"
        )

    def _share_guide(self) -> None:
        analysis = self._analysis_result or self.analysis_service.load_cached(self.candidate)
        if analysis is not None and not (analysis.status == "success" and str(analysis.content or "").strip()):
            analysis = None
        candidate_id = str(getattr(self.candidate, "candidate_id", "") or "guide")
        safe_id = "".join(char for char in candidate_id if char.isalnum() or char in "-_") or "guide"
        output_path = Path(self.service.base_dir) / "tmp" / "guide_shares" / f"{safe_id}.png"
        try:
            image = _build_share_image(self.candidate, self.game_name, analysis, output_path)
            mime = QMimeData()
            mime.setImageData(image)
            mime.setText(_share_text(self.candidate, self.game_name, analysis))
            mime.setUrls([QUrl.fromLocalFile(str(output_path.resolve()))])
            QApplication.clipboard().setMimeData(mime)
        except Exception as exc:
            QMessageBox.warning(self, "分享失败", str(exc)[:200])
            return
        suffix = "，已附带 AI 分析" if analysis is not None else "（当前没有 AI 分析）"
        QMessageBox.information(
            self,
            "已复制分享内容",
            f"分享长图已复制到剪贴板{suffix}。\n可直接粘贴到聊天软件。\n\n本地文件：{output_path}",
        )

    def _render_image(self, available_width: int) -> None:
        pixmap = _load_pixmap(self.candidate, thumbnail=False)
        if pixmap.isNull():
            pixmap = _load_pixmap(self.candidate, thumbnail=True)
        if pixmap.isNull():
            self.image_label.setPixmap(FluentIcon.PHOTO.icon().pixmap(48, 48))
            self.image_label.setText("本地预览已丢失\n可通过来源链接重新查看")
            return
        zoom = self.zoom_combo.currentText()
        if zoom == "适合宽度":
            target_width = max(320, available_width)
            if pixmap.width() > target_width:
                pixmap = pixmap.scaledToWidth(target_width, Qt.TransformationMode.SmoothTransformation)
        elif zoom.endswith("%"):
            try:
                factor = max(0.25, min(4.0, int(zoom[:-1]) / 100.0))
                pixmap = pixmap.scaled(
                    max(1, int(pixmap.width() * factor)),
                    max(1, int(pixmap.height() * factor)),
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            except ValueError:
                pass
        self.image_label.setPixmap(pixmap)
        self.image_label.adjustSize()

    def _render_image_to_viewport(self) -> None:
        if not hasattr(self, "image_scroll"):
            return
        available_width = self.image_scroll.viewport().width()
        if available_width > 0:
            self._render_image(available_width)

    def _adjust_image_zoom(self, direction: int) -> None:
        """Move through the image zoom presets from Ctrl+mouse-wheel input."""
        levels = ["50%", "75%", "100%", "150%", "200%"]
        current = self.zoom_combo.currentText()
        current_index = levels.index(current) if current in levels else 2
        next_index = max(0, min(len(levels) - 1, current_index + (1 if direction > 0 else -1)))
        self.zoom_combo.setCurrentText(levels[next_index])

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if hasattr(self, "zoom_combo") and self.zoom_combo.currentText() == "适合宽度":
            QTimer.singleShot(0, self._render_image_to_viewport)
        if hasattr(self, "analysis_drawer") and self.analysis_drawer.isVisible():
            self._position_analysis_drawer()

    def eventFilter(self, watched, event) -> bool:
        if watched is getattr(self, "analysis_browser", None) and event.type() == QEvent.Type.Wheel:
            if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                direction = event.angleDelta().y()
                sizes = [10, 12, 14, 16, 18, 20]
                current_index = min(range(len(sizes)), key=lambda index: abs(sizes[index] - self._analysis_font_size))
                next_index = max(0, min(len(sizes) - 1, current_index + (1 if direction > 0 else -1)))
                self.analysis_font_combo.setCurrentIndex(next_index)
                return True
            return super().eventFilter(watched, event)
        if watched not in {self.image_scroll.viewport(), self.image_label}:
            return super().eventFilter(watched, event)
        if event.type() == QEvent.Type.Wheel and event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self._adjust_image_zoom(event.angleDelta().y())
            return True
        if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            self._dragging_image = True
            self._drag_origin = event.position().toPoint()
            self._drag_h_value = self.image_scroll.horizontalScrollBar().value()
            self._drag_v_value = self.image_scroll.verticalScrollBar().value()
            self.image_label.setCursor(Qt.CursorShape.ClosedHandCursor)
            return True
        if event.type() == QEvent.Type.MouseMove and self._dragging_image and self._drag_origin is not None:
            current = event.position().toPoint()
            delta = current - self._drag_origin
            self.image_scroll.horizontalScrollBar().setValue(self._drag_h_value - delta.x())
            self.image_scroll.verticalScrollBar().setValue(self._drag_v_value - delta.y())
            return True
        if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
            self._dragging_image = False
            self._drag_origin = None
            self.image_label.setCursor(Qt.CursorShape.OpenHandCursor)
            return True
        return super().eventFilter(watched, event)

    def _sync_actions(self) -> None:
        status = getattr(self.candidate, "status", "candidate")
        self.confirm_button.setEnabled(status == "candidate")
        self.hide_button.setEnabled(status in {"candidate", "confirmed", "failed"})
        self.restore_button.setEnabled(status == "hidden")

    def _confirm(self) -> None:
        if self.service.confirm_candidate(self.candidate.candidate_id):
            self.updated.emit()
            self.accept()

    def _hide(self) -> None:
        reasons = ["与当前游戏无关", "与当前主题无关", "不是攻略图", "图片错误或不可读", "内容过期", "其他"]
        reason, accepted = QInputDialog.getItem(self, "排除攻略图", "排除原因", reasons, 0, False)
        if accepted and self.service.hide_candidate(self.candidate.candidate_id, reason):
            self.updated.emit()
            self.accept()

    def _restore(self) -> None:
        if self.service.restore_candidate(self.candidate.candidate_id):
            self.updated.emit()
            self.accept()

    def _open_source(self) -> None:
        url = str(getattr(self.candidate, "source_url", "") or getattr(self.candidate, "original_image_url", ""))
        if url:
            QDesktopServices.openUrl(QUrl(url))

    def _open_local_preview(self) -> None:
        path = str(getattr(self.candidate, "local_preview_path", "") or "")
        if path and Path(path).is_file():
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))


class ExcludedGuidesDialog(QDialog):
    updated = Signal()

    def __init__(self, candidates, service, game_name_resolver, parent=None) -> None:
        super().__init__(parent)
        self.service = service
        self.game_name_resolver = game_name_resolver
        self.setWindowTitle("已排除攻略图")
        self.resize(720, 500)
        layout = QVBoxLayout(self)
        layout.addWidget(StrongBodyLabel("已排除的本地记录", self))
        self.list_widget = QListWidget(self)
        layout.addWidget(self.list_widget, 1)
        close = PushButton("关闭", self)
        close.clicked.connect(self.accept)
        layout.addWidget(close, 0, Qt.AlignmentFlag.AlignRight)
        self._fill(candidates)

    def _fill(self, candidates) -> None:
        self.list_widget.clear()
        for candidate in candidates:
            row = QWidget(self.list_widget)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(8, 5, 8, 5)
            row_layout.addWidget(BodyLabel(f"{candidate_title(candidate)} · {getattr(candidate, 'hidden_reason', '') or '其他'}", row), 1)
            list_item = QListWidgetItem()
            list_item.setSizeHint(row.sizeHint())
            self.list_widget.addItem(list_item)
            self.list_widget.setItemWidget(list_item, row)
            restore = PushButton("恢复待验证", row)
            restore.clicked.connect(lambda _checked=False, item=candidate, list_row=list_item: self._restore(item, list_row))
            row_layout.addWidget(restore)

    def _restore(self, candidate, list_item) -> None:
        if self.service.restore_candidate(candidate.candidate_id):
            self.updated.emit()
            row = self.list_widget.row(list_item)
            if row >= 0:
                self.list_widget.takeItem(row)
