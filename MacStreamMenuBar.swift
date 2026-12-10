import AppKit
import Foundation
import Darwin

final class MacStreamMenuBar: NSObject, NSApplicationDelegate {
    private let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let projectDirectory = Bundle.main.bundleURL.deletingLastPathComponent()
    private let serverPort = 38471
    private var serverProcess: Process?
    private var readinessTimer: Timer?
    private var menuBarIcon: NSImage?
    private var serverReady = false
    private var openingBrowser = false

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        buildMenu()
        startServer()
    }

    func applicationWillTerminate(_ notification: Notification) {
        readinessTimer?.invalidate()
        stopServer()
    }

    private func buildMenu() {
        let menu = NSMenu()
        menu.addItem(NSMenuItem(title: "Open MacStream", action: #selector(openMacStream), keyEquivalent: "o"))
        menu.addItem(NSMenuItem(title: "Refresh Playlist", action: #selector(refreshPlaylist), keyEquivalent: "r"))
        menu.addItem(NSMenuItem(title: "View Logs", action: #selector(viewLogs), keyEquivalent: "l"))
        menu.addItem(NSMenuItem(title: "Starting MacStream…", action: nil, keyEquivalent: ""))
        menu.items[3].isEnabled = false
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "Quit MacStream", action: #selector(quitMacStream), keyEquivalent: "q"))
        for item in menu.items where item.action != nil {
            item.target = self
        }
        statusItem.menu = menu
        if let iconURL = Bundle.main.resourceURL?.appendingPathComponent("logo.png"),
           let image = NSImage(contentsOf: iconURL) {
            image.size = NSSize(width: 18, height: 18)
            menuBarIcon = image
        }
        statusItem.button?.image = menuBarIcon
        statusItem.button?.imagePosition = .imageOnly
        statusItem.button?.title = menuBarIcon == nil ? "MacStream" : ""
        statusItem.button?.toolTip = "MacStream"
    }

    private func startServer() {
        guard let uv = findUv() else {
            showError("uv was not found. Install uv, then launch MacStream again.")
            NSApp.terminate(nil)
            return
        }
        let process = Process()
        process.executableURL = uv
        process.arguments = ["run", "--quiet", "--script", projectDirectory.appendingPathComponent("macstream.py").path, "--port", String(serverPort), "--no-browser"]
        process.currentDirectoryURL = projectDirectory
        var environment = ProcessInfo.processInfo.environment
        environment["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:" + (environment["PATH"] ?? "")
        process.environment = environment
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = FileHandle.nullDevice
        process.standardError = FileHandle.nullDevice
        process.terminationHandler = { [weak self] child in
            DispatchQueue.main.async {
                guard let self else { return }
                self.readinessTimer?.invalidate()
                self.serverReady = false
                self.updateMenuStatus(child.terminationStatus == 0 ? "MacStream stopped" : "MacStream exited unexpectedly")
                if child.terminationStatus != 0 {
                    self.showError("The MacStream server exited. Check the project logs for details.")
                }
            }
        }
        do {
            try process.run()
            serverProcess = process
            updateMenuStatus("Starting MacStream…")
            readinessTimer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] timer in
                self?.checkServer(timer: timer)
            }
        } catch {
            showError("Could not start the MacStream server: \(error.localizedDescription)")
            NSApp.terminate(nil)
        }
    }

    private func findUv() -> URL? {
        let candidates = ["/opt/homebrew/bin/uv", "/usr/local/bin/uv", "/usr/bin/uv"]
        return candidates.map { URL(fileURLWithPath: $0) }.first { FileManager.default.isExecutableFile(atPath: $0.path) }
    }

    private func checkServer(timer: Timer) {
        guard let process = serverProcess, process.isRunning else {
            timer.invalidate()
            return
        }
        var request = URLRequest(url: URL(string: "http://127.0.0.1:\(serverPort)/api/state")!)
        request.timeoutInterval = 1
        URLSession.shared.dataTask(with: request) { [weak self] _, response, _ in
            guard let self, (response as? HTTPURLResponse)?.statusCode == 200 else { return }
            DispatchQueue.main.async {
                guard !self.serverReady else { return }
                self.serverReady = true
                self.readinessTimer?.invalidate()
                self.updateMenuStatus("MacStream is running")
                if !self.openingBrowser {
                    self.openingBrowser = true
                    NSWorkspace.shared.open(URL(string: "http://127.0.0.1:\(self.serverPort)/")!)
                }
            }
        }.resume()
    }

    private func updateMenuStatus(_ title: String) {
        statusItem.menu?.items.first(where: { $0.action == nil && $0.title != "" })?.title = title
        statusItem.button?.title = menuBarIcon == nil ? (serverReady ? "MacStream" : "MacStream…") : ""
        statusItem.button?.toolTip = title
        statusItem.menu?.items.first(where: { $0.action == #selector(openMacStream) })?.isEnabled = serverReady
        statusItem.menu?.items.first(where: { $0.action == #selector(refreshPlaylist) })?.isEnabled = serverReady
    }

    @objc private func openMacStream() {
        NSWorkspace.shared.open(URL(string: "http://127.0.0.1:\(serverPort)/")!)
    }

    @objc private func viewLogs() {
        let logURL = projectDirectory.appendingPathComponent("logs/macstream.log")
        guard FileManager.default.fileExists(atPath: logURL.path) else {
            showError("No log file exists yet.")
            return
        }
        NSWorkspace.shared.open(logURL)
    }

    @objc private func refreshPlaylist() {
        var request = URLRequest(url: URL(string: "http://127.0.0.1:\(serverPort)/api/refresh")!)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = Data("{}".utf8)
        URLSession.shared.dataTask(with: request) { [weak self] _, response, error in
            DispatchQueue.main.async {
                guard let self else { return }
                let status = (response as? HTTPURLResponse)?.statusCode
                if error != nil || status != 200 {
                    self.showError("Playlist refresh failed. Open MacStream to see the server status.")
                } else {
                    self.updateMenuStatus("Playlist refreshed")
                    DispatchQueue.main.asyncAfter(deadline: .now() + 3) {
                        if self.serverReady { self.updateMenuStatus("MacStream is running") }
                    }
                }
            }
        }.resume()
    }

    @objc private func quitMacStream() {
        stopServer()
        NSApp.terminate(nil)
    }

    private func stopServer() {
        guard let process = serverProcess, process.isRunning else { return }
        kill(process.processIdentifier, SIGINT)
        DispatchQueue.global().asyncAfter(deadline: .now() + 3) {
            if process.isRunning { process.terminate() }
        }
    }

    private func showError(_ message: String) {
        let alert = NSAlert()
        alert.messageText = "MacStream"
        alert.informativeText = message
        alert.alertStyle = .warning
        alert.runModal()
    }
}

let application = NSApplication.shared
let delegate = MacStreamMenuBar()
application.delegate = delegate
application.run()
