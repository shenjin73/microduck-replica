"""Pure-Python version of robot_voice.py (no numpy/scipy).

Same effect chain, intended for the Zero 3W where numpy may not be installed.
24 kHz mono s16le; process 20 ms blocks and keep state between blocks.
"""
from __future__ import annotations

import math

SR = 24000

PRESETS = {
    "light": dict(ring_hz=40.0, ring=0.28, bits=10, hold=1,
                  comb_ms=0.0, comb_fb=0.0, comb_mix=0.0,
                  hp=120.0, lp=7000.0, drive=1.0, gain=1.5),
    "standard": dict(ring_hz=55.0, ring=0.55, bits=10, hold=1,
                     comb_ms=3.2, comb_fb=0.30, comb_mix=0.28,
                     hp=200.0, lp=5500.0, drive=1.2, gain=1.0),
    "heavy": dict(ring_hz=30.0, ring=0.70, bits=6, hold=3,
                  comb_ms=4.1, comb_fb=0.42, comb_mix=0.34,
                  hp=300.0, lp=4000.0, drive=2.1, gain=1.45),
}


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
    def __init__(self, preset="standard", sr=SR):
        p = PRESETS[preset]
        self.p, self.sr = p, sr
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
            v = int(x * 32767.0)
            out[n:n + 2] = v.to_bytes(2, "little", signed=True)
            n += 2
        return bytes(out[:n])


def process_pcm(data, preset="standard", sr=SR):
    fx = RobotVoice(preset, sr)
    out = bytearray()
    block = int(sr * 0.02) * 2
    for i in range(0, len(data), block):
        out += fx.process(data[i:i + block])
    return bytes(out)
