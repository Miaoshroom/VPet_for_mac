import Accelerate
import AudioToolbox
import AVFoundation
import CoreAudio
import Darwin
import Dispatch
import Foundation

// MARK: - Lock-Free SPSC Audio Ring Buffer (C++17 Bridge)

private final class NativeAudioRing: @unchecked Sendable {
    private let capacity: Int
    private let ring: OpaquePointer
    private var drainScratch: [Float]

    init(powerOfTwoCapacity: Int = 65536) {
        guard let created = bt_ring_create(powerOfTwoCapacity) else {
            preconditionFailure("NativeAudioRing capacity must be a power of two >= 2")
        }
        self.capacity = powerOfTwoCapacity
        self.ring = created
        self.drainScratch = Array(repeating: 0.0, count: powerOfTwoCapacity)
    }

    deinit {
        bt_ring_destroy(ring)
    }

    func writeInterleaved(pointer: UnsafePointer<Float>, frameCount: Int, channels: Int, endHostNs: UInt64) {
        guard frameCount > 0, channels > 0 else { return }
        bt_ring_write_interleaved(ring, pointer, frameCount, channels, endHostNs)
    }

    func drain(into destination: inout [Float]) -> UInt64 {
        destination.removeAll(keepingCapacity: true)
        var endHostNs: UInt64 = 0
        let readCount = drainScratch.withUnsafeMutableBufferPointer { buf in
            Int(bt_ring_drain(ring, buf.baseAddress, buf.count, &endHostNs))
        }
        if readCount > 0 {
            destination.append(contentsOf: drainScratch[0..<readCount])
        }
        return endHostNs
    }

    func clear() {
        bt_ring_clear(ring)
    }
}

func classifyAudioRoute(transportType: UInt32) -> String {
    switch transportType {
    case 0, kAudioDeviceTransportTypeBuiltIn:
        return "builtin"
    case kAudioDeviceTransportTypeBluetooth,
         kAudioDeviceTransportTypeBluetoothLE,
         kAudioDeviceTransportTypeAirPlay:
        return "bluetooth"
    default:
        return "wired"
    }
}

// MARK: - Whitelist Bundle ID Matching

func parseMusicApps(from args: [String]) -> Set<String> {
    var result: Set<String> = []
    var i = 1
    while i < args.count {
        let arg = args[i]
        var rawValue: String? = nil
        if arg.hasPrefix("--music-apps=") {
            rawValue = String(arg.dropFirst("--music-apps=".count))
        } else if arg == "--music-apps", i + 1 < args.count, !args[i + 1].hasPrefix("--") {
            rawValue = args[i + 1]
            i += 1
        }
        if let raw = rawValue {
            for part in raw.split(separator: ",") {
                let cleaned = part.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
                if !cleaned.isEmpty { result.insert(cleaned) }
            }
        }
        i += 1
    }
    return result
}

func isWhitelistedBundleID(_ bundleID: String, allowed: Set<String>) -> Bool {
    let bid = bundleID.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
    guard !bid.isEmpty, !allowed.isEmpty else { return false }
    if allowed.contains(bid) { return true }
    return allowed.contains { bid.hasPrefix($0 + ".") }
}

// MARK: - Streaming Resampler (AVAudioConverter -> 44100 Hz Mono)

private final class MonoResampler {
    private static let targetRate: Double = 44100.0
    private let outputFormat = AVAudioFormat(
        commonFormat: .pcmFormatFloat32,
        sampleRate: targetRate,
        channels: 1,
        interleaved: false
    )!
    private var inputRate: Double = 48000.0
    private var inputFormat: AVAudioFormat?
    private var converter: AVAudioConverter?

    init(sampleRate: Double = 48000.0) {
        reset(sampleRate: sampleRate)
    }

    func reset(sampleRate: Double) {
        let validRate = (sampleRate.isFinite && sampleRate >= 8000.0 && sampleRate <= 384000.0)
            ? sampleRate
            : 48000.0
        inputRate = validRate
        if abs(validRate - Self.targetRate) < 1.0 {
            inputFormat = nil
            converter = nil
            return
        }
        let inFmt = AVAudioFormat(
            commonFormat: .pcmFormatFloat32,
            sampleRate: validRate,
            channels: 1,
            interleaved: false
        )!
        inputFormat = inFmt
        converter = AVAudioConverter(from: inFmt, to: outputFormat)
    }

    func process(_ samples: [Float], into out: inout [Float]) {
        out.removeAll(keepingCapacity: true)
        guard !samples.isEmpty else { return }
        guard let inFmt = inputFormat, let conv = converter else {
            out.append(contentsOf: samples)
            return
        }

        let inCount = AVAudioFrameCount(samples.count)
        guard let inBuf = AVAudioPCMBuffer(pcmFormat: inFmt, frameCapacity: inCount) else { return }
        inBuf.frameLength = inCount
        let dst = inBuf.floatChannelData![0]
        samples.withUnsafeBufferPointer { src in
            guard let base = src.baseAddress else { return }
            for i in 0..<samples.count {
                let s = base[i]
                dst[i] = s.isFinite ? s : 0.0
            }
        }

        let outCap = max(64, AVAudioFrameCount(ceil(Double(samples.count) * Self.targetRate / inputRate)) + 64)
        guard let outBuf = AVAudioPCMBuffer(pcmFormat: outputFormat, frameCapacity: outCap) else { return }

        var supplied = false
        var err: NSError?
        while true {
            outBuf.frameLength = 0
            let status = conv.convert(to: outBuf, error: &err) { _, outStatus in
                if supplied {
                    outStatus.pointee = .noDataNow
                    return nil
                }
                supplied = true
                outStatus.pointee = .haveData
                return inBuf
            }
            let produced = Int(outBuf.frameLength)
            if produced > 0 {
                let ch = outBuf.floatChannelData![0]
                out.append(contentsOf: UnsafeBufferPointer(start: ch, count: produced))
            }
            if status != .haveData || produced == 0 {
                break
            }
        }
    }
}

// MARK: - Realtime Beat Tracker (adamstark/BTrack C Bridge)

struct BeatSnapshot {
    var rms: Double
    var bpm: Double
    var beatSeq: UInt64
    var beatMonoMs: Double
}

final class BeatTracker {
    private static let silenceResetSec: Double = 2.0

    private let ctx: OpaquePointer
    private let resampler = MonoResampler()
    private var sampleRate: Double = 48000.0
    private var resampledBuf: [Float] = []

    private var currentRms: Double = 0.0
    private var rmsWindow: [Float] = Array(repeating: 0.0, count: 30) // ~1.5 s @ 50 ms
    private var rmsWindowPos: Int = 0
    private var rmsWindowCount: Int = 0

    private var estimatedBpm: Double = 0.0
    private var beatSeq: UInt64 = 0
    private var lastBeatMonoMs: Double = 0.0
    private var silentSec: Double = 0.0
    private var isResetForSilence: Bool = true

    var isAudioActive: Bool {
        currentRms >= 0.01 || recentActivityRms() >= 0.004
    }

    init(sampleRate: Double = 48000.0) {
        self.ctx = bt_create()!
        reset(sampleRate: sampleRate)
    }

    deinit {
        bt_destroy(ctx)
    }

    func reset(sampleRate: Double) {
        let validRate = (sampleRate.isFinite && sampleRate >= 8000.0 && sampleRate <= 384000.0)
            ? sampleRate
            : 48000.0
        self.sampleRate = validRate
        resampler.reset(sampleRate: validRate)
        bt_reset(ctx)
        currentRms = 0.0
        for i in 0..<rmsWindow.count { rmsWindow[i] = 0.0 }
        rmsWindowPos = 0
        rmsWindowCount = 0
        estimatedBpm = 0.0
        lastBeatMonoMs = 0.0
        silentSec = 0.0
        isResetForSilence = true
    }

    func process(samples: [Float], endMonoMs: Double = 0.0) {
        guard !samples.isEmpty else { return }
        let dtSec = Double(samples.count) / sampleRate

        var rmsVal: Float = 0.0
        samples.withUnsafeBufferPointer { buf in
            guard let base = buf.baseAddress else { return }
            vDSP_rmsqv(base, 1, &rmsVal, vDSP_Length(samples.count))
        }
        if !rmsVal.isFinite { rmsVal = 0.0 }
        currentRms = max(0.0, min(1.0, Double(rmsVal)))
        rmsWindow[rmsWindowPos] = rmsVal * rmsVal
        rmsWindowPos = (rmsWindowPos + 1) % rmsWindow.count
        if rmsWindowCount < rmsWindow.count { rmsWindowCount += 1 }

        if currentRms < 0.001 {
            silentSec += dtSec
            if silentSec >= Self.silenceResetSec {
                if !isResetForSilence {
                    bt_reset(ctx)
                    resampler.reset(sampleRate: sampleRate)
                    isResetForSilence = true
                }
                estimatedBpm = 0.0
                lastBeatMonoMs = 0.0
                return
            }
        } else {
            silentSec = 0.0
            isResetForSilence = false
        }

        resampler.process(samples, into: &resampledBuf)
        var bpm = 0.0
        var beatEvent: Int32 = 0
        var beatAgeSamples = 0.0
        resampledBuf.withUnsafeBufferPointer { buf in
            bt_push(ctx, buf.baseAddress, buf.count, &bpm, &beatEvent, &beatAgeSamples)
        }
        estimatedBpm = bpm.isFinite ? max(0.0, min(300.0, bpm)) : 0.0
        if beatEvent != 0 && endMonoMs > 0.0 {
            beatSeq &+= 1
            let ageMs = beatAgeSamples.isFinite ? max(0.0, beatAgeSamples * 1000.0 / 44100.0) : 0.0
            lastBeatMonoMs = max(0.0, endMonoMs - ageMs)
        }
    }

    func feedSilence(durationSec: Double) {
        let count = max(1, Int((sampleRate * durationSec).rounded()))
        process(samples: Array(repeating: Float(0.0), count: count), endMonoMs: 0.0)
    }

    func snapshot() -> BeatSnapshot {
        BeatSnapshot(
            rms: currentRms,
            bpm: estimatedBpm,
            beatSeq: beatSeq,
            beatMonoMs: lastBeatMonoMs
        )
    }

    private func recentActivityRms() -> Double {
        guard rmsWindowCount > 0 else { return 0.0 }
        var sumSq: Float = 0.0
        for i in 0..<rmsWindowCount { sumSq += rmsWindow[i] }
        return Double(sqrt(sumSq / Float(rmsWindowCount)))
    }
}

// MARK: - CoreAudio Property Helpers

private func globalAddress(_ selector: AudioObjectPropertySelector) -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(
        mSelector: selector,
        mScope: kAudioObjectPropertyScopeGlobal,
        mElement: kAudioObjectPropertyElementMain
    )
}

private func getAudioProperty<T>(
    _ objectID: AudioObjectID,
    _ selector: AudioObjectPropertySelector,
    scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal,
    into value: inout T
) -> Bool {
    var address = AudioObjectPropertyAddress(
        mSelector: selector,
        mScope: scope,
        mElement: kAudioObjectPropertyElementMain
    )
    var size = UInt32(MemoryLayout<T>.size)
    return withUnsafeMutablePointer(to: &value) {
        AudioObjectGetPropertyData(objectID, &address, 0, nil, &size, $0) == noErr
    }
}

private func defaultOutputDeviceID() -> AudioObjectID? {
    var deviceID = AudioObjectID(kAudioObjectUnknown)
    guard getAudioProperty(AudioObjectID(kAudioObjectSystemObject), kAudioHardwarePropertyDefaultOutputDevice, into: &deviceID),
          deviceID != AudioObjectID(kAudioObjectUnknown) else {
        return nil
    }
    return deviceID
}

private func isDefaultOutputMuted() -> Bool {
    guard let deviceID = defaultOutputDeviceID() else { return false }
    var mute: UInt32 = 0
    if getAudioProperty(deviceID, kAudioDevicePropertyMute, scope: kAudioObjectPropertyScopeOutput, into: &mute),
       mute != 0 {
        return true
    }
    var vol: Float32 = 1.0
    if getAudioProperty(deviceID, kAudioHardwareServiceDeviceProperty_VirtualMainVolume, scope: kAudioObjectPropertyScopeOutput, into: &vol),
       vol.isFinite && vol <= 0.0001 {
        return true
    }
    return false
}

// MARK: - CoreAudio Process Tap Capture (macOS 14.2+)

@available(macOS 14.2, *)
private final class ProcessTapCapture: @unchecked Sendable {
    private let queue: DispatchQueue
    private let ringBuffer: NativeAudioRing
    private let onSampleRateChanged: (Double) -> Void
    private let onRouteChanged: (String) -> Void
    private let onMuteChanged: (Bool) -> Void
    private let onFatalFailure: () -> Void

    private var tapID: AudioObjectID = AudioObjectID(kAudioObjectUnknown)
    private var aggregateDeviceID: AudioObjectID = AudioObjectID(kAudioObjectUnknown)
    private var ioProcID: AudioDeviceIOProcID?
    private var defaultDeviceListenerBlock: AudioObjectPropertyListenerBlock?
    private var pendingRebuild: DispatchWorkItem?
    private var stopped: Bool = false

    init(
        queue: DispatchQueue,
        ringBuffer: NativeAudioRing,
        onSampleRateChanged: @escaping (Double) -> Void,
        onRouteChanged: @escaping (String) -> Void,
        onMuteChanged: @escaping (Bool) -> Void,
        onFatalFailure: @escaping () -> Void
    ) {
        self.queue = queue
        self.ringBuffer = ringBuffer
        self.onSampleRateChanged = onSampleRateChanged
        self.onRouteChanged = onRouteChanged
        self.onMuteChanged = onMuteChanged
        self.onFatalFailure = onFatalFailure
    }

    func start() -> Bool {
        stopped = false
        installDefaultOutputListener()
        return createPipeline()
    }

    func stop() {
        stopped = true
        pendingRebuild?.cancel()
        pendingRebuild = nil
        removeDefaultOutputListener()
        teardownPipeline()
    }

    private func installDefaultOutputListener() {
        var address = globalAddress(kAudioHardwarePropertyDefaultOutputDevice)
        let block: AudioObjectPropertyListenerBlock = { [weak self] _, _ in
            guard let self = self, !self.stopped else { return }
            self.scheduleRebuild()
        }
        let status = AudioObjectAddPropertyListenerBlock(
            AudioObjectID(kAudioObjectSystemObject),
            &address,
            queue,
            block
        )
        if status == noErr {
            defaultDeviceListenerBlock = block
        }
    }

    private func removeDefaultOutputListener() {
        guard let block = defaultDeviceListenerBlock else { return }
        var address = globalAddress(kAudioHardwarePropertyDefaultOutputDevice)
        _ = AudioObjectRemovePropertyListenerBlock(
            AudioObjectID(kAudioObjectSystemObject),
            &address,
            queue,
            block
        )
        defaultDeviceListenerBlock = nil
    }

    private func scheduleRebuild(attempt: Int = 1) {
        pendingRebuild?.cancel()
        let delayMs = attempt == 1 ? 150 : 350
        let work = DispatchWorkItem { [weak self] in
            guard let self = self, !self.stopped else { return }
            self.pendingRebuild = nil
            self.teardownPipeline()
            self.ringBuffer.clear()
            if self.createPipeline() { return }
            if attempt < 3 {
                fputs("audio_level_helper: rebuild attempt \(attempt)/3 failed; retrying\n", stderr)
                self.scheduleRebuild(attempt: attempt + 1)
            } else {
                fputs("audio_level_helper: failed to rebuild CoreAudio Process Tap after 3 attempts\n", stderr)
                self.onFatalFailure()
            }
        }
        pendingRebuild = work
        queue.asyncAfter(deadline: .now() + .milliseconds(delayMs), execute: work)
    }

    private func createPipeline() -> Bool {
        // Native mono global process tap excluding nothing
        let tapDesc = CATapDescription(monoGlobalTapButExcludeProcesses: [])
        let tapUUID = UUID()
        tapDesc.uuid = tapUUID
        tapDesc.isPrivate = true
        tapDesc.muteBehavior = .unmuted

        var newTapID = AudioObjectID(kAudioObjectUnknown)
        let tapStatus = AudioHardwareCreateProcessTap(tapDesc, &newTapID)
        guard tapStatus == noErr, newTapID != AudioObjectID(kAudioObjectUnknown) else {
            fputs("audio_level_helper: AudioHardwareCreateProcessTap failed (OSStatus \(tapStatus))\n", stderr)
            return false
        }
        tapID = newTapID

        let aggUID = "com.vpet.for.mac.audio-tap.\(UUID().uuidString)"
        let subTapConfig: [String: Any] = [
            kAudioSubTapUIDKey: tapUUID.uuidString,
            kAudioSubTapDriftCompensationKey: true,
        ]
        let aggDesc: [String: Any] = [
            kAudioAggregateDeviceNameKey: "VPet Audio Tap",
            kAudioAggregateDeviceUIDKey: aggUID,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            kAudioAggregateDeviceTapAutoStartKey: true,
            kAudioAggregateDeviceTapListKey: [subTapConfig],
        ]

        var newAggID = AudioObjectID(kAudioObjectUnknown)
        let aggStatus = AudioHardwareCreateAggregateDevice(aggDesc as CFDictionary, &newAggID)
        guard aggStatus == noErr, newAggID != AudioObjectID(kAudioObjectUnknown) else {
            fputs("audio_level_helper: AudioHardwareCreateAggregateDevice failed (OSStatus \(aggStatus))\n", stderr)
            teardownPipeline()
            return false
        }
        aggregateDeviceID = newAggID

        let sampleRate =
            queryTapStreamSampleRate(tapID: newTapID)
            ?? queryNominalSampleRate(deviceID: newAggID)
            ?? queryDefaultOutputSampleRate()
            ?? 48000.0
        onSampleRateChanged(sampleRate)
        onRouteChanged(queryDefaultOutputRoute())

        let captureSampleRate = sampleRate
        let ring = self.ringBuffer
        var newIOProcID: AudioDeviceIOProcID?
        let ioStatus = AudioDeviceCreateIOProcIDWithBlock(&newIOProcID, newAggID, nil) {
            _, inInputData, inInputTime, _, _ in
            let bufferList = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inInputData))
            for audioBuffer in bufferList {
                guard let mData = audioBuffer.mData, audioBuffer.mDataByteSize > 0 else { continue }
                let channels = max(1, Int(audioBuffer.mNumberChannels))
                let totalFloats = Int(audioBuffer.mDataByteSize) / MemoryLayout<Float>.stride
                let frameCount = totalFloats / channels
                if frameCount > 0 {
                    let nowNs = clock_gettime_nsec_np(CLOCK_UPTIME_RAW)
                    var endNs = nowNs
                    if inInputTime.pointee.mFlags.contains(.hostTimeValid) {
                        let startNs = AudioConvertHostTimeToNanos(inInputTime.pointee.mHostTime)
                        let blockNs = UInt64((Double(frameCount) / captureSampleRate * 1e9).rounded())
                        let candidate = startNs &+ blockNs
                        let diff = candidate >= nowNs ? (candidate - nowNs) : (nowNs - candidate)
                        if diff < 500_000_000 { endNs = candidate }
                    }
                    let floatPtr = mData.assumingMemoryBound(to: Float.self)
                    ring.writeInterleaved(
                        pointer: floatPtr,
                        frameCount: frameCount,
                        channels: channels,
                        endHostNs: endNs
                    )
                    break
                }
            }
        }
        guard ioStatus == noErr, let createdIOProcID = newIOProcID else {
            fputs("audio_level_helper: AudioDeviceCreateIOProcIDWithBlock failed (OSStatus \(ioStatus))\n", stderr)
            teardownPipeline()
            return false
        }
        ioProcID = createdIOProcID

        let startStatus = AudioDeviceStart(newAggID, createdIOProcID)
        guard startStatus == noErr else {
            fputs("audio_level_helper: AudioDeviceStart failed (OSStatus \(startStatus))\n", stderr)
            teardownPipeline()
            return false
        }

        onMuteChanged(isDefaultOutputMuted())
        return true
    }

    private func teardownPipeline() {
        if let procID = ioProcID, aggregateDeviceID != AudioObjectID(kAudioObjectUnknown) {
            _ = AudioDeviceStop(aggregateDeviceID, procID)
            _ = AudioDeviceDestroyIOProcID(aggregateDeviceID, procID)
            ioProcID = nil
        }
        if aggregateDeviceID != AudioObjectID(kAudioObjectUnknown) {
            _ = AudioHardwareDestroyAggregateDevice(aggregateDeviceID)
            aggregateDeviceID = AudioObjectID(kAudioObjectUnknown)
        }
        if tapID != AudioObjectID(kAudioObjectUnknown) {
            _ = AudioHardwareDestroyProcessTap(tapID)
            tapID = AudioObjectID(kAudioObjectUnknown)
        }
    }

    private func queryTapStreamSampleRate(tapID: AudioObjectID) -> Double? {
        var asbd = AudioStreamBasicDescription()
        guard getAudioProperty(tapID, kAudioTapPropertyFormat, into: &asbd),
              asbd.mSampleRate.isFinite, asbd.mSampleRate >= 8000.0 else {
            return nil
        }
        return asbd.mSampleRate
    }

    private func queryNominalSampleRate(deviceID: AudioObjectID) -> Double? {
        var rate: Float64 = 0.0
        guard getAudioProperty(deviceID, kAudioDevicePropertyNominalSampleRate, into: &rate),
              rate.isFinite, rate >= 8000.0 else { return nil }
        return rate
    }

    private func queryDefaultOutputSampleRate() -> Double? {
        guard let deviceID = defaultOutputDeviceID() else { return nil }
        return queryNominalSampleRate(deviceID: deviceID)
    }

    private func queryDefaultOutputRoute() -> String {
        guard let deviceID = defaultOutputDeviceID() else { return "builtin" }
        var transportType: UInt32 = 0
        guard getAudioProperty(deviceID, kAudioDevicePropertyTransportType, into: &transportType) else {
            return "builtin"
        }
        return classifyAudioRoute(transportType: transportType)
    }
}

// MARK: - CoreAudio Whitelisted Music App Monitor

@available(macOS 14.2, *)
final class MusicAppMonitor {
    // shortcut: 使用全局 Process Tap + 白名单布尔门控，暂不动态切换 monoMixdownOfProcesses 专属采集；若边打游戏边听歌时游戏音效对卡点干扰明显再升级
    private static let recheckIntervalTicks: Int = 50 // 50 * 50 ms = 2.5 s
    private static let maxPidCacheEntries: Int = 64

    private let allowed: Set<String>
    private let outputChecker: (() -> Bool)?
    private var pidCache: [pid_t: String] = [:]
    private var musicAppActive: Bool = false
    private var wasSoundActive: Bool = false
    private var ticksSinceCheck: Int = 0
    private var diagActive: Bool = false
    private var diagInStreak: Bool = false
    private var diagTicksSinceCheck: Int = 0

    init(allowed: Set<String>, outputChecker: (() -> Bool)? = nil) {
        self.allowed = allowed
        self.outputChecker = outputChecker
    }

    func updateDanceGate(isSoundActive: Bool) -> Bool {
        guard !allowed.isEmpty else { return false }
        guard isSoundActive else {
            musicAppActive = false
            wasSoundActive = false
            ticksSinceCheck = 0
            return false
        }
        if !wasSoundActive {
            wasSoundActive = true
            ticksSinceCheck = 0
            musicAppActive = checkWhitelistedOutput()
        } else {
            ticksSinceCheck += 1
            if ticksSinceCheck >= Self.recheckIntervalTicks {
                ticksSinceCheck = 0
                musicAppActive = checkWhitelistedOutput()
            }
        }
        return musicAppActive
    }

    func pollDiagnosticOutputEvery50Ticks() -> Bool {
        guard !allowed.isEmpty else { return false }
        if !diagInStreak {
            diagInStreak = true
            diagTicksSinceCheck = 0
            diagActive = checkWhitelistedOutput()
        } else {
            diagTicksSinceCheck += 1
            if diagTicksSinceCheck >= Self.recheckIntervalTicks {
                diagTicksSinceCheck = 0
                diagActive = checkWhitelistedOutput()
            }
        }
        return diagActive
    }

    func recheckDiagnosticNow() -> Bool {
        guard !allowed.isEmpty else { return false }
        diagInStreak = true
        diagTicksSinceCheck = 0
        diagActive = checkWhitelistedOutput()
        return diagActive
    }

    func resetDiagnostic() {
        diagActive = false
        diagInStreak = false
        diagTicksSinceCheck = 0
    }

    private func checkWhitelistedOutput() -> Bool {
        outputChecker?() ?? hasActiveWhitelistedOutput()
    }

    private func hasActiveWhitelistedOutput() -> Bool {
        var address = globalAddress(kAudioHardwarePropertyProcessObjectList)
        var dataSize: UInt32 = 0
        let sizeStatus = AudioObjectGetPropertyDataSize(
            AudioObjectID(kAudioObjectSystemObject),
            &address,
            0,
            nil,
            &dataSize
        )
        guard sizeStatus == noErr, dataSize > 0 else { return false }
        let count = Int(dataSize) / MemoryLayout<AudioObjectID>.stride
        guard count > 0 else { return false }

        var processIDs = Array(repeating: AudioObjectID(kAudioObjectUnknown), count: count)
        let listStatus = AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &address,
            0,
            nil,
            &dataSize,
            &processIDs
        )
        guard listStatus == noErr else { return false }
        let actualCount = min(count, Int(dataSize) / MemoryLayout<AudioObjectID>.stride)

        for i in 0..<actualCount {
            let procID = processIDs[i]
            guard isRunningOutput(procID) else { continue }
            if let bid = queryBundleID(procID) ?? resolveBundleIDViaPID(procID),
               isWhitelistedBundleID(bid, allowed: allowed) {
                return true
            }
        }
        return false
    }

    private func isRunningOutput(_ procID: AudioObjectID) -> Bool {
        var running: UInt32 = 0
        return getAudioProperty(procID, kAudioProcessPropertyIsRunningOutput, into: &running) && running != 0
    }

    private func queryBundleID(_ procID: AudioObjectID) -> String? {
        var cfStr: Unmanaged<CFString>? = nil
        // Take ownership of the CFString retained by CoreAudio to prevent leaks.
        guard getAudioProperty(procID, kAudioProcessPropertyBundleID, into: &cfStr),
              let retained = cfStr?.takeRetainedValue() else { return nil }
        let bid = (retained as String).trimmingCharacters(in: .whitespacesAndNewlines)
        return bid.isEmpty ? nil : bid
    }

    private func resolveBundleIDViaPID(_ procID: AudioObjectID) -> String? {
        var pid: pid_t = 0
        guard getAudioProperty(procID, kAudioProcessPropertyPID, into: &pid), pid > 0 else { return nil }

        if let cached = pidCache[pid] {
            return cached.isEmpty ? nil : cached
        }
        if pidCache.count >= Self.maxPidCacheEntries {
            pidCache.removeAll(keepingCapacity: true)
        }

        var pathBuf = Array(repeating: CChar(0), count: Int(MAXPATHLEN) * 4)
        let len = proc_pidpath(pid, &pathBuf, UInt32(pathBuf.count))
        var resolved = ""
        if len > 0 {
            let execPath = String(cString: pathBuf)
            if let range = execPath.range(of: ".app/", options: .caseInsensitive) {
                let appPath = String(execPath[..<range.upperBound].dropLast())
                if let bid = Bundle(path: appPath)?.bundleIdentifier {
                    resolved = bid
                }
            }
        }
        pidCache[pid] = resolved
        return resolved.isEmpty ? nil : resolved
    }
}

// MARK: - 50ms Tick Processor (Mute Gate + Dance Gate + TCC All-Zero Diagnostic)

struct AudioTickResult {
    var snapshot: BeatSnapshot
    var musicApp: Bool
    var silentTap: Bool
}

@available(macOS 14.2, *)
final class AudioTickProcessor {
    static let silentTapThresholdTicks: Int = 200 // 10.0 s @ 50 ms

    let tracker: BeatTracker
    let musicAppMonitor: MusicAppMonitor
    private(set) var everHadSignal: Bool = false
    private var silentMusicTicks: Int = 0

    init(tracker: BeatTracker, musicAppMonitor: MusicAppMonitor) {
        self.tracker = tracker
        self.musicAppMonitor = musicAppMonitor
    }

    func processTick(samples: [Float], endMonoMs: Double, isOutputMuted: Bool) -> AudioTickResult {
        let hasFrames = !samples.isEmpty

        // Inspect raw tap samples before mute gate so genuine audio permanently latches everHadSignal.
        if !everHadSignal && hasFrames {
            var maxMag: Float = 0.0
            samples.withUnsafeBufferPointer { buf in
                if let base = buf.baseAddress {
                    vDSP_maxmgv(base, 1, &maxMag, vDSP_Length(buf.count))
                }
            }
            if maxMag.isFinite && maxMag > 1e-6 {
                everHadSignal = true
            }
        }

        if !hasFrames || isOutputMuted {
            tracker.feedSilence(durationSec: 0.05)
        } else {
            tracker.process(samples: samples, endMonoMs: endMonoMs)
        }

        let snap = tracker.snapshot()
        let musicApp = musicAppMonitor.updateDanceGate(isSoundActive: !isOutputMuted && tracker.isAudioActive)

        if !everHadSignal && !isOutputMuted && hasFrames {
            if musicAppMonitor.pollDiagnosticOutputEvery50Ticks() {
                silentMusicTicks += 1
                if silentMusicTicks == Self.silentTapThresholdTicks && !musicAppMonitor.recheckDiagnosticNow() {
                    silentMusicTicks = 0
                }
            } else {
                silentMusicTicks = 0
            }
        } else {
            silentMusicTicks = 0
            musicAppMonitor.resetDiagnostic()
        }

        let silentTap = !everHadSignal && silentMusicTicks >= Self.silentTapThresholdTicks
        return AudioTickResult(snapshot: snap, musicApp: musicApp, silentTap: silentTap)
    }
}

// MARK: - Main Entrypoint

func runAudioHelper() -> Never {
    guard #available(macOS 14.2, *) else {
        fputs("audio_level_helper: requires macOS 14.2 or later for CoreAudio Process Tap\n", stderr)
        exit(1)
    }

    let posixLocale = Locale(identifier: "en_US_POSIX")
    let allowedMusicApps = parseMusicApps(from: CommandLine.arguments)
    let controlQueue = DispatchQueue(label: "com.vpet.for.mac.audio-helper", qos: .userInteractive)
    let ringBuffer = NativeAudioRing(powerOfTwoCapacity: 65536)
    let tracker = BeatTracker(sampleRate: 48000.0)
    let musicAppMonitor = MusicAppMonitor(allowed: allowedMusicApps)
    let tickProcessor = AudioTickProcessor(tracker: tracker, musicAppMonitor: musicAppMonitor)
    var currentAudioRoute: String = "builtin"
    var isOutputMuted: Bool = false
    var mutePollTicks: Int = 0

    var capture: ProcessTapCapture?
    var isShuttingDown = false
    func shutdownAndExit(_ code: Int32) {
        guard !isShuttingDown else { return }
        isShuttingDown = true
        capture?.stop()
        exit(code)
    }

    let activeCapture = ProcessTapCapture(
        queue: controlQueue,
        ringBuffer: ringBuffer,
        onSampleRateChanged: { newSampleRate in
            tracker.reset(sampleRate: newSampleRate)
        },
        onRouteChanged: { newRoute in
            currentAudioRoute = newRoute
        },
        onMuteChanged: { muted in
            isOutputMuted = muted
            mutePollTicks = 0
        },
        onFatalFailure: {
            shutdownAndExit(1)
        }
    )
    capture = activeCapture

    // Graceful shutdown on SIGTERM / SIGINT
    signal(SIGTERM, SIG_IGN)
    signal(SIGINT, SIG_IGN)
    let sigTermSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: controlQueue)
    sigTermSource.setEventHandler { shutdownAndExit(0) }
    sigTermSource.resume()

    let sigIntSource = DispatchSource.makeSignalSource(signal: SIGINT, queue: controlQueue)
    sigIntSource.setEventHandler { shutdownAndExit(0) }
    sigIntSource.resume()

    // Exit cleanly when parent closes stdin pipe (only when stdin is a pipe/socket)
    var stdinSource: DispatchSourceRead?
    var stdinStat = stat()
    if fstat(STDIN_FILENO, &stdinStat) == 0 {
        let modeType = stdinStat.st_mode & S_IFMT
        if modeType == S_IFIFO || modeType == S_IFSOCK {
            let source = DispatchSource.makeReadSource(fileDescriptor: STDIN_FILENO, queue: controlQueue)
            source.setEventHandler {
                var byte: UInt8 = 0
                let n = Darwin.read(STDIN_FILENO, &byte, 1)
                if n <= 0 {
                    shutdownAndExit(0)
                }
            }
            source.resume()
            stdinSource = source
        }
    }

    var started = false
    controlQueue.sync {
        started = activeCapture.start()
    }
    guard started else {
        fputs("audio_level_helper: failed to initialize CoreAudio Process Tap (check System Audio Recording permission)\n", stderr)
        exit(1)
    }

    var drainBuffer: [Float] = []
    drainBuffer.reserveCapacity(8192)

    let outputTimer = DispatchSource.makeTimerSource(queue: controlQueue)
    outputTimer.schedule(deadline: .now() + .milliseconds(50), repeating: .milliseconds(50))
    outputTimer.setEventHandler {
        guard !isShuttingDown else { return }
        mutePollTicks += 1
        if mutePollTicks >= 10 {
            mutePollTicks = 0
            isOutputMuted = isDefaultOutputMuted()
        }
        let endNs = ringBuffer.drain(into: &drainBuffer)
        let endMonoMs: Double
        if !drainBuffer.isEmpty && !isOutputMuted {
            endMonoMs = endNs > 0
                ? (Double(endNs) / 1_000_000.0)
                : (Double(clock_gettime_nsec_np(CLOCK_UPTIME_RAW)) / 1_000_000.0)
        } else {
            endMonoMs = 0.0
        }
        let tick = tickProcessor.processTick(
            samples: drainBuffer,
            endMonoMs: endMonoMs,
            isOutputMuted: isOutputMuted
        )
        let snap = tick.snapshot
        let head = String(
            format: "{\"rms\":%.4f,\"bpm\":%.2f",
            locale: posixLocale,
            snap.rms,
            snap.bpm
        )
        let beatMonoStr = String(format: "%.2f", locale: posixLocale, snap.beatMonoMs)
        let line = "\(head),\"music_app\":\(tick.musicApp),\"audio_route\":\"\(currentAudioRoute)\",\"beat_seq\":\(snap.beatSeq),\"beat_t_mono_ms\":\(beatMonoStr),\"silent_tap\":\(tick.silentTap)}\n"
        fputs(line, stdout)
        if fflush(stdout) != 0 {
            shutdownAndExit(0)
        }
    }
    outputTimer.resume()

    // Keep DispatchSources retained under -O after entering dispatchMain().
    withExtendedLifetime((activeCapture, sigTermSource, sigIntSource, stdinSource, outputTimer)) {
        dispatchMain()
    }
}
