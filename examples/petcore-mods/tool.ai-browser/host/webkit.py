"""Expose the Qt 6.9 QML WebView as an embeddable native window on macOS."""
from pathlib import Path

from PySide6.QtCore import Q_ARG, QMetaObject, QUrl
from PySide6.QtQuick import QQuickView


class WebKitView(QQuickView):
    def __init__(self, on_state):
        super().__init__()
        self.setResizeMode(QQuickView.ResizeMode.SizeRootObjectToView)
        self.setSource(QUrl.fromLocalFile(str(Path(__file__).with_name("WebKit.qml"))))
        self._page = self.rootObject()
        if self._page is None:
            raise RuntimeError("; ".join(error.toString() for error in self.errors()))
        self._page.pageState.connect(on_state)

    def url(self):
        return self._page.property("url")

    def setUrl(self, url):
        self._page.setProperty("url", url)

    def isLoading(self):
        return self._page.property("loading")

    def canGoBack(self):
        return self._page.property("canGoBack")

    def canGoForward(self):
        return self._page.property("canGoForward")

    def goBack(self):
        QMetaObject.invokeMethod(self._page, "goBack")

    def goForward(self):
        QMetaObject.invokeMethod(self._page, "goForward")

    def stop(self):
        QMetaObject.invokeMethod(self._page, "stop")

    def reload(self):
        QMetaObject.invokeMethod(self._page, "reload")

    def runJavaScript(self, script):
        QMetaObject.invokeMethod(self._page, "runJavaScript", Q_ARG(str, script))
