"""Pure-Python robot voice chain for 24 kHz mono s16le TTS output.

DeepSeek TTS only returns natural speech, so the machine timbre is added after
synthesis.  The chain runs on 20 ms blocks and keeps every filter/oscillator
state, so it can sit between the TTS WebSocket and aplay without extra
buffering.

Chain: band-limit -> ring modulation -> bitcrush/sample-hold -> metallic comb
-> band-limit -> saturation -> soft limiter.  All stages are cheap enough for
an RK3566 at 24 kHz mono.

Each preset also carries the playback `pitch` (aplay rate multiplier) that
suits it: the effect runs at 24 kHz and the last step plays the same samples
slightly faster, which raises pitch and speed together and makes the voice
sound smaller and less human.
"""
from __future__ import annotations

import math

SR = 24000

PRESETS = {
    # bare electronic colour, still very intelligible
    "light": dict(ring_hz=40.0, ring=0.30, bits=10, hold=1,
                  comb_ms=0.0, comb_fb=0.0, comb_mix=0.0,
                  hp=150.0, lp=6500.0, drive=1.1, gain=1.35, pitch=1.04),
    # previous shipped default: gentle 55 Hz wobble, no real crunch
    "standard": dict(ring_hz=55.0, ring=0.55, bits=10, hold=1,
                     comb_ms=3.2, comb_fb=0.30, comb_mix=0.28,
                     hp=200.0, lp=5500.0, drive=1.2, gain=1.0, pitch=1.08),
    # default: obvious robot.  deep ring modulation + 8-bit crunch + short
    # metallic comb, played ~1.6 semitones high
    "robot": dict(ring_hz=46.0, ring=0.85, bits=8, hold=2,
                  comb_ms=3.0, comb_fb=0.35, comb_mix=0.32,
                  hp=220.0, lp=4800.0, drive=1.5, gain=1.15, pitch=1.12),
    # smaller, squeakier machine duck: faster buzz, tighter band
    "duckbot": dict(ring_hz=64.0, ring=0.90, bits=7, hold=2,
                    comb_ms=2.4, comb_fb=0.32, comb_mix=0.30,
                    hp=300.0, lp=4400.0, drive=1.6, gain=1.2, pitch=1.16),
    # heavy Dalek-style
    "heavy": dict(ring_hz=32.0, ring=1.0, bits=6, hold=3,
                  comb_ms=4.0, comb_fb=0.42, comb_mix=0.34,
                  hp=320.0, lp=3800.0, drive=2.0, gain=1.35, pitch=1.0),
}

DEFAULT_PRESET = "robot"


class _OnePoleHP:
    def __init__(self, sr, fc):
        self.a = math.exp(-2.0 * math.pi * fc / sr)
        self.px = self.py = 0.0

    def __call__(self, x):
        y = self.a * (self.py + x - self.px)
        self.px, self.py = x, y
        return y


class _OnePoleLP:
    def __init__(self, sr, fc):
        self.a = 1.0 - math.exp(-2.0 * math.pi * fc / sr)
        self.py = 0.0

    def __call__(self, x):
        self.py += self.a * (x - self.py)
        return self.py


class RobotVoice:
    def __init__(self, preset=DEFAULT_PRESET, sr=SR):
        if preset not in PRESETS:
            raise ValueError("unknown robot preset: %r" % (preset,))
        p = PRESETS[preset]
        self.preset, self.p, self.sr = preset, p, sr
        self.hp1 = _OnePoleHP(sr, p["hp"])
        self.hp2 = _OnePoleHP(sr, p["hp"])
        self.lp1 = _OnePoleLP(sr, p["lp"])
        self.lp2 = _OnePoleLP(sr, p["lp"])
        self.hp3 = _OnePoleHP(sr, p["hp"] * 0.8)
        self.lp3 = _OnePoleLP(sr, min(p["lp"] * 1.25, 10000.0))
        self.phase = 0.0
        self.dphase = 2.0 * math.pi * p["ring_hz"] / sr
        self.comb_n = max(1, int(round(sr * p["comb_ms"] / 1000.0)))
        self.comb = [0.0] * self.comb_n
        self.comb_pos = 0
        self.hold_value = 0.0
        self.hold_left = 0
        self.levels = 2 ** p["bits"]
        self.drive_norm = math.tanh(p["drive"]) if p["drive"] != 1.0 else 1.0

    def process(self, pcm: bytes) -> bytes:
        p = self.p
        ring, mix = p["ring"], p["comb_mix"]
        fb, drive = p["comb_fb"], p["drive"]
        out = bytearray(len(pcm) // 2 * 2)
        n = 0
        for i in range(0, len(pcm) - 1, 2):
            x = int.from_bytes(pcm[i:i + 2], "little", signed=True) / 32768.0

            # band-limit (two one-pole stages each way ~ 12 dB/oct)
            x = self.lp2(self.lp1(self.hp2(self.hp1(x))))

            # ring modulation
            carrier = math.cos(self.phase)
            self.phase += self.dphase
            if self.phase > 2.0 * math.pi:
                self.phase -= 2.0 * math.pi
            x = (1.0 - ring) * x + ring * x * carrier

            # bitcrush + sample-and-hold
            if self.hold_left <= 0:
                self.hold_value = round(x * self.levels) / self.levels
                self.hold_left = p["hold"]
            self.hold_left -= 1
            x = self.hold_value

            # metallic comb
            if mix > 0.0:
                wet = self.comb[self.comb_pos]
                x = (1.0 - mix) * x + mix * wet
                self.comb[self.comb_pos] = x + fb * wet
                self.comb_pos = (self.comb_pos + 1) % self.comb_n

            # speaker-like band-limit after the effects
            x = self.lp3(self.hp3(x))

            # saturation
            if drive != 1.0:
                x = math.tanh(drive * x) / self.drive_norm

            x *= p["gain"]
            # soft limiter: raises perceived loudness on the small speaker
            x = math.tanh(1.6 * x) * (0.98 / math.tanh(1.6))
            if x > 1.0:
                x = 1.0
            elif x < -1.0:
                x = -1.0
            out[n:n + 2] = int(x * 32767.0).to_bytes(2, "little", signed=True)
            n += 2
        return bytes(out[:n])


def process_pcm(data, preset=DEFAULT_PRESET, sr=SR):
    fx = RobotVoice(preset, sr)
    out = bytearray()
    block = int(sr * 0.02) * 2
    for i in range(0, len(data), block):
        out += fx.process(data[i:i + block])
    return bytes(out)
