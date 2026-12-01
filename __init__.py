from __future__ import annotations

bl_info = {
    "name": "Scene Playback Speed",
    "author": "Andre (original author), enhanced by PTALTS-LK",
    # 上游版本 1.7.43；本 fork 版本 1.7.43-lkrmk-0.0.1 ——
    # bl_info["version"] 只接受整数元组，fork 计数见 blender_manifest.toml。
    "version": (1, 7, 43),
    "blender": (4, 2, 0),
    "location": "Timeline / Sequencer playback bar, Sequencer > Strip > Pauses",
    "description": (
        "Smooth preview playback speed (no skipped frames) as native sliders "
        "in the timeline, plus silence/pause detection for cutting dead air"
    ),
    "doc_url": "https://github.com/PTALTS-LK/Scene-Playback-Speed",
    "tracker_url": "https://github.com/PTALTS-LK/Scene-Playback-Speed/issues",
    "category": "Sequencer",
}

from . import playback
from . import silence


def register():
    playback.register()
    silence.register()


def unregister():
    silence.unregister()
    playback.unregister()
