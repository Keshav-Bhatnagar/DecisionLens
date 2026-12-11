/**
 * Lightweight browser Meet Tab Audio capturer.
 * Uses getDisplayMedia() + Web Audio 16kHz mono WAV encoding with RMS silence gating
 * so users can stream Google Meet audio cleanly even when Google blocks headless server bots.
 */

export interface TabAudioSessionHandle {
  stop: () => Promise<void>;
}

const TARGET_SAMPLE_RATE = 16000;
const CHUNK_SECONDS = 3.5;
const SILENCE_RMS_THRESHOLD = 0.004;

function downsampleTo16kHz(samples: Float32Array, inputSampleRate: number): Int16Array {
  if (inputSampleRate === TARGET_SAMPLE_RATE) {
    const out = new Int16Array(samples.length);
    for (let i = 0; i < samples.length; i++) {
      const s = Math.max(-1, Math.min(1, samples[i]));
      out[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
    }
    return out;
  }
  const ratio = inputSampleRate / TARGET_SAMPLE_RATE;
  const newLength = Math.max(1, Math.floor(samples.length / ratio));
  const out = new Int16Array(newLength);
  for (let i = 0; i < newLength; i++) {
    const start = Math.floor(i * ratio);
    const end = Math.min(samples.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    let count = 0;
    for (let j = start; j < end; j++) {
      sum += samples[j];
      count++;
    }
    const avg = count > 0 ? sum / count : 0;
    const clamped = Math.max(-1, Math.min(1, avg));
    out[i] = clamped < 0 ? clamped * 0x8000 : clamped * 0x7fff;
  }
  return out;
}

function encodeWav16kMono(pcm16: Int16Array): Blob {
  const byteLength = pcm16.length * 2;
  const buffer = new ArrayBuffer(44 + byteLength);
  const view = new DataView(buffer);

  const writeStr = (offset: number, str: string) => {
    for (let i = 0; i < str.length; i++) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  };

  writeStr(0, "RIFF");
  view.setUint32(4, 36 + byteLength, true);
  writeStr(8, "WAVE");
  writeStr(12, "fmt ");
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // Linear PCM
  view.setUint16(22, 1, true); // Mono
  view.setUint32(24, TARGET_SAMPLE_RATE, true);
  view.setUint32(28, TARGET_SAMPLE_RATE * 2, true);
  view.setUint16(32, 2, true); // Block align
  view.setUint16(34, 16, true); // Bits per sample
  writeStr(36, "data");
  view.setUint32(40, byteLength, true);

  let offset = 44;
  for (let i = 0; i < pcm16.length; i++) {
    view.setInt16(offset, pcm16[i], true);
    offset += 2;
  }

  return new Blob([buffer], { type: "audio/wav" });
}

export async function startMeetTabAudioCapture(options: {
  onWavChunk: (blob: Blob) => Promise<void>;
  onEnded?: () => void;
  onError?: (message: string) => void;
}): Promise<TabAudioSessionHandle> {
  if (
    typeof navigator === "undefined" ||
    !navigator.mediaDevices ||
    typeof navigator.mediaDevices.getDisplayMedia !== "function"
  ) {
    throw new Error("This browser does not support tab audio capture (use Chrome or Edge).");
  }

  const stream = await navigator.mediaDevices.getDisplayMedia({
    video: true,
    audio: true,
  });

  const audioTracks = stream.getAudioTracks();
  if (audioTracks.length === 0) {
    stream.getTracks().forEach((t) => t.stop());
    throw new Error(
      "No tab audio detected. Re-click and select your Google Meet tab with 'Also share tab audio' turned ON."
    );
  }

  const AudioCtx = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
  const ctx = new AudioCtx();
  if (ctx.state === "suspended") {
    await ctx.resume();
  }

  const source = ctx.createMediaStreamSource(stream);
  const processor = ctx.createScriptProcessor(4096, 1, 1);
  const silentGain = ctx.createGain();
  silentGain.gain.value = 0;

  let buffered: Float32Array[] = [];
  let sampleCount = 0;
  let stopped = false;
  let uploadChain: Promise<void> = Promise.resolve();
  const samplesPerChunk = Math.floor(ctx.sampleRate * CHUNK_SECONDS);

  const flushBuffer = (minSamples: number) => {
    if (sampleCount < minSamples || buffered.length === 0) {
      buffered = [];
      sampleCount = 0;
      return;
    }
    const merged = new Float32Array(sampleCount);
    let offset = 0;
    let sumSq = 0;
    for (const chunk of buffered) {
      merged.set(chunk, offset);
      for (let i = 0; i < chunk.length; i++) {
        sumSq += chunk[i] * chunk[i];
      }
      offset += chunk.length;
    }
    buffered = [];
    sampleCount = 0;

    const rms = Math.sqrt(sumSq / merged.length);
    if (rms < SILENCE_RMS_THRESHOLD) {
      return;
    }

    const pcm16 = downsampleTo16kHz(merged, ctx.sampleRate);
    const wavBlob = encodeWav16kMono(pcm16);

    uploadChain = uploadChain
      .then(() => options.onWavChunk(wavBlob))
      .catch((err) => {
        if (!stopped && options.onError) {
          options.onError(err?.message || "Failed to transcribe tab audio chunk.");
        }
      });
  };

  processor.onaudioprocess = (ev) => {
    if (stopped) return;
    const input = ev.inputBuffer.getChannelData(0);
    buffered.push(new Float32Array(input));
    sampleCount += input.length;
    if (sampleCount >= samplesPerChunk) {
      flushBuffer(samplesPerChunk);
    }
  };

  source.connect(processor);
  processor.connect(silentGain);
  silentGain.connect(ctx.destination);

  const cleanup = async () => {
    if (stopped) return;
    stopped = true;
    flushBuffer(Math.floor(ctx.sampleRate * 0.6));
    try {
      processor.disconnect();
      source.disconnect();
      silentGain.disconnect();
    } catch {
      // Ignore disconnect errors
    }
    stream.getTracks().forEach((t) => {
      try {
        t.stop();
      } catch {
        // Ignore stop errors
      }
    });
    try {
      await ctx.close();
    } catch {
      // Ignore close errors
    }
    try {
      await uploadChain;
    } catch {
      // Ignore final flush rejection
    }
  };

  audioTracks[0].addEventListener("ended", () => {
    cleanup().finally(() => {
      if (options.onEnded) options.onEnded();
    });
  });

  return {
    stop: cleanup,
  };
}
