import AppKit
import Darwin
import Foundation
import IOKit.hid

let programName = "wn-keymap"
let usageExitCode: Int32 = 64
let utmBundleIdentifier = "com.utmapp.UTM"
let userKeyMappingKey = "UserKeyMapping" as CFString
let mappingSourceKey = "HIDKeyboardModifierMappingSrc"
let mappingDestinationKey = "HIDKeyboardModifierMappingDst"

struct Mapping {
	let source: UInt64
	let destination: UInt64
}

func writeStderr(_ message: String) {
	FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
}

func usageError(_ message: String) -> Never {
	writeStderr("\(programName): \(message)")
	writeStderr("usage: \(programName) --map SRC:DST [--map SRC:DST ...]")
	exit(usageExitCode)
}

func parseUsage(_ text: String) -> UInt64? {
	let lowered = text.lowercased()
	guard lowered.hasPrefix("0x") else { return nil }
	return UInt64(lowered.dropFirst(2), radix: 16)
}

func parseMappings(_ arguments: [String]) -> [Mapping] {
	var mappings: [Mapping] = []
	var index = 0
	while index < arguments.count {
		guard arguments[index] == "--map" else { usageError("unknown argument \(arguments[index])") }
		guard index + 1 < arguments.count else { usageError("--map needs SRC:DST") }
		let parts = arguments[index + 1].split(separator: ":", omittingEmptySubsequences: false)
		guard parts.count == 2, let source = parseUsage(String(parts[0])), let destination = parseUsage(String(parts[1])) else {
			usageError("bad mapping \(arguments[index + 1]), expected hex SRC:DST such as 0x700000039:0x700000062")
		}
		mappings.append(Mapping(source: source, destination: destination))
		index += 2
	}
	if mappings.isEmpty {
		usageError("no mappings given")
	}
	return mappings
}

final class KeyMapper {
	private let client = IOHIDEventSystemClientCreateSimpleClient(kCFAllocatorDefault)
	private let mappings: [Mapping]
	private(set) var active = false

	init(mappings: [Mapping]) {
		self.mappings = mappings
	}

	func activate() {
		guard !active else { return }
		active = true
		var entries = readEntries()
		for mapping in mappings where !entries.contains(where: { usage($0, mappingSourceKey) == mapping.source }) {
			entries.append([
				mappingSourceKey: NSNumber(value: mapping.source),
				mappingDestinationKey: NSNumber(value: mapping.destination)
			])
		}
		write(entries)
		print("\(programName): map on")
	}

	func deactivate() {
		removeOwnEntries()
		guard active else { return }
		active = false
		print("\(programName): map off")
	}

	func removeOwnEntries() {
		let entries = readEntries()
		let kept = entries.filter { !isOwnEntry($0) }
		if kept.count != entries.count {
			write(kept)
		}
	}

	private func readEntries() -> [[String: Any]] {
		return IOHIDEventSystemClientCopyProperty(client, userKeyMappingKey) as? [[String: Any]] ?? []
	}

	private func write(_ entries: [[String: Any]]) {
		if !IOHIDEventSystemClientSetProperty(client, userKeyMappingKey, entries as CFArray) {
			writeStderr("\(programName): cannot write UserKeyMapping")
		}
	}

	private func usage(_ entry: [String: Any], _ key: String) -> UInt64? {
		return (entry[key] as? NSNumber)?.uint64Value
	}

	private func isOwnEntry(_ entry: [String: Any]) -> Bool {
		return mappings.contains { usage(entry, mappingSourceKey) == $0.source && usage(entry, mappingDestinationKey) == $0.destination }
	}
}

setvbuf(stdout, nil, _IOLBF, 0)

signal(SIGPIPE, SIG_IGN)
let mapper = KeyMapper(mappings: parseMappings(Array(CommandLine.arguments.dropFirst())))
var signalSources: [DispatchSourceSignal] = []
for signalNumber in [SIGINT, SIGTERM] {
	signal(signalNumber, SIG_IGN)
	let source = DispatchSource.makeSignalSource(signal: signalNumber, queue: .main)
	source.setEventHandler {
		mapper.deactivate()
		exit(0)
	}
	source.resume()
	signalSources.append(source)
}

mapper.removeOwnEntries()

func update(frontmost application: NSRunningApplication?) {
	if application?.bundleIdentifier == utmBundleIdentifier {
		mapper.activate()
	} else {
		mapper.deactivate()
	}
}

update(frontmost: NSWorkspace.shared.frontmostApplication)
let activationObserver = NSWorkspace.shared.notificationCenter.addObserver(forName: NSWorkspace.didActivateApplicationNotification, object: nil, queue: .main) { notification in
	update(frontmost: notification.userInfo?[NSWorkspace.applicationUserInfoKey] as? NSRunningApplication)
}

RunLoop.main.run()
