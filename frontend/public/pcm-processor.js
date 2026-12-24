// AudioWorklet: PCM16 mono чанки из микрофона (по умолчанию ~50 мс, без MediaRecorder).
class PCMProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const opts = (options && options.processorOptions) || {};
    this.targetRate = opts.targetRate || sampleRate;
    this.chunkMs = opts.chunkMs || 50;
    this.inputRate = sampleRate;
    this._buffer = [];
    this._bufferSamples = 0;
    this._chunkSamplesIn = Math.round(this.inputRate * this.chunkMs / 1000);
  }

  process(inputs) {
    const input = inputs[0];
    if (!input || !input[0]) return true;
    const ch = input[0];
    const copy = new Float32Array(ch.length);
    copy.set(ch);
    this._buffer.push(copy);
    this._bufferSamples += copy.length;

    while (this._bufferSamples >= this._chunkSamplesIn) {
      let needed = this._chunkSamplesIn;
      const parts = [];
      while (needed > 0 && this._buffer.length > 0) {
        const head = this._buffer[0];
        if (head.length <= needed) {
          parts.push(head);
          needed -= head.length;
          this._bufferSamples -= head.length;
          this._buffer.shift();
        } else {
          parts.push(head.slice(0, needed));
          this._buffer[0] = head.slice(needed);
          this._bufferSamples -= needed;
          needed = 0;
        }
      }
      let total = 0;
      for (const p of parts) total += p.length;
      const merged = new Float32Array(total);
      let off = 0;
      for (const p of parts) {
        merged.set(p, off);
        off += p.length;
      }
      this.port.postMessage(
        { type: 'chunk', samples: merged, inputRate: this.inputRate },
        [merged.buffer],
      );
    }
    return true;
  }
}

registerProcessor('pcm-processor', PCMProcessor);
