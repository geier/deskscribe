import Foundation

enum RecordingStatus: String, Codable {
    case recording
    case transcribed
    case cancelled
    case failed
    case empty
    case interrupted

    var displayName: String {
        switch self {
        case .recording: return "Recording"
        case .transcribed: return "Transcribed"
        case .cancelled: return "Cancelled"
        case .failed: return "Failed"
        case .empty: return "Empty"
        case .interrupted: return "Interrupted"
        }
    }
}

struct RecordingEntry: Codable, Equatable {
    var id: UUID
    var createdAt: Date
    var duration: TimeInterval?
    var status: RecordingStatus
    var transcriptPreview: String?

    var audioURL: URL {
        RecordingArchive.directoryURL.appendingPathComponent("\(id.uuidString).wav")
    }

    var metadataURL: URL {
        RecordingArchive.directoryURL.appendingPathComponent("\(id.uuidString).json")
    }
}

/// Keeps recent recordings on disk so a dictation cancelled by accident (or lost to a crash)
/// can be transcribed again from the menu.
enum RecordingArchive {
    static let maxEntries = 10
    static let maxAge: TimeInterval = 24 * 60 * 60
    private static let previewLength = 60

    static var directoryURL: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("DeskScribe", isDirectory: true)
            .appendingPathComponent("Recordings", isDirectory: true)
    }

    static func beginRecording() -> RecordingEntry? {
        let entry = RecordingEntry(id: UUID(), createdAt: Date(), duration: nil, status: .recording, transcriptPreview: nil)
        do {
            try FileManager.default.createDirectory(at: directoryURL, withIntermediateDirectories: true)
            try save(entry)
            return entry
        } catch {
            DebugLog.shared.error("failed to create recording archive entry: \(error.localizedDescription)")
            return nil
        }
    }

    static func entry(id: UUID) -> RecordingEntry? {
        let url = directoryURL.appendingPathComponent("\(id.uuidString).json")
        guard let data = try? Data(contentsOf: url) else { return nil }
        return try? decoder.decode(RecordingEntry.self, from: data)
    }

    static func markStatus(_ status: RecordingStatus, id: UUID?, duration: TimeInterval? = nil, transcript: String? = nil) {
        guard let id, var entry = entry(id: id) else { return }
        entry.status = status
        if let duration {
            entry.duration = duration
        }
        if let transcript {
            let trimmed = transcript.trimmingCharacters(in: .whitespacesAndNewlines)
            entry.transcriptPreview = trimmed.count > previewLength ? String(trimmed.prefix(previewLength)) + "…" : trimmed
        }
        do {
            try save(entry)
        } catch {
            DebugLog.shared.warning("failed to update recording archive entry: \(error.localizedDescription)")
        }
    }

    static func delete(id: UUID?) {
        guard let id else { return }
        let base = directoryURL.appendingPathComponent(id.uuidString)
        try? FileManager.default.removeItem(at: base.appendingPathExtension("wav"))
        try? FileManager.default.removeItem(at: base.appendingPathExtension("json"))
    }

    static func recent(limit: Int = 5) -> [RecordingEntry] {
        Array(allEntries().prefix(limit))
    }

    /// Marks recordings left in the `recording` state by a crash or forced quit as interrupted,
    /// then removes old recordings. Call at launch, before a new recording starts.
    static func recoverInterruptedAndPrune() {
        for var entry in allEntries() where entry.status == .recording {
            entry.status = .interrupted
            entry.duration = audioDuration(url: entry.audioURL)
            try? save(entry)
            DebugLog.shared.info("recording archive: marked interrupted recording \(entry.id.uuidString)")
        }
        prune()
    }

    static func prune(now: Date = Date()) {
        let entries = allEntries()
        for (index, entry) in entries.enumerated() where entry.status != .recording {
            if index >= maxEntries || now.timeIntervalSince(entry.createdAt) > maxAge {
                delete(id: entry.id)
            }
        }

        // Remove audio files whose metadata is missing (e.g. a crash before the sidecar was written).
        let files = (try? FileManager.default.contentsOfDirectory(at: directoryURL, includingPropertiesForKeys: [.contentModificationDateKey])) ?? []
        let knownIDs = Set(allEntries().map { $0.id.uuidString })
        for file in files where file.pathExtension == "wav" {
            let id = file.deletingPathExtension().lastPathComponent
            guard !knownIDs.contains(id) else { continue }
            let modified = (try? file.resourceValues(forKeys: [.contentModificationDateKey]).contentModificationDate) ?? .distantPast
            if now.timeIntervalSince(modified) > maxAge {
                try? FileManager.default.removeItem(at: file)
            }
        }
    }

    /// Loads an archived recording and resamples it to the 16 kHz mono samples the runtime expects.
    static func loadSamples16k(url: URL) throws -> [Float] {
        let wav = try StreamingWAVReader.read(url: url)
        return AudioRecorder.resample(samples: wav.samples, sourceSampleRate: Double(wav.sampleRate), targetSampleRate: 16_000)
    }

    static func audioDuration(url: URL) -> TimeInterval? {
        guard let wav = try? StreamingWAVReader.read(url: url), wav.sampleRate > 0 else { return nil }
        return Double(wav.samples.count) / Double(wav.sampleRate)
    }

    private static func allEntries() -> [RecordingEntry] {
        let files = (try? FileManager.default.contentsOfDirectory(at: directoryURL, includingPropertiesForKeys: nil)) ?? []
        return files
            .filter { $0.pathExtension == "json" }
            .compactMap { url in
                guard let data = try? Data(contentsOf: url) else { return nil }
                return try? decoder.decode(RecordingEntry.self, from: data)
            }
            .sorted { $0.createdAt > $1.createdAt }
    }

    private static func save(_ entry: RecordingEntry) throws {
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        try encoder.encode(entry).write(to: entry.metadataURL, options: .atomic)
    }

    private static var decoder: JSONDecoder {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        return decoder
    }
}

/// Writes 16-bit mono PCM WAV incrementally. The header sizes are patched on `finish()`;
/// if the app dies before that, `StreamingWAVReader` derives the length from the file size.
final class StreamingWAVWriter {
    private let handle: FileHandle
    private var payloadBytes: UInt32 = 0
    private var isFinished = false

    init(url: URL, sampleRate: Int) throws {
        FileManager.default.createFile(atPath: url.path, contents: nil)
        handle = try FileHandle(forWritingTo: url)

        var header = Data()
        let bytesPerSample = 2
        header.appendWAVString("RIFF")
        header.appendWAVUInt32(36)
        header.appendWAVString("WAVE")
        header.appendWAVString("fmt ")
        header.appendWAVUInt32(16)
        header.appendWAVUInt16(1)
        header.appendWAVUInt16(1)
        header.appendWAVUInt32(UInt32(sampleRate))
        header.appendWAVUInt32(UInt32(sampleRate * bytesPerSample))
        header.appendWAVUInt16(UInt16(bytesPerSample))
        header.appendWAVUInt16(UInt16(bytesPerSample * 8))
        header.appendWAVString("data")
        header.appendWAVUInt32(0)
        try handle.write(contentsOf: header)
    }

    func append(_ samples: [Float]) {
        guard !isFinished, !samples.isEmpty else { return }
        var data = Data(capacity: samples.count * 2)
        for sample in samples {
            let clamped = max(-1.0, min(1.0, sample))
            var value = Int16(clamped * Float(Int16.max)).littleEndian
            withUnsafeBytes(of: &value) { data.append(contentsOf: $0) }
        }
        do {
            try handle.write(contentsOf: data)
            payloadBytes &+= UInt32(data.count)
        } catch {
            DebugLog.shared.error("failed writing archived recording audio: \(error.localizedDescription)")
        }
    }

    func finish() {
        guard !isFinished else { return }
        isFinished = true
        do {
            var riffSize = Data()
            riffSize.appendWAVUInt32(36 &+ payloadBytes)
            var dataSize = Data()
            dataSize.appendWAVUInt32(payloadBytes)
            try handle.seek(toOffset: 4)
            try handle.write(contentsOf: riffSize)
            try handle.seek(toOffset: 40)
            try handle.write(contentsOf: dataSize)
            try handle.close()
        } catch {
            DebugLog.shared.warning("failed finalizing archived recording: \(error.localizedDescription)")
            try? handle.close()
        }
    }
}

enum StreamingWAVReader {
    struct Audio {
        let sampleRate: Int
        let samples: [Float]
    }

    enum ReadError: LocalizedError {
        case invalid(String)

        var errorDescription: String? {
            switch self {
            case .invalid(let path): return "Unsupported or damaged recording: \(path)"
            }
        }
    }

    static func read(url: URL) throws -> Audio {
        let data = try Data(contentsOf: url)
        guard data.count >= 12,
              String(data: data[0..<4], encoding: .ascii) == "RIFF",
              String(data: data[8..<12], encoding: .ascii) == "WAVE" else {
            throw ReadError.invalid(url.path)
        }

        var offset = 12
        var sampleRate: Int?
        var channels = 1
        var bitsPerSample = 16
        var payload: Range<Int>?

        while offset + 8 <= data.count {
            let chunkID = String(data: data[offset..<(offset + 4)], encoding: .ascii)
            let chunkSize = Int(uint32(data, at: offset + 4))
            let start = offset + 8

            if chunkID == "data" {
                // A header that was never finalized has size 0; use the rest of the file.
                let end = (chunkSize == 0 || start + chunkSize > data.count) ? data.count : start + chunkSize
                payload = start..<end
                break
            }

            guard start + chunkSize <= data.count else { throw ReadError.invalid(url.path) }
            if chunkID == "fmt ", chunkSize >= 16 {
                channels = Int(uint16(data, at: start + 2))
                sampleRate = Int(uint32(data, at: start + 4))
                bitsPerSample = Int(uint16(data, at: start + 14))
            }
            offset = start + chunkSize + (chunkSize % 2)
        }

        guard let sampleRate, let payload, channels == 1, bitsPerSample == 16 else {
            throw ReadError.invalid(url.path)
        }

        var samples: [Float] = []
        samples.reserveCapacity(payload.count / 2)
        var position = payload.lowerBound
        while position + 2 <= payload.upperBound {
            let value = Int16(bitPattern: uint16(data, at: position))
            samples.append(Float(value) / 32768.0)
            position += 2
        }
        return Audio(sampleRate: sampleRate, samples: samples)
    }

    private static func uint16(_ data: Data, at offset: Int) -> UInt16 {
        UInt16(data[offset]) | (UInt16(data[offset + 1]) << 8)
    }

    private static func uint32(_ data: Data, at offset: Int) -> UInt32 {
        UInt32(data[offset])
            | (UInt32(data[offset + 1]) << 8)
            | (UInt32(data[offset + 2]) << 16)
            | (UInt32(data[offset + 3]) << 24)
    }
}

private extension Data {
    mutating func appendWAVString(_ value: String) {
        append(value.data(using: .ascii)!)
    }

    mutating func appendWAVUInt16(_ value: UInt16) {
        var littleEndian = value.littleEndian
        Swift.withUnsafeBytes(of: &littleEndian) { append(contentsOf: $0) }
    }

    mutating func appendWAVUInt32(_ value: UInt32) {
        var littleEndian = value.littleEndian
        Swift.withUnsafeBytes(of: &littleEndian) { append(contentsOf: $0) }
    }
}
