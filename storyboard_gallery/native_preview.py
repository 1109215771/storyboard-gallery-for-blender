# SPDX-License-Identifier: GPL-3.0-or-later

"""Refresh visible storyboard thumbnails after drawing has settled."""

from time import monotonic

import bpy
import imbuf
import numpy
from bpy.app.handlers import persistent

from . import disk_cache, tiles


DEFAULT_REFRESH_DELAY_MS = 100
IDLE_INTERVAL = 0.08
PAINT_POLL_INTERVAL = 0.025
THUMBNAIL_INTERVAL = 0.12
_PAINT_OPERATORS = ('GREASE_PENCIL_OT_', 'PAINT_OT_', 'SCULPT_OT_')

_views = {}
_dirty = {}
_attempted = set()
_busy = False
_painting = False
_quiet_since = 0.0


def reset():
    global _painting, _quiet_since
    _views.clear()
    _dirty.clear()
    _attempted.clear()
    _painting = False
    _quiet_since = 0.0


def refresh_delay(context):
    from . import gallery_preferences

    preferences = gallery_preferences(context)
    delay_ms = preferences.refresh_delay_ms if preferences is not None else DEFAULT_REFRESH_DELAY_MS
    return delay_ms / 1000


def unwatch(region_id):
    _views.pop(region_id, None)


def watch(region, selected, keys):
    region_id = region.as_pointer()
    if not keys:
        unwatch(region_id)
        return
    previous = _views.get(region_id)
    if selected and (previous is None or previous[1] != selected):
        _dirty.setdefault(selected, monotonic())
    _views[region_id] = (keys[0][1], selected, keys)
    if not bpy.app.timers.is_registered(tick):
        bpy.app.timers.register(tick, first_interval=IDLE_INTERVAL)


@persistent
def mark_scene_change(scene, depsgraph):
    if _busy:
        return
    changed_at = monotonic()
    for source_uid, selected, _ in _views.values():
        if selected and scene.session_uid in (selected[0], source_uid):
            _dirty[selected] = changed_at


@persistent
def refresh_after_history(_scene):
    changed_at = monotonic()
    for _, selected, _ in _views.values():
        if selected:
            _dirty[selected] = changed_at


def visible_areas():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type != 'VIEW_3D' or not area.spaces.active.show_region_ui:
                continue
            for region in area.regions:
                if (region.as_pointer() in _views and tiles.has_layout(region)
                        and tiles.panel_visible(area, region)):
                    yield window, area, region


def native_target(context, source, strip):
    from . import strip_span

    span = strip_span(strip)
    if not span or not span[0] <= source.frame_current < span[1]:
        return None
    # The linear frame mapping below does not apply to reversed or retimed strips.
    if strip.use_reverse_frames or strip.retiming_keys:
        return None
    frame = source.frame_current - round(strip.frame_start) + strip.animation_offset_start
    if strip.scene.frame_start + frame != strip.scene.frame_current:
        return None
    for window in context.window_manager.windows:
        if window.workspace.sequencer_scene != source or not hasattr(window, 'screenshot'):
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
                    return window, area, region
    return None


def camera_frame(context, window, area, strip):
    from . import capture_pixels

    shot = strip.scene
    layer = strip.view_layer or (window.view_layer if shot == window.scene else shot.view_layers[0])
    region = next(region for region in area.regions if region.type == 'WINDOW')
    with context.temp_override(window=window, area=area, region=region, scene=shot, view_layer=layer):
        if layer.depsgraph is None:
            layer.update()
        return capture_pixels(shot, layer, area.spaces.active, region, 'SOLID', strip.scene_camera)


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
    bounds = (
        (region.x + max(0, left), region.y + max(0, bottom)),
        (region.x + min(region.width, right), region.y + min(region.height, top)),
    )
    with context.temp_override(window=window, area=area, region=region):
        pixels = window.screenshot(region=bounds)
    height, width, _ = pixels.shape
    if max(width, height) > 256:
        scale = 256 / max(width, height)
        out_size = (max(1, round(width * scale)), max(1, round(height * scale)))
        image = imbuf.new((width, height))
        with image.with_buffer(write=True) as buffer:
            buffer.cast('B')[:] = pixels.cast('B')
        image.resize(out_size, method='BILINEAR')
        with image.with_buffer() as buffer:
            return *out_size, (numpy.asarray(buffer).astype(numpy.float32) / 255.0).ravel()
    rgba = numpy.asarray(pixels).astype(numpy.float32) / 255.0
    return width, height, rgba.ravel()


def capture_thumbnail(context, window, area, source, strip, active):
    if active:
        target = native_target(context, source, strip)
        if target is not None:
            try:
                frame = sample_visible_preview(context, *target, source)
            except (OSError, RuntimeError, ValueError):
                frame = None
            if frame is not None:
                return frame
    return camera_frame(context, window, area, strip)


def manual_refresh(scene_uid):
    for key in tuple(_dirty):
        if key[0] == scene_uid:
            del _dirty[key]
    tiles.invalidate(scene_uid)


@persistent
def save_project(_filepath):
    try:
        disk_cache.follow_save()
    except OSError as error:
        print(f"Storyboard Gallery: {error}")


def pending_thumbnail(views, ready_before):
    for window, area, source, active, _ in views:
        if (active and active[0] == window.scene.session_uid
                and _dirty.get(active, float('inf')) <= ready_before):
            return window, area, source, active, True

    # A shot may have been switched away from before its delay expired.
    for window, area, source, active, _ in views:
        for key, changed_at in _dirty.items():
            if key != active and key[1] == source.session_uid and changed_at <= ready_before:
                return window, area, source, key, False

    # Avoid rendering a missing thumbnail while a more recent edit is settling.
    if _dirty:
        return None
    for window, area, source, active, keys in views:
        for key in keys:
            if key != active and key not in _attempted and not tiles.has_cached_frame(key):
                return window, area, source, key, False
    return None


def painting_windows():
    return {
        window.as_pointer() for window in bpy.context.window_manager.windows
        if any(operator.bl_idname.startswith(_PAINT_OPERATORS) for operator in window.modal_operators)
    }


def tick():
    from . import _batch, find_scene

    global _busy, _painting, _quiet_since
    visible = list(visible_areas())
    visible_ids = {region.as_pointer() for _, _, region in visible}
    for region_id in _views.keys() - visible_ids:
        tiles.forget(region_id)
        unwatch(region_id)
    if not visible:
        reset()
        return None
    if _batch is not None or bpy.app.is_job_running('RENDER'):
        return 0.3

    now = monotonic()
    painting = painting_windows()
    if painting:
        _painting = True
        for window, _, region in visible:
            _, active, _ = _views[region.as_pointer()]
            if active and window.as_pointer() in painting:
                _dirty[active] = now
        return PAINT_POLL_INTERVAL
    if _painting:
        _painting = False
        _quiet_since = now
    delay = refresh_delay(bpy.context)
    ready_before = now - delay
    if _quiet_since > ready_before:
        return min(IDLE_INTERVAL, _quiet_since + delay - now)

    views = []
    for window, area, region in visible:
        source_uid, active, keys = _views[region.as_pointer()]
        source = find_scene(source_uid)
        if source is not None and source.sequence_editor is not None and not window.screen.is_animation_playing:
            views.append((window, area, source, active, keys))
    visible_sources = {source_uid for source_uid, _, _ in _views.values()}
    for key in tuple(_dirty):
        if key[1] not in visible_sources:
            del _dirty[key]
    visible_keys = {key for _, _, keys in _views.values() for key in keys}
    _attempted.intersection_update(visible_keys)

    pending = pending_thumbnail(views, ready_before)
    if pending is None:
        wait = min((changed_at - ready_before for changed_at in _dirty.values()
                    if changed_at > ready_before), default=IDLE_INTERVAL)
        return min(IDLE_INTERVAL, wait)
    window, area, source, key, active = pending
    _dirty.pop(key, None)
    _attempted.add(key)
    strip = source.sequence_editor.strips_all.get(key[2])
    if strip is None or strip.type != 'SCENE' or strip.scene is None or strip.scene.session_uid != key[0]:
        return THUMBNAIL_INTERVAL

    _busy = True
    try:
        frame = capture_thumbnail(bpy.context, window, area, source, strip, active)
        disk_cache.write(disk_cache.path_for(strip.scene, source, strip.name), frame)
        if key in visible_keys:
            tiles.update(key, frame)
        for _, _, sidebar in visible:
            sidebar.tag_redraw()
    except (OSError, RuntimeError, ValueError, ReferenceError, TypeError) as error:
        print(f"Storyboard Gallery: {strip.name}: {error}")
    finally:
        _busy = False
    return THUMBNAIL_INTERVAL


def register():
    if not bpy.app.background:
        bpy.app.handlers.depsgraph_update_post.append(mark_scene_change)
        bpy.app.handlers.frame_change_post.append(mark_scene_change)
        bpy.app.handlers.save_post.append(save_project)


def unregister():
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)
    for handlers in (bpy.app.handlers.depsgraph_update_post, bpy.app.handlers.frame_change_post):
        if mark_scene_change in handlers:
            handlers.remove(mark_scene_change)
    if save_project in bpy.app.handlers.save_post:
        bpy.app.handlers.save_post.remove(save_project)
    reset()
