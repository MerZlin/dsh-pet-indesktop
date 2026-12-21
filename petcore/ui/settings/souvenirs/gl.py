"""An optional 3.3 core canvas. All GL objects belong to this widget's context."""

from __future__ import annotations

import logging

from PySide6.QtCore import Signal
from PySide6.QtGui import QSurfaceFormat, QVector2D
from PySide6.QtOpenGL import (
    QOpenGLBuffer,
    QOpenGLShader,
    QOpenGLShaderProgram,
    QOpenGLTexture,
    QOpenGLVertexArrayObject,
    QOpenGLVersionFunctionsFactory,
    QOpenGLVersionProfile,
)
from PySide6.QtOpenGLWidgets import QOpenGLWidget

from . import shaders
from .art import collection, texture
from .mesh import FLOATS, geometry

log = logging.getLogger(__name__)
GL_FLOAT, GL_TRIANGLES = 0x1406, 4
GL_DEPTH_TEST, GL_DEPTH_BUFFER_BIT = 0x0B71, 0x0100


class Canvas(QOpenGLWidget):
    failed = Signal()

    def __init__(self, view):
        super().__init__(view)
        self.view = view
        self.program = self.vao = self.buffer = self.gl = None
        self.textures = {}
        self.ranges = {}
        self.broken = False
        fmt = QSurfaceFormat()
        fmt.setVersion(3, 3)
        fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
        fmt.setDepthBufferSize(24)
        fmt.setSamples(4)
        self.setFormat(fmt)

    def initializeGL(self):
        try:
            profile = QOpenGLVersionProfile(self.format())
            profile.setVersion(3, 3)
            profile.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
            self.gl = QOpenGLVersionFunctionsFactory.get(profile, self.context())
            if not self.gl or not self.gl.initializeOpenGLFunctions():
                raise RuntimeError("OpenGL 3.3 Core not supported")
            self.context().aboutToBeDestroyed.connect(self.cleanup)
            self.program = prog = QOpenGLShaderProgram()
            for stage, code in (
                (QOpenGLShader.ShaderTypeBit.Vertex, shaders.VERTEX),
                (QOpenGLShader.ShaderTypeBit.Fragment, shaders.FRAGMENT),
            ):
                if not prog.addShaderFromSourceCode(stage, code):
                    raise RuntimeError(prog.log())
            if not prog.link() or not prog.bind():
                raise RuntimeError(prog.log())
            self.vao = QOpenGLVertexArrayObject()
            self.buffer = QOpenGLBuffer()
            if not self.vao.create() or not self.buffer.create():
                raise RuntimeError("Cannot allocate GL buffers")
            self.vao.bind()
            self.buffer.bind()
            # Keep the four small meshes in one buffer. IDs 0..2 are the background.
            stride = FLOATS * 4
            raw = bytearray(3 * stride)
            for item in collection():
                mesh = geometry(item)
                self.ranges[item] = (len(raw) // stride, len(mesh) // stride)
                raw.extend(mesh)
            self.buffer.allocate(bytes(raw), len(raw))
            for loc, offset, size in ((0, 0, 3), (1, 3, 3), (2, 6, 2), (3, 8, 1)):
                prog.enableAttributeArray(loc)
                prog.setAttributeBuffer(loc, GL_FLOAT, offset * 4, size, FLOATS * 4)
            self.vao.release()
            self.buffer.release()
            prog.setUniformValue(prog.uniformLocation("printA"), 0)
            prog.setUniformValue(prog.uniformLocation("printB"), 1)
            prog.release()
        except Exception:
            self._fail()

    def _fail(self):
        log.warning("Switching souvenir viewer to raster rendering", exc_info=True)
        self.broken = True
        self.failed.emit()

    def _upload(self, item):
        # Re-uploading on every switch can accumulate queued allocations on AMD.
        pair = self.textures[item] = []
        for back in (False, True):
            tex = QOpenGLTexture(texture(item, back))
            if not tex.isCreated():
                raise RuntimeError("Cannot upload souvenir texture")
            tex.setWrapMode(QOpenGLTexture.WrapMode.ClampToEdge)
            pair.append(tex)

    def paintGL(self):
        if self.broken or not self.program:
            return
        try:
            item, pose = self.view.item, self.view.pose
            if item not in self.textures:
                self._upload(item)
            prog = self.program
            prog.bind()
            self.vao.bind()
            for unit, tex in enumerate(self.textures[item]):
                tex.bind(unit)
            scale = 2 * pose.scale(item, self.view.frame_rect())
            prog.setUniformValue(prog.uniformLocation("rotation"), pose.rotation())
            prog.setUniformValue(
                prog.uniformLocation("scale"), QVector2D(scale / self.width(), scale / self.height())
            )
            prog.setUniformValue(prog.uniformLocation("gloss"), item.gloss)
            material = {"foil": 1, "dome": 2}.get(item.model, 0)
            prog.setUniformValue(prog.uniformLocation("material"), material if self.view.foil else 0)
            self.gl.glEnable(GL_DEPTH_TEST)
            self.gl.glClear(GL_DEPTH_BUFFER_BIT)
            self.gl.glDrawArrays(GL_TRIANGLES, 0, 3)
            self.gl.glDrawArrays(GL_TRIANGLES, *self.ranges[item])
            self.gl.glDisable(GL_DEPTH_TEST)
            for unit in (1, 0):
                self.textures[item][unit].release(unit)
            self.vao.release()
            prog.release()
        except Exception:
            self._fail()

    def cleanup(self):
        if self.program is None:
            return
        self.makeCurrent()
        self.context().aboutToBeDestroyed.disconnect(self.cleanup)
        for pair in self.textures.values():
            for tex in pair:
                tex.destroy()
        for resource in (self.vao, self.buffer):
            if resource is not None:
                resource.destroy()
        self.textures.clear()
        self.program = self.vao = self.buffer = self.gl = None
        self.doneCurrent()
