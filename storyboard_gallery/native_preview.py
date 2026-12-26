# SPDX-License-Identifier: GPL-3.0-or-later

"""Observe visible galleries. Never open or reconfigure a Sequencer editor."""

from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

import bpy
import imbuf
from bpy.app.handlers import persistent
import numpy

from . import tiles


_views = {}
_busy = False
_dirty = {}
_last_seen = {}
_attempted = set()


def reset():
    _views.clear()
    _dirty.clear()
    _last_seen.clear()
    _attempted.clear()


def unwatch(region_id):
    _views.pop(region_id, None)
    _last_seen.pop(region_id, None)


def watch(region, selected, keys):
    region_id = region.as_pointer()
    if not keys:
        unwatch(region_id)
        return
    _views[region_id] = (keys[0][1], selected, keys)
    if _last_seen.get(region_id) != selected:
        _last_seen[region_id] = selected
        if selected:
            _dirty[selected] = monotonic() + 0.12
    if not bpy.app.timers.is_registered(tick):
        bpy.app.timers.register(tick, first_interval=0.1)


@persistent
def mark_scene_change(scene, depsgraph):
    if _busy or not _views:
        return
    for source_uid, selected, _ in tuple(_views.values()):
        if selected and scene.session_uid in (selected[0], source_uid):
            _dirty[selected] = monotonic() + 0.35


@persistent
def refresh_after_history(scene):
    # Keep the last good frame visible while the active shot is captured again.
    for _, selected, _ in _views.values():
        if selected and selected[0] == scene.session_uid:
            _dirty[selected] = monotonic() + 0.35


def visible_areas():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type != 'VIEW_3D' or not area.spaces.active.show_region_ui:
                continue
            for region in area.regions:
                if (region.as_pointer() in _views and tiles.has_layout(region)
                        and tiles.panel_visible(area, region)):
                    yield window, area, region


def native_frame(context, source, strip):
    from . import strip_span

    if not hasattr(imbuf.types.ImBuf, 'with_buffer'):
        return None
    span = strip_span(strip)
    if not span or not span[0] <= source.frame_current < span[1]:
        return None
    if not strip.use_reverse_frames and not strip.retiming_keys:
        frame = source.frame_current - round(strip.frame_start) + strip.animation_offset_start
        if strip.scene.frame_start + frame != strip.scene.frame_current:
            return None
    for window in context.window_manager.windows:
        if window.workspace.sequencer_scene != source:
            continue
        for area in window.screen.areas:
            if area.type != 'SEQUENCE_EDITOR':
                continue
            space = area.spaces.active
            if (space.view_type == 'SEQUENCER' or space.display_mode != 'IMAGE'
                    or space.proxy_render_size == 'NONE'):
                continue
            for region in area.regions:
                if region.type == 'PREVIEW' and region.width > 1:
                    return sample_visible_preview(context, window, area, region, source)
    return None


def refresh(context, window, area, source, strip):
    from . import capture_pixels

    try:
        pixels = native_frame(context, source, strip)
    except (OSError, RuntimeError, ValueError):
        pixels = None
    if pixels is not None:
        return pixels

    # Blender also uses a viewport draw for camera-input scene strips. Use
    # evaluated camera data without changing the active scene or playhead.
    shot = strip.scene
    layer = strip.view_layer or (window.view_layer if shot == window.scene else shot.view_layers[0])
    region = next(region for region in area.regions if region.type == 'WINDOW')
    with context.temp_override(window=window, area=area, region=region, scene=shot, view_layer=layer):
        if layer.depsgraph is None:
            layer.update()
        return capture_pixels(shot, layer, area.spaces.active, region, 'SOLID', strip.scene_camera)


def tick():
    from . import _batch, find_scene

    global _busy
    visible = list(visible_areas())
    visible_ids = {region.as_pointer() for _, _, region in visible}
    for region_id in _views.keys() - visible_ids:
        # Hiding the entire sidebar stops its draw handler immediately.
        tiles.forget(region_id)
        unwatch(region_id)
    if not visible:
        reset()
        return None
    active_keys = {_views[region_id][1] for region_id in visible_ids}
    for key in _dirty.keys() - active_keys:
        del _dirty[key]
    if _batch is not None or bpy.app.is_job_running('RENDER'):
        return 0.3
    for window, area, region in visible:
        source_uid, active, keys = _views[region.as_pointer()]
        source = find_scene(source_uid)
        if source is None or source.sequence_editor is None or window.screen.is_animation_playing:
            continue
        strips = source.sequence_editor.strips_all
        if active and active[0] != window.scene.session_uid:
            continue
        pending = active if active and _dirty.get(active, float("inf")) <= monotonic() else None
        if pending is None:
            # Seed empty cards once. Edits only invalidate the active shot.
            pending = next((key for key in keys if key not in _attempted and key not in _dirty), None)
        if pending is None:
            continue
        _dirty.pop(pending, None)
        _attempted.add(pending)
        strip = strips.get(pending[2])
        if strip is None or strip.type != 'SCENE' or strip.scene is None:
            continue
        if pending != active and tiles.has_cached_frame(pending, strip.scene):
            continue
        _busy = True
        try:
            pixels = refresh(bpy.context, window, area, source, strip)
            tiles.update(pending, pixels)
            for _, _, sidebar in visible:
                sidebar.tag_redraw()
        except (RuntimeError, ValueError, ReferenceError, TypeError) as error:
            print(f"Storyboard Gallery: {strip.name}: {error}")
        finally:
            _busy = False
        return 0.12
    return 0.16


def register():
    if not bpy.app.background:
        bpy.app.handlers.depsgraph_update_post.append(mark_scene_change)
        bpy.app.handlers.frame_change_post.append(mark_scene_change)


def unregister():
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)
    for handlers in (bpy.app.handlers.depsgraph_update_post, bpy.app.handlers.frame_change_post):
        if mark_scene_change in handlers:
            handlers.remove(mark_scene_change)
    reset()


def sample_visible_preview(context, window, area, region, source):
    render = source.render
    width = render.resolution_x * render.pixel_aspect_x / render.pixel_aspect_y
    height = render.resolution_y
    left, bottom = region.view2d.view_to_region(-width / 2, -height / 2, clip=False)
    right, top = region.view2d.view_to_region(width / 2, height / 2, clip=False)
    if (
        left < -2 or bottom < -2 or right > region.width + 2 or top > region.height + 2
        or right - left < 8 or top - bottom < 8
    ):
        return None

    # Sequencer draw hooks receive the overlay framebuffer. The native screenshot
    # reads the finished, color-managed editor area without evaluating another frame.
    with TemporaryDirectory(prefix="blender-storyboard-") as directory:
        filepath = str(Path(directory) / "preview.png")
        with context.temp_override(window=window, area=area, region=region):
            if bpy.ops.screen.screenshot_area(filepath=filepath) != {'FINISHED'}:
                return None
        image = imbuf.load(filepath)
        image_width, image_height = image.size
    offset_x = region.x - area.x
    offset_y = region.y - area.y
    x_scale = image_width / area.width
    y_scale = image_height / area.height
    x0 = max(0, round((offset_x + left) * x_scale))
    x1 = min(image_width, round((offset_x + right) * x_scale))
    y0 = max(0, round((offset_y + bottom) * y_scale))
    y1 = min(image_height, round((offset_y + top) * y_scale))
    if x1 <= x0 or y1 <= y0:
        return None
    scale = min(1.0, 256 / max(x1 - x0, y1 - y0))
    out_width = max(1, round((x1 - x0) * scale))
    out_height = max(1, round((y1 - y0) * scale))
    image.crop((x0, y0), (x1 - 1, y1 - 1))
    image.resize((out_width, out_height), method='BILINEAR')
    with image.with_buffer() as buffer:
        rgba = numpy.asarray(buffer).astype(numpy.float32) / 255.0
    return out_width, out_height, rgba.ravel()
