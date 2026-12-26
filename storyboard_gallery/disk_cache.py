# SPDX-License-Identifier: GPL-3.0-or-later

"""Disposable, per-project thumbnail data stored outside the blend file."""

from contextlib import contextmanager
from hashlib import sha256
from os import replace
from pathlib import Path
from shutil import copyfile
from tempfile import NamedTemporaryFile, gettempdir
from uuid import uuid4

import bpy
import imbuf
import numpy


_project_directory = None
_unsaved_project = None


def reset():
    global _project_directory, _unsaved_project
    _project_directory = None
    _unsaved_project = uuid4().hex


def digest(*parts):
    return sha256('\0'.join(parts).encode('utf-8')).hexdigest()


def directory():
    global _project_directory
    if _project_directory is None:
        configured = bpy.context.preferences.filepaths.temporary_directory
        base = Path(bpy.path.abspath(configured)) if configured else Path(gettempdir())
        if not base.is_dir():
            base = Path(gettempdir())
        filepath = bpy.data.filepath
        project = digest(str(Path(filepath).resolve())) if filepath else _unsaved_project
        _project_directory = base / 'Storyboard Gallery' / project
    return _project_directory


def path_for(scene, source=None, strip_name=None):
    parts = (scene.name_full, scene.library.filepath if scene.library else '')
    if source is not None:
        parts += (source.name_full, source.library.filepath if source.library else '', strip_name)
    return directory() / (digest(*parts) + '.png')


def candidates(scene, source, strip_name):
    paths = [path_for(scene, source, strip_name), path_for(scene)]
    existing = []
    for path in paths:
        try:
            existing.append((path.stat().st_mtime_ns, path))
        except OSError:
            continue
    return [path for _, path in sorted(existing, reverse=True)]


def read(path):
    image = imbuf.load(str(path))
    width, height = image.size
    with image.with_buffer() as buffer:
        rgba = numpy.asarray(buffer).astype(numpy.float32) / 255.0
    return width, height, rgba.ravel()


@contextmanager
def replace_png(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, suffix='.png', delete=False) as temporary:
        filename = Path(temporary.name)
    try:
        yield filename
        if not filename.stat().st_size:
            raise OSError(f"Could not write thumbnail: {path}")
        replace(filename, path)
    finally:
        filename.unlink(missing_ok=True)


def write(path, frame):
    width, height, rgba = frame
    image = imbuf.new((width, height))
    image.file_type = 'PNG'
    pixels = numpy.rint(numpy.asarray(rgba) * 255).clip(0, 255).astype(numpy.uint8)
    with image.with_buffer(write=True) as buffer:
        buffer.cast('B')[:] = pixels.reshape(-1)
    with replace_png(path) as filename:
        imbuf.write(image, filepath=str(filename))


def follow_save():
    """Reuse thumbnails made before the first save or under the old project name."""
    global _project_directory
    previous = _project_directory
    _project_directory = None
    current = directory()
    if previous is None or previous == current:
        return
    for path in previous.glob('*.png'):
        destination = current / path.name
        if not destination.exists():
            with replace_png(destination) as filename:
                copyfile(path, filename)


reset()
