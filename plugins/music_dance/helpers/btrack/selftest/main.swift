import CoreAudio
import Darwin
import Foundation

// MARK: - Self-Test (Synthetic BPM, Phase & Edge Cases)

private func addKick(_ out: inout [Float], at startSec: Double, amp: Double, sampleRate: Double) {
    let startIdx = Int((startSec * sampleRate).rounded())
    for i in 0..<Int((0.12 * sampleRate).rounded()) where startIdx + i < out.count {
        let t = Double(i) / sampleRate
        // Kick pitch sweep from ~120 Hz down to ~65 Hz
        let freq = 65.0 + 55.0 * exp(-t * 35.0)
        out[startIdx + i] += Float(0.85 * amp * exp(-t * 28.0) * sin(2.0 * .pi * freq * t))
    }
}

private func synthesizeKickTrain(bpm: Double, durationSec: Double, sampleRate: Double) -> [Float] {
    let totalSamples = Int((durationSec * sampleRate).rounded())
    var out = Array(repeating: Float(0.0), count: totalSamples)
    let beatPeriodSec = 60.0 / bpm
    var tBeat = 0.0
    while Int((tBeat * sampleRate).rounded()) < totalSamples {
        addKick(&out, at: tBeat, amp: 1.0, sampleRate: sampleRate)
        tBeat += beatPeriodSec
    }
    return out
}

private func addSnare(_ out: inout [Float], at startSec: Double, sampleRate: Double, lcg: inout UInt64) {
    let startIdx = Int((startSec * sampleRate).rounded())
    var prevUnit = 0.0
    for i in 0..<Int((0.10 * sampleRate).rounded()) where startIdx + i < out.count {
        let t = Double(i) / sampleRate
        lcg = lcg &* 6364136223846793005 &+ 1442695040888963407
        let unit = Double(lcg >> 33) / Double(UInt32.max) * 2.0 - 1.0
        let hpNoise = 0.5 * (unit - prevUnit)
        prevUnit = unit
        out[startIdx + i] += Float(0.45 * exp(-t * 35.0) * sin(2.0 * .pi * 300.0 * t) + 0.40 * exp(-t * 28.0) * hpNoise)
    }
}

private func addHat(_ out: inout [Float], at startSec: Double, amp: Double, sampleRate: Double, lcg: inout UInt64) {
    let startIdx = Int((startSec * sampleRate).rounded())
    for i in 0..<Int((0.03 * sampleRate).rounded()) where startIdx + i < out.count {
        let t = Double(i) / sampleRate
        lcg = lcg &* 6364136223846793005 &+ 1442695040888963407
        let unit = Double(lcg >> 33) / Double(UInt32.max) * 2.0 - 1.0
        out[startIdx + i] += Float(amp * exp(-t * 90.0) * unit)
    }
}

private func runSelfTest() -> Int32 {
    let sampleRate = 48000.0
    let chunkSize = 2400 // 50 ms chunks
    let baseMonoMs = 1_000_000.0
    func feed(
        _ tracker: BeatTracker,
        _ signal: [Float],
        startMonoMs: Double = baseMonoMs,
        onChunk: ((Double) -> Void)? = nil
    ) {
        var offset = 0
        while offset < signal.count {
            let end = min(signal.count, offset + chunkSize)
            let endMonoMs = startMonoMs + (Double(end) / sampleRate) * 1000.0
            tracker.process(samples: Array(signal[offset..<end]), endMonoMs: endMonoMs)
            onChunk?(Double(end) / sampleRate)
            offset = end
        }
    }
    func check(_ ok: Bool, _ msg: @autoclosure () -> String) -> Bool {
        if !ok { fputs("self-test FAILED (\(msg()))\n", stderr) }
        return ok
    }

    // 1. Synthetic 120 BPM kick train -> BPM in [118, 122], beat onset error < 0.08 beats
    do {
        let tracker = BeatTracker(sampleRate: sampleRate)
        let signal = synthesizeKickTrain(bpm: 120.0, durationSec: 8.0, sampleRate: sampleRate)
        var phaseErrorsAtOnset: [Double] = []
        var maxRms: Double = 0.0
        var lastSeq: UInt64 = 0
        feed(tracker, signal) { sec in
            let snapNow = tracker.snapshot()
            maxRms = max(maxRms, snapNow.rms)
            if sec >= 4.0 && snapNow.beatSeq != lastSeq && snapNow.beatMonoMs > 0.0 {
                let beatTimeSec = (snapNow.beatMonoMs - baseMonoMs) / 1000.0
                let beatPos = beatTimeSec / 0.5
                phaseErrorsAtOnset.append(abs(beatPos - beatPos.rounded()))
            }
            lastSeq = snapNow.beatSeq
        }
        let snap = tracker.snapshot()
        let avgPhaseErr = phaseErrorsAtOnset.reduce(0.0, +) / Double(max(1, phaseErrorsAtOnset.count))
        fputs(String(format: "  [120 BPM] bpm=%.2f avgPhaseErr=%.3f\n", snap.bpm, avgPhaseErr), stderr)
        guard check(snap.bpm >= 118.0 && snap.bpm <= 122.0, "120 BPM: expected bpm in 118...122, got \(snap.bpm)") else { return 1 }
        guard check(maxRms > 0.05, "120 BPM: expected maxRms > 0.05, got \(maxRms)") else { return 1 }
        guard check(!phaseErrorsAtOnset.isEmpty && avgPhaseErr < 0.08, "120 BPM phase: expected onset count > 0 and avg error < 0.08, got count=\(phaseErrorsAtOnset.count), err=\(avgPhaseErr)") else { return 1 }
    }

    // 2. Synthetic 100 BPM kick train -> BPM in [98, 102]
    do {
        let tracker = BeatTracker(sampleRate: sampleRate)
        let signal = synthesizeKickTrain(bpm: 100.0, durationSec: 8.0, sampleRate: sampleRate)
        feed(tracker, signal)
        let snap = tracker.snapshot()
        fputs(String(format: "  [100 BPM] bpm=%.2f\n", snap.bpm), stderr)
        guard check((98.0...102.0).contains(snap.bpm), "100 BPM: bpm=\(snap.bpm)") else { return 1 }
    }

    // 3. Dense 154 BPM J-rock (kick/snare + 16th hi-hats, like Senbonzakura) -> BPM in [150, 158]
    do {
        let tracker = BeatTracker(sampleRate: sampleRate)
        var signal = Array(repeating: Float(0.0), count: Int(8.0 * sampleRate))
        var lcg: UInt64 = 0x1540_CAFE_BABE_1234
        let period = 60.0 / 154.0
        var beatIdx = 0
        while Double(beatIdx) * period < 8.0 {
            let t = Double(beatIdx) * period
            if beatIdx % 2 == 0 { addKick(&signal, at: t, amp: 0.9, sampleRate: sampleRate) }
            else { addSnare(&signal, at: t, sampleRate: sampleRate, lcg: &lcg) }
            addHat(&signal, at: t, amp: 0.15, sampleRate: sampleRate, lcg: &lcg)
            addHat(&signal, at: t + 0.25 * period, amp: 0.14, sampleRate: sampleRate, lcg: &lcg)
            addHat(&signal, at: t + 0.50 * period, amp: 0.12, sampleRate: sampleRate, lcg: &lcg)
            addHat(&signal, at: t + 0.75 * period, amp: 0.14, sampleRate: sampleRate, lcg: &lcg)
            beatIdx += 1
        }
        feed(tracker, signal)
        let snap = tracker.snapshot()
        fputs(String(format: "  [154 BPM] bpm=%.2f\n", snap.bpm), stderr)
        guard check((150.0...158.0).contains(snap.bpm), "154 BPM dense: bpm=\(snap.bpm)") else { return 1 }
    }

    // 4. Silence -> rms ~ 0
    do {
        let tracker = BeatTracker(sampleRate: sampleRate)
        for _ in 0..<60 {
            tracker.feedSilence(durationSec: 0.05)
        }
        let snap = tracker.snapshot()
        guard check(snap.rms < 0.001, "silence: rms=\(snap.rms)") else { return 1 }
    }

    // 5. Syncopated pop/rock 120 BPM (kick 1&3, snare 2&4, off-beat kick 3.5 @ 0.7x)
    do {
        let tracker = BeatTracker(sampleRate: sampleRate)
        var signal = Array(repeating: Float(0.0), count: Int(8.0 * sampleRate))
        var lcg: UInt64 = 0xCAFE_BABE_1234_5678
        for bar in 0..<4 {
            let t0 = Double(bar) * 2.0
            addKick(&signal, at: t0, amp: 1.0, sampleRate: sampleRate)
            addSnare(&signal, at: t0 + 0.5, sampleRate: sampleRate, lcg: &lcg)
            addKick(&signal, at: t0 + 1.0, amp: 1.0, sampleRate: sampleRate)
            addKick(&signal, at: t0 + 1.25, amp: 0.7, sampleRate: sampleRate)
            addSnare(&signal, at: t0 + 1.5, sampleRate: sampleRate, lcg: &lcg)
        }
        var phaseErrs: [Double] = []
        var lastSeq: UInt64 = 0
        feed(tracker, signal) { sec in
            let snapNow = tracker.snapshot()
            if sec >= 4.0 && snapNow.beatSeq != lastSeq && snapNow.beatMonoMs > 0.0 {
                let beatTimeSec = (snapNow.beatMonoMs - baseMonoMs) / 1000.0
                let beatPos = beatTimeSec / 0.5
                phaseErrs.append(abs(beatPos - beatPos.rounded()))
            }
            lastSeq = snapNow.beatSeq
        }
        let snap = tracker.snapshot()
        let avgErr = phaseErrs.reduce(0.0, +) / Double(max(1, phaseErrs.count))
        fputs(String(format: "  [sync120] bpm=%.2f avgPhaseErr=%.3f\n", snap.bpm, avgErr), stderr)
        guard check((118.0...122.0).contains(snap.bpm) && !phaseErrs.isEmpty && avgErr < 0.08, "syncopated 120: bpm=\(snap.bpm), count=\(phaseErrs.count), err=\(avgErr)") else { return 1 }
    }

    // 6. No-kick mid/high chord pulses 110 BPM (zero energy < 200 Hz)
    do {
        let tracker = BeatTracker(sampleRate: sampleRate)
        var signal = Array(repeating: Float(0.0), count: Int(8.0 * sampleRate))
        let period = 60.0 / 110.0
        let pulseLen = Int(0.12 * sampleRate)
        var tBeat = 0.0
        while tBeat < 8.0 {
            let start = Int((tBeat * sampleRate).rounded())
            for i in 0..<pulseLen where start + i < signal.count {
                let t = Double(i) / sampleRate
                let w = 0.22 * exp(-t * 26.0)
                let s = sin(2.0 * .pi * 350.0 * t) + sin(2.0 * .pi * 700.0 * t)
                    + sin(2.0 * .pi * 1400.0 * t) + sin(2.0 * .pi * 3000.0 * t)
                signal[start + i] += Float(w * s)
            }
            tBeat += period
        }
        feed(tracker, signal)
        let snap = tracker.snapshot()
        fputs(String(format: "  [nokick]  bpm=%.2f\n", snap.bpm), stderr)
        guard check((108.0...112.0).contains(snap.bpm), "no-kick 110: bpm=\(snap.bpm)") else { return 1 }
    }

    // 7. Fast anime 175 BPM alternating kick + snare -> folded half-tempo 87.5 BPM
    do {
        let tracker = BeatTracker(sampleRate: sampleRate)
        var signal = Array(repeating: Float(0.0), count: Int(8.0 * sampleRate))
        var lcg: UInt64 = 0xDEAD_BEEF_9876_5432
        let period = 60.0 / 175.0
        var beatIdx = 0
        while Double(beatIdx) * period < 8.0 {
            let t = Double(beatIdx) * period
            if beatIdx % 2 == 0 { addKick(&signal, at: t, amp: 1.0, sampleRate: sampleRate) }
            else { addSnare(&signal, at: t, sampleRate: sampleRate, lcg: &lcg) }
            beatIdx += 1
        }
        feed(tracker, signal)
        let snap = tracker.snapshot()
        fputs(String(format: "  [175->87] bpm=%.2f\n", snap.bpm), stderr)
        guard check((85.5...89.5).contains(snap.bpm), "175->87.5 BPM: bpm=\(snap.bpm)") else { return 1 }
    }

    // 8. Tempo transition: 6.0s @ 100 BPM -> 8.0s @ 136 BPM
    do {
        let tracker = BeatTracker(sampleRate: sampleRate)
        feed(tracker, synthesizeKickTrain(bpm: 100.0, durationSec: 6.0, sampleRate: sampleRate))
        let snap1 = tracker.snapshot()
        guard check((98.0...102.0).contains(snap1.bpm), "tempo switch part 1: bpm=\(snap1.bpm)") else { return 1 }
        feed(tracker, synthesizeKickTrain(bpm: 136.0, durationSec: 8.0, sampleRate: sampleRate))
        let snap2 = tracker.snapshot()
        fputs(String(format: "  [switch]  100->136: bpm1=%.2f bpm2=%.2f\n", snap1.bpm, snap2.bpm), stderr)
        guard check((132.0...140.0).contains(snap2.bpm), "tempo switch part 2: bpm=\(snap2.bpm)") else { return 1 }
    }

    // 9. Whitelist CLI parsing & Bundle ID matching
    do {
        let parsed = parseMusicApps(from: [
            "helper", "--music-apps= Com.Netease.163Music , , dev.egoist.music ",
        ])
        guard check(parsed == Set(["com.netease.163music", "dev.egoist.music"]), "parseMusicApps =: got \(parsed)") else { return 1 }
        let parsedSpace = parseMusicApps(from: ["helper", "--music-apps", "dev.egoist.music"])
        guard check(parsedSpace == Set(["dev.egoist.music"]), "parseMusicApps space: got \(parsedSpace)") else { return 1 }
        guard check(parseMusicApps(from: ["helper", "--music-apps", ""]).isEmpty, "parseMusicApps empty") else { return 1 }
        for hit in [
            "com.netease.163music",
            "COM.NETEASE.163MUSIC",
            "com.netease.163music.helper.renderer",
            "dev.egoist.music",
            "dev.egoist.music.dev",
        ] {
            guard check(isWhitelistedBundleID(hit, allowed: parsed), "whitelist hit: expected true for \(hit)") else { return 1 }
        }
        for miss in ["dev.egoist.musicvideo", "com.google.chrome", "", "   "] {
            guard check(!isWhitelistedBundleID(miss, allowed: parsed), "whitelist miss: expected false for \(miss)") else { return 1 }
        }
    }

    // 10. Sample-rate reset sanity check across [8000, 44100, 96000, 384000]
    let srTracker = BeatTracker(sampleRate: sampleRate)
    for sr in [8000.0, 44100.0, 96000.0, 384000.0] {
        srTracker.reset(sampleRate: sr)
        srTracker.process(samples: Array(repeating: Float(0.05), count: Int(sr * 0.1)), endMonoMs: baseMonoMs + 100.0)
        let s = srTracker.snapshot()
        guard check(s.rms.isFinite && s.bpm.isFinite && s.beatMonoMs.isFinite, "sampleRate \(sr): non-finite snapshot") else { return 1 }
    }

    // 11. BtAudioRing SPSC zero packet loss, stereo downmix, capacity clamp & seqlock end_host_ns
    do {
        guard check(bt_ring_create(0) == nil && bt_ring_create(1) == nil && bt_ring_create(3) == nil, "bt_ring_create invalid capacity should return nil") else { return 1 }
        guard let ring = bt_ring_create(1024) else {
            _ = check(false, "bt_ring_create(1024) returned nil")
            return 1
        }
        defer { bt_ring_destroy(ring) }

        let batchFrames = 200
        let nsPerFrame: UInt64 = 20_833
        let t0Ns: UInt64 = 10_000_000_000
        var stereo = Array(repeating: Float(0.0), count: batchFrames * 2)
        for batch in 0..<3 {
            for i in 0..<batchFrames {
                let globalIdx = batch * batchFrames + i
                let v = Float(globalIdx) * 0.001
                stereo[i * 2] = v - 0.1
                stereo[i * 2 + 1] = v + 0.1
            }
            if batch == 1 {
                // Verify non-finite sanitization
                stereo[0] = Float.nan
                stereo[1] = Float.infinity
            }
            let endNs = t0Ns + UInt64((batch + 1) * batchFrames) * nsPerFrame
            stereo.withUnsafeBufferPointer { buf in
                bt_ring_write_interleaved(ring, buf.baseAddress, batchFrames, 2, endNs)
            }
        }

        var partial = Array(repeating: Float(0.0), count: 350)
        var partialEndNs: UInt64 = 0
        let n1 = partial.withUnsafeMutableBufferPointer { buf in
            Int(bt_ring_drain(ring, buf.baseAddress, buf.count, &partialEndNs))
        }
        guard check(n1 == 350, "BtAudioRing partial drain count: expected 350, got \(n1)") else { return 1 }
        let expected350Ns = t0Ns + UInt64(350) * nsPerFrame
        let diff350 = partialEndNs >= expected350Ns ? (partialEndNs - expected350Ns) : (expected350Ns - partialEndNs)
        guard check(diff350 < 100_000, "BtAudioRing seqlock back-calc error too large: \(diff350) ns") else { return 1 }
        guard check(abs(partial[0] - 0.0) < 1e-5 && abs(partial[10] - 0.010) < 1e-5, "BtAudioRing stereo downmix mismatch") else { return 1 }
        guard check(partial[200].isFinite && partial[200] == 0.0, "BtAudioRing NaN sanitization failed: \(partial[200])") else { return 1 }

        var rest = Array(repeating: Float(0.0), count: 500)
        var restEndNs: UInt64 = 0
        let n2 = rest.withUnsafeMutableBufferPointer { buf in
            Int(bt_ring_drain(ring, buf.baseAddress, buf.count, &restEndNs))
        }
        let expected600Ns = t0Ns + UInt64(600) * nsPerFrame
        guard check(n2 == 250 && restEndNs == expected600Ns, "BtAudioRing final drain: count=\(n2), endNs=\(restEndNs), expected=\(expected600Ns)") else { return 1 }
        guard check(abs(rest[249] - 0.599) < 1e-4, "BtAudioRing final sample mismatch: \(rest[249])") else { return 1 }

        var emptyEndNs: UInt64 = 999
        let n3 = rest.withUnsafeMutableBufferPointer { buf in
            Int(bt_ring_drain(ring, buf.baseAddress, buf.count, &emptyEndNs))
        }
        guard check(n3 == 0 && emptyEndNs == 0, "BtAudioRing empty drain: n3=\(n3), endNs=\(emptyEndNs)") else { return 1 }

        // Capacity clamp check: write 1500 mono frames into 1024-cap ring -> clamps to 1024
        let big = Array(repeating: Float(0.25), count: 1500)
        big.withUnsafeBufferPointer { buf in
            bt_ring_write_interleaved(ring, buf.baseAddress, big.count, 1, t0Ns + 1500 * nsPerFrame)
        }
        var bigOut = Array(repeating: Float(0.0), count: 2048)
        var bigEndNs: UInt64 = 0
        let n4 = bigOut.withUnsafeMutableBufferPointer { buf in
            Int(bt_ring_drain(ring, buf.baseAddress, buf.count, &bigEndNs))
        }
        let expectedClampNs = t0Ns + UInt64(1024) * nsPerFrame
        let diffClamp = bigEndNs >= expectedClampNs ? (bigEndNs - expectedClampNs) : (expectedClampNs - bigEndNs)
        guard check(n4 == 1024 && diffClamp < 200_000, "BtAudioRing clamp drain: n4=\(n4), diff=\(diffClamp)") else { return 1 }

        bt_ring_clear(ring)
        let n5 = bigOut.withUnsafeMutableBufferPointer { buf in
            Int(bt_ring_drain(ring, buf.baseAddress, buf.count, &bigEndNs))
        }
        guard check(n5 == 0 && bigEndNs == 0, "BtAudioRing clear failed") else { return 1 }
    }

    // 12. Monotonic beatSeq across reset() and 2.5s silence
    do {
        let tracker = BeatTracker(sampleRate: sampleRate)
        feed(tracker, synthesizeKickTrain(bpm: 120.0, durationSec: 4.0, sampleRate: sampleRate), startMonoMs: 1_000_000.0)
        let snap1 = tracker.snapshot()
        guard check(snap1.beatSeq > 0 && snap1.beatMonoMs > 0.0, "monotonic phase 1: seq=\(snap1.beatSeq), t=\(snap1.beatMonoMs)") else { return 1 }

        tracker.reset(sampleRate: sampleRate)
        let snapReset = tracker.snapshot()
        guard check(snapReset.beatSeq == snap1.beatSeq && snapReset.beatMonoMs == 0.0, "monotonic after reset: seq=\(snapReset.beatSeq) vs \(snap1.beatSeq), t=\(snapReset.beatMonoMs)") else { return 1 }

        feed(tracker, synthesizeKickTrain(bpm: 120.0, durationSec: 4.0, sampleRate: sampleRate), startMonoMs: 2_000_000.0)
        let snap2 = tracker.snapshot()
        guard check(snap2.beatSeq > snapReset.beatSeq && snap2.beatMonoMs > 0.0, "monotonic phase 2: seq=\(snap2.beatSeq) vs \(snapReset.beatSeq), t=\(snap2.beatMonoMs)") else { return 1 }

        for _ in 0..<50 {
            tracker.feedSilence(durationSec: 0.05)
        }
        let snapSilence = tracker.snapshot()
        guard check(snapSilence.beatSeq == snap2.beatSeq && snapSilence.beatMonoMs == 0.0, "monotonic after silence: seq=\(snapSilence.beatSeq) vs \(snap2.beatSeq), t=\(snapSilence.beatMonoMs)") else { return 1 }

        feed(tracker, synthesizeKickTrain(bpm: 120.0, durationSec: 4.0, sampleRate: sampleRate), startMonoMs: 3_000_000.0)
        let snap3 = tracker.snapshot()
        guard check(snap3.beatSeq > snapSilence.beatSeq && snap3.beatMonoMs > 0.0, "monotonic phase 3: seq=\(snap3.beatSeq) vs \(snapSilence.beatSeq), t=\(snap3.beatMonoMs)") else { return 1 }
    }

    // 13. classifyAudioRoute (builtin / bluetooth / wired)
    do {
        guard check(classifyAudioRoute(transportType: 0) == "builtin", "route 0") else { return 1 }
        guard check(classifyAudioRoute(transportType: kAudioDeviceTransportTypeBuiltIn) == "builtin", "route builtin") else { return 1 }
        guard check(classifyAudioRoute(transportType: kAudioDeviceTransportTypeBluetooth) == "bluetooth", "route bt") else { return 1 }
        guard check(classifyAudioRoute(transportType: kAudioDeviceTransportTypeBluetoothLE) == "bluetooth", "route btle") else { return 1 }
        guard check(classifyAudioRoute(transportType: kAudioDeviceTransportTypeAirPlay) == "bluetooth", "route airplay") else { return 1 }
        guard check(classifyAudioRoute(transportType: kAudioDeviceTransportTypeUSB) == "wired", "route usb") else { return 1 }
        guard check(classifyAudioRoute(transportType: kAudioDeviceTransportTypeHDMI) == "wired", "route hdmi") else { return 1 }
        guard check(classifyAudioRoute(transportType: kAudioDeviceTransportTypeDisplayPort) == "wired", "route dp") else { return 1 }
        guard check(classifyAudioRoute(transportType: kAudioDeviceTransportTypeThunderbolt) == "wired", "route tb") else { return 1 }
    }

    // 14. Mute gate: forces rms == 0.0, musicApp == false (even during 1.5s active window), silentTap == false
    do {
        let tracker = BeatTracker(sampleRate: sampleRate)
        let monitor = MusicAppMonitor(allowed: ["com.netease.163music"], outputChecker: { true })
        let processor = AudioTickProcessor(tracker: tracker, musicAppMonitor: monitor)
        let loud = Array(repeating: Float(0.25), count: chunkSize)

        let t1 = processor.processTick(samples: loud, endMonoMs: baseMonoMs + 50.0, isOutputMuted: false)
        guard check(t1.snapshot.rms > 0.1 && t1.musicApp && !t1.silentTap && tracker.isAudioActive, "mute gate warmup") else { return 1 }

        let t2 = processor.processTick(samples: loud, endMonoMs: baseMonoMs + 100.0, isOutputMuted: true)
        guard check(tracker.isAudioActive, "mute gate expected 1.5s activity window still active") else { return 1 }
        guard check(t2.snapshot.rms == 0.0 && !t2.musicApp && !t2.silentTap, "mute gate muted tick: rms=\(t2.snapshot.rms), musicApp=\(t2.musicApp), silentTap=\(t2.silentTap)") else { return 1 }

        let t3 = processor.processTick(samples: loud, endMonoMs: baseMonoMs + 150.0, isOutputMuted: false)
        guard check(t3.snapshot.rms > 0.1 && t3.musicApp && !t3.silentTap, "mute gate unmuted recovery") else { return 1 }
    }

    // 15. everHadSignal permanent latch even while muted prevents silentTap forever
    do {
        let tracker = BeatTracker(sampleRate: sampleRate)
        let monitor = MusicAppMonitor(allowed: ["com.netease.163music"], outputChecker: { true })
        let processor = AudioTickProcessor(tracker: tracker, musicAppMonitor: monitor)
        let zeros = Array(repeating: Float(0.0), count: chunkSize)

        let latched = processor.processTick(samples: [Float(0.01)], endMonoMs: 0.0, isOutputMuted: true)
        guard check(processor.everHadSignal && latched.snapshot.rms == 0.0 && !latched.musicApp && !latched.silentTap, "everHadSignal muted latch") else { return 1 }

        for i in 0..<220 {
            let res = processor.processTick(samples: zeros, endMonoMs: baseMonoMs + Double(i + 1) * 50.0, isOutputMuted: false)
            guard check(!res.silentTap && !res.musicApp, "everHadSignal blocked silentTap at tick \(i + 1)") else { return 1 }
        }
    }

    // 16. TCC all-zero diagnostic: 199 -> false, 200 -> true; empty/muted/output-stop resets streak & diagnostic cache
    do {
        var whitelistedActive = true
        var pollCount = 0
        let tracker = BeatTracker(sampleRate: sampleRate)
        let monitor = MusicAppMonitor(allowed: ["com.netease.163music"]) {
            pollCount += 1
            return whitelistedActive
        }
        let processor = AudioTickProcessor(tracker: tracker, musicAppMonitor: monitor)
        let zeros = Array(repeating: Float(0.0), count: chunkSize)

        for i in 1...199 {
            let res = processor.processTick(samples: zeros, endMonoMs: baseMonoMs + Double(i) * 50.0, isOutputMuted: false)
            guard check(!res.silentTap && !res.musicApp, "silentTap early trigger at tick \(i)") else { return 1 }
        }
        guard check(pollCount == 4, "diagnostic 50-tick cadence expected 4 polls, got \(pollCount)") else { return 1 }
        let at200 = processor.processTick(samples: zeros, endMonoMs: baseMonoMs + 10_000.0, isOutputMuted: false)
        guard check(at200.silentTap && !at200.musicApp, "silentTap expected true at tick 200") else { return 1 }

        // Empty frames reset streak and require 200 continuous ticks again
        let emptyRes = processor.processTick(samples: [], endMonoMs: 0.0, isOutputMuted: false)
        guard check(!emptyRes.silentTap, "empty frames should reset silentTap") else { return 1 }
        for i in 1...199 {
            guard check(!processor.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: false).silentTap, "post-empty early trigger at \(i)") else { return 1 }
        }
        guard check(processor.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: false).silentTap, "post-empty expected true at 200") else { return 1 }

        // Mute resets streak AND diagnostic cache so next unmuted tick polls fresh
        guard check(!processor.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: true).silentTap, "mute should reset silentTap") else { return 1 }
        whitelistedActive = false
        let pollsBeforeResume = pollCount
        let resumeOff = processor.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: false)
        guard check(pollCount == pollsBeforeResume + 1 && !resumeOff.silentTap, "mute resetDiagnostic should force fresh poll") else { return 1 }
        guard check(!processor.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: true).silentTap, "second mute reset") else { return 1 }
        whitelistedActive = true
        for i in 1...199 {
            guard check(!processor.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: false).silentTap, "post-mute early trigger at \(i)") else { return 1 }
        }
        guard check(processor.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: false).silentTap, "post-mute expected true at 200") else { return 1 }

        // Whitelisted output stopping mid-streak resets streak and re-requires 200 continuous ticks
        let tracker2 = BeatTracker(sampleRate: sampleRate)
        var active2 = true
        let monitor2 = MusicAppMonitor(allowed: ["com.netease.163music"]) { active2 }
        let processor2 = AudioTickProcessor(tracker: tracker2, musicAppMonitor: monitor2)
        for _ in 1...100 {
            guard check(!processor2.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: false).silentTap, "stop-reset warmup") else { return 1 }
        }
        // Tick 101 triggers the 50-tick re-poll (ticks 1, 51, 101) and observes active2 == false
        active2 = false
        guard check(!processor2.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: false).silentTap, "stop-reset drop at 101") else { return 1 }
        active2 = true
        // Ticks 102..150 stay cached false; tick 151 re-polls true (streak = 1); ticks 152..349 -> streak 2..199
        for i in 1...(49 + 199) {
            guard check(!processor2.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: false).silentTap, "stop-reset premature trigger at offset \(i)") else { return 1 }
        }
        guard check(processor2.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: false).silentTap, "stop-reset expected true after 200 continuous ticks") else { return 1 }

        // Stopping at 8s (tick 160, between 50-tick polls) must be caught by immediate recheck at tick 200
        let tracker3 = BeatTracker(sampleRate: sampleRate)
        var active3 = true
        let monitor3 = MusicAppMonitor(allowed: ["com.netease.163music"]) { active3 }
        let processor3 = AudioTickProcessor(tracker: tracker3, musicAppMonitor: monitor3)
        for tick in 1...205 {
            if tick == 160 { active3 = false }
            let res = processor3.processTick(samples: zeros, endMonoMs: 0.0, isOutputMuted: false)
            guard check(!res.silentTap, "stopped-at-8s false silentTap at tick \(tick)") else { return 1 }
        }
    }

    fputs("self-test PASSED\n", stderr)
    return 0
}

exit(runSelfTest())
