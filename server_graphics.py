#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 GLYFO LABS LLC
"""GPU-backed, deterministic image-motion rendering for the Atom Server."""
from __future__ import annotations

import base64
import io
import json
import re
import time
import zipfile
from typing import Any

MAX_IMAGE_BYTES = 12 * 1024 * 1024
MAX_FRAMES = 48
MAX_OUTPUT_BYTES = 64 * 1024 * 1024


class GraphicsError(ValueError):
    pass


def _playwright():
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        raise GraphicsError("GPU graphics runtime is not installed. Update Atom Server to install Playwright and Chromium.") from error
    return sync_playwright


def _data_image(value: Any) -> tuple[str, bytes]:
    if not isinstance(value, str) or not value.startswith("data:image/") or ";base64," not in value:
        raise GraphicsError("input.image must be a base64 PNG, JPEG, or WebP data URI")
    mime, encoded = value[5:].split(";base64,", 1)
    if mime not in {"image/png", "image/jpeg", "image/webp"} or len(encoded) > MAX_IMAGE_BYTES * 2:
        raise GraphicsError("input.image must be PNG, JPEG, or WebP and no larger than 12 MB")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, base64.binascii.Error) as error:
        raise GraphicsError("input.image contains invalid base64 data") from error
    if not raw or len(raw) > MAX_IMAGE_BYTES:
        raise GraphicsError("input.image must be nonempty and no larger than 12 MB")
    signatures = {"image/png": raw.startswith(b"\x89PNG\r\n\x1a\n"), "image/jpeg": raw.startswith(b"\xff\xd8\xff"), "image/webp": raw.startswith(b"RIFF") and raw[8:12] == b"WEBP"}
    if not signatures[mime]:
        raise GraphicsError("input.image MIME type does not match its file signature")
    return mime, raw


def _webgl_scene(image_uri: str, width: int, height: int, motion: str, renderer_only: bool = False) -> str:
    return f'''<!doctype html><meta charset="utf-8"><style>html,body{{margin:0;background:#000;width:100%;height:100%;overflow:hidden}}canvas{{display:block;width:{width}px;height:{height}px}}</style><canvas id="c" width="{width}" height="{height}"></canvas><script>
window.gpuInfo={{}};
window.ready=(async()=>{{
 const c=document.querySelector('#c');
 const gl=c.getContext('webgl2',{{alpha:false,antialias:false,preserveDrawingBuffer:true,powerPreference:'high-performance'}});
 if(!gl) throw new Error('WebGL2 unavailable');
 const ext=gl.getExtension('WEBGL_debug_renderer_info');
 window.gpuInfo={{vendor:ext?gl.getParameter(ext.UNMASKED_VENDOR_WEBGL):gl.getParameter(gl.VENDOR),renderer:ext?gl.getParameter(ext.UNMASKED_RENDERER_WEBGL):gl.getParameter(gl.RENDERER),version:gl.getParameter(gl.VERSION)}};
 const vs=`#version 300 es\nin vec2 p; out vec2 uv; void main(){{uv=(p+1.)*.5;gl_Position=vec4(p,0.,1.);}}`;
 const fs=`#version 300 es\nprecision highp float; in vec2 uv; out vec4 color; uniform sampler2D tex; uniform vec2 imageAspect; uniform vec2 viewAspect; uniform float zoom; uniform vec2 pan; void main(){{vec2 q=uv; if(imageAspect.x>viewAspect.x){{float visible=viewAspect.x/imageAspect.x; q.x=(q.x-.5)*visible+.5;}}else{{float visible=imageAspect.x/viewAspect.x; q.y=(q.y-.5)*visible+.5;}} q=(q-.5)/zoom+.5+pan; if(q.x<0.||q.x>1.||q.y<0.||q.y>1.){{color=vec4(0.025,0.035,0.03,1.);return;}} vec3 rgb=texture(tex,q).rgb; float d=distance(uv,vec2(.5)); float vignette=1.-smoothstep(.48,.78,d)*.16; color=vec4(rgb*vignette,1.);}}`;
 function shader(type,src){{const s=gl.createShader(type);gl.shaderSource(s,src);gl.compileShader(s);if(!gl.getShaderParameter(s,gl.COMPILE_STATUS))throw new Error(gl.getShaderInfoLog(s));return s;}}
 const program=gl.createProgram();gl.attachShader(program,shader(gl.VERTEX_SHADER,vs));gl.attachShader(program,shader(gl.FRAGMENT_SHADER,fs));gl.linkProgram(program);if(!gl.getProgramParameter(program,gl.LINK_STATUS))throw new Error(gl.getProgramInfoLog(program));gl.useProgram(program);
 const buffer=gl.createBuffer();gl.bindBuffer(gl.ARRAY_BUFFER,buffer);gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,1,-1,-1,1,-1,1,1,-1,1,1]),gl.STATIC_DRAW);const loc=gl.getAttribLocation(program,'p');gl.enableVertexAttribArray(loc);gl.vertexAttribPointer(loc,2,gl.FLOAT,false,0,0);
 const img=new Image();img.src='{image_uri}';await img.decode();const texture=gl.createTexture();gl.bindTexture(gl.TEXTURE_2D,texture);gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL,true);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,img);
 gl.uniform1i(gl.getUniformLocation(program,'tex'),0);gl.uniform2f(gl.getUniformLocation(program,'imageAspect'),img.width/img.height,1.);gl.uniform2f(gl.getUniformLocation(program,'viewAspect'),{width}/{height},1.);
 window.drawFrame=(index,total)=>{{const t=total<=1?0:index/(total-1);const eased=t*t*(3.-2.*t);let zoom=1.;let panX=0.;let panY=0.;if('{motion}'==='slow_push')zoom=1.+.065*eased;else if('{motion}'==='slow_pull')zoom=1.065-.065*eased;else if('{motion}'==='pan_left'){{zoom=1.045;panX=.025-.05*eased;}}else if('{motion}'==='pan_right'){{zoom=1.045;panX=-.025+.05*eased;}}else if('{motion}'==='drift'){{zoom=1.035;panX=-.016+.032*eased;panY=.012-.024*eased;}}gl.uniform1f(gl.getUniformLocation(program,'zoom'),zoom);gl.uniform2f(gl.getUniformLocation(program,'pan'),panX,panY);gl.drawArrays(gl.TRIANGLES,0,6);gl.finish();}};
 if({str(renderer_only).lower()}){{window.drawFrame(0,1);return;}}
 window.drawFrame(0,1);
}})();
</script>'''.replace("\n+", "\n")


def _open_browser(playwright_api):
    return playwright_api.chromium.launch(headless=True, args=["--use-gl=angle", "--use-angle=d3d11", "--force_high_performance_gpu", "--enable-webgl", "--ignore-gpu-blocklist", "--disable-software-rasterizer"])


def probe_gpu() -> dict[str, Any]:
    started = time.monotonic()
    try:
        with _playwright()() as p:
            browser = _open_browser(p)
            try:
                page = browser.new_page(viewport={"width": 32, "height": 32})
                page.set_content(_webgl_scene("data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/pN8AAAAASUVORK5CYII=", 32, 32, "static", True))
                page.evaluate("() => window.ready")
                info = page.evaluate("() => window.gpuInfo")
            finally:
                browser.close()
    except Exception as error:
        return {"status": "unavailable", "gpu_accelerated": False, "reason": str(error)[:600], "elapsed_ms": round((time.monotonic() - started) * 1000)}
    renderer = str(info.get("renderer", ""))
    accelerated = bool(renderer and not re.search(r"swiftshader|software|llvmpipe", renderer, re.I))
    return {"status": "ready" if accelerated else "software-renderer", "gpu_accelerated": accelerated, "vendor": info.get("vendor"), "renderer": renderer, "version": info.get("version"), "backend": "WebGL2/ANGLE-D3D11" if accelerated else "WebGL2/software", "elapsed_ms": round((time.monotonic() - started) * 1000)}


def render_image_motion(request: dict[str, Any]) -> dict[str, Any]:
    _, raw_image = _data_image(request.get("image"))
    width, height = request.get("width", 720), request.get("height", 1280)
    frames, fps, motion = request.get("frames", 48), request.get("fps", 24), request.get("motion", "slow_push")
    if any(not isinstance(value, int) or isinstance(value, bool) for value in (width, height, frames, fps)):
        raise GraphicsError("width, height, frames, and fps must be integers")
    if width < 256 or height < 256 or width > 1080 or height > 1920 or width % 2 or height % 2:
        raise GraphicsError("frame dimensions must be even and between 256x256 and 1080x1920")
    if not 1 <= frames <= MAX_FRAMES or not 1 <= fps <= 60:
        raise GraphicsError(f"frames must be 1 through {MAX_FRAMES} and fps 1 through 60")
    if motion not in {"static", "slow_push", "slow_pull", "pan_left", "pan_right", "drift"}:
        raise GraphicsError("motion must be static, slow_push, slow_pull, pan_left, pan_right, or drift")
    image_uri = "data:image/png;base64," + base64.b64encode(raw_image).decode("ascii") if raw_image.startswith(b"\x89PNG") else request["image"]
    started = time.monotonic()
    archive = io.BytesIO()
    with _playwright()() as p:
        browser = _open_browser(p)
        try:
            page = browser.new_page(viewport={"width": width, "height": height}, device_scale_factor=1)
            page.set_content(_webgl_scene(image_uri, width, height, motion))
            page.evaluate("() => window.ready")
            gpu = page.evaluate("() => window.gpuInfo")
            renderer = str(gpu.get("renderer", ""))
            if not renderer or re.search(r"swiftshader|software|llvmpipe", renderer, re.I):
                raise GraphicsError(f"WebGL did not select the NVIDIA GPU; renderer reported: {renderer or 'unknown'}")
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as output:
                for index in range(frames):
                    page.evaluate("([i,n]) => window.drawFrame(i,n)", [index, frames])
                    output.writestr(f"frames/frame-{index:04d}.png", page.locator("canvas").screenshot(type="png", animations="disabled"))
        finally:
            browser.close()
    data = archive.getvalue()
    if len(data) > MAX_OUTPUT_BYTES:
        raise GraphicsError("Rendered frame archive exceeds the 64 MB response limit")
    elapsed = round((time.monotonic() - started) * 1000)
    return {"status": "completed", "artifact": {"name": "frames.zip", "mime_type": "application/zip", "data_b64": base64.b64encode(data).decode("ascii"), "bytes": len(data), "frames": frames, "width": width, "height": height, "fps": fps}, "execution": {"location": "windows-gpu", "backend": "WebGL2/ANGLE-D3D11", "gpu_renderer": renderer, "elapsed_ms": elapsed}, "manifest": {"schema": "atom.graphics-motion/v1", "motion": motion, "frame_hash_sha256": __import__("hashlib").sha256(data).hexdigest(), "deterministic": True}}
