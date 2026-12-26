# -*- coding: utf-8 -*-
from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QByteArray, QElapsedTimer, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QPushButton, QWidget

UI_FONT = "Microsoft YaHei UI"
MONO_FONT = "Cascadia Mono"

C = {
    "canvas": "#F3F0EA",
    "surface": "#FBFAF7",
    "field": "#FFFEFB",
    "sidebar": "#F3F0EA",
    "sink": "#F3F0EA",
    "ink": "#293247",
    "ink2": "#3B4354",
    "muted": "#64635F",
    "muted2": "#64635F",
    "muted_disabled": "#8C8880",
    "warn_text": "#7A5B22",
    "line": "#E8E3DA",
    "line2": "#D8D0C3",
    "accent": "#315F9F",
    "accent_hover": "#274D84",
    "accent_deep": "#274D84",
    "accent_soft": "#E8EDF2",
    "accent_line": "#C4D1E3",
    "glow": "#56C6EE",
    "gilt": "#C9A24B",
    "ok": "#28634F",
    "ok_soft": "#E8F3EC",
    "warn": "#7A5B22",
    "warn_soft": "#F6F0E0",
    "warn_edge": "#E4D6B4",
    "danger": "#A33D43",
    "danger_soft": "#FBECEF",
    "danger_edge": "#E9C9CD",
}

STYLESHEET = f"""
* {{
    font-family: "{UI_FONT}", "Segoe UI", sans-serif;
    color: {C['ink']};
    outline: none;
}}
QMainWindow, QWidget#appRoot {{
    background: transparent;
}}
QFrame#k32OuterShell {{
    background: {C['surface']};
    border: 1px solid {C['line2']};
    border-radius: 14px;
}}
QWidget {{
    font-size: 13px;
}}
QToolTip {{
    background: {C['ink']};
    color: #FFFFFF;
    border: 1px solid #334155;
    border-radius: 6px;
    padding: 6px 9px;
    font-size: 12px;
}}

/* Header & shell */
QFrame#headerBar {{
    background: {C['surface']};
    border-bottom: 1px solid {C['line']};
    border-top-right-radius: 13px;
}}
QLabel#sessionTitle {{
    font-size: 14px;
    font-weight: 600;
    color: {C['ink']};
}}
QFrame#sidebar {{
    background: {C['sidebar']};
    border-right: 1px solid {C['line']};
    border-top-left-radius: 13px;
    border-bottom-left-radius: 13px;
}}
QLabel#brandName {{
    font-size: 15px;
    font-weight: 700;
}}
QLabel#sideSection {{
    font-size: 11px;
    color: {C['muted']};
    font-weight: 600;
}}
QLineEdit#sideSearch {{
    background: #FFFFFF;
    border: 1px solid {C['line']};
    border-radius: 8px;
    padding: 7px 10px 7px 32px;
    font-size: 13px;
    color: {C['ink']};
}}
QLineEdit#sideSearch:focus {{
    border-color: {C['accent']};
}}
QFrame#sessionRow {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 8px;
}}
QFrame#sessionRow:hover {{
    background: {C['line']};
}}
QFrame#sessionRow[selected="true"] {{
    background: {C['field']};
    border-color: {C['line']};
}}
QLabel#sessionRowTitle {{
    font-size: 13px;
    font-weight: 500;
    color: {C['ink']};
    background: transparent;
}}
QLabel#sessionRowMeta {{
    font-size: 11px;
    color: {C['muted']};
}}

/* Generic buttons */
QPushButton {{
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 13px;
    color: {C['ink2']};
    background: transparent;
}}
QPushButton:hover {{
    background: {C['sink']};
    color: {C['ink']};
}}
QPushButton:pressed {{
    background: {C['line']};
    color: {C['ink']};
}}
QPushButton:focus {{
    border: 1px solid {C['accent']};
    color: {C['ink']};
}}
QPushButton#iconBtn {{
    padding: 0px;
    border: none;
    border-radius: 7px;
    background: transparent;
}}
QPushButton#iconBtn:hover {{
    background: {C['sink']};
}}
QPushButton#newChatBtn {{
    background: {C['field']};
    color: {C['ink']};
    border: 1px solid {C['line2']};
    font-weight: 500;
    padding: 7px 12px;
    text-align: left;
    border-radius: 8px;
}}
QPushButton#newChatBtn:hover {{
    background: {C['accent_soft']};
    border-color: {C['accent']};
    color: {C['accent_deep']};
}}
QPushButton#newChatBtn:pressed {{
    background: {C['line']};
}}
QPushButton#newChatBtn:focus {{
    border-color: {C['accent']};
}}

QPushButton#navBtn {{
    text-align: left;
    padding: 7px 10px;
    border: 1px solid transparent;
    border-radius: 8px;
    font-size: 13px;
    color: {C['ink2']};
}}
QPushButton#navBtn:hover {{
    background: {C['sink']};
}}
QPushButton#navBtn[active="true"] {{
    background: {C['accent_soft']};
    color: {C['accent_deep']};
    font-weight: 600;
}}
QPushButton#navBtn:pressed {{
    background: {C['line']};
}}
QPushButton#navBtn:disabled {{
    color: {C['muted_disabled']};
    background: transparent;
}}
QPushButton#navBtn:focus {{
    border: 1px solid {C['accent']};
    background: {C['accent_soft']};
    color: {C['accent_deep']};
}}

QPushButton#sideNavBtn {{
    text-align: left;
    padding: 8px 10px;
    color: {C['ink2']};
    border-radius: 8px;
}}
QPushButton#menuPill {{
    background: {C['field']};
    border: 1px solid {C['line']};
    border-radius: 8px;
    padding: 5px 26px 5px 10px;
    font-size: 13px;
    color: {C['ink2']};
}}
QPushButton#menuPill:hover {{
    border-color: {C['line2']};
    background: {C['sink']};
    color: {C['ink']};
}}
QPushButton#menuPill:pressed {{
    background: {C['line']};
}}
QPushButton#menuPill:focus {{
    border-color: {C['accent']};
}}
QPushButton#menuPill:disabled {{
    background: {C['sink']};
    color: {C['muted_disabled']};
    border-color: {C['line']};
}}
QPushButton#menuPill[composerModel="true"] {{
    background: transparent;
    border-color: transparent;
    padding: 4px 24px 4px 8px;
}}
QPushButton#menuPill[composerModel="true"]:hover {{
    background: {C['sink']};
    color: {C['ink']};
    border-color: transparent;
}}
QPushButton#menuPill[composerModel="true"]:pressed {{
    background: {C['line']};
}}
QPushButton#menuPill[composerModel="true"]:focus {{
    border-color: {C['accent']};
}}
QPushButton#menuPill[composerModel="true"]:disabled {{
    background: transparent;
    color: {C['muted_disabled']};
    border-color: transparent;
}}

QPushButton#menuPill[warn="true"] {{
    color: {C['warn']};
    background: {C['warn_soft']};
    border-color: #F3D9A4;
}}
QPushButton#sceneBtn {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 5px 24px 5px 8px;
    font-size: 12px;
    color: {C['muted']};
}}
QPushButton#sceneBtn:hover {{
    background: {C['sink']};
    color: {C['ink2']};
}}
QFrame#inlineConfirmStrip {{
    background: #FFFDF7;
    border: 1px solid #E5D6B5;
    border-radius: 12px;
}}
QFrame#inlineConfirmStrip QLabel {{
    background: transparent;
    border: none;
}}
QFrame#sideQuestionPanel {{
    background: {C['field']};
    border: 1px solid {C['line']};
    border-radius: 12px;
}}
QFrame#sideQuestionPanel QLabel, QWidget#sideQuestionBody {{
    background: transparent;
    border: none;
}}
QLineEdit#sideFollowEdit {{
    background: {C['field']};
    color: {C['ink']};
    border: 1px solid {C['line2']};
    border-radius: 7px;
    min-height: 28px;
    max-height: 28px;
    padding: 0px 9px;
    font-size: 13px;
}}
QLineEdit#sideFollowEdit:hover {{
    border-color: {C['muted']};
}}
QLineEdit#sideFollowEdit:focus {{
    border-color: {C['accent']};
}}
QLineEdit#sideFollowEdit:disabled {{
    background: {C['sink']};
    color: {C['muted_disabled']};
}}

QFrame#sideQuestionPanel QLabel#sideQuestionAttribution {{
    background: transparent;
    border: none;
    border-top: 1px solid {C['line']};
    padding-top: 5px;
    font-size: 11px;
    color: {C['muted']};
}}
QScrollArea#sideQuestionScroll {{
    background: transparent;
    border: none;
}}
QLabel#sideQuestionTitle {{
    font-size: 14px;
    font-weight: 600;
    color: {C['ink']};
}}
QLabel#sideQuestionHint {{
    font-size: 11px;
    color: {C['muted']};
}}
QLabel#sideQuestionText {{
    font-size: 13px;
    font-weight: 600;
    color: {C['ink']};
}}
QLabel#sideQuestionError {{
    font-size: 13px;
    color: {C['danger']};
}}
QFrame#modelCurrentSummary {{
    background: transparent;
    border-bottom: 1px solid {C['line']};
}}
QFrame#modelCurrentSummary QLabel {{
    background: transparent;
    border: none;
}}

QPushButton#menuPill[chev="true"], QPushButton#outlineBtn[chev="true"] {{
    padding-right: 26px;
}}
QFrame#approvalDock {{
    background: {C['field']};
    border: 1px solid {C['line']};
    border-radius: 14px;
}}
QFrame#approvalDock QLabel {{
    background: transparent;
    border: none;
}}
QStackedWidget#pageStack {{
    background: {C['surface']};
}}
QWidget#settingsWorkspace, QWidget#settingsTopBar, QWidget#settingsScrollBody, QWidget#tasksWorkspace {{
    background: {C['surface']};
}}
QWidget#settingsTopBar {{
    border-bottom: 1px solid {C['line']};
}}
QFrame#modelLedgerSheet {{
    background: {C['field']};
    border: 1px solid {C['line']};
    border-radius: 12px;
}}
QFrame#runListPanel {{
    background: {C['field']};
    border: 1px solid {C['line']};
    border-radius: 12px;
}}
QFrame#modelLedgerRow {{
    background: transparent;
    border: none;
    border-bottom: 1px solid {C['line']};
    border-radius: 0px;
}}
QFrame#modelLedgerRow:hover {{
    background: {C['sink']};
}}

QMenu {{
    background: #FFFFFF;
    border: 1px solid {C['line2']};
    border-radius: 10px;
    padding: 6px;
    font-size: 13px;
}}
QMenu::item {{
    padding: 7px 12px 7px 10px;
    border-radius: 6px;
    color: {C['ink2']};
    min-width: 150px;
}}
QMenu::item:selected {{
    background: {C['accent_soft']};
    color: {C['accent_deep']};
}}
QMenu::item:checked {{
    font-weight: 600;
}}
QMenu::separator {{
    height: 1px;
    background: {C['line']};
    margin: 5px 8px;
}}

/* Chat content */
QScrollArea#chatScroll {{
    background: {C['surface']};
    border: none;
}}
QScrollBar:vertical {{
    background: transparent;
    width: 8px;
    margin: 4px 2px;
}}
QScrollBar::handle:vertical {{
    background: {C['line2']};
    border-radius: 4px;
    min-height: 32px;
}}
QScrollBar::handle:vertical:hover {{
    background: {C['muted']};
}}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
    height: 0px;
}}
QLabel#bodyProse {{
    font-size: 15px;
    color: {C['ink']};
    line-height: 1.65;
}}
QLabel#mutedText {{
    color: {C['muted']};
    font-size: 12px;
}}
QLabel#assistantName {{
    font-size: 13px;
    font-weight: 700;
    color: {C['ink']};
}}
QFrame#userBubble {{
    background: {C['accent_soft']};
    border: 1px solid {C['accent_line']};
    border-top-left-radius: 14px;
    border-top-right-radius: 14px;
    border-bottom-left-radius: 14px;
    border-bottom-right-radius: 5px;
}}
QLabel#userText {{
    font-size: 14px;
    color: {C['ink']};
}}
QPushButton#ghostAction {{
    color: {C['muted']};
    font-size: 12px;
    padding: 4px 7px;
    border-radius: 6px;
}}
QPushButton#ghostAction:hover {{
    color: {C['ink']};
    background: {C['sink']};
}}
QPushButton#ghostAction[active="true"] {{
    color: {C['accent_deep']};
    background: {C['accent_soft']};
}}

/* Trace & collapsible */
QLabel#traceGroupLabel {{
    font-size: 12px;
    font-weight: 600;
    color: {C['muted']};
}}
QFrame#toolRow {{
    background: transparent;
    border: none;
}}
QFrame#toolHeader {{
    background: transparent;
    border-radius: 7px;
}}
QFrame#toolHeader:hover {{
    background: {C['sink']};
}}
QLabel#toolTitle {{
    font-size: 13px;
    font-weight: 500;
    color: {C['ink']};
}}
QLabel#toolMeta {{
    font-size: 12px;
    color: {C['muted']};
}}
QFrame#toolHeader[rowState="failed"] QLabel#toolMeta {{
    color: {C['danger']};
}}
QFrame#toolDetail {{
    background: {C['sink']};
    border: 1px solid {C['line']};
    border-radius: 8px;
}}
QLabel#monoCmd {{
    font-family: "{MONO_FONT}", Consolas, monospace;
    font-size: 12px;
    color: {C['ink']};
    background: transparent;
}}
QLabel#monoOut {{
    font-family: "{MONO_FONT}", Consolas, monospace;
    font-size: 12px;
    color: {C['ink2']};
    background: transparent;
}}
QProgressBar#slimProgress {{
    background: {C['line']};
    border: none;
    border-radius: 2px;
    max-height: 3px;
    min-height: 3px;
}}
QProgressBar#slimProgress::chunk {{
    background: {C['accent']};
    border-radius: 2px;
}}

/* Fish school */
QFrame#fishPanel {{
    background: {C['field']};
    border: 1px solid {C['line']};
    border-radius: 12px;
}}
QFrame#fishHeader {{
    background: {C['sink']};
    border-bottom: 1px solid {C['line']};
    border-top-left-radius: 11px;
    border-top-right-radius: 11px;
}}
QFrame#fishHeader:hover {{
    background: {C['sink']};
}}
QLabel#fishTitle {{
    font-size: 14px;
    font-weight: 700;
}}
QFrame#fishRow {{
    background: transparent;
    border-bottom: 1px solid {C['line']};
}}
QFrame#fishRow[lastInList="true"] {{
    border-bottom: none;
}}
QFrame#fishRowHead {{
    background: transparent;
    border-radius: 6px;
}}
QFrame#fishRowHead:hover {{
    background: {C['sink']};
}}
QLabel#fishMemberName {{
    font-size: 13px;
    font-weight: 600;
}}
QLabel#fishModelTag {{
    font-family: "{MONO_FONT}", Consolas, monospace;
    font-size: 11px;
    color: {C['muted']};
}}
QScrollArea#fishMembersScroll {{
    background: transparent;
    border: none;
}}
QWidget#fishMembersViewport, QWidget#fishMembersHost {{
    background: transparent;
    border: none;
}}
QFrame#fishDetail {{
    background: {C['sink']};
    border-radius: 8px;
    margin-bottom: 4px;
}}
QPushButton#smallStop {{
    font-size: 12px;
    color: {C['muted']};
    padding: 3px 7px;
    border-radius: 5px;
}}
QPushButton#smallStop:hover {{
    color: {C['danger']};
    background: {C['danger_soft']};
}}
QPushButton#livePill {{
    background: {C['accent_soft']};
    color: {C['accent_deep']};
    border: 1px solid {C['accent_line']};
    border-radius: 11px;
    padding: 3px 9px;
    font-size: 12px;
    font-weight: 600;
}}

/* Delivery */
QFrame#deliveryPanel {{
    background: {C['field']};
    border: 1px solid {C['line']};
    border-radius: 12px;
}}
QFrame#deliveryHead {{
    background: {C['surface']};
    border-bottom: 1px solid {C['line']};
    border-top-left-radius: 12px;
    border-top-right-radius: 12px;
}}
QLabel#deliveryTitle {{
    font-size: 14px;
    font-weight: 700;
}}
QFrame#artifactRow {{
    background: #FFFFFF;
    border: none;
    border-bottom: 1px solid {C['line']};
}}
QFrame#artifactRow:last {{
    border-bottom: none;
}}
QPushButton#outlineBtn {{
    background: {C['field']};
    border: 1px solid {C['line2']};
    border-radius: 7px;
    padding: 4px 12px;
    min-height: 28px;
    font-size: 13px;
    color: {C['ink2']};
}}
QPushButton#outlineBtn:hover {{
    border-color: {C['accent']};
    color: {C['accent_deep']};
    background: {C['accent_soft']};
}}
QPushButton#outlineBtn:pressed {{
    background: {C['line']};
    color: {C['ink']};
}}

QPushButton#primarySmall {{
    background: {C['accent']};
    color: #FFFFFF;
    border: 1px solid {C['accent']};
    border-radius: 7px;
    padding: 5px 12px;
    font-size: 13px;
    font-weight: 500;
}}
QPushButton#primarySmall:pressed {{
    background: {C['accent_hover']};
    border-color: {C['accent_hover']};
}}

QPushButton#primarySmall:hover {{
    background: {C['accent_hover']};
}}
QPushButton#primarySmall:focus {{
    border-color: {C['accent_deep']};
    background: {C['accent_hover']};
}}

QPushButton#primarySmall:disabled {{
    background: {C['sink']};
    color: {C['muted_disabled']};
    border-color: {C['line']};
}}
QPushButton#outlineBtn:disabled {{
    background: {C['sink']};
    color: {C['muted_disabled']};
    border-color: {C['line']};
}}
QScrollArea#taskDetailScroll {{
    background: {C['surface']};
    border: none;
}}
QWidget#taskDetailHost {{
    background: {C['surface']};
}}

/* Empty state */
QLabel#emptyTitle {{
    font-size: 26px;
    font-weight: 700;
    color: {C['ink']};
}}
QLabel#emptySub {{
    font-size: 14px;
    color: {C['muted']};
}}
QFrame#starterRow {{
    background: transparent;
    border-bottom: 1px solid {C['line']};
}}
QFrame#starterRow:hover {{
    background: {C['sink']};
}}
QLabel#starterTitle {{
    font-size: 14px;
    font-weight: 600;
    color: {C['ink']};
}}
QLabel#starterSub {{
    font-size: 12px;
    color: {C['muted']};
}}
QLabel#kbd {{
    background: {C['sink']};
    border: 1px solid {C['line']};
    border-radius: 5px;
    padding: 1px 6px;
    font-family: "{MONO_FONT}", Consolas, monospace;
    font-size: 11px;
    color: {C['ink2']};
}}

/* Composer */
QWidget#composerAxis {{
    background: {C['surface']};
    border-bottom-right-radius: 13px;
}}
QWidget#k32TasksContent {{
    border-bottom-right-radius: 13px;
}}
QFrame#k32OuterShell[shellMaximized="true"] {{
    border-radius: 0px;
    border: none;
}}
QFrame#k32OuterShell[shellMaximized="true"] QFrame#sidebar,
QFrame#k32OuterShell[shellMaximized="true"] QFrame#headerBar,
QFrame#k32OuterShell[shellMaximized="true"] QWidget#composerAxis,
QFrame#k32OuterShell[shellMaximized="true"] QWidget#k32TasksContent,
QFrame#k32OuterShell[shellMaximized="true"] QStackedWidget#pageStack {{
    border-radius: 0px;
}}

QFrame#composer {{
    background: {C['field']};
    border: 1px solid {C['line2']};
    border-radius: 15px;
}}
QFrame#composer[focused="true"] {{
    border: 1px solid {C['accent']};
}}
QTextEdit#promptEdit {{
    background: transparent;
    border: none;
    padding: 0px;
    font-size: 14px;
    color: {C['ink']};
    selection-background-color: {C['accent_line']};
}}
QPushButton#composerTool {{
    background: transparent;
    border-radius: 7px;
    padding: 5px 8px;
    font-size: 12px;
    color: {C['muted']};
}}
QPushButton#composerTool:hover {{
    background: {C['sink']};
    color: {C['ink']};
}}
QPushButton#commandSlashBtn {{
    background: {C['sink']};
    border: 1px solid {C['line']};
    border-radius: 7px;
    padding: 4px 0px;
    font-family: "{MONO_FONT}", Consolas, monospace;
    font-size: 13px;
    font-weight: 700;
    color: {C['ink2']};
}}
QPushButton#commandSlashBtn:hover {{
    border-color: {C['accent_line']};
    color: {C['accent_deep']};
}}
QLabel#composerHint {{
    font-size: 12px;
    color: {C['muted']};
}}

QLabel#composerNotice {{
    font-size: 12px;
    color: {C['ink2']};
}}
QLabel#composerNotice[level="warn"] {{
    color: {C['warn_text']};
}}
QPushButton#contextTideBtn {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 0px;
}}
QPushButton#contextTideBtn:hover {{
    background: {C['sink']};
    border-color: {C['line']};
}}
QFrame#queueBanner {{
    background: {C['sink']};
    border-radius: 7px;
}}
QLabel#queueBannerText {{
    color: {C['ink2']};
    font-size: 12px;
}}
QFrame#sideSearchEntry {{
    background: #FFFFFF;
    border: 1px solid {C['line']};
    border-radius: 8px;
}}
QFrame#sideSearchEntry:hover {{
    border-color: {C['line2']};
    background: #F8FAFE;
}}
QFrame#attachChip {{
    background: {C['sink']};
    border: 1px solid {C['line']};
    border-radius: 7px;
}}
QPushButton#sendBtn {{
    background: {C['accent']};
    color: #FFFFFF;
    border: 1px solid {C['accent']};
    border-radius: 17px;
    padding: 0px;
}}
QPushButton#sendBtn:hover {{
    background: {C['accent_hover']};
    border-color: {C['accent_hover']};
}}
QPushButton#sendBtn:pressed {{
    background: {C['accent_deep']};
    border-color: {C['accent_deep']};
}}
QPushButton#sendBtn:focus {{
    border-color: {C['ink']};
}}
QPushButton#sendBtn:disabled {{
    background: {C['line']};
    border-color: {C['line']};
    color: {C['muted']};
}}
QPushButton#sendBtn[empty="true"] {{
    background: {C['line']};
}}
QPushButton#sendBtn[running="true"] {{
    background: {C['ink']};
}}
QPushButton#sendBtn[running="true"]:hover {{
    background: #334155;
}}
QFrame#commandPalette {{
    background: {C['field']};
    border: 1px solid {C['line']};
    border-radius: 12px;
}}
QFrame#cmdItem {{
    background: transparent;
    border: none;
    border-radius: 8px;
}}
QFrame#cmdItem:hover {{
    background: {C['sink']};
}}
QFrame#cmdItem[active="true"] {{
    background: {C['accent_soft']};
}}
QFrame#cmdItem QLabel {{
    background: transparent;
    border: none;
}}
QScrollArea#paletteScroll, QWidget#paletteListHost {{
    background: transparent;
    border: none;
}}

/* Overlays */
QFrame#sideDrawer {{
    background: #FFFFFF;
    border-left: 1px solid {C['line2']};
}}
QLabel#drawerTitle {{
    font-size: 15px;
    font-weight: 700;
}}
QFrame#toast {{
    background: #172033;
    border-radius: 8px;
}}
QLabel#toastLabel {{
    color: #FFFFFF;
    font-size: 13px;
}}

/* Whole-UI completion states & long side conversation */
QTextBrowser#sideQuestionReading {{
    background: transparent;
    border: none;
    color: {C['ink']};
    selection-background-color: {C['accent_line']};
}}
QPushButton#sideNewContentBtn {{
    background: {C['accent_soft']};
    color: {C['accent_deep']};
    border: 1px solid {C['accent_line']};
    border-radius: 7px;
    padding: 3px 8px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#sideNewContentBtn:hover {{
    background: {C['accent_soft']};
}}
QPushButton#sideReopenBtn {{
    background: {C['accent_soft']};
    color: {C['accent_deep']};
    border: 1px solid {C['accent_line']};
    border-radius: 8px;
    padding: 3px 10px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#sideReopenBtn:hover {{
    background: {C['accent_soft']};
    border-color: {C['accent']};
}}
QFrame#questionDock {{
    background: {C['field']};
    border: 1px solid {C['line']};
    border-radius: 14px;
}}
QFrame#questionDock QLabel, QWidget#questionOptionsRow {{
    background: transparent;
    border: none;
}}
QLabel#questionKicker {{
    color: {C['warn_text']};
    font-size: 12px;
    font-weight: 600;
}}
QLabel#questionPrompt {{
    color: {C['ink']};
    font-size: 14px;
    font-weight: 600;
}}
QLabel#questionReceipt {{
    color: {C['ink']};
    font-size: 13px;
    font-weight: 500;
}}
QPushButton#optionChoiceBtn {{
    background: {C['field']};
    border: 1px solid {C['line2']};
    border-radius: 7px;
    padding: 7px 10px;
    font-size: 13px;
    color: {C['ink']};
    text-align: left;
}}
QPushButton#optionChoiceBtn:hover {{
    border-color: {C['accent']};
    background: {C['sink']};
}}
QPushButton#optionChoiceBtn:pressed {{
    background: {C['line']};
}}
QPushButton#optionChoiceBtn:disabled {{
    color: {C['muted_disabled']};
    background: {C['sink']};
}}

QPushButton#optionChoiceBtn:checked {{
    background: {C['accent_soft']};
    border: 1px solid {C['accent']};
    color: {C['accent_deep']};
    font-weight: 600;
}}
QFrame#recoveryCard {{
    background: {C['field']};
    border: 1px solid {C['line']};
    border-radius: 14px;
}}
QFrame#recoveryCard QLabel {{
    background: transparent;
    border: none;
}}
QLabel#recoveryTitle {{
    font-size: 15px;
    font-weight: 700;
    color: {C['ink']};
}}
QLabel#recoveryStatus {{
    font-size: 12px;
    font-weight: 600;
    color: {C['warn_text']};
}}
QLabel#recoveryStatus[tone="running"] {{
    color: {C['accent_deep']};
}}
QLabel#recoveryStatus[tone="done"] {{
    color: {C['ok']};
}}
QLabel#recoveryStatus[tone="muted"] {{
    color: {C['muted']};
}}
QFrame#recoveryFacts {{
    background: {C['sink']};
    border: 1px solid {C['line']};
    border-radius: 9px;
}}
QFrame#recoveryFacts QLabel {{
    font-size: 12px;
    color: {C['ink2']};
}}
QLabel#recoveryStatus,
QFrame#recoveryCard QPushButton {{
    font-weight: 600;
}}
QWidget#markdownReply {{
    background: transparent;
}}
QTextBrowser#markdownTextView {{
    background: transparent;
    border: none;
    font-size: 15px;
    color: {C['ink']};
    selection-background-color: {C['accent_line']};
}}
QFrame#codeBlockCard {{
    background: {C['sink']};
    border: 1px solid {C['line']};
    border-radius: 10px;
}}
QWidget#codeBlockHead {{
    background: {C['sink']};
    border-bottom: 1px solid {C['line']};
    border-top-left-radius: 9px;
    border-top-right-radius: 9px;
}}
QWidget#codeBlockHead QLabel {{
    background: transparent;
    border: none;
}}
QLabel#codeBlockLang {{
    color: {C['muted']};
}}
QTextEdit#codeBlockEditor {{
    font-family: "Cascadia Mono", Consolas, monospace;
    font-size: 12px;
    background: transparent;
    border: none;
    color: {C['ink']};
    selection-background-color: {C['accent_line']};
}}
QPushButton#smallRetry {{
    background: #FFFFFF;
    border: 1px solid #F0C9CB;
    border-radius: 6px;
    padding: 2px 8px;
    font-size: 12px;
    font-weight: 600;
    color: {C['danger']};
}}
QPushButton#smallRetry:hover {{
    background: {C['danger_soft']};
    border-color: {C['danger']};
}}
QLabel#draftBadge, QLabel#libDraftBadge {{
    background: {C['warn_soft']};
    color: {C['warn_text']};
    border: 1px solid {C['warn_edge']};
    border-radius: 5px;
    padding: 0px 5px;
    font-size: 10px;
    font-weight: 600;
}}
QFrame#approvalRiskBanner {{
    background: {C['danger_soft']};
    border: 1px solid {C['danger_edge']};
    border-radius: 8px;
}}
QFrame#approvalRiskBanner QLabel {{
    background: transparent;
    border: none;
    color: {C['danger']};
    font-size: 12px;
    font-weight: 600;
}}
QFrame#turnFailureBanner {{
    background: {C['danger_soft']};
    border: 1px solid {C['danger_edge']};
    border-radius: 8px;
}}
QFrame#turnFailureBanner QLabel {{
    background: transparent;
    border: none;
}}
QFrame#turnFailureBanner QLabel#turnFailureReason {{
    color: {C['danger']};
    font-size: 13px;
    font-weight: 600;
}}
QFrame#turnFailureBanner QLabel#turnFailureDetail {{
    color: {C['muted']};
    font-size: 12px;
    font-weight: 400;
}}
QFrame#turnFailureBanner QPushButton#smallRetry:disabled {{
    background: {C['sink']};
    border-color: {C['danger_edge']};
    color: {C['muted_disabled']};
}}
QFrame#connAlertBanner {{
    background: {C['danger_soft']};
    border: 1px solid {C['danger_edge']};
    border-radius: 12px;
}}
QFrame#connAlertBanner[severity="warn"] {{
    background: {C['warn_soft']};
    border-color: {C['warn_edge']};
}}
QFrame#connAlertBanner QLabel {{
    background: transparent;
    border: none;
    color: {C['ink']};
    font-size: 13px;
}}
QFrame#connAlertBanner QLabel#connAlertTitle {{
    font-weight: 700;
    color: {C['danger']};
}}
QFrame#connAlertBanner[severity="warn"] QLabel#connAlertTitle {{
    color: {C['warn_text']};
}}
QLineEdit#keyMissingHighlight {{
    background: {C['warn_soft']};
    border: 1.5px solid {C['warn']};
    border-radius: 8px;
}}

/* Visible keyboard focus without geometry shifts (ID rules outrank generic QPushButton) */
QPushButton#ghostAction, QPushButton#iconBtn, QPushButton#composerTool {{
    border: 1px solid transparent;
}}
QPushButton#ghostAction:focus, QPushButton#iconBtn:focus, QPushButton#composerTool:focus {{
    border: 1px solid {C['accent']};
    color: {C['accent_deep']};
}}
QPushButton#outlineBtn:focus {{
    border: 1px solid {C['accent']};
    color: {C['accent_deep']};
}}
QPushButton#menuPill:focus, QPushButton#sceneBtn:focus {{
    border: 1px solid {C['accent']};
}}
QPushButton#optionChoiceBtn:focus, QPushButton#commandSlashBtn:focus {{
    border: 1px solid {C['accent']};
}}
QPushButton#smallRetry:focus, QPushButton#sideNewContentBtn:focus, QPushButton#sideReopenBtn:focus {{
    border: 1px solid {C['accent']};
}}
QPushButton#primarySmall:focus {{
    background: {C['accent_deep']};
    color: #FFFFFF;
}}
"""


def system_animations_enabled() -> bool:
    """系统是否允许界面动画（与生产 theme.system_animations_enabled 同一判据）。"""
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        return True
    effects = (Qt.UIEffect.UI_AnimateCombo, Qt.UIEffect.UI_AnimateMenu, Qt.UIEffect.UI_AnimateTooltip)
    try:
        return any(bool(app.isEffectEnabled(effect)) for effect in effects)
    except Exception:
        return True


def font(size: int, weight: int = 400, mono: bool = False) -> QFont:
    f = QFont(MONO_FONT if mono else UI_FONT)
    f.setPixelSize(size)
    f.setWeight(QFont.Weight(weight))
    return f


_ICON_PATHS = {
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "message": '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
    "history": '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5M12 7v5l3 2"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
    "folder": '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    "shield": '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>',
    "chevron-down": '<path d="m6 9 6 6 6-6"/>',
    "chevron-right": '<path d="m9 18 6-6-6-6"/>',
    "panel-left": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/>',
    "paperclip": '<path d="m20.5 11.5-8.2 8.2a5 5 0 0 1-7.1-7.1l8.5-8.5a3.3 3.3 0 0 1 4.7 4.7l-8.5 8.5a1.7 1.7 0 0 1-2.4-2.4l7.8-7.8"/>',
    "arrow-up": '<path d="M12 19V5m-6 6 6-6 6 6"/>',
    "stop": '<rect x="7" y="7" width="10" height="10" rx="1.5" fill="currentColor" stroke="none"/>',
    "terminal": '<path d="m4 17 6-5-6-5m8 10h8"/>',
    "file": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/>',
    "file-text": '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6M8 13h8M8 17h6"/>',
    "git-branch": '<circle cx="6" cy="6" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><path d="M6 8.5v7M18 8.5c0 5-12 2.5-12 7"/>',
    "command": '<path d="M18 3a3 3 0 0 0-3 3v12a3 3 0 1 0 3-3H6a3 3 0 1 0 3 3V6a3 3 0 1 0-3 3h12a3 3 0 1 0-3-3"/>',
    "at-sign": '<circle cx="12" cy="12" r="4"/><path d="M16 8v5a3 3 0 0 0 6 0v-1a10 10 0 1 0-4 8"/>',
    "copy": '<rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
    "rotate": '<path d="M3 12a9 9 0 1 0 3-6.7L3 8"/><path d="M3 3v5h5"/>',
    "fork": '<circle cx="12" cy="18" r="2"/><circle cx="6" cy="6" r="2"/><circle cx="18" cy="6" r="2"/><path d="M6 8v2a4 4 0 0 0 4 4h4a4 4 0 0 0 4-4V8M12 14v2"/>',
    "nodes": '<rect x="3" y="3" width="6" height="6" rx="1.5"/><rect x="15" y="3" width="6" height="6" rx="1.5"/><rect x="9" y="15" width="6" height="6" rx="1.5"/><path d="M6 9v3h12V9M12 12v3"/>',
    "external": '<path d="M15 3h6v6M10 14 21 3M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>',
    "arrow-right": '<path d="M5 12h14m-6-6 6 6-6 6"/>',
    "arrow-left": '<path d="M19 12H5m6 6-6-6 6-6"/>',
    "x": '<path d="m6 6 12 12M18 6 6 18"/>',
    "minus": '<path d="M5 12h14"/>',
    "square": '<rect x="6" y="6" width="12" height="12" rx="1"/>',
    "restore": '<rect x="8" y="8" width="11" height="11" rx="1"/><path d="M5 16V5a1 1 0 0 1 1-1h11"/>',
    "check": '<path d="m5 12 4.5 4.5L19 7"/>',
    "clock": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "download": '<path d="M12 3v12m-5-5 5 5 5-5M5 21h14"/>',
    "play": '<path d="m8 5 11 7-11 7z"/>',
}


@lru_cache(maxsize=256)
def icon(name: str, color: str = C["ink2"], size: int = 16) -> QIcon:
    body = _ICON_PATHS.get(name, _ICON_PATHS["file"])
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{size}" height="{size}" '
        f'viewBox="0 0 24 24" fill="none" stroke="{color}" stroke-width="1.8" '
        f'stroke-linecap="round" stroke-linejoin="round">{body}</svg>'
    ).replace("currentColor", color)
    renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
    pix = QPixmap(size * 2, size * 2)
    pix.fill(Qt.GlobalColor.transparent)
    pix.setDevicePixelRatio(2.0)
    p = QPainter(pix)
    renderer.render(p, QRectF(0, 0, size, size))
    p.end()
    return QIcon(pix)


class MenuChevronButton(QPushButton):
    def __init__(self, text: str = "", icon_name: str | None = None, icon_color: str = C["muted"], parent=None):
        super().__init__(text, parent)
        self.setProperty("chev", "true")
        self._chev_color = icon_color
        if icon_name:
            from PySide6.QtCore import QSize

            self.setIcon(icon(icon_name, icon_color, 14))
            self.setIconSize(QSize(14, 14))

    def paintEvent(self, event):
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor(self.property("warn") and C["warn"] or C["muted"]), 1.7)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        cx, cy = self.width() - 13.0, self.height() / 2.0
        path = QPainterPath(QPointF(cx - 3.2, cy - 1.8))
        path.lineTo(QPointF(cx, cy + 1.4))
        path.lineTo(QPointF(cx + 3.2, cy - 1.8))
        p.drawPath(path)
        p.end()


class StatusGlyph(QWidget):
    def __init__(self, state: str = "done", size: int = 16, parent=None):
        super().__init__(parent)
        self._state = state
        self._angle = 0
        self.setFixedSize(size, size)

    def state(self) -> str:
        return self._state

    def set_state(self, state: str):
        if state != self._state:
            self._state = state
            self.update()

    def advance(self):
        self._angle = (self._angle + 28) % 360
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = self.width()
        r = QRectF(1.5, 1.5, s - 3, s - 3)
        st = self._state
        if st in ("done", "ok"):
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(C["ok"]))
            p.drawEllipse(r)
            pen = QPen(QColor("#FFFFFF"), 1.6)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            path = QPainterPath(QPointF(s * 0.31, s * 0.52))
            path.lineTo(QPointF(s * 0.45, s * 0.67))
            path.lineTo(QPointF(s * 0.70, s * 0.35))
            p.drawPath(path)
        elif st == "running":
            p.setPen(QPen(QColor(C["accent_line"]), 2.0))
            p.drawEllipse(r)
            pen = QPen(QColor(C["accent"]), 2.0)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(pen)
            p.drawArc(r.toRect(), self._angle * 16, 250 * 16)
        elif st == "failed":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(C["danger"]))
            p.drawEllipse(r)
            pen = QPen(QColor("#FFFFFF"), 1.6)
            p.setPen(pen)
            p.drawLine(QPointF(s * 0.35, s * 0.35), QPointF(s * 0.65, s * 0.65))
            p.drawLine(QPointF(s * 0.65, s * 0.35), QPointF(s * 0.35, s * 0.65))
        elif st == "stopped":
            p.setPen(QPen(QColor(C["warn"]), 1.5))
            p.setBrush(QColor(C["warn_soft"]))
            p.drawEllipse(r)
            p.fillRect(QRectF(s * 0.36, s * 0.36, s * 0.28, s * 0.28), QColor(C["warn"]))
        else:
            p.setPen(QPen(QColor("#94A3B8"), 1.5))
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.drawEllipse(r)
        p.end()


class ChevronLabel(QWidget):
    def __init__(self, expanded: bool = False, size: int = 14, parent=None):
        super().__init__(parent)
        self._expanded = expanded
        self.setFixedSize(size, size)

    def set_expanded(self, value: bool):
        self._expanded = value
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(QPen(QColor(C["muted"]), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
        s = self.width()
        cx, cy = s / 2, s / 2
        if self._expanded:
            pts = [(cx - 3.5, cy - 2), (cx, cy + 2), (cx + 3.5, cy - 2)]
        else:
            pts = [(cx - 2, cy - 3.5), (cx + 2, cy), (cx - 2, cy + 3.5)]
        path = QPainterPath(QPointF(*pts[0]))
        for pt in pts[1:]:
            path.lineTo(QPointF(*pt))
        p.drawPath(path)
        p.end()


class SpineMarker(QWidget):
    """Left rail node that connects into one continuous execution line.
QFrame#approvalPreview {{
    background: {C['sink']};
    border: 1px solid {C['line']};
    border-radius: 8px;
}}
QFrame#approvalPreview QLabel {{
    background: transparent;
    border: none;
}}
"""

    def __init__(self, state: str = "done", line_above: bool = True, line_below: bool = True, parent=None):
        super().__init__(parent)
        self.state = state
        self.line_above = line_above
        self.line_below = line_below
        self.angle = 0
        self.pulse = 0.25
        self.animate_pulse = True
        self.setFixedWidth(26)

    def set_state(self, state: str):
        self.state = state
        self.update()

    def advance(self):
        self.angle = (self.angle + 28) % 360
        self.pulse = (self.pulse + 0.045) % 1.0
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx = self.width() / 2.0
        node_y = 18.0
        line_col = QColor(C["line2"])
        p.setPen(QPen(line_col, 1.5))
        if self.line_above:
            p.drawLine(QPointF(cx, 0), QPointF(cx, node_y - 8))
        if self.line_below:
            p.drawLine(QPointF(cx, node_y + 8), QPointF(cx, self.height()))
        if self.state == "running" and self.animate_pulse and self.height() > 54:
            seg_top = node_y + 12.0
            seg_len = max(8.0, self.height() - seg_top - 6.0)
            center = seg_top + self.pulse * seg_len
            y0, y1 = max(seg_top, center - 14), min(seg_top + seg_len, center + 14)
            if y1 > y0:
                grad = QLinearGradient(0, y0, 0, y1)
                col = QColor(C["accent"])
                col.setAlpha(0)
                grad.setColorAt(0.0, col)
                col.setAlpha(185)
                grad.setColorAt(0.5, col)
                col.setAlpha(0)
                grad.setColorAt(1.0, col)
                p.setPen(QPen(QBrush(grad), 2.4))
                p.drawLine(QPointF(cx, y0), QPointF(cx, y1))
        r = 5.0 if self.state != "running" else 6.0
        rect = QRectF(cx - r, node_y - r, 2 * r, 2 * r)
        if self.state == "done":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(C["ok"]))
            p.drawEllipse(rect)
            p.setPen(QPen(QColor("#FFFFFF"), 1.3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            p.drawLine(QPointF(cx - 2.2, node_y), QPointF(cx - 0.4, node_y + 2.0))
            p.drawLine(QPointF(cx - 0.4, node_y + 2.0), QPointF(cx + 2.4, node_y - 1.8))
        elif self.state == "running":
            import math

            glow = QColor(C["accent"])
            glow.setAlpha(26)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(glow)
            p.drawEllipse(QPointF(cx, node_y), 10.5, 10.5)
            p.setBrush(QColor(C["accent_soft"]))
            p.setPen(QPen(QColor(C["accent_line"]), 1.5))
            p.drawEllipse(rect.adjusted(-1.2, -1.2, 1.2, 1.2))
            for dx, br, off in ((-3.0, 1.9, 0.0), (2.6, 2.3, 0.36), (0.1, 1.7, 0.68)):
                ph = (self.angle / 360.0 + off) % 1.0
                bx = cx + dx + math.sin(ph * 6.28) * 0.7
                by = node_y + 4.4 - ph * 8.8
                col = QColor(C["accent"])
                col.setAlpha(int(240 * (1.0 - ph * 0.4)))
                p.setBrush(col)
                p.drawEllipse(QPointF(bx, by), br, br)
        elif self.state == "failed":
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(C["danger"]))
            p.drawEllipse(rect)
        else:
            p.setPen(QPen(QColor("#94A3B8"), 1.4))
            p.setBrush(QColor("#FFFFFF"))
            p.drawEllipse(rect)
        p.end()


class SwimTrack(QWidget):
    clicked = Signal()

    def __init__(self, state: str = "running", progress: float = 0.0, parent=None):
        super().__init__(parent)
        self._state = state
        self._frac = progress / 100.0
        self._phase = 0.0
        self.animate = True
        self.setFixedSize(64, 28)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("点击查看成员当前工作与执行记录")

    def set_state(self, state: str, progress_float: float):
        self._state = state
        self._frac = max(0.0, min(1.0, progress_float / 100.0))
        self.update()

    def advance_phase(self):
        return

    def mouseReleaseEvent(self, event):
        self.clicked.emit()
        super().mouseReleaseEvent(event)

    def paintEvent(self, event):
        from .identity import whale_pixmap

        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        w = self.width()
        y_track = 11.0
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(C["line"]))
        p.drawRoundedRect(QRectF(0, y_track, w - 2, 6), 3, 3)
        pos = 4.0 + (w - 30.0) * self._frac

        if self._state == "done":
            p.setBrush(QColor("#C8E3D5"))
            p.drawRoundedRect(QRectF(0, y_track, w - 2, 6), 3, 3)
            col = C["ok"]
        elif self._state == "running":
            p.setBrush(QColor(C["accent_line"]))
            p.drawRoundedRect(QRectF(0, y_track, max(6.0, pos + 6), 6), 3, 3)
            col = C["accent"]
        elif self._state == "stopped":
            col = "#B07A28"
        elif self._state == "failed":
            col = C["danger"]
        else:
            col = "#7E8BA3"


        pm = whale_pixmap(22, col)
        draw_x = int(round(min(pos, w - 27.0) - 10)) if self._state == "done" else int(round(pos - 10))
        p.drawPixmap(draw_x, 3, pm)
        p.end()


class RunningPulseDot(QWidget):
    def __init__(self, active: bool = True, parent=None):
        super().__init__(parent)
        self.setFixedSize(14, 14)
        self.active = active
        self.phase = 0.0

    def advance(self):
        return

    def set_active(self, value: bool):
        self.active = value
        self.setVisible(value)
        self.update()

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx = cy = self.width() / 2.0
        halo_r = 5.2
        halo = QColor(C["accent"])
        halo.setAlpha(30 if self.active else 0)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(halo)
        p.drawEllipse(QPointF(cx, cy), halo_r, halo_r)
        p.setBrush(QColor(C["accent"]))
        p.drawEllipse(QPointF(cx, cy), 3.2, 3.2)
        p.end()


class DeliverySeal(QWidget):
    def __init__(self, size: int = 28, parent=None):
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._s = size

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = self._s
        c = QPointF(s / 2, s / 2)
        outer = QColor(C["ok"])
        outer.setAlpha(28)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(outer)
        p.drawEllipse(c, s * 0.48, s * 0.48)
        p.setBrush(QColor(C["ok"]))
        p.drawEllipse(c, s * 0.35, s * 0.35)
        pen = QPen(QColor("#FFFFFF"), max(1.4, s * 0.06))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        path = QPainterPath(QPointF(s * 0.36, s * 0.51))
        path.lineTo(QPointF(s * 0.46, s * 0.62))
        path.lineTo(QPointF(s * 0.65, s * 0.39))
        p.drawPath(path)
        p.end()




class StateFlash(QWidget):
    def __init__(self, target: QWidget, color: str = C["accent"], duration_ms: int = 440):
        super().__init__(target)
        self._color = QColor(color)
        self._duration = duration_ms
        self._clock = QElapsedTimer()
        self._clock.start()
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setGeometry(target.rect())
        self.raise_()
        self.show()
        self._timer = QTimer(self)
        self._timer.setInterval(24)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

    def _tick(self):
        if self._clock.elapsed() >= self._duration:
            self._timer.stop()
            self.hide()
            self.deleteLater()
            return
        self.update()

    def paintEvent(self, event):
        t = min(1.0, self._clock.elapsed() / self._duration)
        ease = (1.0 - t) ** 2
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        fill = QColor(self._color)
        fill.setAlpha(int(30 * ease))
        edge = QColor(self._color)
        edge.setAlpha(int(95 * ease))
        p.setBrush(fill)
        p.setPen(QPen(edge, 1.2))
        p.drawRoundedRect(self.rect().adjusted(1, 1, -2, -2), 10, 10)
        p.end()



