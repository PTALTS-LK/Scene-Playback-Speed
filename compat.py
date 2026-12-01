"""Blender 4.2–5.x sequencer API shims."""

from __future__ import annotations

import bpy


def sequencer_scene(context):
    space = getattr(context, "space_data", None)
    if space is not None and getattr(space, "type", None) == "SEQUENCE_EDITOR":
        scene = getattr(context, "sequencer_scene", None)
        if scene is not None:
            return scene
    return getattr(context, "scene", None)


def ensure_editor(scene):
    editor = scene.sequence_editor
    if editor is None:
        editor = scene.sequence_editor_create()
    return editor


def strip_collection(editor):
    if hasattr(editor, "strips"):
        return editor.strips
    return editor.sequences


def all_strips(editor):
    if editor is None:
        return []
    if hasattr(editor, "strips_all"):
        return list(editor.strips_all)
    if hasattr(editor, "sequences_all"):
        return list(editor.sequences_all)
    collection = strip_collection(editor)
    return list(collection) if collection is not None else []


def strip_start(strip):
    if hasattr(strip, "frame_final_start"):
        return int(strip.frame_final_start)
    if hasattr(strip, "left_handle"):
        return int(strip.left_handle)
    return int(strip.frame_start)


def strip_end(strip):
    if hasattr(strip, "frame_final_end"):
        return int(strip.frame_final_end)
    if hasattr(strip, "right_handle"):
        return int(strip.right_handle)
    duration = getattr(strip, "frame_final_duration", None)
    if duration is None:
        duration = getattr(strip, "duration", 0)
    return strip_start(strip) + int(duration)


def scene_fps(scene):
    fps = float(scene.render.fps)
    base = float(scene.render.fps_base) or 1.0
    return fps / base


def new_color_strip(editor, name, channel, frame_start, frame_end):
    collection = strip_collection(editor)
    length = max(1, int(frame_end) - int(frame_start))
    attempts = (
        dict(
            name=name,
            type="COLOR",
            channel=int(channel),
            frame_start=int(frame_start),
            frame_end=int(frame_end),
        ),
        dict(
            name=name,
            type="COLOR",
            channel=int(channel),
            frame_start=int(frame_start),
            length=length,
        ),
    )
    last_error = None
    for kwargs in attempts:
        try:
            return collection.new_effect(**kwargs)
        except TypeError as error:
            last_error = error
    raise last_error


def next_free_channel(editor, preferred=None):
    used = [strip.channel for strip in all_strips(editor)]
    if not used:
        return 1 if preferred is None else int(preferred)
    highest = max(used)
    channel = highest + 1
    if channel > 128:
        channel = 128
    return channel


def strip_filepath(strip):
    if strip.type == "SOUND" and getattr(strip, "sound", None):
        sound = strip.sound
        path = getattr(sound, "filepath", "")
        return bpy.path.abspath(path) if path else ""
    if strip.type == "MOVIE":
        path = getattr(strip, "filepath", "")
        return bpy.path.abspath(path) if path else ""
    return ""
