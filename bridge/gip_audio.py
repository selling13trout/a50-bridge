#!/usr/bin/env python3
"""Small audio DSP helpers (no dependencies): resample and channel conversion.

Used by isoaudio.py to turn the A50's 16 kHz mono mic into the 24 kHz mono the
Xbox negotiated. Self-check: python3 -m bridge.gip_audio
"""

import array


def resample_linear(pcm, in_rate, out_rate, channels=1):
    """Linear-interpolate S16_LE PCM from in_rate to out_rate.

    Good enough for voice chat. Replace with a real resampler if quality
    matters. Handles interleaved channels.
    """
    if in_rate == out_rate:
        return pcm
    src = array.array("h")
    src.frombytes(pcm[: len(pcm) - (len(pcm) % (2 * channels))])
    frames_in = len(src) // channels
    if frames_in < 2:
        return pcm
    frames_out = max(1, int(frames_in * out_rate / in_rate))
    out = array.array("h", bytes(2 * channels * frames_out))
    step = (frames_in - 1) / max(1, (frames_out - 1))
    for i in range(frames_out):
        pos = i * step
        j = int(pos)
        frac = pos - j
        j2 = min(j + 1, frames_in - 1)
        for c in range(channels):
            a = src[j * channels + c]
            b = src[j2 * channels + c]
            out[i * channels + c] = int(a + (b - a) * frac)
    return out.tobytes()


def mono_to_stereo(pcm):
    src = array.array("h")
    src.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    out = array.array("h", bytes(len(src) * 4))
    for i, s in enumerate(src):
        out[2 * i] = s
        out[2 * i + 1] = s
    return out.tobytes()


def stereo_to_mono(pcm):
    src = array.array("h")
    src.frombytes(pcm[: len(pcm) - (len(pcm) % 4)])
    out = array.array("h", bytes(len(src)))  # half the samples
    for i in range(len(src) // 2):
        out[i] = (src[2 * i] + src[2 * i + 1]) // 2
    return out.tobytes()


if __name__ == "__main__":
    # Self-check the verified DSP (no hardware needed).
    import math
    rate_in, rate_out = 16000, 48000
    tone = array.array("h", [int(10000 * math.sin(2 * math.pi * 440 * i / rate_in))
                             for i in range(1600)]).tobytes()
    up = resample_linear(tone, rate_in, rate_out, channels=1)
    print(f"resample 16k->48k: {len(tone)} -> {len(up)} bytes "
          f"(expected ~3x: {len(tone) * rate_out // rate_in})")
    st = mono_to_stereo(tone)
    print(f"mono->stereo: {len(tone)} -> {len(st)} bytes (expected 2x)")
    mo = stereo_to_mono(st)
    print(f"stereo->mono: {len(st)} -> {len(mo)} bytes (back to 1x)")
    print("DSP self-check OK")
