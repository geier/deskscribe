import Accelerate
import Foundation

/// Transcript style requested from Cohere Transcribe: `clean` drops fillers and repetitions.
enum CohereTranscriptMode: String, CaseIterable {
    case clean
    case verbatim
}

/// Languages Cohere Transcribe 2 accepts in its decoder prompt.
enum CohereLanguages {
    static let all: [(code: String, name: String)] = [
        ("de", "German"), ("en", "English"), ("ar", "Arabic"), ("zh", "Chinese"), ("nl", "Dutch"),
        ("fr", "French"), ("el", "Greek"), ("it", "Italian"), ("ja", "Japanese"), ("ko", "Korean"),
        ("pl", "Polish"), ("pt", "Portuguese"), ("es", "Spanish"), ("vi", "Vietnamese")
    ]

    static let autoCode = "auto"

    /// Languages written without spaces between words, whose chunk transcripts are joined directly.
    static let unspaced: Set<String> = ["zh", "ja"]
}

struct CohereModelConfig: Decodable {
    struct MelFilterbank: Decodable {
        let file: String
    }

    struct Decoder: Decodable {
        let layers: Int
        let kvHeads: Int
        let headDim: Int
        let maxPositions: Int
        let maxNewTokens: Int
    }

    struct Tokens: Decodable {
        let eos: Int
        let decoderStart: Int
        let startOfContext: Int
        let startOfTranscript: Int
        let pnc: Int
        let transcriptModes: [String: Int]
        let languages: [String: Int]
        let autoLanguage: Int
    }

    let modelType: String
    let melFilterbank: MelFilterbank
    let maxAudioClipS: Double
    let overlapChunkSecond: Double
    let decoder: Decoder
    let tokens: Tokens

    static func load(from url: URL) throws -> CohereModelConfig {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(CohereModelConfig.self, from: Data(contentsOf: url))
    }
}

/// Turns SentencePiece-style BPE ids back into text: drops special tokens, maps `▁` to a space,
/// and reassembles `<0xNN>` byte-fallback tokens into UTF-8.
struct CohereTokenDecoder {
    private let tokens: [String]
    private let specialIDs: Set<Int>

    private struct File: Decodable {
        let tokens: [String]
        let specialIds: [Int]
    }

    init(url: URL) throws {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let file = try decoder.decode(File.self, from: Data(contentsOf: url))
        tokens = file.tokens
        specialIDs = Set(file.specialIds)
    }

    func decode(_ ids: [Int]) -> String {
        var bytes: [UInt8] = []
        for id in ids where !specialIDs.contains(id) && id >= 0 && id < tokens.count {
            let piece = tokens[id]
            if piece.count == 6, piece.hasPrefix("<0x"), piece.hasSuffix(">"),
               let byte = UInt8(piece.dropFirst(3).prefix(2), radix: 16) {
                bytes.append(byte)
            } else {
                bytes.append(contentsOf: Array(piece.replacingOccurrences(of: "\u{2581}", with: " ").utf8))
            }
        }
        return String(decoding: bytes, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
    }
}

/// Runs Cohere Transcribe 2 packages exported by `scripts/export_cohere_onnx.py`: an encoder graph
/// that also produces the decoder's cross-attention keys/values, and a single-step decoder graph
/// with an explicit self-attention cache, decoded greedily.
final class CohereTranscribeEngine {
    static let requiredFiles = [
        "encoder-model.onnx",
        "decoder-model.onnx",
        "tokens.json",
        "config.json",
        "mel_fbanks_cohere128.bin",
        "MODEL_LICENSE.md"
    ]

    private let config: CohereModelConfig
    private let encoder: NativeONNXSession
    private let decoder: NativeONNXSession
    private let preprocessor: NativeONNXPreprocessor
    private let tokenDecoder: CohereTokenDecoder
    private let sampleRate = 16_000
    private let energyWindowSamples = 1_600

    init(modelDirectory: URL) throws {
        config = try CohereModelConfig.load(from: modelDirectory.appendingPathComponent("config.json"))
        encoder = try NativeONNXSession(modelURL: modelDirectory.appendingPathComponent("encoder-model.onnx"))
        decoder = try NativeONNXSession(modelURL: modelDirectory.appendingPathComponent("decoder-model.onnx"))
        preprocessor = try NativeONNXPreprocessor(modelDirectory: modelDirectory, filterbankFileName: config.melFilterbank.file)
        tokenDecoder = try CohereTokenDecoder(url: modelDirectory.appendingPathComponent("tokens.json"))
        DebugLog.shared.info("cohere sessions loaded encoderInputs=\(encoder.inputNames) decoderInputs=\(decoder.inputNames) layers=\(config.decoder.layers)")
    }

    /// - Parameters:
    ///   - language: A code from `CohereLanguages`, or nil to let the model detect the language.
    ///   - checkCancellation: Called between decoding steps; throw to abort.
    func transcribe(samples: [Float], language: String?, mode: CohereTranscriptMode, checkCancellation: () throws -> Void) throws -> String {
        let chunks = splitIntoChunks(samples)
        var texts: [String] = []
        for (index, chunk) in chunks.enumerated() {
            try checkCancellation()
            let startedAt = Date()
            let text = try transcribeChunk(chunk, language: language, mode: mode, checkCancellation: checkCancellation)
            DebugLog.shared.info("cohere chunk \(index + 1)/\(chunks.count) samples=\(chunk.count) characters=\(text.count) in \(String(format: "%.3fs", Date().timeIntervalSince(startedAt)))")
            if !text.isEmpty {
                texts.append(text)
            }
        }
        let separator = language.map { CohereLanguages.unspaced.contains($0) } == true ? "" : " "
        return texts.joined(separator: separator)
    }

    private func transcribeChunk(_ samples: [Float], language: String?, mode: CohereTranscriptMode, checkCancellation: () throws -> Void) throws -> String {
        guard !samples.isEmpty else { return "" }
        let features = trimmedFeatures(samples)
        let encoderOutputs = try encoder.run(
            withInputs: ["features": NativeONNXTensor(data: features.data, shape: [1, 128, NSNumber(value: features.frames)], type: .float)],
            outputNames: ["cross_keys", "cross_values"]
        )
        guard let crossKeys = encoderOutputs["cross_keys"], let crossValues = encoderOutputs["cross_values"] else {
            throw NativeONNXRuntimeError.invalidEncoderOutput
        }
        try checkCancellation()

        let decoderConfig = config.decoder
        let emptyCacheShape: [NSNumber] = [NSNumber(value: decoderConfig.layers), 1, NSNumber(value: decoderConfig.kvHeads), 0, NSNumber(value: decoderConfig.headDim)]
        var pastKeys = NativeONNXTensor(data: Data(), shape: emptyCacheShape, type: .float)
        var pastValues = NativeONNXTensor(data: Data(), shape: emptyCacheShape, type: .float)

        var newTokens = prompt(language: language, mode: mode)
        var position = 0
        var generated: [Int] = []
        let tokenLimit = min(decoderConfig.maxNewTokens, decoderConfig.maxPositions - newTokens.count)

        for _ in 0..<tokenLimit {
            try checkCancellation()
            let positions = (position..<(position + newTokens.count)).map(Int64.init)
            let outputs = try decoder.run(
                withInputs: [
                    "input_ids": Self.int64Tensor(newTokens.map(Int64.init)),
                    "position_ids": Self.int64Tensor(positions),
                    "past_keys": pastKeys,
                    "past_values": pastValues,
                    "cross_keys": crossKeys,
                    "cross_values": crossValues
                ],
                outputNames: ["logits", "present_keys", "present_values"]
            )
            guard let logits = outputs["logits"], let presentKeys = outputs["present_keys"], let presentValues = outputs["present_values"] else {
                throw NativeONNXRuntimeError.invalidDecoderOutput
            }
            position += newTokens.count
            pastKeys = presentKeys
            pastValues = presentValues

            let token = Self.argmax(logits.data)
            if token == config.tokens.eos {
                break
            }
            generated.append(token)
            newTokens = [token]
        }

        return tokenDecoder.decode(generated)
    }

    private func prompt(language: String?, mode: CohereTranscriptMode) -> [Int] {
        let tokens = config.tokens
        let languageToken = language.flatMap { tokens.languages[$0] } ?? tokens.autoLanguage
        let modeToken = tokens.transcriptModes[mode.rawValue] ?? tokens.transcriptModes[CohereTranscriptMode.verbatim.rawValue] ?? 0
        return [tokens.decoderStart, tokens.startOfContext, tokens.startOfTranscript, tokens.pnc, modeToken, languageToken]
    }

    /// The preprocessor pads one frame past the valid length; the encoder runs without an
    /// attention mask, so only the valid frames are passed on.
    private func trimmedFeatures(_ samples: [Float]) -> (data: Data, frames: Int) {
        let features = preprocessor.features(samples: samples)
        let featureCount = 128
        let frameCount = features.data.count / (featureCount * MemoryLayout<Float>.size)
        let valid = min(features.length, frameCount)
        guard valid < frameCount else { return (features.data, frameCount) }

        var trimmed = [Float](repeating: 0, count: featureCount * valid)
        features.data.withUnsafeBytes { raw in
            let source = raw.bindMemory(to: Float.self)
            for mel in 0..<featureCount {
                for frame in 0..<valid {
                    trimmed[mel * valid + frame] = source[mel * frameCount + frame]
                }
            }
        }
        return (trimmed.withUnsafeBufferPointer { Data(buffer: $0) }, valid)
    }

    /// Splits audio longer than the model's clip length at the quietest point near each boundary,
    /// like the Hugging Face feature extractor does.
    private func splitIntoChunks(_ samples: [Float]) -> [[Float]] {
        let chunkSize = max(1, Int((config.maxAudioClipS * Double(sampleRate)).rounded()))
        let contextSize = max(1, Int((config.overlapChunkSecond * Double(sampleRate)).rounded()))
        guard samples.count > chunkSize else { return [samples] }

        var chunks: [[Float]] = []
        var start = 0
        while start < samples.count {
            if start + chunkSize >= samples.count {
                chunks.append(Array(samples[start...]))
                break
            }
            let searchStart = max(start, start + chunkSize - contextSize)
            let searchEnd = min(start + chunkSize, samples.count)
            var split = searchEnd > searchStart ? quietestPoint(samples, from: searchStart, to: searchEnd) : start + chunkSize
            split = max(start + 1, min(split, samples.count))
            chunks.append(Array(samples[start..<split]))
            start = split
        }
        return chunks
    }

    private func quietestPoint(_ samples: [Float], from start: Int, to end: Int) -> Int {
        guard end - start > energyWindowSamples else { return (start + end) / 2 }
        var quietest = start
        var lowestEnergy = Float.greatestFiniteMagnitude
        var offset = start
        while offset < end - energyWindowSamples {
            var energy: Float = 0
            samples.withUnsafeBufferPointer { buffer in
                vDSP_rmsqv(buffer.baseAddress! + offset, 1, &energy, vDSP_Length(energyWindowSamples))
            }
            if energy < lowestEnergy {
                lowestEnergy = energy
                quietest = offset
            }
            offset += energyWindowSamples
        }
        return quietest
    }

    private static func int64Tensor(_ values: [Int64]) -> NativeONNXTensor {
        let data = values.withUnsafeBufferPointer { Data(buffer: $0) }
        return NativeONNXTensor(data: data, shape: [1, NSNumber(value: values.count)], type: .int64)
    }

    private static func argmax(_ data: Data) -> Int {
        data.withUnsafeBytes { raw in
            let values = raw.bindMemory(to: Float.self)
            var maxValue: Float = 0
            var maxIndex: vDSP_Length = 0
            vDSP_maxvi(values.baseAddress!, 1, &maxValue, &maxIndex, vDSP_Length(values.count))
            return Int(maxIndex)
        }
    }
}
