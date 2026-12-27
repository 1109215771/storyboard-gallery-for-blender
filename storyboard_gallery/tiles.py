# SPDX-License-Identifier: GPL-3.0-or-later

"""Native, text-free hit targets with a matching image layer in the sidebar."""

import bpy
import gpu
import numpy
from gpu_extras.batch import batch_for_shader
from gpu_extras.presets import draw_texture_2d

from . import disk_cache


_layouts = {}
_visible = {}
_static_textures = {}
_handler = None
PANEL_INSETS = 54


def reset():
    _static_textures.clear()
    _visible.clear()
    _layouts.clear()


def forget(region_id):
    _layouts.pop(region_id, None)
    _visible.pop(region_id, None)
    prune_textures()


def prune_textures():
    keys = set().union(*_visible.values())
    for key in _static_textures.keys() - keys:
        del _static_textures[key]


def has_layout(region):
    return region.as_pointer() in _layouts


def panel_width(region):
    scale = bpy.context.preferences.system.ui_scale or 1.0
    view = region.view2d
    return (view.region_to_view(region.width, 0)[0] - view.region_to_view(0, 0)[0]) / scale


def panel_visible(area, region):
    # Clicking the active tab leaves a narrow tab strip with the same category
    # and show_region_ui still true. Only draw if there is room for panel content.
    return (area.type == 'VIEW_3D' and area.spaces.active.show_region_ui
            and region.type == 'UI' and region.active_panel_category == "分镜画廊"
            and region.width > 1 and panel_width(region) > PANEL_INSETS)


def invalidate(uid):
    for key in tuple(_static_textures):
        if key[0] == uid:
            del _static_textures[key]


def key_for(source, strip):
    return (strip.scene.session_uid, source.session_uid, strip.name)


def texture_from_frame(width, height, rgba):
    pixels = numpy.ascontiguousarray(rgba, dtype=numpy.float32)
    data = gpu.types.Buffer('FLOAT', width * height * 4, pixels)
    return gpu.types.GPUTexture((width, height), format='RGBA8', data=data)


def update(key, frame):
    _static_textures[key] = texture_from_frame(*frame)


def has_cached_frame(key):
    return _static_textures.get(key) is not None


def load_texture(scene, source, strip_name):
    for path in disk_cache.candidates(scene, source, strip_name):
        try:
            return texture_from_frame(*disk_cache.read(path))
        except (OSError, RuntimeError, ValueError, TypeError):
            continue

    # Older projects can still display their existing packed thumbnails.
    image = scene.storyboard_gallery.thumbnail
    if image:
        width, height = image.size
        if not width or not height:
            return None
        pixels = numpy.empty(width * height * 4, dtype=numpy.float32)
        image.pixels.foreach_get(pixels)
    else:
        preview = scene.preview
        if preview is None or not all(preview.image_size):
            return None
        width, height = preview.image_size
        pixels = preview.image_pixels_float[:]
    return texture_from_frame(width, height, pixels)


def layout_grid(context, layout, source, strips, active, columns=1):
    region = context.region
    scale = context.preferences.system.ui_scale or 1.0
    # The tab strip takes one UI unit. Measure in View2D units so scrolling
    # and sidebar zoom apply to the images and the underlying operators alike.
    usable = panel_width(region) - PANEL_INSETS
    if usable < 8:
        return
    columns = max(1, min(3, int(columns)))
    cell_width = usable / columns
    if cell_width < 8:
        return
    render = source.render
    aspect = (render.resolution_x * render.pixel_aspect_x) / (
        render.resolution_y * render.pixel_aspect_y
    )
    height = min(220, max(36, round((cell_width - 4) / aspect) + 4))
    grid = layout.column(align=True)
    entries = []
    for start in range(0, len(strips), columns):
        row = grid.split(align=True)
        row.scale_y = height / 20
        items = strips[start:start + columns]
        for strip in items:
            # A whitespace label reserves the entire cell for native hit testing.
            row.context_pointer_set("storyboard_card_strip", strip)
            button = row.operator("storyboard_gallery.switch", text=" ", emboss=False)
            button.source_uid = source.session_uid
            button.strip_name = strip.name
            entries.append((key_for(source, strip), strip == active))
        for _ in range(columns - len(items)):
            row.label(text="")
    _layouts[region.as_pointer()] = (columns, cell_width, height, scale, entries)


def rectangle(x, y, width, height, color):
    shader = gpu.shader.from_builtin('UNIFORM_COLOR')
    vertices = ((x, y), (x + width, y), (x + width, y + height), (x, y + height))
    shader.bind()
    shader.uniform_float('color', color)
    batch_for_shader(shader, 'TRI_FAN', {"pos": vertices}).draw(shader)


def draw_grid():
    from . import native_preview

    context = bpy.context
    region = context.region
    if region is None:
        return
    if not panel_visible(context.area, region):
        forget(region.as_pointer())
        native_preview.unwatch(region.as_pointer())
        return
    layout = _layouts.get(region.as_pointer())
    if not layout:
        native_preview.unwatch(region.as_pointer())
        return
    columns, cell_width, height, scale, entries = layout
    scenes = {scene.session_uid: scene for scene in bpy.data.scenes}
    source = scenes.get(entries[0][0][1]) if entries else None
    if source is None:
        forget(region.as_pointer())
        native_preview.unwatch(region.as_pointer())
        return
    project = region.view2d.view_to_region
    border = max(1, round(1.6 * scale))
    visible = []
    selected = None
    for index, (key, active) in enumerate(entries):
        row, col = divmod(index, columns)
        # Panel inset and one header containing the source selector.
        left = 17 + col * cell_width
        top = -34 - row * height
        x, y = project((left + 2) * scale, (top - height + 2) * scale, clip=False)
        right, upper = project((left + cell_width - 2) * scale, (top - 2) * scale, clip=False)
        if upper <= 0 or y >= region.height:
            continue
        scene = scenes.get(key[0])
        if scene is None:
            continue
        visible.append(key)
        if active:
            selected = key
        if key not in _static_textures:
            _static_textures[key] = load_texture(scene, source, key[2])
        texture = _static_textures[key]
        width, tile_height = right - x, upper - y
        outline = (0.24, 0.53, 0.89, 1.0) if active else (0.15, 0.15, 0.15, 1.0)
        rectangle(x - border, y - border, width + 2 * border, tile_height + 2 * border, outline)
        rectangle(x, y, width, tile_height, (0.11, 0.11, 0.11, 1.0))
        if texture is None:
            rectangle(x + width / 2 - 7, y + tile_height / 2 - 4, 14, 8, (0.32, 0.32, 0.32, 1))
            continue
        ratio = min(width / texture.width, tile_height / texture.height)
        w, h = round(texture.width * ratio), round(texture.height * ratio)
        draw_texture_2d(texture, (x + (width - w) // 2, y + (tile_height - h) // 2), w, h)
    _visible[region.as_pointer()] = set(visible)
    prune_textures()
    native_preview.watch(region, selected, visible)


def register():
    global _handler
    if not bpy.app.background:
        _handler = bpy.types.SpaceView3D.draw_handler_add(draw_grid, (), 'UI', 'POST_PIXEL')


def unregister():
    global _handler
    if _handler is not None:
        bpy.types.SpaceView3D.draw_handler_remove(_handler, 'UI')
        _handler = None
    reset()
