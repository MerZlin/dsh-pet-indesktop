import QtQuick
import QtWebView

WebView {
    signal pageState(string state, string detail)
    onLoadingChanged: function (request) {
        if (request.status === WebView.LoadSucceededStatus)
            pageState("Succeeded", "")
        else if (request.status === WebView.LoadStartedStatus)
            pageState("Started", "")
        else if (request.status === WebView.LoadFailedStatus)
            pageState("Failed", request.errorString || "")
        else
            pageState("Stopped", "")
    }
}
