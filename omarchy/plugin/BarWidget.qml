import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

BarWidget {
    id: root
    moduleName: "community.bitwarden-window"
    implicitWidth: button.implicitWidth
    implicitHeight: button.implicitHeight

    property double deadlineMs: 0
    property double nowMs: Date.now()
    property double lastProbeMs: 0
    property Item clickedWidget: null
    property bool popupOpen: false
    readonly property string client: Quickshell.env("HOME") + "/.local/bin/bw-window"
    readonly property bool busy: status.running || unlock.running || extension.running
    readonly property int minutes: Math.ceil(Math.max(0, deadlineMs - nowMs) / 60000)
    readonly property int hours: Math.floor(minutes / 60)
    readonly property string hourText: Commons.I18n.formatNumber(hours)
    readonly property string minuteText: Commons.I18n.formatNumber(minutes % 60)
    readonly property string countdown: !hours ? minuteText + " min"
        : hourText + " h" + (minutes % 60 ? " " + minuteText + " min" : "")
    readonly property string verticalCountdown: !hours ? minuteText + "m"
        : hourText + "h" + (minutes % 60 ? "\n" + minuteText + "m" : "")

    Commons.Translations { id: strings; directory: Qt.resolvedUrl("i18n") }

    function close() { popupOpen = false }

    // Omarchy creates one widget per screen. Share the CLI probe and the
    // password dialog, while keeping each popup anchored to the clicked bar.
    function widgets() {
        const items = bar ? bar.moduleWidgets(moduleName) : []
        return items.length ? items : [root]
    }

    function poll() {
        const primary = widgets()[0]
        if (primary !== root) {
            nowMs = Date.now()
            deadlineMs = primary.deadlineMs
            return
        }
        probe(null, false)
    }

    function probe(clicked, force) {
        if (unlock.running || extension.running) return
        if (clicked) clickedWidget = clicked
        const elapsed = Date.now() - lastProbeMs
        if (status.running || (!force && elapsed >= 0 && elapsed < 30000)) return
        lastProbeMs = Date.now()
        status.running = true
    }

    function acceptStatus(code, normalExit) {
        const statusLine = output.text.split(/\r?\n/, 1)[0].trim()
        const match = normalExit && code === 0 && /^Bitwarden window open; (\d{1,6}) seconds remaining\.$/.exec(statusLine)
        const now = Date.now()
        const deadline = match && Number(match[1]) <= 302400 ? now + Math.max(1, Number(match[1])) * 1000 : 0
        for (const widget of widgets()) {
            widget.nowMs = now
            widget.deadlineMs = deadline
            if (!deadline) widget.close()
        }
        const clicked = clickedWidget
        clickedWidget = null
        if (!clicked) return
        if (deadline) clicked.popupOpen = !clicked.popupOpen
        else unlock.running = true
    }

    function extendWindow(extraHours) {
        if (busy || !minutes) return
        // Release the popup's focus grab before the broker asks for confirmation.
        for (const widget of widgets()) widget.close()
        extension.command = [client, "extend", String(extraHours * 60)]
        extension.running = true
    }

    Timer {
        interval: 45000
        running: true
        repeat: true
        onTriggered: root.poll()
    }
    Component.onCompleted: Qt.callLater(root.poll)

    Timer {
        interval: 1000
        running: root.deadlineMs > 0
        repeat: true
        onTriggered: {
            const now = Date.now()
            const sinceTick = now - root.nowMs
            root.nowMs = now
            if (sinceTick < 0 || sinceTick > 5000) {
                // Reconcile a clock adjustment or resume with the broker's boot clock.
                root.deadlineMs = 0
                root.widgets()[0].probe(null, true)
            } else if (now >= root.deadlineMs) {
                root.deadlineMs = 0
            }
            if (!root.deadlineMs) root.close()
        }
    }

    Process {
        id: status
        command: [root.client, "status"]
        stdout: StdioCollector { id: output; waitForEnd: true }
        stderr: StdioCollector {}
        onExited: (code, exitStatus) => root.acceptStatus(code, exitStatus === 0)
    }

    Process {
        id: extension
        stdout: StdioCollector {}
        stderr: StdioCollector {}
        onExited: (code, exitStatus) => {
            if (exitStatus !== 0 || (code !== 0 && code !== 5))
                Quickshell.execDetached(["omarchy-notification-send", "Bitwarden Window", strings.t("extendFailed")])
            Qt.callLater(() => root.widgets()[0].probe(null, true))
        }
    }

    Process {
        id: unlock
        command: [decodeURIComponent(Qt.resolvedUrl("bin/unlock").toString().replace(/^file:\/\//, ""))]
        onExited: Qt.callLater(() => root.widgets()[0].probe(null, true))
    }

    WidgetButton {
        id: button
        anchors.fill: parent
        bar: root.bar
        text: root.vertical
            ? (root.minutes ? "BW\n" + root.verticalCountdown : "BW")
            : (root.minutes ? " BW " + root.countdown : " BW")
        tooltipText: root.minutes ? strings.t("remaining").arg(root.countdown) : strings.t("unlock")
        onPressed: mouseButton => {
            if (mouseButton === Qt.LeftButton)
                root.widgets()[0].probe(root, true)
        }
    }

    PopupCard {
        id: popup
        anchorItem: button
        bar: root.bar
        owner: root
        open: root.popupOpen && root.minutes > 0
        contentWidth: popup.fittedContentWidth(Style.space(310))
        contentHeight: popup.fittedContentHeight(column.implicitHeight)

        Column {
            id: column
            width: parent.width
            spacing: Style.space(6)

            Text {
                width: parent.width
                wrapMode: Text.WordWrap
                textFormat: Text.PlainText
                text: strings.t("extend")
                color: Commons.Color.popups.text
                font.family: Style.font.family
                font.pixelSize: Style.font.subtitle
                font.bold: true
            }
            Text {
                width: parent.width
                wrapMode: Text.WordWrap
                textFormat: Text.PlainText
                text: strings.t("remaining").arg(root.countdown)
                color: Commons.Color.popups.text
                font.family: Style.font.family
                font.pixelSize: Style.font.body
            }
            Row {
                id: choices
                width: parent.width
                spacing: Style.space(6)
                enabled: !root.widgets()[0].busy

                Repeater {
                    model: [12, 24, 72]
                    delegate: Button {
                        required property int modelData
                        width: (choices.width - 2 * choices.spacing) / 3
                        bordered: true
                        foreground: Commons.Color.popups.text
                        text: strings.t("addHours").arg(Commons.I18n.formatNumber(modelData))
                        onClicked: root.widgets()[0].extendWindow(modelData)
                    }
                }
            }
        }
    }
}
