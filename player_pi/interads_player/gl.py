"""
Warstwa OpenGL: jeden shader, jeden prostokąt, tekstury i bufory ramki.

Shadery w stylu GLSL 1.20 / GLSL ES 1.00 działają zarówno na Raspberry Pi (OpenGL ES 2/3, Mesa V3D),
jak i na komputerze deweloperskim (desktop OpenGL), więc całość da się uruchomić i sprawdzić bez Pi.
"""
import ctypes
import logging
import math

import OpenGL

OpenGL.ERROR_CHECKING = False   # szybciej — błędy sprawdzamy ręcznie tam, gdzie to ważne
OpenGL.ERROR_LOGGING = False
from OpenGL import GL  # noqa: E402

log = logging.getLogger(__name__)

VERTEX_SHADER = """
attribute vec2 a_pos;
attribute vec2 a_uv;
uniform float u_scale;
uniform float u_offset;
uniform float u_rot;
uniform float u_flip_y;
uniform vec2 u_uv_scale;
varying vec2 v_uv;
void main() {
    vec2 p = a_pos * u_scale;
    // Obrót wokół osi Y z perspektywą (dla przejścia "flip"); w = głębokość
    float x = p.x * cos(u_rot);
    float z = p.x * sin(u_rot);
    float w = 1.0 + z * 0.3;
    gl_Position = vec4(x + u_offset * 2.0 * w, p.y, 0.0, w);
    vec2 uv = vec2(a_uv.x, mix(a_uv.y, 1.0 - a_uv.y, u_flip_y));
    // Dopasowanie (cover/contain) liczone względem środka obrazu
    v_uv = (uv - 0.5) * u_uv_scale + 0.5;
}
"""

FRAGMENT_SHADER = """
uniform sampler2D u_tex;
uniform float u_alpha;
varying vec2 v_uv;
void main() {
    if (v_uv.x < 0.0 || v_uv.x > 1.0 || v_uv.y < 0.0 || v_uv.y > 1.0) {
        gl_FragColor = vec4(0.0, 0.0, 0.0, u_alpha);   // pasy przy dopasowaniu "contain"
    } else {
        gl_FragColor = vec4(texture2D(u_tex, v_uv).rgb, u_alpha);
    }
}
"""


def _prelude():
    version = (GL.glGetString(GL.GL_VERSION) or b'').decode(errors='replace')
    if 'OpenGL ES' in version:
        return '#version 100\nprecision mediump float;\n', version
    return '#version 120\n', version


def _compile(kind, source):
    shader = GL.glCreateShader(kind)
    GL.glShaderSource(shader, source)
    GL.glCompileShader(shader)
    if not GL.glGetShaderiv(shader, GL.GL_COMPILE_STATUS):
        raise RuntimeError('Błąd kompilacji shadera: ' + GL.glGetShaderInfoLog(shader).decode(errors='replace'))
    return shader


class Renderer:
    """Rysuje teksturę na pełnym ekranie z parametrami warstwy przejścia."""

    def __init__(self, width, height):
        self.width, self.height = width, height
        prelude, version = _prelude()
        log.info('OpenGL: %s | %s', version, (GL.glGetString(GL.GL_RENDERER) or b'').decode(errors='replace'))
        self.program = GL.glCreateProgram()
        vs = _compile(GL.GL_VERTEX_SHADER, prelude + VERTEX_SHADER)
        fs = _compile(GL.GL_FRAGMENT_SHADER, prelude + FRAGMENT_SHADER)
        GL.glAttachShader(self.program, vs)
        GL.glAttachShader(self.program, fs)
        GL.glBindAttribLocation(self.program, 0, 'a_pos')
        GL.glBindAttribLocation(self.program, 1, 'a_uv')
        GL.glLinkProgram(self.program)
        if not GL.glGetProgramiv(self.program, GL.GL_LINK_STATUS):
            raise RuntimeError('Błąd linkowania shadera: ' + GL.glGetProgramInfoLog(self.program).decode(errors='replace'))
        self.u = {name: GL.glGetUniformLocation(self.program, name)
                  for name in ('u_scale', 'u_offset', 'u_rot', 'u_flip_y', 'u_uv_scale', 'u_tex', 'u_alpha')}

        # Prostokąt na cały ekran: (x, y, u, v) × 4 wierzchołki (TRIANGLE_STRIP)
        quad = (ctypes.c_float * 16)(-1, -1, 0, 0,  1, -1, 1, 0,  -1, 1, 0, 1,  1, 1, 1, 1)
        self.vbo = GL.glGenBuffers(1)
        GL.glBindBuffer(GL.GL_ARRAY_BUFFER, self.vbo)
        GL.glBufferData(GL.GL_ARRAY_BUFFER, ctypes.sizeof(quad), quad, GL.GL_STATIC_DRAW)
        GL.glPixelStorei(GL.GL_UNPACK_ALIGNMENT, 1)

    def begin(self, fbo=0):
        """Przygotowanie do rysowania (stan GL mógł zmienić mpv)."""
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, fbo)
        GL.glViewport(0, 0, self.width, self.height)
        GL.glDisable(GL.GL_DEPTH_TEST)
        GL.glDisable(GL.GL_CULL_FACE)
        GL.glDisable(GL.GL_SCISSOR_TEST)
        GL.glClearColor(0.0, 0.0, 0.0, 1.0)
        GL.glClear(GL.GL_COLOR_BUFFER_BIT)
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
        GL.glUseProgram(self.program)
        GL.glBindBuffer(GL.GL_ARRAY_BUFFER, self.vbo)
        GL.glEnableVertexAttribArray(0)
        GL.glEnableVertexAttribArray(1)
        GL.glVertexAttribPointer(0, 2, GL.GL_FLOAT, GL.GL_FALSE, 16, ctypes.c_void_p(0))
        GL.glVertexAttribPointer(1, 2, GL.GL_FLOAT, GL.GL_FALSE, 16, ctypes.c_void_p(8))
        GL.glActiveTexture(GL.GL_TEXTURE0)
        GL.glUniform1i(self.u['u_tex'], 0)

    def draw(self, texture, layer, uv_scale=(1.0, 1.0)):
        if not layer.visible or layer.alpha <= 0.001 or texture is None:
            return
        GL.glBindTexture(GL.GL_TEXTURE_2D, texture.id)
        GL.glUniform1f(self.u['u_scale'], layer.scale)
        GL.glUniform1f(self.u['u_offset'], layer.offset_x)
        GL.glUniform1f(self.u['u_rot'], layer.rotate_y)
        GL.glUniform1f(self.u['u_flip_y'], 1.0 if texture.flip_y else 0.0)
        GL.glUniform2f(self.u['u_uv_scale'], uv_scale[0], uv_scale[1])
        GL.glUniform1f(self.u['u_alpha'], min(1.0, layer.alpha))
        GL.glDrawArrays(GL.GL_TRIANGLE_STRIP, 0, 4)

    def end(self):
        GL.glDisableVertexAttribArray(0)
        GL.glDisableVertexAttribArray(1)
        GL.glBindBuffer(GL.GL_ARRAY_BUFFER, 0)
        GL.glUseProgram(0)
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)

    def clear(self):
        self.begin()
        self.end()

    def read_pixels(self):
        """Zrzut ekranu (diagnostyka/testy): bajty RGBA od dołu do góry."""
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
        GL.glPixelStorei(GL.GL_PACK_ALIGNMENT, 1)
        return GL.glReadPixels(0, 0, self.width, self.height, GL.GL_RGBA, GL.GL_UNSIGNED_BYTE)


def fit_uv_scale(fit, src_w, src_h, dst_w, dst_h):
    """Skala współrzędnych tekstury dla dopasowania cover (przycięcie) albo contain (pasy)."""
    if not src_w or not src_h:
        return 1.0, 1.0
    src, dst = src_w / src_h, dst_w / dst_h
    if math.isclose(src, dst, rel_tol=1e-3):
        return 1.0, 1.0
    if fit == 'cover':
        return (dst / src, 1.0) if src > dst else (1.0, src / dst)
    return (1.0, src / dst) if src > dst else (dst / src, 1.0)


class Texture:
    def __init__(self, width, height, flip_y=False, fmt=None):
        self.width, self.height, self.flip_y = width, height, flip_y
        fmt = fmt or GL.GL_RGB
        self.id = GL.glGenTextures(1)
        GL.glBindTexture(GL.GL_TEXTURE_2D, self.id)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_LINEAR)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MAG_FILTER, GL.GL_LINEAR)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_S, GL.GL_CLAMP_TO_EDGE)
        GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_T, GL.GL_CLAMP_TO_EDGE)
        GL.glTexImage2D(GL.GL_TEXTURE_2D, 0, fmt, width, height, 0, fmt, GL.GL_UNSIGNED_BYTE, None)
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)

    def delete(self):
        if self.id:
            GL.glDeleteTextures([self.id])
            self.id = 0


class Framebuffer:
    """Tekstura, do której można rysować (np. klatka filmu z mpv podczas przejścia)."""

    def __init__(self, width, height):
        self.texture = Texture(width, height, flip_y=False, fmt=GL.GL_RGBA)
        self.width, self.height = width, height
        self.id = GL.glGenFramebuffers(1)
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self.id)
        GL.glFramebufferTexture2D(GL.GL_FRAMEBUFFER, GL.GL_COLOR_ATTACHMENT0, GL.GL_TEXTURE_2D, self.texture.id, 0)
        status = GL.glCheckFramebufferStatus(GL.GL_FRAMEBUFFER)
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
        if status != GL.GL_FRAMEBUFFER_COMPLETE:
            raise RuntimeError(f'Niekompletny bufor ramki (0x{status:x})')

    def clear(self):
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self.id)
        GL.glViewport(0, 0, self.width, self.height)
        GL.glClearColor(0.0, 0.0, 0.0, 1.0)
        GL.glClear(GL.GL_COLOR_BUFFER_BIT)
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)


class ProgressiveUpload:
    """
    Wgrywa obraz do tekstury pasami po kilkadziesiąt wierszy na klatkę. Wgranie całego obrazu 4K
    naraz trwa na Pi dziesiątki milisekund i przycięłoby trwający film — po kawałku jest niewidoczne.
    """

    def __init__(self, texture, rgb_bytes, rows_per_step=96):
        self.texture = texture
        self.data = memoryview(rgb_bytes)
        self.row = 0
        self.rows_per_step = rows_per_step
        self.stride = texture.width * 3

    @property
    def done(self):
        return self.row >= self.texture.height

    def step(self, rows=None):
        if self.done:
            return True
        n = min(rows or self.rows_per_step, self.texture.height - self.row)
        chunk = self.data[self.row * self.stride:(self.row + n) * self.stride]
        GL.glBindTexture(GL.GL_TEXTURE_2D, self.texture.id)
        GL.glTexSubImage2D(GL.GL_TEXTURE_2D, 0, 0, self.row, self.texture.width, n,
                           GL.GL_RGB, GL.GL_UNSIGNED_BYTE, chunk.tobytes())
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
        self.row += n
        if self.done:
            self.data = None  # zwolnij pamięć zdekodowanego obrazu
        return self.done

    def finish(self):
        while not self.done:
            self.step(self.texture.height)
