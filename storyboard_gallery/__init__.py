# SPDX-License-Identifier: GPL-3.0-or-later

"""Browse the camera scene strips in a Blender edit."""

from time import monotonic

import bpy
import gpu
import numpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, EnumProperty, IntProperty, PointerProperty, StringProperty

from . import disk_cache, native_preview, tiles


THUMBNAIL_EDGE = 256
_batch = None


def strip_span(strip):
    start, end = strip.frame_final_start, strip.frame_final_end
    parent = strip.parent_meta()
    while parent is not None and not parent.mute:
        start = max(start, parent.frame_final_start)
        end = min(end, parent.frame_final_end)
        parent = parent.parent_meta()
    return (start, end) if parent is None and start < end else None


def scene_strips(source):
    editor = source.sequence_editor
    if editor is None:
        return []
    shots = []
    for strip in editor.strips_all:
        if (
            strip.type != 'SCENE' or strip.scene is None or strip.scene == source
            or strip.scene_input != 'CAMERA' or strip.mute
        ):
            continue
        span = strip_span(strip)
        if span is not None:
            shots.append((span[0], strip.channel, strip))
    shots.sort(key=lambda entry: entry[:2])
    return [strip for _, _, strip in shots]


def edit_scenes():
    return [
        scene for scene in bpy.data.scenes
        if scene.sequence_editor is not None and scene_strips(scene)
    ]


def gallery_source(context):
    selected = context.window_manager.storyboard_gallery_source
    if selected is not None and selected.sequence_editor is not None:
        return selected
    native_source = getattr(context.workspace, "sequencer_scene", None)
    if native_source is not None and native_source.sequence_editor is not None:
        return native_source
    if scene_strips(context.scene):
        return context.scene
    recent = find_scene(context.window_manager.storyboard_gallery_recent_source)
    if recent is not None and recent.sequence_editor is not None:
        return recent
    candidates = edit_scenes()
    return candidates[0] if len(candidates) == 1 else None


def find_scene(uid):
    return next((scene for scene in bpy.data.scenes if scene.session_uid == uid), None)


def redraw():
    for window in bpy.context.window_manager.windows:
        for area in window.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()


@persistent
def clear_previews(_filepath):
    native_preview.reset()
    tiles.reset()
    disk_cache.reset()


@persistent
def stop_refresh_before_load(_filepath):
    clear_previews(_filepath)
    if _batch is not None:
        _batch.cancel(bpy.context)


def thumbnail_size(scene):
    render = scene.render
    width = render.resolution_x * render.pixel_aspect_x
    height = render.resolution_y * render.pixel_aspect_y
    scale = THUMBNAIL_EDGE / max(width, height)
    return max(1, round(width * scale)), max(1, round(height * scale))


def capture_pixels(scene, view_layer, space, region, quality, camera=None):
    camera = camera or scene.camera
    if camera is None:
        raise RuntimeError("场景没有活动相机")
    if camera.data.type == 'PANO':
        raise RuntimeError("全景相机暂不支持视口预览")
    if camera.name not in view_layer.objects:
        raise RuntimeError("活动相机不在当前视图层")
    if space.local_view is not None:
        raise RuntimeError("请退出局部视图后再刷新缩略图")

    width, height = thumbnail_size(scene)
    depsgraph = view_layer.depsgraph
    if depsgraph is None:
        raise RuntimeError("场景尚未求值")
    evaluated_camera = camera.evaluated_get(depsgraph)
    view = evaluated_camera.matrix_world.normalized().inverted()
    projection = evaluated_camera.calc_matrix_camera(depsgraph, x=width, y=height)

    original_shading = space.shading.type
    original_overlays = space.overlay.show_overlays
    buffer = gpu.types.GPUOffScreen(width, height)
    try:
        if original_shading != quality:
            space.shading.type = quality
        if original_overlays:
            space.overlay.show_overlays = False
        buffer.draw_view3d(
            scene, view_layer, space, region, view, projection,
            do_color_management=True, draw_background=True,
        )
        with buffer.bind():
            framebuffer = gpu.state.active_framebuffer_get()
            pixels = framebuffer.read_color(0, 0, width, height, 4, 0, 'UBYTE')
            pixels.dimensions = width * height * 4
            rgba = numpy.frombuffer(pixels, dtype=numpy.uint8).astype(numpy.float32) / 255.0
    finally:
        if original_overlays:
            space.overlay.show_overlays = True
        if original_shading != quality:
            space.shading.type = original_shading
        buffer.free()
    return width, height, rgba


def refresh_thumbnail(context, scene, quality):
    if not scene.is_editable:
        raise RuntimeError("链接场景的缩略图需在源工程中刷新")

    window = context.window
    area = context.area
    region = next(region for region in area.regions if region.type == 'WINDOW')
    space = area.spaces.active
    layer = window.view_layer if scene == window.scene else scene.view_layers[0]
    with context.temp_override(window=window, area=area, region=region, scene=scene, view_layer=layer):
        if layer.depsgraph is None:
            layer.update()
        frame = capture_pixels(scene, layer, space, region, quality)

    disk_cache.write(disk_cache.path_for(scene), frame)
    native_preview.manual_refresh(scene.session_uid)


class STORYBOARD_PG_scene(bpy.types.PropertyGroup):
    thumbnail: PointerProperty(type=bpy.types.Image, options=set())


def drawing_target(layer, previous):
    def can_draw(obj):
        return (obj is not None and obj.type == 'GREASEPENCIL' and obj.is_editable
                and obj.data.is_editable and not obj.hide_select and obj.visible_get(view_layer=layer))

    active = layer.objects.active
    if can_draw(active):
        return active
    if layer.objects.get(previous.name) == previous and can_draw(previous):
        return previous
    candidates = [obj for obj in layer.objects if can_draw(obj)]
    return candidates[0] if len(candidates) == 1 else None


def switch_shot(context, scene, view_layer=None):
    window = context.window
    if window.scene == scene:
        return
    previous = window.view_layer.objects.active
    painting = previous is not None and previous.mode == 'PAINT_GREASE_PENCIL'
    window.scene = scene
    if view_layer is not None and window.view_layer != view_layer:
        window.view_layer = view_layer
    if not painting:
        return

    layer = window.view_layer
    target = drawing_target(layer, previous)
    if target is None:
        return
    if layer.objects.active != target:
        target.select_set(True, view_layer=layer)
        layer.objects.active = target
    if target.mode != 'PAINT_GREASE_PENCIL':
        region = next(r for r in context.area.regions if r.type == 'WINDOW')
        with context.temp_override(window=window, area=context.area, region=region,
                                   scene=scene, view_layer=layer):
            if bpy.ops.object.mode_set.poll():
                bpy.ops.object.mode_set(mode='PAINT_GREASE_PENCIL')


class STORYBOARD_OT_switch(bpy.types.Operator):
    bl_idname = "storyboard_gallery.switch"
    bl_label = "切换到分镜"
    bl_description = "打开这个片段引用的分镜场景"

    source_uid: IntProperty(options={'SKIP_SAVE'})
    strip_name: StringProperty(options={'SKIP_SAVE'})

    @classmethod
    def description(cls, context, properties):
        return properties.strip_name or cls.bl_description

    def execute(self, context):
        source = find_scene(self.source_uid)
        if source is None or source.sequence_editor is None:
            return {'CANCELLED'}
        strip = source.sequence_editor.strips_all.get(self.strip_name)
        if strip is None or strip.type != 'SCENE' or strip.scene is None:
            return {'CANCELLED'}
        context.window_manager.storyboard_gallery_recent_source = source.session_uid
        context.window_manager.storyboard_gallery_active_strip = strip.name
        switch_shot(context, strip.scene)
        redraw()
        return {'FINISHED'}


def shot_context_menu(self, context):
    button = getattr(context, "button_operator", None)
    if getattr(getattr(button, "bl_rna", None), "identifier", "") == "STORYBOARD_GALLERY_OT_switch":
        source = find_scene(button.source_uid)
        strip = source.sequence_editor.strips_all.get(button.strip_name) if source and source.sequence_editor else None
    else:
        strip = getattr(context, "storyboard_card_strip", None)
        source = strip.id_data if strip else None
    if not strip or not strip.scene:
        return
    layout = self.layout
    layout.operator_context = 'INVOKE_DEFAULT'
    layout.label(text=strip.name, icon='SEQUENCE', translate=False)
    for action, label, icon in (
        ('BEFORE', "以此镜头为模板，向前插入", 'TRIA_UP'),
        ('AFTER', "以此镜头为模板，向后插入", 'TRIA_DOWN'),
        ('RENAME', "重命名片段…", 'GREASEPENCIL'),
        ('LOCATE', "在剪辑中定位", 'VIEWZOOM'),
    ):
        if action == 'RENAME':
            layout.separator()
        item = layout.operator(STORYBOARD_OT_card.bl_idname, text=label, icon=icon)
        item.action = action
        item.source_uid = source.session_uid
        item.strip_name = strip.name
    layout.separator()


def copy_shot(reference):
    # Scene New operates on the window scene. The clicked card can belong to
    # another scene, and a context-only override leaves the window out of sync.
    window = bpy.context.window
    previous, layer = window.scene, window.view_layer
    prefs = bpy.context.preferences
    try:
        if previous != reference:
            window.scene = reference
        if window.scene != reference:
            raise RuntimeError("无法切换到模板场景")

        # FULL_COPY follows the user's duplication preferences. Keep local
        # drawing, camera and animation edits independent even with linking on.
        keys = ("use_duplicate_camera", "use_duplicate_grease_pencil",
                "use_duplicate_mesh", "use_duplicate_action", "use_duplicate_material")
        disabled = [key for key in keys if not getattr(prefs.edit, key)]
        dirty = prefs.is_dirty
        try:
            for key in disabled:
                setattr(prefs.edit, key, True)
            result = bpy.ops.scene.new(type='FULL_COPY')
        finally:
            for key in disabled:
                setattr(prefs.edit, key, False)
            prefs.is_dirty = dirty
        if 'FINISHED' not in result or window.scene == reference:
            raise RuntimeError("无法复制模板场景")
        return window.scene
    finally:
        # Leave the final switch (including Grease Pencil mode) to switch_shot.
        if window.scene != previous:
            window.scene = previous
        if window.view_layer != layer:
            window.view_layer = layer


def match_shot_strip(added, anchor, cut, length):
    shot = added.scene
    shot.storyboard_gallery.thumbnail = None
    if anchor.view_layer is not None:
        added.view_layer = shot.view_layers[anchor.view_layer.name]
    if anchor.scene_camera is not None:
        # Full copy preserves collection order, but renames duplicated objects.
        index = list(anchor.scene.objects).index(anchor.scene_camera)
        camera = shot.objects[index]
        if camera.type != 'CAMERA' or camera == anchor.scene_camera:
            raise ValueError("无法复制片段指定的相机")
        shot.camera = camera
        added.scene_camera = camera

    # Keep the template's frame numbers for drawings and keyframes. Trim the
    # strip, not the scene. Blender can change channels during intermediate edits.
    added.use_reverse_frames = anchor.use_reverse_frames
    if anchor.content_trim_start or anchor.content_trim_end:
        added.content_trim_start = anchor.content_trim_start
        added.content_trim_end = anchor.content_trim_end
    if anchor.left_handle_offset:
        added.left_handle_offset = anchor.left_handle_offset
    if added.left_handle != cut:
        added.content_start = cut - anchor.left_handle_offset
    if added.duration != length:
        added.duration = length
    if added.channel != anchor.channel:
        added.channel = anchor.channel


def insert_shot(source, anchor, before):
    editor = source.sequence_editor
    if anchor.parent_meta() or editor.meta_stack:
        raise ValueError("请先退出复合片段，并选择顶层镜头")
    cut = anchor.left_handle if before else anchor.right_handle
    length = anchor.right_handle - anchor.left_handle
    moving = []
    for strip in editor.strips:
        camera = strip.type == 'SCENE' and strip.scene_input == 'CAMERA'
        if strip.right_handle <= cut:
            continue
        if not camera:
            if strip.channel == anchor.channel or strip.type == 'META':
                raise ValueError("后方有复合片段或同轨其他素材，请先在剪辑中整理")
            continue
        if strip.left_handle < cut:
            raise ValueError("插入点有跨越该位置的镜头，请先处理重叠")
        if strip.lock or editor.channels[strip.channel].lock:
            raise ValueError("后续镜头或轨道已锁定")
        moving.append((strip.left_handle, strip, strip.content_start, strip.channel))
    if anchor.lock or editor.channels[anchor.channel].lock:
        raise ValueError("当前镜头或轨道已锁定")
    moving.sort(key=lambda item: item[0], reverse=True)
    old_end = source.frame_end
    shot = copy_shot(anchor.scene)
    added = None
    shifted = []
    try:
        for left, strip, start, channel in moving:
            shifted.append((strip, start, channel))
            strip.content_start = start + length
            if strip.left_handle != left + length or strip.channel != channel:
                raise ValueError("无法在原轨道顺延镜头")
        added = editor.strips.new_scene(shot.name, shot, anchor.channel, cut)
        match_shot_strip(added, anchor, cut, length)
        if added.channel != anchor.channel or added.left_handle != cut or added.right_handle != cut + length:
            raise ValueError("插入位置或时长超出范围")
        source.frame_end = max(old_end, added.right_handle - 1,
                               max((s.right_handle - 1 for s, _, _ in shifted), default=0))
        return added
    except Exception:
        if added is not None:
            editor.strips.remove(added)
        for strip, start, channel in reversed(shifted):
            strip.content_start = start
            if strip.channel != channel:
                strip.channel = channel
        source.frame_end = old_end
        bpy.data.scenes.remove(shot)
        raise


class STORYBOARD_OT_card(bpy.types.Operator):
    bl_idname = "storyboard_gallery.card"
    bl_label = "分镜操作"
    bl_options = {'UNDO', 'INTERNAL'}

    source_uid: IntProperty(options={'SKIP_SAVE'})
    strip_name: StringProperty(options={'SKIP_SAVE'})
    action: EnumProperty(items=[(k, k, "") for k in ('BEFORE', 'AFTER', 'RENAME', 'LOCATE')])
    title: StringProperty(name="片段名", options={'SKIP_SAVE'})

    def invoke(self, context, event):
        if self.action == 'RENAME':
            self.title = self.strip_name
            return context.window_manager.invoke_props_dialog(self, title="重命名片段")
        return self.execute(context)

    def draw(self, context):
        self.layout.prop(self, "title")
        self.layout.label(text="仅修改剪辑中的片段名，保留场景名")

    def execute(self, context):
        source = find_scene(self.source_uid)
        if not source or not source.sequence_editor or _batch is not None:
            self.report({'WARNING'}, "请等待刷新完成或重新打开画廊")
            return {'CANCELLED'}
        editor = source.sequence_editor
        strip = editor.strips_all.get(self.strip_name)
        if strip not in scene_strips(source):
            return {'CANCELLED'}
        wm = context.window_manager
        if self.action == 'LOCATE':
            # Keep both the drawing scene and the edit playhead untouched.
            for other in editor.strips_all:
                other.select_left_handle = other.select_right_handle = False
                other.select = other == strip
            editor.active_strip = strip
            for window in wm.windows:
                for area in window.screen.areas:
                    if area.type == 'SEQUENCE_EDITOR':
                        area.tag_redraw()
            return {'FINISHED'}
        elif not source.is_editable:
            self.report({'WARNING'}, "剪辑场景只读")
            return {'CANCELLED'}
        elif self.action == 'RENAME':
            if not self.title.strip():
                self.report({'WARNING'}, "请输入片段名")
                return {'CANCELLED'}
            strip.name = self.title.strip()
            if wm.storyboard_gallery_active_strip == self.strip_name:
                wm.storyboard_gallery_active_strip = strip.name
        else:
            try:
                strip = insert_shot(source, strip, self.action == 'BEFORE')
            except Exception as error:
                self.report({'WARNING'}, str(error))
                return {'CANCELLED'}
            wm.storyboard_gallery_active_strip = strip.name
            switch_shot(context, strip.scene, strip.view_layer)
        wm.storyboard_gallery_recent_source = source.session_uid
        redraw()
        return {'FINISHED'}


class STORYBOARD_OT_source(bpy.types.Operator):
    bl_idname = "storyboard_gallery.source"
    bl_label = "选择剪辑场景"
    bl_description = "将此场景的序列编辑器作为画廊来源"

    scene_uid: IntProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        source = find_scene(self.scene_uid)
        context.window_manager.storyboard_gallery_source = source
        context.window_manager.storyboard_gallery_active_strip = ""
        redraw()
        return {'FINISHED'}


class STORYBOARD_OT_refresh(bpy.types.Operator):
    bl_idname = "storyboard_gallery.refresh"
    bl_label = "刷新缩略图"
    bl_description = "从活动相机生成 256 像素的视口预览"

    all_scenes: BoolProperty(options={'SKIP_SAVE'})

    @classmethod
    def poll(cls, context):
        return _batch is None and context.area is not None and context.area.type == 'VIEW_3D'

    def execute(self, context):
        global _batch
        quality = context.window_manager.storyboard_gallery_quality
        source = gallery_source(context)
        scenes = list(dict.fromkeys(
            strip.scene for strip in scene_strips(source)
        )) if source is not None else []
        if not self.all_scenes:
            if context.scene not in scenes:
                self.report({'WARNING'}, "请先打开要刷新的分镜")
                return {'CANCELLED'}
            try:
                refresh_thumbnail(context, context.scene, quality)
            except (OSError, RuntimeError, ValueError) as error:
                self.report({'WARNING'}, str(error))
                return {'CANCELLED'}
            redraw()
            return {'FINISHED'}

        self._pending = [
            scene.session_uid for scene in scenes
            if scene.is_editable and scene.camera is not None
        ]
        if not self._pending:
            self.report({'WARNING'}, "可见分镜中没有可刷新的相机")
            return {'CANCELLED'}
        self._total = len(self._pending)
        self._done = 0
        self._errors = []
        self._quality = quality
        self._area = context.area.as_pointer()
        self._wm = context.window_manager
        self._next_tick = monotonic()
        self._timer = self._wm.event_timer_add(0.12, window=context.window)
        _batch = self
        self._wm.modal_handler_add(self)
        redraw()
        return {'RUNNING_MODAL'}

    def cancel(self, context):
        global _batch
        if getattr(self, "_timer", None) is not None:
            self._wm.event_timer_remove(self._timer)
            self._timer = None
        if _batch is self:
            _batch = None
        redraw()

    def modal(self, context, event):
        if _batch is not self:
            return {'CANCELLED'}
        if event.type == 'ESC':
            self.cancel(context)
            self.report({'INFO'}, f"已停止刷新，保留已更新的 {self._done} 张缩略图")
            return {'CANCELLED'}
        if event.type != 'TIMER' or monotonic() < self._next_tick:
            return {'PASS_THROUGH'}
        self._next_tick = monotonic() + 0.12
        area = next(
            (area for area in context.window.screen.areas if area.as_pointer() == self._area),
            None,
        )
        if area is None or area.type != 'VIEW_3D':
            self.cancel(context)
            return {'CANCELLED'}
        scene = find_scene(self._pending.pop(0))
        if scene is not None:
            try:
                with context.temp_override(area=area):
                    refresh_thumbnail(context, scene, self._quality)
            except (OSError, RuntimeError, ValueError) as error:
                self._errors.append(f"{scene.name} · {error}")
            else:
                self._done += 1
        if self._pending:
            area.tag_redraw()
            return {'RUNNING_MODAL'}
        self.cancel(context)
        if self._errors:
            self.report(
                {'WARNING'}, f"已更新 {self._done} 张，失败 {len(self._errors)} 张 · {self._errors[0]}",
            )
        else:
            self.report({'INFO'}, f"已更新 {self._done} 张缩略图")
        return {'FINISHED'}


def gallery_preferences(context):
    addon = context.preferences.addons.get(__package__)
    return addon.preferences if addon else None


def gallery_columns(context):
    preferences = gallery_preferences(context)
    return int(preferences.column_count) if preferences else 1


class STORYBOARD_AP_preferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    column_count: EnumProperty(
        name="画廊列数",
        description="固定每行显示的分镜缩略图数量",
        items=tuple((str(n), f"{n} 列", f"每行显示 {n} 张缩略图") for n in range(1, 4)),
        default='1',
        update=lambda self, context: redraw(),
    )
    refresh_delay_ms: IntProperty(
        name="停笔刷新延迟（毫秒）",
        description="停止绘画后，等待多久再自动更新分镜缩略图",
        default=native_preview.DEFAULT_REFRESH_DELAY_MS,
        min=0,
        max=5000,
        soft_max=1000,
    )

    def draw(self, context):
        self.layout.prop(self, "column_count")
        self.layout.prop(self, "refresh_delay_ms")


class STORYBOARD_MT_options(bpy.types.Menu):
    bl_idname = "STORYBOARD_MT_options"
    bl_label = "画廊设置"

    def draw(self, context):
        layout = self.layout
        layout.operator(STORYBOARD_OT_refresh.bl_idname, text="刷新当前分镜", icon='FILE_REFRESH')
        layout.prop_menu_enum(context.window_manager, "storyboard_gallery_quality")
        preferences = gallery_preferences(context)
        if preferences is not None:
            layout.separator()
            layout.prop_menu_enum(preferences, "column_count", text="画廊列数")
            layout.prop(preferences, "refresh_delay_ms")


class STORYBOARD_MT_sources(bpy.types.Menu):
    bl_idname = "STORYBOARD_MT_sources"
    bl_label = "剪辑场景"

    def draw(self, context):
        layout = self.layout
        layout.operator(STORYBOARD_OT_source.bl_idname, text="自动选择", icon='FILE_REFRESH')
        source = gallery_source(context)
        for scene in edit_scenes():
            operator = layout.operator(
                STORYBOARD_OT_source.bl_idname, text=scene.name, translate=False,
                icon='CHECKMARK' if scene == source else 'SEQUENCE',
            )
            operator.scene_uid = scene.session_uid


class STORYBOARD_PT_gallery(bpy.types.Panel):
    bl_idname = "STORYBOARD_PT_gallery"
    bl_label = "分镜画廊"
    bl_category = "分镜画廊"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    # Blender inserts headerless panels before regular tabs, including Item.
    bl_options = {'HEADER_LAYOUT_EXPAND'}

    def draw_header(self, context):
        # Blender skips draw() when collapsed. Discard the old grid in that case.
        tiles.forget(context.region.as_pointer())
        if not properties_ready():
            return
        layout = self.layout
        layout.operator_context = 'EXEC_DEFAULT'
        source = gallery_source(context)

        toolbar = layout.row(align=True)
        toolbar.menu(
            STORYBOARD_MT_sources.bl_idname, text=source.name if source else "选剪辑场景",
            translate=source is None, icon='SEQUENCE',
        )
        refresh = toolbar.row(align=True)
        refresh.enabled = source is not None and bool(scene_strips(source))
        refresh.operator(
            STORYBOARD_OT_refresh.bl_idname, text="", icon='FILE_REFRESH',
        ).all_scenes = True
        toolbar.menu(STORYBOARD_MT_options.bl_idname, text="", icon='DOWNARROW_HLT')

    def draw(self, context):
        layout = self.layout
        layout.operator_context = 'EXEC_DEFAULT'
        if not properties_ready():
            # RNA registration is not allowed during panel drawing.
            if not bpy.app.timers.is_registered(restore_properties):
                bpy.app.timers.register(restore_properties)
            layout.label(text="正在恢复分镜画廊…", icon='TIME')
            return
        source = gallery_source(context)
        strips = scene_strips(source) if source is not None else []
        if not strips:
            if source is not None:
                layout.label(text="剪辑中暂无可用的相机场景片段")
            elif edit_scenes():
                layout.label(text="请选择要浏览的剪辑场景")
            else:
                layout.label(text="在序列编辑器中添加场景片段")
            return

        active = next(
            (strip for strip in strips
             if strip.name == context.window_manager.storyboard_gallery_active_strip
             and strip.scene == context.scene),
            None,
        )
        if active is None:
            active = next((strip for strip in strips if strip.scene == context.scene), None)

        tiles.layout_grid(context, layout, source, strips, active, gallery_columns(context))
        if _batch is not None:
            processed = _batch._total - len(_batch._pending)
            layout.label(text=f"正在刷新 {processed}/{_batch._total} · Esc 停止", icon='TIME')


CLASSES = (
    STORYBOARD_AP_preferences,
    STORYBOARD_PG_scene,
    STORYBOARD_OT_switch,
    STORYBOARD_OT_card,
    STORYBOARD_OT_source,
    STORYBOARD_OT_refresh,
    STORYBOARD_MT_options,
    STORYBOARD_MT_sources,
    STORYBOARD_PT_gallery,
)


_WM_PROPERTIES = (
    "storyboard_gallery_source", "storyboard_gallery_active_strip",
    "storyboard_gallery_recent_source", "storyboard_gallery_quality",
)


def properties_ready():
    return (hasattr(bpy.types.Scene, "storyboard_gallery")
            and all(hasattr(bpy.types.WindowManager, key) for key in _WM_PROPERTIES))


def restore_properties():
    # Unloading a legacy copy in another repository deletes shared RNA properties.
    if getattr(bpy.types, "STORYBOARD_PT_gallery", None) is STORYBOARD_PT_gallery:
        if not properties_ready():
            register_properties()
        redraw()


def register_properties():
    bpy.types.Scene.storyboard_gallery = PointerProperty(type=STORYBOARD_PG_scene)
    bpy.types.WindowManager.storyboard_gallery_source = PointerProperty(
        type=bpy.types.Scene, options={'SKIP_SAVE'},
    )
    bpy.types.WindowManager.storyboard_gallery_active_strip = StringProperty(options={'SKIP_SAVE'})
    bpy.types.WindowManager.storyboard_gallery_recent_source = IntProperty(options={'SKIP_SAVE'})
    bpy.types.WindowManager.storyboard_gallery_quality = EnumProperty(
        name="缩略图质量",
        items=(
            ('SOLID', "实体", "使用实体视口生成缩略图"),
            ('MATERIAL', "材质预览", "使用材质预览生成缩略图，复杂场景耗时较长"),
        ),
        default='SOLID',
    )


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    register_properties()
    bpy.types.UI_MT_button_context_menu.prepend(shot_context_menu)
    tiles.register()
    native_preview.register()
    bpy.app.handlers.load_pre.append(stop_refresh_before_load)
    bpy.app.handlers.load_post.append(clear_previews)
    bpy.app.handlers.undo_post.append(native_preview.refresh_after_history)
    bpy.app.handlers.redo_post.append(native_preview.refresh_after_history)


def unregister():
    if bpy.app.timers.is_registered(restore_properties):
        bpy.app.timers.unregister(restore_properties)
    bpy.types.UI_MT_button_context_menu.remove(shot_context_menu)
    native_preview.unregister()
    tiles.unregister()
    if _batch is not None:
        _batch.cancel(bpy.context)
    bpy.app.handlers.redo_post.remove(native_preview.refresh_after_history)
    bpy.app.handlers.undo_post.remove(native_preview.refresh_after_history)
    bpy.app.handlers.load_post.remove(clear_previews)
    bpy.app.handlers.load_pre.remove(stop_refresh_before_load)
    if getattr(bpy.types, "STORYBOARD_PT_gallery", None) is STORYBOARD_PT_gallery:
        for key in _WM_PROPERTIES:
            if hasattr(bpy.types.WindowManager, key):
                delattr(bpy.types.WindowManager, key)
        if hasattr(bpy.types.Scene, "storyboard_gallery"):
            del bpy.types.Scene.storyboard_gallery
    for cls in reversed(CLASSES):
        if cls.is_registered:
            bpy.utils.unregister_class(cls)
