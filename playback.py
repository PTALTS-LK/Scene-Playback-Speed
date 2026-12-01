"""Smooth VSE / timeline playback speed.

Picture is a wall-clock timer. Audio keeps pitch via TD-PSOLA (YouTube /
VLC style). Older Blender falls back to handle.pitch (chipmunk).
"""

from __future__ import annotations

import os
import time

import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, FloatProperty, IntProperty, PointerProperty
from bpy.types import Operator, PropertyGroup

from . import compat

SPEED_STEP = 0.25
SPEED_MIN = 0.25
SPEED_MAX = 4.0
PERCENT_MIN = 25.0
PERCENT_MAX = 400.0

_TAKEOVER_DELAY = 0.05
_IDLE_INTERVAL = 0.25
_PLAY_INTERVAL = 0.008

_updating_props = False
_header_draw_funcs = []
_takeover_guard = False
_in_tick = False
_addon_alive = False
_timer_started = False
_hold_ticks = False
_native_resume_pending = False
_paused = False
_op_epoch = 0
_prefetch_queued = {}
_prefetch_timer_on = False

_player = {
    "playing": False,
    "reverse": False,
    "speed": 1.0,
    "fps": 24.0,
    "scene_ptr": None,
    "frame0": 0,
    "t0": 0.0,
    "handles": [],
    "device": None,
    "orig_use_audio": None,
    "orig_use_audio_scrub": None,
    "orig_audio_volume": None,
    "audio_key": frozenset(),
    "audio_arm_t": 0.0,
    "prefetch_token": 0,
    "pending": None,
    "pending_cut": None,
    "slice_job": None,
    "slice_wall": 0.0,
    "await_key": None,
    "need_followup": None,
    "scrubbing": False,
    "layout_sig": None,
    "layout_settle_t": None,
}


def _settings(scene):
    return scene.vse_speed


def _clamp_speed(value):
    return max(SPEED_MIN, min(SPEED_MAX, float(value)))


def _snap_speed(value):
    snapped = round(float(value) / SPEED_STEP) * SPEED_STEP
    return _clamp_speed(snapped)


def _is_native_playing(context=None):
    try:
        if context is not None:
            screen = getattr(context, "screen", None)
            if screen is not None:
                return bool(getattr(screen, "is_animation_playing", False))
        wm = bpy.context.window_manager
        for window in wm.windows:
            screen = window.screen
            if screen is not None and getattr(screen, "is_animation_playing", False):
                return True
    except Exception:
        return False
    return False


def is_custom_playing():
    return bool(_player["playing"])


def _resolve_scene():
    ptr = _player.get("scene_ptr")
    if ptr:
        try:
            for scene in bpy.data.scenes:
                if scene.as_pointer() == ptr:
                    return scene
        except Exception:
            pass
    try:
        return bpy.context.scene
    except Exception:
        return None


def _frame_range(scene):
    if scene.use_preview_range:
        return int(scene.frame_preview_start), int(scene.frame_preview_end)
    return int(scene.frame_start), int(scene.frame_end)


def _should_loop(scene):
    mode = getattr(scene, "playback_loop_mode", None)
    if mode in {"NONE", "PLAYONCE", "PLAY_ONCE", "ONCE"}:
        return False
    return True


def _redraw_editors():
    try:
        wm = bpy.context.window_manager
        if wm is None:
            return
        for window in wm.windows:
            screen = window.screen
            if screen is None:
                continue
            for area in screen.areas:
                if area.type in {
                    "SEQUENCE_EDITOR",
                    "DOPESHEET_EDITOR",
                    "GRAPH_EDITOR",
                    "NLA_EDITOR",
                    "VIEW_3D",
                    "IMAGE_EDITOR",
                }:
                    area.tag_redraw()
    except Exception:
        pass


def _cancel_native():
    try:
        wm = bpy.context.window_manager
        if wm is None:
            return
        for window in wm.windows:
            screen = window.screen
            if screen is None:
                continue
            override = {
                "window": window,
                "screen": screen,
                "scene": getattr(window, "scene", None) or bpy.context.scene,
            }
            try:
                with bpy.context.temp_override(**override):
                    bpy.ops.screen.animation_cancel(restore_frame=False)
            except Exception:
                try:
                    bpy.ops.screen.animation_cancel(restore_frame=False)
                except Exception:
                    pass
            break
    except Exception:
        pass
    return None


def _play_was_reverse():
    try:
        op = bpy.context.window_manager.operators[-1]
        if op.bl_idname in {"SCREEN_OT_animation_play", "screen.animation_play"}:
            return bool(op.properties.get("reverse", False))
    except Exception:
        return False
    return False


def _mute_scene_audio(scene, mute):
    """Silence Blender's own sequencer audio. frame_set every tick would
    otherwise mix original snippets on top of the stretched voice (tin).
    """
    if scene is None:
        return
    try:
        if mute:
            if _player.get("orig_use_audio") is None and hasattr(scene, "use_audio"):
                _player["orig_use_audio"] = bool(scene.use_audio)
            if _player.get("orig_use_audio_scrub") is None and hasattr(scene, "use_audio_scrub"):
                _player["orig_use_audio_scrub"] = bool(scene.use_audio_scrub)
            if _player.get("orig_audio_volume") is None and hasattr(scene, "audio_volume"):
                _player["orig_audio_volume"] = float(scene.audio_volume)
            if hasattr(scene, "use_audio"):
                scene.use_audio = False
            if hasattr(scene, "use_audio_scrub"):
                scene.use_audio_scrub = False
            if hasattr(scene, "audio_volume"):
                scene.audio_volume = 0.0
        else:
            if _player.get("orig_use_audio") is not None and hasattr(scene, "use_audio"):
                scene.use_audio = bool(_player["orig_use_audio"])
            if _player.get("orig_use_audio_scrub") is not None and hasattr(scene, "use_audio_scrub"):
                scene.use_audio_scrub = bool(_player["orig_use_audio_scrub"])
            if _player.get("orig_audio_volume") is not None and hasattr(scene, "audio_volume"):
                scene.audio_volume = float(_player["orig_audio_volume"])
            _player["orig_use_audio"] = None
            _player["orig_use_audio_scrub"] = None
            _player["orig_audio_volume"] = None
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Audio: stretch once per arm. No per-frame seeking (that doubled the speed).
# ---------------------------------------------------------------------------

_can_keep_pitch = None


def _keep_pitch_available():
    global _can_keep_pitch
    if _can_keep_pitch is not None:
        return _can_keep_pitch
    try:
        import aud
        _can_keep_pitch = hasattr(aud.Sound, "timeStretchPitchScale")
    except Exception:
        _can_keep_pitch = False
    return _can_keep_pitch


def _period_at(mono, sr, center):
    """Local pitch period in samples, or None if unvoiced.

    YIN (CMND): autocorrelation often peaks at T/2 and raises pitch
    (chipmunk + tin comb). YIN takes the smallest tau that actually
    matches a glottal cycle.
    """
    import numpy as np

    min_p = max(16, int(sr / 280.0))
    max_p = min(int(sr / 70.0), max(32, mono.shape[0] // 4))
    half = max(max_p * 2 + 8, int(sr * 0.04))
    lo = max(0, int(center) - half // 2)
    hi = min(int(mono.shape[0]), lo + half)
    if hi - lo < max_p + min_p + 8:
        return None
    w = np.asarray(mono[lo:hi], dtype=np.float32)
    w = w - float(w.mean())
    corr = np.correlate(w, w, mode="full")
    mid = corr.shape[0] // 2
    if mid + max_p >= corr.shape[0]:
        return None
    r = corr[mid : mid + max_p + 1].astype(np.float64)
    r0 = float(r[0])
    if r0 <= 1e-12:
        return None
    d = np.maximum(0.0, r0 - r)
    csum = np.cumsum(d)
    tau = np.arange(d.shape[0], dtype=np.float64)
    cmnd = np.ones_like(d)
    cmnd[1:] = np.where(
        csum[1:] > 1e-12,
        d[1:] * tau[1:] / np.maximum(csum[1:], 1e-12),
        1.0,
    )
    thresh = 0.15
    tau0 = None
    for t in range(min_p, max_p + 1):
        if cmnd[t] < thresh:
            while t + 1 <= max_p and cmnd[t + 1] < cmnd[t]:
                t += 1
            tau0 = t
            break
    if tau0 is None:
        seg = cmnd[min_p : max_p + 1]
        t = min_p + int(np.argmin(seg))
        if float(cmnd[t]) > 0.42:
            return None
        tau0 = t
    if min_p < tau0 < max_p:
        a = float(cmnd[tau0 - 1])
        b = float(cmnd[tau0])
        c = float(cmnd[tau0 + 1])
        denom = a - 2.0 * b + c
        if abs(denom) > 1e-12:
            delta = 0.5 * (a - c) / denom
            if abs(delta) <= 1.0:
                return float(tau0) + delta
    return float(tau0)


def _estimate_period(mono, sample_rate):
    """Median pitch period (70–280 Hz). None if not voiced."""
    import numpy as np

    sr = float(sample_rate)
    hop = max(64, int(sr * 0.04))
    limit = int(mono.shape[0])
    step = max(hop, limit // 8) if limit > hop else hop
    peaks = []
    pos = 0
    while pos + hop <= limit:
        p = _period_at(mono, sr, pos + hop // 2)
        if p is not None:
            peaks.append(p)
        pos += step
        if len(peaks) >= 8:
            break
    if not peaks:
        return None
    min_p = max(16, int(sr / 280.0))
    return max(min_p, int(round(float(np.median(peaks)))))


def _period_contour(mono, sr, fallback):
    """Smoothed F0 along the source. Unvoiced holds the last period.

    A single period for the whole slice imposes a comb — that was the
    leftover robot / tin. Window size still follows this slowly so it
    does not jump between 6 ms and 2 periods (that blubbered at 3×).
    """
    import numpy as np

    hop = max(64, int(sr * 0.025))
    n = int(mono.shape[0])
    count = max(1, (n - 1) // hop)
    out = np.empty(count, dtype=np.float32)
    min_p = max(16, int(sr / 280.0))
    max_p = min(int(sr / 70.0), max(32, n // 4))
    last = float(fallback) if fallback else 0.0
    for i in range(count):
        p = _period_at(mono, sr, i * hop + hop // 2)
        if p is not None:
            p = float(p)
            if last > 0.0:
                if abs(p * 2.0 - last) < abs(p - last) * 0.7:
                    p *= 2.0
                elif abs(p * 0.5 - last) < abs(p - last) * 0.7:
                    p *= 0.5
                p = max(float(min_p), min(float(max_p), p))
                last = 0.7 * last + 0.3 * p
            else:
                last = max(float(min_p), min(float(max_p), p))
        out[i] = last if last > 0.0 else float(min_p * 2)
    if last <= 0.0 and fallback:
        out[:] = float(fallback)
    return hop, out


def _hann_periodic(win):
    import numpy as np

    n = np.arange(win, dtype=np.float32)
    return (0.5 - 0.5 * np.cos(2.0 * np.pi * n / max(win, 1)))[:, None]


def _psola_grains(x, marks, speed, sr, contour, contour_hop, fallback):
    """Pitch-synchronous grains. `marks` is the signal used to find pulses."""
    import numpy as np

    n_in, channels = x.shape
    n_out = max(64, int(round(n_in / speed)))
    max_p = min(int(sr / 70.0), max(32, n_in // 4))
    max_win = max_p * 2 + 16
    y = np.zeros((n_out + max_win, channels), dtype=np.float32)
    wsum = np.zeros((n_out + max_win, 1), dtype=np.float32)
    windows = {}
    out_pos = 0
    prev = None
    default_hop = max(24, int(fallback) if fallback else int(round(sr * 0.008)))
    mono = np.asarray(marks, dtype=np.float32).reshape(-1)

    while out_pos < n_out:
        target = int(round(out_pos * speed))
        if target >= n_in - 32:
            break
        if contour is not None:
            fi = min(int(contour.shape[0]) - 1, max(0, target // contour_hop))
            hop_out = max(24, min(max_p, int(round(float(contour[fi])))))
        else:
            hop_out = default_hop
        win = hop_out * 2
        if win % 2:
            win += 1
        search = max(4, hop_out // 8)
        if target + win > n_in or out_pos + win > y.shape[0]:
            break
        half = max(4, hop_out // 3)
        lo_p = max(0, target - half)
        hi_p = min(n_in, target + half + 1)
        if hi_p > lo_p + 4:
            peak = lo_p + int(np.argmax(np.abs(mono[lo_p:hi_p])))
            chosen = peak - win // 2
        else:
            chosen = target
        ol = win - hop_out
        if prev is not None and prev.shape[0] == ol and ol > 16:
            lo = max(0, chosen - search)
            hi = min(n_in - ol, chosen + search)
            if hi > lo:
                corr = np.correlate(mono[lo : hi + ol], prev, mode="valid")
                if corr.size:
                    expected = float(chosen - lo)
                    sigma = max(2.5, search * 0.28)
                    idx = np.arange(corr.size, dtype=np.float32)
                    bias = np.exp(-0.5 * ((idx - expected) / sigma) ** 2)
                    chosen = lo + int(np.argmax(corr * bias))
        chosen = max(0, min(n_in - win, chosen))
        window = windows.get(win)
        if window is None:
            window = _hann_periodic(win)
            windows[win] = window
        y[out_pos : out_pos + win] += x[chosen : chosen + win] * window
        wsum[out_pos : out_pos + win] += window
        prev = mono[chosen + hop_out : chosen + win]
        if prev.shape[0] < 16:
            break
        out_pos += hop_out

    y = y[:n_out]
    wsum = np.maximum(wsum[:n_out], 1e-4)
    return y / wsum


def _fade_peak(y, sr, speed):
    import numpy as np

    fade_s = 0.008
    fade = min(int(sr * fade_s), max(6, y.shape[0] // 20))
    if fade > 4:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)[:, None]
        y[:fade] *= ramp
        y[-fade:] *= ramp[::-1]
    peak = float(np.max(np.abs(y))) if y.size else 0.0
    if peak > 1.0:
        y *= 0.95 / peak
    return y


def _lp_f0(mono, sr, cutoff=450.0):
    """Moving-average lowpass so YIN tracks F0, not F1 (tin / chipmunk)."""
    import numpy as np

    k = max(7, int(round(float(sr) / float(cutoff))))
    if k % 2 == 0:
        k += 1
    kern = np.ones(k, dtype=np.float32) / float(k)
    return np.convolve(np.asarray(mono, dtype=np.float32), kern, mode="same")


def _sola_stretch(x, speed, sr):
    """One grain at a time, 4 ms splice — not 50 % dual-voice mix.

    50 % OLA stacked two consecutive snippets (same voice, slightly
    different formants). Slow speech hid it; fast speech sounded like
    two tones taking turns. YouTube 2× does that mix; we do not have to.
    """
    import numpy as np

    fade = max(36, int(round(sr * 0.008)))
    sp = float(speed)
    if sp < 0.98:
        # Slowdown copies grains. A ~7 ms source hop was a flanger (tin
        # at 0.5×/0.25×). ~10 ms is near speech F0, not a metal comb.
        hop_in = max(48, int(round(sr * 0.010)))
        hop_out = max(hop_in + 8, int(round(hop_in / max(sp, 0.2))))
        win = hop_out + fade
    elif sp >= 2.75:
        win = max(fade * 3, int(round(sr * 0.017)))
        hop_out = max(fade + 8, win - fade)
    elif sp >= 2.4:
        win = max(fade * 3, int(round(sr * 0.020)))
        hop_out = max(fade + 8, win - fade)
    else:
        win = max(fade * 3, int(round(sr * 0.022)))
        hop_out = max(fade + 8, win - fade)
    if win % 2:
        win += 1
    n_in, channels = x.shape
    n_out = max(win, int(round(n_in / speed)))
    y = np.zeros((n_out + win, channels), dtype=np.float32)
    wsum = np.zeros((n_out + win, 1), dtype=np.float32)
    window = _hann_periodic(win)
    out_pos = 0
    while out_pos < n_out:
        target = int(round(out_pos * speed))
        if target + win > n_in or out_pos + win > y.shape[0]:
            break
        chosen = max(0, min(n_in - win, target))
        y[out_pos : out_pos + win] += x[chosen : chosen + win] * window
        wsum[out_pos : out_pos + win] += window
        out_pos += hop_out
        if (out_pos // hop_out) % 40 == 0:
            time.sleep(0)
    y = y[:n_out]
    wsum = np.maximum(wsum[:n_out], 1e-4)
    return y / wsum


def _wsola_stretch(data, speed, sample_rate):
    """Pitch-preserving stretch (WSOLA). Rubberband is fallback only."""
    import numpy as np

    x = np.asarray(data, dtype=np.float32)
    if x.ndim == 1:
        x = x[:, None]
    n_in, _channels = x.shape
    speed = max(0.25, min(4.0, float(speed)))
    if n_in < 64 or abs(speed - 1.0) < 0.02:
        return x
    sr = float(sample_rate) or 48000.0
    return _fade_peak(_sola_stretch(x, speed, sr), sr, speed)


def _time_stretch_keep_pitch(sound, speed):
    """Rubberband on an already-decoded buffer. Formants on; CONSISTENT
    quality (HIGH plus stacked threads was stalling the PC at 4×).
    """
    if sound is None or abs(float(speed) - 1.0) < 0.001:
        return sound
    if not _keep_pitch_available():
        return None
    try:
        import aud
        quality = getattr(aud, "STRETCHER_QUALITY_CONSISTENT", 2)
        return sound.timeStretchPitchScale(
            1.0 / float(speed),
            1.0,
            quality,
            True,
        )
    except Exception:
        return None


_STRETCH_SLICE = 2.0
_SLICE_XFADE = 0.008


def _first_slice_sec(speed):
    if float(speed) >= 2.75:
        return 1.6
    return 2.0


def _is_stretch_speed(speed):
    return _keep_pitch_available() and abs(float(speed) - 1.0) > 0.001


def _continue_slice_sec(speed):
    if float(speed) >= 2.75:
        return 1.5
    return _STRETCH_SLICE


def _cut_prefetch_sec(speed):
    if float(speed) >= 2.75:
        return 1.5
    return 2.0


def _decode_slice_numpy(raw, orig, src_end, max_sec=None):
    span = _STRETCH_SLICE if max_sec is None else float(max_sec)
    span = min(max(0.2, span), 2.0)
    end = min(float(src_end), float(orig) + span)
    if end <= orig + 0.01:
        return None, 48000.0, end
    try:
        piece = raw.limit(max(0.0, orig), end)
    except Exception:
        return None, 48000.0, end
    try:
        piece = piece.rechannel(1)
    except Exception:
        pass
    try:
        piece = piece.cache()
    except Exception:
        pass
    rate = 48000.0
    try:
        specs = getattr(piece, "specs", None)
        if specs:
            rate = float(specs[0]) or rate
        data = piece.data()
    except Exception:
        return None, rate, end
    return data, rate, end


def _numpy_to_sound(data, rate):
    import numpy as np
    import aud

    stretched = np.ascontiguousarray(data, dtype=np.float32)
    if stretched.ndim == 1:
        stretched = stretched[:, None]
    return aud.Sound.buffer(stretched, float(rate))


def _rubberband_numpy(data, rate, speed):
    """Stretch a decoded buffer only — never the whole sound file."""
    import numpy as np
    import aud

    buf = np.ascontiguousarray(data, dtype=np.float32)
    if buf.ndim == 1:
        buf = buf[:, None]
    sound = aud.Sound.buffer(buf, float(rate))
    stretched = _time_stretch_keep_pitch(sound, speed)
    if stretched is None:
        return None
    try:
        stretched = stretched.cache()
    except Exception:
        pass
    try:
        out = stretched.data()
    except Exception:
        return None
    if out is None or not getattr(out, "size", 0):
        return None
    out = np.ascontiguousarray(out, dtype=np.float32)
    if out.ndim == 1:
        out = out[:, None]
    n_expect = max(64, int(round(buf.shape[0] / max(float(speed), 0.001))))
    if out.shape[0] > n_expect + 64:
        out = out[:n_expect]
    return out


def _stretch_to_numpy(raw, orig, src_end, speed, max_sec=None):
    """Decode a short slice, WSOLA first. Rubberband only if that fails."""
    data, rate, end = _decode_slice_numpy(raw, orig, src_end, max_sec=max_sec)
    if data is None or not getattr(data, "size", 0):
        return None, 48000.0, end
    try:
        return _wsola_stretch(data, speed, rate), rate, end
    except Exception:
        pass
    try:
        rb = _rubberband_numpy(data, rate, speed)
        if rb is not None:
            return rb, rate, end
    except Exception:
        pass
    return None, rate, end


def _stretched_slice(raw, orig, src_end, speed, max_sec=None):
    data, rate, _end = _stretch_to_numpy(raw, orig, src_end, speed, max_sec=max_sec)
    if data is not None and getattr(data, "size", 0):
        try:
            return _numpy_to_sound(data, rate)
        except Exception:
            pass
    return None


def _bump_prefetch():
    _player["prefetch_token"] = int(_player.get("prefetch_token") or 0) + 1
    _player["pending"] = None
    _player["pending_cut"] = None
    _player["slice_job"] = None
    _player["slice_wall"] = 0.0
    _player["await_key"] = None
    _player["need_followup"] = None
    _player["layout_settle_t"] = None
    _prefetch_queued.clear()


def _find_next_sound_strip(scene, after_frame):
    """Next sound that starts at/after this timeline frame. Never wrap to 0."""
    if after_frame is None or float(after_frame) <= 0.0:
        return None
    best = None
    best_start = None
    after = float(after_frame)
    for strip in _iter_sound_strips(scene):
        try:
            start = float(compat.strip_start(strip))
        except Exception:
            continue
        if start + 0.5 < after:
            continue
        if best_start is None or start < best_start:
            best = strip
            best_start = start
    return best


def _pop_prefetch_job():
    if "pending" in _prefetch_queued:
        return _prefetch_queued.pop("pending")
    if _prefetch_queued:
        slot = next(iter(_prefetch_queued))
        return _prefetch_queued.pop(slot)
    return None


def _run_prefetch_job(job):
    if job["token"] != _player.get("prefetch_token") or not _player.get("playing"):
        return
    try:
        import aud
        raw = aud.Sound(job["path"])
        data, rate, end = _stretch_to_numpy(
            raw,
            job["orig"],
            job["src_end"],
            job["speed"],
            max_sec=job.get("max_sec"),
        )
        if data is None or not getattr(data, "size", 0):
            return
        if job["token"] != _player.get("prefetch_token") or not _player.get("playing"):
            return
        try:
            sound = _numpy_to_sound(data, rate)
        except Exception:
            sound = None
        _player[job["slot"]] = {
            "sound": sound,
            "data": None if sound is not None else data,
            "rate": rate,
            "orig": job["orig"],
            "end": end,
            "path": job["path"],
            "src_end": job["src_end"],
            "speed": job["speed"],
            "volume": job["volume"],
            "s1": job.get("s1"),
            "ptr": job.get("ptr"),
        }
    except Exception:
        return


def _prefetch_timer():
    """Prepare the next audio slice on Blender's timer (main thread)."""
    global _prefetch_timer_on
    if not _addon_alive or not _player.get("playing"):
        _prefetch_queued.clear()
        _prefetch_timer_on = False
        return None
    job = _pop_prefetch_job()
    if job is None:
        _prefetch_timer_on = False
        return None
    _run_prefetch_job(job)
    if _prefetch_queued and _addon_alive and _player.get("playing"):
        return 0.02
    _prefetch_timer_on = False
    return None


def _ensure_prefetch_timer():
    global _prefetch_timer_on
    if _prefetch_timer_on:
        is_reg = getattr(bpy.app.timers, "is_registered", None)
        if callable(is_reg) and is_reg(_prefetch_timer):
            return
    try:
        bpy.app.timers.register(
            _prefetch_timer, persistent=True, first_interval=0.04
        )
        _prefetch_timer_on = True
    except Exception:
        _prefetch_timer_on = False


def _schedule_prefetch(
    path, orig, src_end, speed, volume, s1=None, slot="pending", max_sec=None, ptr=None
):
    token = int(_player.get("prefetch_token") or 0)
    if not path or orig >= src_end - 0.02:
        return
    _prefetch_queued[slot] = {
        "token": token,
        "path": path,
        "orig": orig,
        "src_end": src_end,
        "speed": speed,
        "volume": volume,
        "s1": s1,
        "slot": slot,
        "max_sec": max_sec,
        "ptr": ptr,
    }
    _ensure_prefetch_timer()


def _has_cut_job():
    return _player.get("pending_cut") is not None or "pending_cut" in _prefetch_queued


def _has_pending_job():
    return _player.get("pending") is not None or "pending" in _prefetch_queued


def _schedule_next_strip(speed):
    job = _player.get("slice_job") or {}
    s1 = job.get("s1")
    if s1 is None:
        return
    scene = _resolve_scene()
    if scene is None:
        return
    fps = max(float(_player.get("fps") or compat.scene_fps(scene)), 0.001)
    nxt = _find_next_sound_strip(scene, float(s1))
    if nxt is None:
        return
    n0 = float(compat.strip_start(nxt))
    n1 = float(compat.strip_end(nxt))
    trim = _strip_trim_seconds(nxt, fps)
    nend = trim + (n1 - n0) / fps
    npath = compat.strip_filepath(nxt)
    nvol = float(getattr(nxt, "volume", 1.0) or 1.0)
    _schedule_prefetch(
        npath,
        trim,
        nend,
        speed,
        nvol,
        s1=n1,
        slot="pending_cut",
        max_sec=_cut_prefetch_sec(speed),
        ptr=nxt.as_pointer(),
    )


def _schedule_upcoming_from_frame(scene, frame, speed):
    """Prefetch the next sound after a gap. Start-in-gap used to stay silent."""
    nxt = _find_next_sound_strip(scene, float(frame) + 0.5)
    if nxt is None:
        return
    fps = max(float(_player.get("fps") or compat.scene_fps(scene)), 0.001)
    n0 = float(compat.strip_start(nxt))
    n1 = float(compat.strip_end(nxt))
    if n1 <= n0:
        return
    trim = _strip_trim_seconds(nxt, fps)
    nend = trim + (n1 - n0) / fps
    npath = compat.strip_filepath(nxt)
    nvol = float(getattr(nxt, "volume", 1.0) or 1.0)
    _schedule_prefetch(
        npath,
        trim,
        nend,
        speed,
        nvol,
        s1=n1,
        slot="pending_cut",
        max_sec=_cut_prefetch_sec(speed),
        ptr=nxt.as_pointer(),
    )


def _schedule_current_from_frame(scene, frame, speed):
    """Queue the strip under the playhead (entering from a gap)."""
    fps = max(float(_player.get("fps") or compat.scene_fps(scene)), 0.001)
    for strip in _iter_sound_strips(scene):
        try:
            s0 = float(compat.strip_start(strip))
            s1 = float(compat.strip_end(strip))
            if frame < s0 or frame >= s1 or s1 <= s0:
                continue
            sound = getattr(strip, "sound", None)
            if sound is None:
                continue
            path = compat.strip_filepath(strip)
            trim = _strip_trim_seconds(strip, fps)
            src_end = trim + (s1 - s0) / fps
            orig = trim + (frame - s0) / fps
            if src_end <= orig + 0.001 or not path:
                continue
            volume = float(getattr(strip, "volume", 1.0) or 1.0)
            _schedule_prefetch(
                path,
                orig,
                src_end,
                speed,
                volume,
                s1=s1,
                slot="pending",
                max_sec=_cut_prefetch_sec(speed),
                ptr=strip.as_pointer(),
            )
            return
        except Exception:
            continue


def _schedule_followup(speed):
    job = _player.get("slice_job") or {}
    path = job.get("path") or ""
    next_orig = float(job.get("next_orig") or 0.0)
    src_end = float(job.get("src_end") or 0.0)
    volume = float(job.get("volume") or 1.0)
    s1 = job.get("s1")
    if path and next_orig < src_end - 0.02:
        _schedule_prefetch(
            path,
            next_orig,
            src_end,
            speed,
            volume,
            s1=s1,
            slot="pending",
            max_sec=_continue_slice_sec(speed),
            ptr=job.get("ptr"),
        )
    _schedule_next_strip(speed)


def _replace_handle(device, sound, volume, pitch=1.0):
    """Exactly one playing handle. Stops leftovers that were stacking at cuts."""
    for handle in list(_player.get("handles") or []):
        try:
            handle.stop()
        except Exception:
            pass
    _player["handles"] = []
    handle = device.play(sound)
    try:
        handle.keep = False
    except Exception:
        pass
    try:
        handle.volume = float(volume or 1.0)
    except Exception:
        pass
    try:
        handle.pitch = float(pitch)
    except Exception:
        pass
    _player["handles"] = [handle]
    return handle


def _play_pending(device, slot="pending"):
    pending = _player.get(slot)
    _player[slot] = None
    if slot == "pending_cut":
        _player["pending"] = None
    if not pending:
        return False
    if abs(float(pending.get("speed") or 0) - float(_player.get("speed") or 0)) > 0.02:
        return False
    sound = pending.get("sound")
    if sound is None:
        data = pending.get("data")
        if data is None:
            return False
        try:
            sound = _numpy_to_sound(data, pending["rate"])
        except Exception:
            return False
    try:
        _replace_handle(device, sound, pending.get("volume"))
    except Exception:
        return False
    wall = (float(pending.get("end") or 0.0) - float(pending.get("orig") or 0.0))
    wall /= max(float(pending.get("speed") or 1.0), 0.001)
    _player["slice_wall"] = wall
    _player["audio_arm_t"] = time.perf_counter()
    _player["slice_job"] = {
        "path": pending.get("path") or "",
        "next_orig": float(pending.get("end") or 0.0),
        "src_end": float(pending.get("src_end") or 0.0),
        "speed": float(pending.get("speed") or 1.0),
        "volume": float(pending.get("volume") or 1.0),
        "s1": pending.get("s1"),
        "ptr": pending.get("ptr"),
    }
    # Do not stretch the next slice on this video tick — that GIL hitch
    # was the playhead twitch every few seconds.
    _player["need_followup"] = float(pending.get("speed") or 1.0)
    _player["await_key"] = None
    return True


def _get_device():
    if _player["device"] is not None:
        return _player["device"]
    try:
        import aud
        _player["device"] = aud.Device()
        return _player["device"]
    except Exception:
        return None


def _raw_sound(sound_db):
    """File-backed sound at original rate — not a factory that may already be scaled."""
    if sound_db is None:
        return None
    try:
        import aud
    except ImportError:
        return None
    path = getattr(sound_db, "filepath", "") or ""
    try:
        path = bpy.path.abspath(path)
    except Exception:
        path = ""
    if path and os.path.isfile(path):
        try:
            return aud.Sound(path)
        except Exception:
            pass
    factory = getattr(sound_db, "factory", None)
    if factory is not None:
        return factory
    return None


def _strip_trim_seconds(strip, fps):
    """Seconds into the source file at the strip's left handle.

    After cuts, Blender 5.x may store the skip in content_trim_start *or*
    as content_start sitting left of the visible handle. Use the larger.
    """
    fps = max(float(fps), 0.001)
    s0 = float(compat.strip_start(strip))
    trim_frames = 0.0
    for attr in ("content_trim_start", "animation_offset_start"):
        if hasattr(strip, attr):
            try:
                trim_frames = max(trim_frames, float(getattr(strip, attr) or 0))
            except Exception:
                pass
    if hasattr(strip, "content_start"):
        try:
            trim_frames = max(trim_frames, s0 - float(strip.content_start))
        except Exception:
            pass
    try:
        extra = float(getattr(strip, "sound_offset", 0.0) or 0.0)
    except Exception:
        extra = 0.0
    return max(0.0, trim_frames) / fps + extra


def _iter_sound_strips(scene):
    editor = getattr(scene, "sequence_editor", None)
    if editor is None:
        return
    try:
        strips = compat.all_strips(editor)
    except Exception:
        return
    seen = set()
    for strip in strips:
        try:
            if strip.type != "SOUND" or getattr(strip, "mute", False):
                continue
            if getattr(strip, "sound", None) is None:
                continue
            ptr = strip.as_pointer()
            if ptr in seen:
                continue
            seen.add(ptr)
            yield strip
        except Exception:
            continue


def _scene_has_sound(scene):
    """True when the sequencer has audible strips to follow."""
    try:
        for _strip in _iter_sound_strips(scene):
            return True
    except Exception:
        return False
    return False


def _current_sound_key(scene, frame):
    ids = []
    for strip in _iter_sound_strips(scene):
        try:
            if compat.strip_start(strip) <= frame < compat.strip_end(strip):
                ids.append(strip.as_pointer())
        except Exception:
            continue
    return frozenset(ids)


def _stop_audio(drop_device=True):
    for handle in list(_player["handles"]):
        try:
            handle.stop()
        except Exception:
            pass
    _player["handles"] = []
    if drop_device:
        device = _player.get("device")
        if device is not None:
            try:
                device.stopAll()
            except Exception:
                pass
        _bump_prefetch()


def _start_audio_linear(scene, frame, speed, device, fps):
    """1×: play current + delayed future strips. Cuts need no WSOLA."""
    handles = []
    for strip in _iter_sound_strips(scene):
        try:
            s0 = compat.strip_start(strip)
            s1 = compat.strip_end(strip)
            if frame >= s1 or s1 <= s0:
                continue
            sound = _raw_sound(strip.sound)
            if sound is None:
                continue
            trim = _strip_trim_seconds(strip, fps)
            src_end = trim + (s1 - s0) / fps
            if frame >= s0:
                orig = trim + (frame - s0) / fps
                delay = 0.0
            else:
                orig = trim
                delay = (s0 - frame) / fps
            if src_end <= orig + 0.001:
                continue
            try:
                sound = sound.limit(max(0.0, orig), src_end)
            except Exception:
                pass
            if delay > 0.0:
                try:
                    sound = sound.delay(delay)
                except Exception:
                    continue
            handle = device.play(sound)
            try:
                handle.keep = False
            except Exception:
                pass
            try:
                handle.volume = float(getattr(strip, "volume", 1.0) or 1.0)
            except Exception:
                pass
            try:
                handle.pitch = 1.0
            except Exception:
                pass
            handles.append(handle)
        except Exception:
            continue
    _player["handles"] = handles
    _player["audio_key"] = _current_sound_key(scene, frame)
    _player["audio_arm_t"] = time.perf_counter()


def _start_audio(scene, frame, speed, reverse, quick=False):
    """Play sound under the playhead."""
    _stop_audio()
    if reverse or speed <= 0 or not _scene_has_sound(scene):
        _player["audio_key"] = frozenset()
        return
    device = _get_device()
    if device is None:
        _player["audio_key"] = frozenset()
        return
    fps = _player["fps"] or compat.scene_fps(scene)
    fps = max(float(fps), 0.001)
    if not _is_stretch_speed(speed):
        _start_audio_linear(scene, frame, speed, device, fps)
        return
    for strip in _iter_sound_strips(scene):
        try:
            s0 = compat.strip_start(strip)
            s1 = compat.strip_end(strip)
            if frame >= s1 or s1 <= s0 or frame < s0:
                continue
            sound = _raw_sound(strip.sound)
            if sound is None:
                continue
            path = compat.strip_filepath(strip)
            trim = _strip_trim_seconds(strip, fps)
            src_end = trim + (s1 - s0) / fps
            orig = trim + (frame - s0) / fps
            if src_end <= orig + 0.001:
                continue
            first_sec = 0.55 if quick else _first_slice_sec(speed)
            stretched = _stretched_slice(
                sound, orig, src_end, speed, max_sec=first_sec
            )
            if stretched is None:
                continue
            volume = float(getattr(strip, "volume", 1.0) or 1.0)
            try:
                _replace_handle(device, stretched, volume, 1.0)
            except Exception:
                continue
            if path:
                slice_end = min(src_end, orig + first_sec)
                _player["slice_wall"] = (slice_end - orig) / max(float(speed), 0.001)
                _player["slice_job"] = {
                    "path": path,
                    "next_orig": slice_end,
                    "src_end": src_end,
                    "speed": speed,
                    "volume": volume,
                    "s1": s1,
                    "ptr": strip.as_pointer(),
                }
                _player["need_followup"] = float(speed)
            break
        except Exception:
            continue
    _player["audio_key"] = _current_sound_key(scene, frame)
    _player["audio_arm_t"] = time.perf_counter()
    if not _audio_handle_alive() and not _has_cut_job():
        _schedule_upcoming_from_frame(scene, frame, speed)


def _arm_clock(scene, frame):
    _player["t0"] = time.perf_counter()
    _player["frame0"] = int(frame)
    _player["fps"] = compat.scene_fps(scene)


def _target_raw():
    elapsed = time.perf_counter() - _player["t0"]
    delta = elapsed * _player["fps"] * _player["speed"]
    if _player["reverse"]:
        return _player["frame0"] - delta
    return _player["frame0"] + delta


def _player_tick():
    global _in_tick
    if not _player["playing"] or _in_tick or _hold_ticks:
        return
    _in_tick = True
    try:
        scene = _resolve_scene()
        if scene is None:
            _player["playing"] = False
            _stop_audio()
            return
        try:
            screen = bpy.context.screen
            scrubbing = bool(screen is not None and getattr(screen, "is_scrubbing", False))
        except Exception:
            scrubbing = False
        speed = _player["speed"]
        keep_seek = True
        try:
            keep_seek = bool(_settings(scene).keep_playing_on_seek)
        except Exception:
            pass
        if not keep_seek:
            if scrubbing:
                stop_custom()
                return
        elif scrubbing:
            if not _player.get("scrubbing"):
                _player["scrubbing"] = True
                _stop_audio(drop_device=False)
            return

        start, end = _frame_range(scene)
        raw = _target_raw()
        looping = _should_loop(scene)
        if keep_seek:
            try:
                actual = int(scene.frame_current)
            except Exception:
                actual = int(raw)
            fps = max(float(_player.get("fps") or 24.0), 1.0)
            seek_frames = max(16, int(round(fps * max(float(speed), 1.0) * 0.2)))
            if _player.get("scrubbing") or abs(actual - int(raw)) > seek_frames:
                _player["scrubbing"] = False
                actual = max(start, min(end, actual))
                _arm_clock(scene, actual)
                _start_audio(scene, actual, speed, _player["reverse"], quick=True)
                return

        if _player["reverse"]:
            if raw < start:
                if looping:
                    try:
                        scene.frame_set(end)
                    except Exception:
                        return
                    _arm_clock(scene, end)
                    _start_audio(scene, end, speed, True)
                    return
                try:
                    scene.frame_set(start)
                except Exception:
                    pass
                stop_custom()
                return
            frame = int(raw)
        else:
            if raw > end:
                if looping:
                    try:
                        scene.frame_set(start)
                    except Exception:
                        return
                    _arm_clock(scene, start)
                    _start_audio(scene, start, speed, False)
                    return
                try:
                    scene.frame_set(end)
                except Exception:
                    pass
                stop_custom()
                return
            frame = int(raw)

        frame = max(start, min(end, frame))
        try:
            prev_f = int(scene.frame_current)
        except Exception:
            prev_f = frame
        jump = abs(frame - prev_f)
        cap = max(2, int(round(float(speed) * 1.25)))
        if 1 < jump <= cap * 4 and jump > cap:
            # Late tick after a stretch GIL: ease the playhead instead of
            # skipping several frames at once (the 2× twitch).
            frame = prev_f + cap if frame > prev_f else prev_f - cap
        frame = max(start, min(end, frame))
        try:
            if prev_f != frame:
                scene.frame_set(frame)
        except Exception:
            # Keep going — a failed draw must not kill the clock.
            return
        _keep_audio_alive(scene, frame, speed)
    finally:
        _in_tick = False


def _audio_handle_alive():
    handles = _player.get("handles") or []
    if not handles:
        return False
    for handle in handles:
        try:
            status = int(getattr(handle, "status", 1))
        except Exception:
            return True
        if status in {1, 2}:
            return True
    return False


def _prune_handles():
    live = []
    for handle in list(_player.get("handles") or []):
        try:
            status = int(getattr(handle, "status", 1))
        except Exception:
            live.append(handle)
            continue
        if status in {1, 2}:
            live.append(handle)
    _player["handles"] = live


def _pending_matches_key(pending, scene, key):
    if not pending or not key:
        return False
    ptr = pending.get("ptr")
    if ptr is not None and ptr in key:
        return True
    if pending.get("s1") is None:
        return False
    for strip in _iter_sound_strips(scene):
        try:
            if strip.as_pointer() not in key:
                continue
            if abs(float(compat.strip_end(strip)) - float(pending["s1"])) < 1.5:
                return True
        except Exception:
            continue
    return False


def _audio_layout_sig(scene, frame):
    """Current + next sound strip ranges. Changes when a strip is moved."""
    cur = []
    for strip in _iter_sound_strips(scene):
        try:
            s0 = float(compat.strip_start(strip))
            s1 = float(compat.strip_end(strip))
            if s0 <= frame < s1:
                cur.append((strip.as_pointer(), int(round(s0)), int(round(s1))))
        except Exception:
            continue
    nxt = _find_next_sound_strip(scene, float(frame) + 0.5)
    nxt_t = None
    if nxt is not None:
        try:
            nxt_t = (
                nxt.as_pointer(),
                int(round(float(compat.strip_start(nxt)))),
                int(round(float(compat.strip_end(nxt)))),
            )
        except Exception:
            nxt_t = None
    return (tuple(sorted(cur)), nxt_t)


def _rearm_audio_after_layout(scene, frame, speed):
    _stop_audio(drop_device=False)
    _bump_prefetch()
    key = _current_sound_key(scene, frame)
    _player["audio_key"] = key
    if not _is_stretch_speed(speed):
        _start_audio(scene, frame, speed, False)
        return
    if key:
        _schedule_current_from_frame(scene, frame, speed)
    else:
        _schedule_upcoming_from_frame(scene, frame, speed)


def _drop_stale_audio():
    """Release handles left behind when the strips they followed are gone."""
    if not _player["handles"]:
        return
    _stop_audio(drop_device=False)
    _player["audio_key"] = frozenset()
    _player["layout_sig"] = None


def _keep_audio_alive(scene, frame, speed):
    """1× uses delayed strips. Faster speeds never play the next strip early."""
    if _player["reverse"] or speed <= 0:
        return
    if not _scene_has_sound(scene):
        # Plain animation scene: nothing to follow.
        _drop_stale_audio()
        return
    sig = _audio_layout_sig(scene, frame)
    prev_sig = _player.get("layout_sig")
    if prev_sig is None:
        _player["layout_sig"] = sig
    elif sig != prev_sig:
        _player["layout_sig"] = sig
        if _player.get("layout_settle_t") is None:
            _stop_audio(drop_device=False)
            _bump_prefetch()
        _player["layout_settle_t"] = time.perf_counter()
        return
    if _player.get("layout_settle_t") is not None:
        if time.perf_counter() - float(_player["layout_settle_t"]) < 0.12:
            return
        _player["layout_settle_t"] = None
        _rearm_audio_after_layout(scene, frame, speed)
        return
    if not _is_stretch_speed(speed):
        if not _audio_handle_alive():
            _start_audio(scene, frame, speed, False)
        return
    _prune_handles()
    key = _current_sound_key(scene, frame)
    prev = _player.get("audio_key") or frozenset()
    device = _get_device()
    armed = time.perf_counter() - float(_player.get("audio_arm_t") or 0.0)
    follow = _player.get("need_followup")
    if follow is not None and armed >= 0.05:
        _player["need_followup"] = None
        _schedule_followup(float(follow))
    if key != prev:
        if not key:
            _stop_audio(drop_device=False)
            _player["audio_key"] = key
            _player["await_key"] = None
            if not _has_cut_job():
                _schedule_upcoming_from_frame(scene, frame, speed)
            return
        if (
            device is not None
            and _pending_matches_key(_player.get("pending_cut"), scene, key)
            and _play_pending(device, slot="pending_cut")
        ):
            _player["audio_key"] = key
            return
        if (
            device is not None
            and _pending_matches_key(_player.get("pending"), scene, key)
            and _play_pending(device, slot="pending")
        ):
            _player["audio_key"] = key
            return
        _player["audio_key"] = key
        if _has_cut_job() or _has_pending_job():
            _player["await_key"] = key
            return
        _schedule_current_from_frame(scene, frame, speed)
        _player["await_key"] = key
        return
    if not key:
        if not _has_cut_job():
            _schedule_upcoming_from_frame(scene, frame, speed)
        return
    if armed < 0.15:
        return
    wall = float(_player.get("slice_wall") or 0.0)
    cont = _player.get("pending")
    if (
        wall > 0.08
        and cont is not None
        and device is not None
        and _pending_matches_key(cont, scene, key)
        and armed >= max(0.0, wall - _SLICE_XFADE)
    ):
        _play_pending(device, slot="pending")
        return
    if _audio_handle_alive():
        return
    if (
        device is not None
        and _pending_matches_key(_player.get("pending_cut"), scene, key)
        and _play_pending(device, slot="pending_cut")
    ):
        return
    if (
        device is not None
        and _pending_matches_key(_player.get("pending"), scene, key)
        and _play_pending(device, slot="pending")
    ):
        return
    if not _has_pending_job() and not _has_cut_job():
        _schedule_followup(speed)


def _persistent_tick():
    if not _addon_alive:
        return None
    if not _player["playing"]:
        return _IDLE_INTERVAL
    try:
        _player_tick()
    except Exception:
        pass
    if not _player["playing"]:
        return _IDLE_INTERVAL
    fps = _player["fps"] or 24.0
    speed = _player["speed"] or 1.0
    per_frame = 1.0 / max(1.0, fps * speed)
    return min(_PLAY_INTERVAL, max(0.001, per_frame))


def _ensure_timer():
    global _timer_started
    if _timer_started:
        is_reg = getattr(bpy.app.timers, "is_registered", None)
        if callable(is_reg) and is_reg(_persistent_tick):
            return
    try:
        bpy.app.timers.register(_persistent_tick, persistent=True, first_interval=_IDLE_INTERVAL)
        _timer_started = True
    except Exception:
        _timer_started = False


def start_custom(scene, reverse=False):
    global _hold_ticks
    try:
        speed = _clamp_speed(_settings(scene).speed_factor)
    except Exception:
        return False
    stop_custom()
    frame = int(scene.frame_current)
    _hold_ticks = True
    try:
        _player["playing"] = True
        _player["reverse"] = bool(reverse)
        _player["speed"] = speed
        _player["scene_ptr"] = scene.as_pointer()
        _mute_scene_audio(scene, True)
        _start_audio(scene, frame, speed, reverse, quick=True)
        try:
            scene.frame_set(frame)
        except Exception:
            pass
        _arm_clock(scene, frame)
        _ensure_timer()
    finally:
        _hold_ticks = False
    _redraw_editors()
    return True


def stop_custom():
    global _takeover_guard, _hold_ticks, _in_tick
    was = _player["playing"]
    _player["playing"] = False
    _player["scrubbing"] = False
    _takeover_guard = False
    _hold_ticks = False
    _in_tick = False
    scene = _resolve_scene()
    _stop_audio()
    _mute_scene_audio(scene, False)
    _player["scene_ptr"] = None
    if was:
        _redraw_editors()


def _bump_epoch():
    global _op_epoch
    _op_epoch += 1
    return _op_epoch


def restart_custom(scene):
    """Change speed without leaving the current frame.

    Ticks are held so the picture cannot advance while audio is re-armed.
    """
    global _hold_ticks
    try:
        speed = _clamp_speed(_settings(scene).speed_factor)
    except Exception:
        return
    reverse = _player["reverse"]
    _hold_ticks = True
    try:
        frame = int(scene.frame_current)
        _stop_audio()
        _player["speed"] = speed
        _player["reverse"] = reverse
        _player["scene_ptr"] = scene.as_pointer()
        _start_audio(scene, frame, speed, reverse, quick=True)
        try:
            scene.frame_set(frame)
        except Exception:
            pass
        _arm_clock(scene, frame)
        _player["playing"] = True
    finally:
        _hold_ticks = False


def _schedule_takeover(scene, reverse=False):
    global _takeover_guard
    if _paused:
        return
    if _takeover_guard:
        return
    _takeover_guard = True
    scene_ptr = scene.as_pointer()
    epoch = _op_epoch

    def _run():
        global _takeover_guard
        _takeover_guard = False
        if not _addon_alive or _paused or epoch != _op_epoch:
            return None
        try:
            _cancel_native()
        except Exception:
            pass
        if _paused or epoch != _op_epoch:
            return None
        target = _scene_by_ptr(scene_ptr)
        if target is None:
            return None
        if _player["playing"]:
            return None
        try:
            start_custom(target, reverse=reverse)
        except Exception:
            stop_custom()
        return None

    try:
        bpy.app.timers.register(_run, first_interval=_TAKEOVER_DELAY)
    except Exception:
        _takeover_guard = False


def _scene_by_ptr(scene_ptr):
    try:
        for scn in bpy.data.scenes:
            if scn.as_pointer() == scene_ptr:
                return scn
    except Exception:
        pass
    try:
        return bpy.context.scene
    except Exception:
        return None


def _call_animation_play(scene, reverse):
    if scene is None:
        return
    try:
        wm = bpy.context.window_manager
        win = bpy.context.window
        if win is None and wm is not None and wm.windows:
            win = wm.windows[0]
        override = {"scene": scene}
        if win is not None:
            override["window"] = win
            override["screen"] = win.screen
        with bpy.context.temp_override(**override):
            bpy.ops.screen.animation_play(reverse=bool(reverse))
    except Exception:
        try:
            bpy.ops.screen.animation_play(reverse=bool(reverse))
        except Exception:
            pass


def _resume_native_play(scene_ptr, frame, reverse, epoch):
    """Start Blender's 1× player after leaving custom speed.

    animation_play is a toggle — never call it if something is already
    playing, and ignore this job if pause/play happened in the meantime.
    """
    global _native_resume_pending
    _native_resume_pending = False
    if epoch != _op_epoch or _paused or _player["playing"]:
        return None
    if _is_native_playing():
        return None
    scene = _scene_by_ptr(scene_ptr)
    if scene is None:
        return None
    try:
        scene.frame_set(int(frame))
    except Exception:
        pass
    _call_animation_play(scene, reverse)
    return None


def _schedule_native_resume(scene, frame, reverse):
    global _native_resume_pending
    if _paused or _native_resume_pending:
        return
    _native_resume_pending = True
    scene_ptr = scene.as_pointer()
    epoch = _op_epoch

    def _run():
        return _resume_native_play(scene_ptr, frame, reverse, epoch)

    try:
        bpy.app.timers.register(_run, first_interval=0.0)
    except Exception:
        _native_resume_pending = False
        _resume_native_play(scene_ptr, frame, reverse, epoch)


def _on_speed_changed(context):
    try:
        scene = compat.sequencer_scene(context) if context else bpy.context.scene
    except Exception:
        return
    if scene is None:
        return
    speed = _clamp_speed(_settings(scene).speed_factor)
    if is_custom_playing():
        restart_custom(scene)
        return
    if _paused:
        return
    if _is_native_playing(context) and _speed_takeover_wanted(scene):
        _schedule_takeover(scene, reverse=_play_was_reverse())


def _on_speed_factor_update(self, context):
    global _updating_props
    if _updating_props:
        return
    _updating_props = True
    try:
        snapped = _snap_speed(self.speed_factor)
        if abs(snapped - self.speed_factor) > 1e-6:
            self.speed_factor = snapped
        self.speed_percent = snapped * 100.0
        self.speed_steps = int(round(snapped / SPEED_STEP))
    finally:
        _updating_props = False
    _on_speed_changed(context)


def _on_speed_percent_update(self, context):
    global _updating_props
    if _updating_props:
        return
    _updating_props = True
    try:
        percent = max(PERCENT_MIN, min(PERCENT_MAX, float(self.speed_percent)))
        self.speed_percent = percent
        factor = percent / 100.0
        self.speed_factor = factor
        self.speed_steps = int(round(_snap_speed(factor) / SPEED_STEP))
    finally:
        _updating_props = False
    _on_speed_changed(context)


def _on_speed_steps_update(self, context):
    global _updating_props
    if _updating_props:
        return
    _updating_props = True
    try:
        steps = max(1, min(int(SPEED_MAX / SPEED_STEP), int(self.speed_steps)))
        self.speed_steps = steps
        factor = steps * SPEED_STEP
        self.speed_factor = factor
        self.speed_percent = factor * 100.0
    finally:
        _updating_props = False
    _on_speed_changed(context)


class VSESpeedSettings(PropertyGroup):
    speed_factor: FloatProperty(
        name="Speed",
        description="Preview playback speed in 0.25× steps",
        default=1.0,
        min=SPEED_MIN,
        max=SPEED_MAX,
        soft_min=SPEED_MIN,
        soft_max=SPEED_MAX,
        step=25,
        precision=2,
        update=_on_speed_factor_update,
    )
    speed_percent: FloatProperty(
        name="Speed",
        description="Preview playback speed as a percentage (100% = realtime)",
        default=100.0,
        min=PERCENT_MIN,
        max=PERCENT_MAX,
        soft_min=PERCENT_MIN,
        soft_max=PERCENT_MAX,
        step=100,
        precision=0,
        update=_on_speed_percent_update,
    )
    speed_steps: IntProperty(
        name="Speed",
        description="Preview playback speed in 0.25× steps",
        default=4,
        min=1,
        max=int(SPEED_MAX / SPEED_STEP),
        update=_on_speed_steps_update,
    )
    keep_playing_on_seek: BoolProperty(
        name="Keep Playing After Jump",
        description=(
            "When you move the playhead during preview, continue from the "
            "new frame instead of pausing"
        ),
        default=True,
    )


class VSE_OT_speed_nudge(Operator):
    bl_idname = "vse_speed.nudge"
    bl_label = "Nudge Playback Speed"
    bl_description = "Change preview playback speed by 0.25×"
    bl_options = {"REGISTER"}

    delta: FloatProperty(default=0.25)

    def execute(self, context):
        scene = compat.sequencer_scene(context)
        settings = _settings(scene)
        settings.speed_factor = _snap_speed(settings.speed_factor + self.delta)
        return {"FINISHED"}


class VSE_OT_speed_reset(Operator):
    bl_idname = "vse_speed.reset"
    bl_label = "Reset Playback Speed"
    bl_description = "Set preview playback speed back to 1×"
    bl_options = {"REGISTER"}

    def execute(self, context):
        scene = compat.sequencer_scene(context)
        _settings(scene).speed_factor = 1.0
        return {"FINISHED"}


class VSE_OT_speed_stop(Operator):
    bl_idname = "vse_speed.stop"
    bl_label = "Pause"
    bl_description = "Pause sped-up / slowed-down preview playback"
    bl_options = {"REGISTER"}

    def execute(self, context):
        global _paused
        _paused = True
        _bump_epoch()
        stop_custom()
        try:
            _cancel_native()
        except Exception:
            pass
        return {"FINISHED"}


def draw_speed_controls(layout, context):
    scene = compat.sequencer_scene(context)
    if scene is None or not hasattr(scene, "vse_speed"):
        return
    settings = scene.vse_speed

    layout.separator()

    if is_custom_playing():
        row = layout.row(align=True)
        row.operator("vse_speed.stop", text="", icon="PAUSE")

    row = layout.row(align=True)
    row.scale_x = 0.85
    row.prop(settings, "speed_factor", text="Speed", slider=True)

    row = layout.row(align=True)
    row.scale_x = 0.7
    row.prop(settings, "speed_percent", text="%", slider=True)

    if abs(settings.speed_factor - 1.0) > 0.001:
        row = layout.row(align=True)
        row.operator("vse_speed.reset", text="1×")

    try:
        from .silence import all_pause_strips
        row = layout.row(align=True)
        if all_pause_strips(context):
            op = row.operator("sequencer.cut_pause_gap", text="Cut Pause")
            op.only_selected = True
        row.popover("SEQUENCER_PT_pauses_popover", text="Pauses")
    except Exception:
        pass


def _draw_speed_header(self, context):
    # DOPESHEET_HT_header also serves Dope Sheet / Action / Grease Pencil.
    # Only the Timeline subtype gets the widgets there; the other editors keep
    # their footer playback bar (attached separately below).
    if type(self).__name__ == "DOPESHEET_HT_header":
        space = getattr(context, "space_data", None)
        if getattr(space, "mode", None) != "TIMELINE":
            return
    draw_speed_controls(self.layout, context)


def _vse_has_strips(scene):
    editor = getattr(scene, "sequence_editor", None)
    if editor is None:
        return False
    try:
        for _strip in compat.all_strips(editor):
            return True
    except Exception:
        return False
    return False


def _speed_takeover_wanted(scene):
    """Run our own clock only when there is something to apply.

    Any speed other than 1× needs the timer player. At 1× a scene without
    sequencer strips is left to Blender's native player (heavy 3D scenes keep
    their normal playback), while strips still run through our clock so
    picture and sound stay on one timeline.
    """
    try:
        speed = _clamp_speed(_settings(scene).speed_factor)
    except Exception:
        return False
    if abs(speed - 1.0) > 0.001:
        return True
    return _vse_has_strips(scene)


@persistent
def _on_playback_pre(scene, *args):
    global _paused
    try:
        _settings(scene)
    except Exception:
        return
    if is_custom_playing():
        # Space / Play while custom-running = pause.
        _paused = True
        epoch = _bump_epoch()
        stop_custom()

        def _cancel():
            if epoch != _op_epoch or not _paused or _player["playing"]:
                return None
            _cancel_native()
            return None

        try:
            bpy.app.timers.register(_cancel, first_interval=0.0)
        except Exception:
            pass
        return
    _paused = False
    if not _speed_takeover_wanted(scene):
        return
    _schedule_takeover(scene, reverse=_play_was_reverse())


@persistent
def _on_load_pre(*args):
    stop_custom()


@persistent
def _on_render_pre(scene, *args):
    stop_custom()


_PLAYBACK_HEADER_TYPES = (
    "SEQUENCER_HT_playback_controls",
    "DOPESHEET_HT_playback_controls",
    "GRAPH_HT_playback_controls",
    "NLA_HT_playback_controls",
    "TIME_HT_playback_controls",
)

# The Timeline controls live in its top header, not in a playback footer.
# Blender < 5.0 has a dedicated Timeline space (TIME_HT_header); from 5.0 on the
# Timeline is the Dope Sheet editor in "TIMELINE" mode (DOPESHEET_HT_header).
_TIMELINE_HEADER_TYPES = (
    "TIME_HT_header",
    "DOPESHEET_HT_header",
)


def _try_append(header, func):
    """Return True when the header accepted the draw callback."""
    try:
        header.append(func)
    except (AttributeError, RuntimeError, TypeError):
        return False
    return True


def _install_speed_ui():
    """Append to official headers. Do not patch Blender UI modules."""
    for name in _PLAYBACK_HEADER_TYPES + _TIMELINE_HEADER_TYPES:
        header = getattr(bpy.types, name, None)
        if header is None:
            continue
        if _try_append(header, _draw_speed_header):
            _header_draw_funcs.append((header, _draw_speed_header))
    if _header_draw_funcs:
        return
    # Last resort: the plain Sequencer header (no footer region in some builds).
    header = getattr(bpy.types, "SEQUENCER_HT_header", None)
    if header is not None and _try_append(header, _draw_speed_header):
        _header_draw_funcs.append((header, _draw_speed_header))


def _uninstall_speed_ui():
    for header, func in _header_draw_funcs:
        try:
            header.remove(func)
        except Exception:
            pass
    _header_draw_funcs.clear()


def _append_handler(collection, func):
    if func not in collection:
        collection.append(func)


def _remove_handler(collection, func):
    try:
        collection.remove(func)
    except ValueError:
        pass


CLASSES = (
    VSESpeedSettings,
    VSE_OT_speed_nudge,
    VSE_OT_speed_reset,
    VSE_OT_speed_stop,
)


def register():
    global _addon_alive, _timer_started
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.vse_speed = PointerProperty(type=VSESpeedSettings)

    _append_handler(bpy.app.handlers.animation_playback_pre, _on_playback_pre)
    _append_handler(bpy.app.handlers.render_pre, _on_render_pre)
    _append_handler(bpy.app.handlers.load_pre, _on_load_pre)

    _install_speed_ui()

    _addon_alive = True
    _timer_started = False
    _ensure_timer()


def unregister():
    global _addon_alive, _timer_started, _prefetch_timer_on
    _addon_alive = False
    stop_custom()
    _timer_started = False
    _prefetch_timer_on = False
    _prefetch_queued.clear()
    try:
        if bpy.app.timers.is_registered(_persistent_tick):
            bpy.app.timers.unregister(_persistent_tick)
    except Exception:
        pass
    try:
        if bpy.app.timers.is_registered(_prefetch_timer):
            bpy.app.timers.unregister(_prefetch_timer)
    except Exception:
        pass

    _uninstall_speed_ui()

    _remove_handler(bpy.app.handlers.animation_playback_pre, _on_playback_pre)
    _remove_handler(bpy.app.handlers.render_pre, _on_render_pre)
    _remove_handler(bpy.app.handlers.load_pre, _on_load_pre)

    if hasattr(bpy.types.Scene, "vse_speed"):
        del bpy.types.Scene.vse_speed
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
