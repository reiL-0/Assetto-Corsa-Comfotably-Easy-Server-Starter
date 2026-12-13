"""Assetto Corsa 0x46 car-position kinematics for an 18 Hz line-following bot.

Pure functions, no I/O: speed + curvature + acceleration in, the fields a real client puts in its position packet out
(wheel speeds per wheel, steer, rpm, gear, brake, gas, attitude). Field encodings come from acs.exe `ACClient::sendCarPosition`.
Written by Gemini, reviewed and tested by Claude (see tests/test_kinematics.py).

ponytail: one generic car (CarConfig); per-car gears/steer lock come from the car's data files later. The steer byte scale is unverified against a real client.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

STATUS_BRAKE = 0x10
STATUS_LIGHTS = 0x20
STATUS_DRS = 0x400


def _clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else (hi if x > hi else x)


def wheel_byte(w: float) -> int:
    """Wheel angular speed (rad/s) -> the uint8 of the packet: 100 = still, 20 steps per decade."""
    if w == 0.0:
        return 100
    s = 1.0 if w > 0.0 else -1.0
    return int(_clamp(round(100.0 + s * math.log10(abs(w) + 1.0) * 20.0), 0, 255))


def wheel_omega(b: int) -> float:
    """The inverse: uint8 -> rad/s."""
    d = _clamp(b, 0, 255) - 100
    if d == 0:
        return 0.0
    return math.copysign(10.0 ** (abs(d) / 20.0) - 1.0, d)


@dataclass(frozen=True, slots=True)
class CarConfig:
    wheelbase: float = 2.6
    track: float = 1.5
    wheel_r: float = 0.33
    steer_ratio: float = 12.0
    steer_lock: float = 450.0   # steering wheel lock, degrees
    gear_ratios: tuple[float, ...] = (3.5, 2.4, 1.8, 1.4, 1.15, 0.95)
    final_drive: float = 3.8
    rpm_idle: float = 1000.0
    rpm_max: float = 7500.0
    rpm_shift: float = 7000.0
    shift_cut_s: float = 0.15


@dataclass(frozen=True, slots=True)
class Frame:
    yaw_rate: float
    pitch: float
    roll: float
    wheel_bytes: tuple[int, int, int, int]   # FL, FR, RL, RR
    steer_byte: int
    front_wheel_byte: int
    rpm: int
    gear: int   # 0 = R, 1 = N, 2 = 1st ...
    brake: bool
    gas: int    # 0..255

    def status_bits(self, *, lights: bool = False, drs: bool = False) -> int:
        return (STATUS_BRAKE if self.brake else 0) | (STATUS_LIGHTS if lights else 0) | (STATUS_DRS if drs else 0)


def wheel_omegas(speed: float, kappa: float, a_long: float, cfg: CarConfig) -> tuple[float, float, float, float]:
    """(FL, FR, RL, RR) rad/s; + kappa = left turn, so the right wheels are the outer ones."""
    half_tk = 0.5 * cfg.track * kappa
    w_l = speed * (1.0 - half_tk) / cfg.wheel_r
    w_r = speed * (1.0 + half_tk) / cfg.wheel_r
    f_scale = 1.0 - _clamp((-a_long - 1.5) * 0.015, 0.0, 0.15)   # the fronts turn a little slower under heavy braking
    return (w_l * f_scale, w_r * f_scale, w_l, w_r)


@dataclass(slots=True)
class Kinematics:
    cfg: CarConfig = field(default_factory=CarConfig)
    gear: int = 1
    shift_timer: float = 0.0

    def _raw_rpm(self, speed: float, ratio: float) -> float:
        return abs(speed) / self.cfg.wheel_r * ratio * self.cfg.final_drive * (30.0 / math.pi)

    def step(self, dt: float, speed: float, a_long: float, kappa: float, slope: float = 0.0) -> Frame:
        c = self.cfg
        self.shift_timer = max(0.0, self.shift_timer - max(0.0, dt))
        max_gear = len(c.gear_ratios) + 1
        if speed < -0.1:
            self.gear = 0
            raw_rpm = self._raw_rpm(speed, c.gear_ratios[0])
        elif speed < 0.2 and a_long <= 0.1:
            self.gear = 1
            raw_rpm = c.rpm_idle
        else:
            if self.gear < 2:
                self.gear = 2
            raw_rpm = self._raw_rpm(speed, c.gear_ratios[self.gear - 2])
            if self.shift_timer <= 0.0:
                if raw_rpm >= c.rpm_shift and self.gear < max_gear:
                    self.gear += 1
                    self.shift_timer = c.shift_cut_s
                    raw_rpm = self._raw_rpm(speed, c.gear_ratios[self.gear - 2])
                elif (self.gear > 2 and raw_rpm < 0.55 * c.rpm_shift
                      and self._raw_rpm(speed, c.gear_ratios[self.gear - 3]) < 0.9 * c.rpm_shift):
                    self.gear -= 1
                    self.shift_timer = c.shift_cut_s
                    raw_rpm = self._raw_rpm(speed, c.gear_ratios[self.gear - 2])
        rpm = int(round(_clamp(raw_rpm, max(1.0, c.rpm_idle), min(16000.0, c.rpm_max))))

        yaw_rate = speed * kappa
        pitch = slope - 0.01 * a_long
        roll = _clamp(-0.004 * speed * speed * kappa, -0.07, 0.07)

        max_delta = math.radians(c.steer_lock / c.steer_ratio)
        delta = _clamp(math.atan(c.wheelbase * kappa), -max_delta, max_delta)
        steer_deg = math.degrees(delta) * c.steer_ratio
        steer_byte = int(_clamp(int(steer_deg), -127, 127)) + 127
        front_wheel_byte = int(_clamp(round(delta * 2.0 * 57.2958), -127, 127)) + 127

        ws = wheel_omegas(speed, kappa, a_long, c)
        brake = a_long < -1.5
        if brake or self.shift_timer > 0.0 or self.gear == 1:
            gas_norm = 0.0
        else:
            drag = 0.0004 * speed * speed + 9.81 * math.sin(slope)
            gas_norm = _clamp((a_long + drag) / 3.0, 0.0, 1.0)
        return Frame(yaw_rate, pitch, roll, tuple(wheel_byte(w) for w in ws), steer_byte, front_wheel_byte, rpm, self.gear, brake,
                     int(round(gas_norm * 255.0)))
