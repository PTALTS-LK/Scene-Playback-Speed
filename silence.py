"""Detect long silent (or missing) audio regions in the VSE."""

from __future__ import annotations

import os

import bpy
import numpy as np
from bpy.props import BoolProperty, EnumProperty, FloatProperty, PointerProperty
from bpy.types import Menu, Operator, Panel, PropertyGroup

from . import compat

PAUSE_MARKER_PREFIX = "Pause "
PAUSE_STRIP_PREFIX = "Pause "
PAUSE_PROP = "vse_pause"
DONE_STRIP_PREFIX = "Edited "
DONE_PROP = "vse_done"
ANALYSIS_RATE = 200
WINDOW_SECONDS = 0.25
CHUNK_SEC = 60.0


def _settings(scene):
    return scene.vse_pauses


def _iter_sound_sources(scene):
    editor = scene.sequence_editor
    if editor is None:
        return
    seen_files = set()
    for strip in compat.all_strips(editor):
        if getattr(strip, "mute", False):
            continue
        start, end = compat.strip_start(strip), compat.strip_end(strip)
        if end <= start:
            continue

        if strip.type == "SOUND" and getattr(strip, "sound", None):
            yield strip, strip.sound, start, end
            path = compat.strip_filepath(strip)
            if path:
                seen_files.add(os.path.normcase(path))
            continue

        if strip.type == "MOVIE":
            path = compat.strip_filepath(strip)
            key = os.path.normcase(path) if path else ""
            if key and key in seen_files:
                continue
            yield strip, path, start, end
            if key:
                seen_files.add(key)


def _open_sound(source):
    """Open a sound without caching the whole file into RAM."""
    try:
        import aud
    except ImportError:
        return None

    sound = None
    if source is not None and not isinstance(source, str):
        factory = getattr(source, "factory", None)
        if factory is not None:
            sound = factory
        else:
            path = getattr(source, "filepath", "")
            if path:
                sound = aud.Sound(bpy.path.abspath(path))
    elif isinstance(source, str) and source:
        if not os.path.isfile(source):
            return None
        sound = aud.Sound(source)
    if sound is None:
        return None
    try:
        sound = sound.rechannel(1)
    except Exception:
        pass
    try:
        sound = sound.resample(float(ANALYSIS_RATE), 0)
    except Exception:
        pass
    return sound


def _read_chunk(sound, t0, t1):
    """Decode one time slice (seconds) at analysis rate. No full-file cache."""
    if sound is None or t1 <= t0:
        return None
    piece = sound
    try:
        piece = sound.limit(float(t0), float(t1))
    except Exception:
        pass
    try:
        data = piece.data()
    except Exception:
        return None
    if data is None or len(data) == 0:
        return None
    return np.asarray(data, dtype=np.float32)


def _rms_windows(samples, sample_rate):
    if samples.ndim > 1:
        samples = samples.mean(axis=1)
    window = max(1, int(sample_rate * WINDOW_SECONDS))
    count = samples.shape[0] // window
    if count < 1:
        rms = np.sqrt(np.mean(samples * samples)) if samples.size else 0.0
        return np.array([rms], dtype=np.float32), WINDOW_SECONDS
    clipped = samples[: count * window].reshape(count, window)
    rms = np.sqrt(np.mean(clipped * clipped, axis=1)).astype(np.float32)
    return rms, window / float(sample_rate)


def _strip_content_offset_seconds(strip, scene_fps):
    """Seconds into the source file that correspond to the left handle."""
    offset_frames = 0
    for attr in ("animation_offset_start", "content_trim_start", "frame_offset_start"):
        if hasattr(strip, attr):
            offset_frames = int(getattr(strip, attr) or 0)
            break
    sound_offset = float(getattr(strip, "sound_offset", 0.0) or 0.0)
    return (offset_frames / scene_fps) + sound_offset


def _paint_energy(timeline, has_data, start_frame, end_frame, energy, scene_fps):
    """Write per-window RMS onto the timeline array (max of overlapping sources)."""
    length = timeline.shape[0]
    for index, value in enumerate(energy):
        t0 = start_frame + int(round(index * WINDOW_SECONDS * scene_fps))
        t1 = start_frame + int(round((index + 1) * WINDOW_SECONDS * scene_fps))
        t0 = max(0, min(length, t0))
        t1 = max(t0 + 1, min(length, t1))
        if t0 >= length:
            break
        timeline[t0:t1] = np.maximum(timeline[t0:t1], value)
        has_data[t0:t1] = True
        if t1 >= end_frame:
            break


def detect_pauses(scene, min_seconds, threshold, include_gaps, progress=None):
    editor = scene.sequence_editor
    if editor is None:
        return []

    fps = compat.scene_fps(scene)
    frame_start = int(scene.frame_start)
    frame_end = int(scene.frame_end)
    if scene.use_preview_range:
        frame_start = int(scene.frame_preview_start)
        frame_end = int(scene.frame_preview_end)
    if frame_end <= frame_start:
        return []

    length = frame_end - frame_start + 1
    energy = np.zeros(length, dtype=np.float32)
    has_data = np.zeros(length, dtype=bool)

    sources = list(_iter_sound_sources(scene))
    jobs = []
    for strip, source, s_start, s_end in sources:
        vis_start = max(frame_start, s_start)
        vis_end = min(frame_end, s_end)
        if vis_end <= vis_start:
            continue
        duration = (vis_end - vis_start) / max(fps, 0.001)
        jobs.append((strip, source, s_start, vis_start, vis_end, duration))
    total_sec = sum(j[5] for j in jobs) or 1.0
    done_sec = 0.0

    for strip, source, s_start, vis_start, vis_end, duration in jobs:
        sound = _open_sound(source)
        if sound is None:
            done_sec += duration
            if progress:
                progress(min(99, int(100.0 * done_sec / total_sec)))
            continue
        offset_sec = _strip_content_offset_seconds(strip, fps)
        t_src0 = offset_sec + (vis_start - s_start) / max(fps, 0.001)
        t_src1 = offset_sec + (vis_end - s_start) / max(fps, 0.001)
        t = t_src0
        while t < t_src1:
            chunk_end = min(t + CHUNK_SEC, t_src1)
            samples = _read_chunk(sound, t, chunk_end)
            if samples is not None:
                rms, _dt = _rms_windows(samples, ANALYSIS_RATE)
                if rms.size:
                    chunk_tl0 = vis_start + int(round((t - t_src0) * fps))
                    local = max(0, chunk_tl0 - frame_start)
                    _paint_energy(
                        energy[local:],
                        has_data[local:],
                        0,
                        vis_end - chunk_tl0,
                        rms,
                        fps,
                    )
            done_sec += chunk_end - t
            t = chunk_end
            if progress:
                progress(min(99, int(100.0 * done_sec / total_sec)))

    if progress:
        progress(100)

    if include_gaps:
        silent = np.where(has_data, energy < float(threshold), True)
    else:
        if not np.any(has_data):
            return []
        silent = has_data & (energy < float(threshold))
    min_frames = max(1, int(round(float(min_seconds) * fps)))
    pauses = []
    index = 0
    n = int(silent.shape[0])
    while index < n:
        if not silent[index]:
            index += 1
            continue
        begin = index
        while index < n and silent[index]:
            index += 1
        if index - begin >= min_frames:
            pauses.append((frame_start + begin, frame_start + index))
    return pauses


def _is_pause_strip(strip):
    try:
        if strip.get(PAUSE_PROP):
            return True
    except Exception:
        pass
    try:
        if strip.get("vse_pause_start") is not None:
            return True
    except Exception:
        pass
    name = strip.name or ""
    return strip.type == "COLOR" and name.startswith(PAUSE_STRIP_PREFIX)


def _is_done_strip(strip):
    try:
        if strip.get(DONE_PROP):
            return True
    except Exception:
        pass
    name = strip.name or ""
    return strip.type == "COLOR" and name.startswith(DONE_STRIP_PREFIX)


def _style_done_strip(strip):
    try:
        strip.color = (0.2, 0.92, 0.38)
    except Exception:
        pass
    try:
        strip.blend_type = "ALPHA_OVER"
    except Exception:
        pass
    try:
        strip.blend_alpha = 0.0
    except Exception:
        pass
    try:
        strip.color_tag = "COLOR_04"
    except Exception:
        pass
    try:
        strip[DONE_PROP] = 1
    except Exception:
        pass
    try:
        strip.name = DONE_STRIP_PREFIX.rstrip()
    except Exception:
        pass


def clear_done_marks(scene):
    editor = scene.sequence_editor
    removed = 0
    if editor is None:
        return removed
    collection = compat.strip_collection(editor)
    for strip in list(compat.all_strips(editor)):
        if _is_done_strip(strip):
            try:
                collection.remove(strip)
                removed += 1
            except Exception:
                pass
    return removed


def mark_done_before(scene, frame):
    """Green bar from the timeline start up to `frame` (reviewed so far)."""
    editor = compat.ensure_editor(scene)
    start = int(getattr(scene, "frame_start", 1) or 1)
    end = int(frame)
    if end <= start:
        return None
    channel = None
    for strip in compat.all_strips(editor):
        if _is_done_strip(strip):
            channel = strip.channel
            break
    clear_done_marks(scene)
    if channel is None:
        channel = compat.next_free_channel(editor)
    strip = compat.new_color_strip(
        editor,
        DONE_STRIP_PREFIX.rstrip(),
        channel,
        start,
        end,
    )
    _style_done_strip(strip)
    return strip


def _active_strip(context):
    for attr in ("active_strip", "active_sequence_strip"):
        strip = getattr(context, attr, None)
        if strip is not None:
            return strip
    scene = compat.sequencer_scene(context)
    editor = getattr(scene, "sequence_editor", None) if scene else None
    if editor is None:
        return None
    return getattr(editor, "active_strip", None) or getattr(editor, "active_sequence", None)


def _is_pause_marker(marker):
    return (marker.name or "").startswith(PAUSE_MARKER_PREFIX)


def clear_pause_marks(scene):
    editor = scene.sequence_editor
    removed_strips = 0
    if editor is not None:
        collection = compat.strip_collection(editor)
        for strip in list(compat.all_strips(editor)):
            if _is_pause_strip(strip):
                try:
                    collection.remove(strip)
                    removed_strips += 1
                except Exception:
                    pass
    removed_markers = 0
    for marker in list(scene.timeline_markers):
        if _is_pause_marker(marker):
            scene.timeline_markers.remove(marker)
            removed_markers += 1
    return removed_strips, removed_markers


def _format_timecode(frame, fps):
    if fps <= 0:
        return str(frame)
    total = frame / fps
    hours = int(total // 3600)
    minutes = int((total % 3600) // 60)
    seconds = int(total % 60)
    if hours:
        return "{:d}:{:02d}:{:02d}".format(hours, minutes, seconds)
    return "{:d}:{:02d}".format(minutes, seconds)


def mark_pauses(scene, pauses, make_strips, make_markers):
    editor = compat.ensure_editor(scene)
    fps = compat.scene_fps(scene)
    channel = compat.next_free_channel(editor)
    created_strips = 0
    created_markers = 0

    for index, (start, end) in enumerate(pauses, start=1):
        label = "{}{}–{}".format(
            PAUSE_STRIP_PREFIX,
            _format_timecode(start, fps),
            _format_timecode(end, fps),
        )
        if make_markers:
            marker = scene.timeline_markers.new(
                "{}{}".format(PAUSE_MARKER_PREFIX, index),
                frame=int(start),
            )
            created_markers += 1
            del marker
        if make_strips:
            strip = compat.new_color_strip(editor, label, channel, start, end)
            try:
                strip.color = (0.75, 0.12, 0.12)
            except Exception:
                pass
            try:
                strip.blend_type = "ALPHA_OVER"
            except Exception:
                pass
            try:
                # Keep the preview clean; the strip is only a timeline flag.
                strip.blend_alpha = 0.0
            except Exception:
                pass
            try:
                strip.color_tag = "COLOR_01"
            except Exception:
                pass
            try:
                strip[PAUSE_PROP] = 1
                strip["vse_pause_start"] = int(start)
                strip["vse_pause_end"] = int(end)
            except Exception:
                pass
            created_strips += 1
    return created_strips, created_markers


def pause_ranges_from_scene(scene):
    ranges = []
    editor = scene.sequence_editor
    if editor is not None:
        for strip in compat.all_strips(editor):
            if _is_pause_strip(strip):
                ranges.append((compat.strip_start(strip), compat.strip_end(strip)))
    if ranges:
        ranges.sort()
        return ranges
    frames = [m.frame for m in scene.timeline_markers if _is_pause_marker(m)]
    frames.sort()
    return [(f, f) for f in frames]


def all_pause_strips(context):
    scene = compat.sequencer_scene(context) or getattr(context, "scene", None)
    if scene is None or getattr(scene, "sequence_editor", None) is None:
        return []
    return [strip for strip in compat.all_strips(scene.sequence_editor) if _is_pause_strip(strip)]


def selected_pause_strips(context):
    return [
        strip
        for strip in all_pause_strips(context)
        if getattr(strip, "select", False)
    ]


def pause_strips_for_cut(context):
    """Selected pause strips, or the one under the playhead."""
    selected = selected_pause_strips(context)
    if selected:
        return selected
    scene = compat.sequencer_scene(context) or getattr(context, "scene", None)
    if scene is None:
        return []
    frame = int(scene.frame_current)
    return [
        strip
        for strip in all_pause_strips(context)
        if compat.strip_start(strip) <= frame < compat.strip_end(strip)
    ]


def _keep_channel(strip, channel):
    try:
        if int(strip.channel) != int(channel):
            strip.channel = int(channel)
    except Exception:
        pass


def _overlap_settings(scene):
    ts = getattr(scene, "tool_settings", None)
    return getattr(ts, "sequencer_tool_settings", None) if ts is not None else None


def _split_strip_at(strip, frame):
    start, end = compat.strip_start(strip), compat.strip_end(strip)
    if frame <= start or frame >= end:
        return None
    channel = strip.channel
    new = None
    if hasattr(strip, "split"):
        for kwargs in (
            dict(frame=int(frame), split_method="SOFT"),
            dict(frame=int(frame), type="SOFT"),
        ):
            try:
                new = strip.split(**kwargs)
                break
            except TypeError:
                continue
            except Exception:
                new = None
                break
        else:
            try:
                new = strip.split(int(frame), "SOFT")
            except Exception:
                new = None
    _keep_channel(strip, channel)
    if new is not None:
        _keep_channel(new, channel)
    return new


def _sequencer_override(context, scene):
    wm = getattr(context, "window_manager", None)
    if wm is None:
        return None
    for window in wm.windows:
        screen = window.screen
        if screen is None:
            continue
        for area in screen.areas:
            if area.type != "SEQUENCE_EDITOR":
                continue
            region = None
            for candidate in area.regions:
                if candidate.type == "WINDOW":
                    region = candidate
                    break
            if region is None and area.regions:
                region = area.regions[0]
            override = {
                "window": window,
                "screen": screen,
                "area": area,
                "scene": scene,
            }
            if region is not None:
                override["region"] = region
            return override
    return None


def _nudge_strip(strip, delta):
    """Move a strip on the timeline by delta frames (visual start)."""
    delta = int(delta)
    if delta == 0:
        return
    channel = strip.channel
    old = compat.strip_start(strip)
    for attr in ("frame_start", "content_start"):
        if hasattr(strip, attr):
            try:
                setattr(strip, attr, getattr(strip, attr) + delta)
                if compat.strip_start(strip) != old:
                    _keep_channel(strip, channel)
                    return
            except Exception:
                continue
    if hasattr(strip, "left_handle"):
        try:
            strip.left_handle = int(strip.left_handle) + delta
        except Exception:
            pass
    _keep_channel(strip, channel)


def _shift_strips_left(scene, from_frame, gap):
    """Close a gap by moving every strip that starts at/after from_frame.

    Does not use gap_remove — that operator follows the playhead and often
    reports success without moving anything.
    """
    if gap <= 0:
        return
    from_frame = int(from_frame)
    gap = int(gap)
    for strip in list(compat.all_strips(scene.sequence_editor)):
        try:
            if compat.strip_start(strip) >= from_frame:
                _nudge_strip(strip, -gap)
        except Exception:
            continue
    for marker in scene.timeline_markers:
        if marker.frame >= from_frame:
            marker.frame -= gap
        elif from_frame - gap <= marker.frame < from_frame:
            marker.frame = from_frame - gap


def ripple_remove_pauses(scene, pauses, context=None):
    """Cut pause ranges out of the timeline and close the gaps.

    Uses the current strip handles, so resized/moved pause flags are honored.
    """
    editor = scene.sequence_editor
    if editor is None or not pauses:
        return 0

    collection = compat.strip_collection(editor)
    removed = 0
    total_gap = 0
    overlap = _overlap_settings(scene)
    old_overlap = None
    if overlap is not None and hasattr(overlap, "overlap_mode"):
        old_overlap = overlap.overlap_mode
        try:
            overlap.overlap_mode = "OVERWRITE"
        except Exception:
            old_overlap = None
    try:
        # Work from the end so later frame numbers stay valid.
        for start, end in sorted(pauses, key=lambda r: r[0], reverse=True):
            start, end = int(start), int(end)
            if end <= start:
                continue
            for cut in (end, start):
                for strip in list(compat.all_strips(editor)):
                    if (
                        _is_pause_strip(strip)
                        or _is_done_strip(strip)
                        or getattr(strip, "lock", False)
                    ):
                        continue
                    _split_strip_at(strip, cut)

            for strip in list(compat.all_strips(editor)):
                s0, s1 = compat.strip_start(strip), compat.strip_end(strip)
                overlaps = s0 < end and s1 > start
                if _is_pause_strip(strip) and overlaps:
                    try:
                        collection.remove(strip)
                    except Exception:
                        pass
                    continue
                if getattr(strip, "lock", False) or _is_done_strip(strip):
                    continue
                if s0 >= start and s1 <= end:
                    try:
                        collection.remove(strip)
                        removed += 1
                    except Exception:
                        pass

            channels = {}
            for strip in compat.all_strips(editor):
                try:
                    channels[strip.as_pointer()] = int(strip.channel)
                except Exception:
                    pass

            gap = end - start
            _shift_strips_left(scene, end, gap)
            for strip in compat.all_strips(editor):
                ch = channels.get(strip.as_pointer())
                if ch is not None:
                    _keep_channel(strip, ch)
            total_gap += gap
            try:
                scene.frame_set(int(start))
            except Exception:
                scene.frame_current = int(start)

            for marker in list(scene.timeline_markers):
                if _is_pause_marker(marker) and start <= marker.frame < end:
                    try:
                        scene.timeline_markers.remove(marker)
                    except Exception:
                        pass
    finally:
        if overlap is not None and old_overlap is not None:
            try:
                overlap.overlap_mode = old_overlap
            except Exception:
                pass

    if total_gap and hasattr(scene, "frame_end"):
        try:
            scene.frame_end = max(int(scene.frame_start), int(scene.frame_end) - int(total_gap))
        except Exception:
            pass
    return removed


class VSEPauseSettings(PropertyGroup):
    min_seconds: FloatProperty(
        name="Minimum Length",
        description="Mark pauses that last at least this many seconds",
        default=10.0,
        min=0.5,
        max=600.0,
        step=10,
        precision=1,
    )
    threshold: FloatProperty(
        name="Silence Threshold",
        description=(
            "RMS level treated as silence. Raise this if quiet room tone "
            "is still counted as speech"
        ),
        default=0.02,
        min=0.0001,
        max=0.5,
        soft_min=0.001,
        soft_max=0.1,
        step=1,
        precision=4,
    )
    include_gaps: BoolProperty(
        name="Include Missing Audio",
        description="Also mark timeline regions that have no sound strip at all",
        default=True,
    )
    make_strips: BoolProperty(
        name="Color Strips",
        description="Place red flag strips on a free channel (hidden in the preview)",
        default=True,
    )
    make_markers: BoolProperty(
        name="Markers",
        description="Place timeline markers at the start of each pause",
        default=True,
    )
    mark_done_after_cut: BoolProperty(
        name="Mark Edited After Cut",
        description=(
            "After cutting a pause, paint a green bar from the start "
            "up to the cut so finished regions are obvious"
        ),
        default=True,
    )


class VSE_OT_detect_pauses(Operator):
    bl_idname = "vse_speed.detect_pauses"
    bl_label = "Detect Pauses"
    bl_description = (
        "Find regions with no audio or only very quiet audio and mark them "
        "on the timeline"
    )
    bl_options = {"REGISTER", "UNDO"}

    min_seconds: FloatProperty(name="Minimum Length", default=10.0, min=0.5, max=600.0)
    threshold: FloatProperty(name="Silence Threshold", default=0.02, min=0.0001, max=0.5)
    include_gaps: BoolProperty(name="Include Missing Audio", default=True)
    make_strips: BoolProperty(name="Color Strips", default=True)
    make_markers: BoolProperty(name="Markers", default=True)

    @classmethod
    def poll(cls, context):
        scene = compat.sequencer_scene(context)
        return scene is not None and scene.sequence_editor is not None

    def invoke(self, context, event):
        scene = compat.sequencer_scene(context)
        settings = _settings(scene)
        self.min_seconds = settings.min_seconds
        self.threshold = settings.threshold
        self.include_gaps = settings.include_gaps
        self.make_strips = settings.make_strips
        self.make_markers = settings.make_markers
        return context.window_manager.invoke_props_dialog(self, width=320)

    def draw(self, context):
        layout = self.layout
        layout.use_property_split = True
        layout.prop(self, "min_seconds")
        layout.prop(self, "threshold")
        layout.prop(self, "include_gaps")
        layout.separator()
        layout.prop(self, "make_strips")
        layout.prop(self, "make_markers")
        layout.separator()
        layout.label(text="Long videos are scanned in 1-minute chunks.")

    def execute(self, context):
        scene = compat.sequencer_scene(context)
        settings = _settings(scene)
        settings.min_seconds = self.min_seconds
        settings.threshold = self.threshold
        settings.include_gaps = self.include_gaps
        settings.make_strips = self.make_strips
        settings.make_markers = self.make_markers

        clear_pause_marks(scene)
        wm = context.window_manager
        wm.progress_begin(0, 100)
        try:
            pauses = detect_pauses(
                scene,
                min_seconds=self.min_seconds,
                threshold=self.threshold,
                include_gaps=self.include_gaps,
                progress=wm.progress_update,
            )
        finally:
            wm.progress_end()
        if not pauses:
            self.report({"INFO"}, "No pauses of {:.1f}s or longer found".format(self.min_seconds))
            return {"FINISHED"}
        n_strips, n_markers = mark_pauses(
            scene, pauses, self.make_strips, self.make_markers
        )
        self.report(
            {"INFO"},
            "Marked {} pause(s) ({} strips, {} markers)".format(
                len(pauses), n_strips, n_markers
            ),
        )
        return {"FINISHED"}


class VSE_OT_clear_pauses(Operator):
    bl_idname = "vse_speed.clear_pauses"
    bl_label = "Clear Pause Marks"
    bl_description = "Remove pause color strips and markers created by Detect Pauses"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        scene = compat.sequencer_scene(context)
        strips, markers = clear_pause_marks(scene)
        self.report({"INFO"}, "Removed {} strips and {} markers".format(strips, markers))
        return {"FINISHED"}


class VSE_OT_jump_pause(Operator):
    bl_idname = "vse_speed.jump_pause"
    bl_label = "Jump to Pause"
    bl_description = "Move the playhead to the next or previous marked pause"
    bl_options = {"REGISTER"}

    direction: EnumProperty(
        items=(
            ("NEXT", "Next", "Jump to the next pause"),
            ("PREV", "Previous", "Jump to the previous pause"),
        ),
        default="NEXT",
    )

    def execute(self, context):
        scene = compat.sequencer_scene(context)
        if scene is None:
            return {"CANCELLED"}
        ranges = pause_ranges_from_scene(scene)
        if not ranges:
            self.report({"WARNING"}, "No pause marks. Run Detect Pauses first")
            return {"CANCELLED"}
        current = int(scene.frame_current)
        if self.direction == "NEXT":
            target = next((start for start, _end in ranges if start > current), None)
            if target is None:
                target = ranges[0][0]
        else:
            earlier = [start for start, _end in ranges if start < current]
            target = earlier[-1] if earlier else ranges[-1][0]
        scene.frame_set(int(target))
        return {"FINISHED"}


class VSE_OT_select_pauses(Operator):
    bl_idname = "vse_speed.select_pauses"
    bl_label = "Select Pause Strips"
    bl_description = "Select the red pause flag strips so they can be cut or deleted"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        scene = compat.sequencer_scene(context)
        if scene is None:
            return {"CANCELLED"}
        editor = scene.sequence_editor
        if editor is None:
            return {"CANCELLED"}
        count = 0
        for strip in compat.all_strips(editor):
            is_pause = _is_pause_strip(strip)
            strip.select = is_pause
            if is_pause:
                count += 1
                editor.active_strip = strip
        self.report({"INFO"}, "Selected {} pause strip(s)".format(count))
        return {"FINISHED"}


class VSE_OT_cut_pauses(Operator):
    bl_idname = "sequencer.cut_pause_gap"
    bl_label = "Cut Pause and Close Gap"
    bl_description = (
        "Delete the selected pause from the timeline and ripple the "
        "following strips left. Trim the red pause strip first if needed"
    )
    bl_options = {"REGISTER", "UNDO"}

    only_selected: BoolProperty(
        name="Selected Only",
        description="Only cut selected pause strips",
        default=True,
        options={"SKIP_SAVE"},
    )

    def invoke(self, context, event):
        selected = selected_pause_strips(context)
        if self.only_selected or selected:
            return self.execute(context)
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        scene = compat.sequencer_scene(context) or getattr(context, "scene", None)
        if scene is None or scene.sequence_editor is None:
            self.report({"ERROR"}, "No sequencer")
            return {"CANCELLED"}
        if self.only_selected:
            strips = pause_strips_for_cut(context)
            ranges = [
                (compat.strip_start(strip), compat.strip_end(strip))
                for strip in strips
            ]
            if not ranges:
                self.report(
                    {"WARNING"},
                    "Select a red pause strip, or park the playhead on one",
                )
                return {"CANCELLED"}
        else:
            ranges = pause_ranges_from_scene(scene)
        real = [(s, e) for s, e in ranges if e - s > 1]
        if not real:
            self.report(
                {"WARNING"},
                "Pause has no duration. Stretch the red strip, then cut",
            )
            return {"CANCELLED"}
        from . import playback as speed_playback
        was_playing = speed_playback.is_custom_playing()
        speed_playback._hold_ticks = True
        try:
            removed = ripple_remove_pauses(scene, real, context=context)
            settings = _settings(scene)
            if getattr(settings, "mark_done_after_cut", True):
                try:
                    mark_done_before(scene, scene.frame_current)
                except Exception:
                    pass
        finally:
            speed_playback._hold_ticks = False
            if was_playing:
                try:
                    speed_playback.restart_custom(scene)
                except Exception:
                    pass
        self.report(
            {"INFO"},
            "Cut {} pause(s) and closed the gap ({} strip piece(s) removed)".format(
                len(real), removed
            ),
        )
        return {"FINISHED"}


class VSE_OT_mark_edited(Operator):
    bl_idname = "sequencer.mark_edited_to_playhead"
    bl_label = "Mark Edited to Playhead"
    bl_description = (
        "Paint a green bar from the start of the timeline to the playhead "
        "so finished regions stand out"
    )
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        scene = compat.sequencer_scene(context) or getattr(context, "scene", None)
        if scene is None:
            return {"CANCELLED"}
        strip = mark_done_before(scene, scene.frame_current)
        if strip is None:
            self.report({"WARNING"}, "Playhead is at the start")
            return {"CANCELLED"}
        self.report({"INFO"}, "Marked edited up to frame {}".format(int(scene.frame_current)))
        return {"FINISHED"}


class VSE_OT_clear_edited(Operator):
    bl_idname = "sequencer.clear_edited_marks"
    bl_label = "Clear Edited Marks"
    bl_description = "Remove the green edited-region bars"
    bl_options = {"REGISTER", "UNDO"}

    def execute(self, context):
        scene = compat.sequencer_scene(context) or getattr(context, "scene", None)
        if scene is None:
            return {"CANCELLED"}
        removed = clear_done_marks(scene)
        self.report({"INFO"}, "Removed {} edited mark(s)".format(removed))
        return {"FINISHED"}


def draw_pauses_contents(layout, context):
    scene = compat.sequencer_scene(context) or getattr(context, "scene", None)
    if scene is not None and hasattr(scene, "vse_speed"):
        layout.prop(scene.vse_speed, "keep_playing_on_seek")
        layout.separator()
    layout.operator("vse_speed.detect_pauses", icon="SOUND")
    layout.separator()
    layout.operator("vse_speed.jump_pause", text="Next Pause").direction = "NEXT"
    layout.operator("vse_speed.jump_pause", text="Previous Pause").direction = "PREV"
    layout.operator("vse_speed.select_pauses", icon="RESTRICT_SELECT_OFF")
    layout.separator()
    selected = selected_pause_strips(context)
    cut = layout.operator(
        "sequencer.cut_pause_gap",
        text="Cut Selected Pause and Close Gap" if selected else "Cut All Pauses and Close Gaps",
    )
    cut.only_selected = bool(selected)
    layout.operator("vse_speed.clear_pauses")
    layout.separator()
    if scene is not None and hasattr(scene, "vse_pauses"):
        layout.prop(scene.vse_pauses, "mark_done_after_cut")
    layout.operator("sequencer.mark_edited_to_playhead")
    layout.operator("sequencer.clear_edited_marks")


class SEQUENCER_MT_pauses(Menu):
    bl_label = "Pauses"
    bl_idname = "SEQUENCER_MT_pauses"

    def draw(self, context):
        draw_pauses_contents(self.layout, context)


class SEQUENCER_PT_pauses_popover(Panel):
    """Stays open for checkboxes; right-click still uses the menu."""
    bl_label = "Pauses"
    bl_idname = "SEQUENCER_PT_pauses_popover"
    bl_space_type = "SEQUENCE_EDITOR"
    bl_region_type = "HEADER"
    bl_ui_units_x = 14

    def draw(self, context):
        draw_pauses_contents(self.layout, context)


def draw_pauses_menu(self, context):
    try:
        layout = self.layout
        layout.separator()
        if selected_pause_strips(context):
            op = layout.operator(
                "sequencer.cut_pause_gap",
                text="Cut Pause and Close Gap",
            )
            op.only_selected = True
        layout.menu("SEQUENCER_MT_pauses")
    except Exception:
        try:
            self.layout.menu("SEQUENCER_MT_pauses")
        except Exception:
            pass


def draw_editor_pauses_menu(self, context):
    try:
        self.layout.menu("SEQUENCER_MT_pauses")
    except Exception:
        pass


def draw_header_pause_cut(self, context):
    try:
        row = self.layout.row(align=True)
        if all_pause_strips(context):
            op = row.operator(
                "sequencer.cut_pause_gap",
                text="Cut Pause",
            )
            op.only_selected = True
        row.popover("SEQUENCER_PT_pauses_popover", text="Pauses")
    except Exception:
        pass


class SEQUENCER_PT_pause_strip(Panel):
    bl_label = "Pause"
    bl_space_type = "SEQUENCE_EDITOR"
    bl_region_type = "UI"
    bl_category = "Pause"

    @classmethod
    def poll(cls, context):
        strip = _active_strip(context)
        if strip is not None and _is_pause_strip(strip):
            return True
        return bool(selected_pause_strips(context))

    def draw(self, context):
        layout = self.layout
        layout.label(text="Remove this pause from the edit")
        op = layout.operator(
            "sequencer.cut_pause_gap",
            text="Cut Pause and Close Gap",
        )
        op.only_selected = True
        layout.separator()
        layout.operator("vse_speed.detect_pauses", text="Detect Pauses")
        layout.operator("vse_speed.clear_pauses", text="Clear Pause Marks")
        layout.separator()
        scene = compat.sequencer_scene(context) or getattr(context, "scene", None)
        if scene is not None and hasattr(scene, "vse_pauses"):
            layout.prop(scene.vse_pauses, "mark_done_after_cut")
        layout.operator("sequencer.mark_edited_to_playhead")
        layout.operator("sequencer.clear_edited_marks")


class PROPERTIES_PT_sequencer_pause(Panel):
    bl_label = "Pause"
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "sequencer"

    @classmethod
    def poll(cls, context):
        return SEQUENCER_PT_pause_strip.poll(context)

    def draw(self, context):
        SEQUENCER_PT_pause_strip.draw(self, context)


_MENU_TARGETS = (
    "SEQUENCER_MT_strip",
    "SEQUENCER_MT_context_menu",
    "SEQUENCER_MT_sequencer_context_menu",
)
_HEADER_TARGETS = (
    "SEQUENCER_HT_header",
)
_EDITOR_MENU_TARGETS = (
    "SEQUENCER_MT_editor_menus",
)
_DRAW_HOOKS = []


CLASSES = (
    VSEPauseSettings,
    VSE_OT_detect_pauses,
    VSE_OT_clear_pauses,
    VSE_OT_jump_pause,
    VSE_OT_select_pauses,
    VSE_OT_cut_pauses,
    VSE_OT_mark_edited,
    VSE_OT_clear_edited,
    SEQUENCER_MT_pauses,
    SEQUENCER_PT_pauses_popover,
    SEQUENCER_PT_pause_strip,
    PROPERTIES_PT_sequencer_pause,
)


def _append_draw(type_name, func):
    target = getattr(bpy.types, type_name, None)
    if target is None:
        return
    try:
        target.append(func)
        _DRAW_HOOKS.append((target, func))
    except Exception:
        pass


def register():
    _DRAW_HOOKS.clear()
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.vse_pauses = PointerProperty(type=VSEPauseSettings)
    for name in _MENU_TARGETS:
        _append_draw(name, draw_pauses_menu)
    for name in _EDITOR_MENU_TARGETS:
        _append_draw(name, draw_editor_pauses_menu)
    for name in _HEADER_TARGETS:
        _append_draw(name, draw_header_pause_cut)


def unregister():
    for target, func in list(_DRAW_HOOKS):
        try:
            target.remove(func)
        except Exception:
            pass
    _DRAW_HOOKS.clear()
    if hasattr(bpy.types.Scene, "vse_pauses"):
        del bpy.types.Scene.vse_pauses
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
