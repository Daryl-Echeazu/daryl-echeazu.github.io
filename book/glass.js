/* Liquid glass for the booking card, hand-rolled in WebGL2, no dependencies.
   The only thing behind the card is the timelapse, so the card samples the
   <video> straight into a texture: a frosted, tinted body, and a rim that
   bends the skyline like the bevel of a thick pane. The CSS card underneath
   (backdrop-filter) stays as the fallback when WebGL2 is missing, and
   /book/?flat shows it on purpose for comparison.                        */
(function () {
  "use strict";
  var GLASS = { rim: 30, bend: 22, tint: 0.56, tintColor: [18, 18, 21], light: [-0.55, -0.85] };
  if (/\bflat\b/.test(location.search)) return;
  var sky = document.getElementById("sky"), card = document.querySelector(".card");
  if (!sky || !card || !window.WebGL2RenderingContext) return;
  var canvas = document.createElement("canvas");
  canvas.className = "lens"; canvas.setAttribute("aria-hidden", "true");
  var gl = canvas.getContext("webgl2", { alpha: true, premultipliedAlpha: false, antialias: false, depth: false, stencil: false, powerPreference: "low-power" });
  if (!gl) return;
  card.insertBefore(canvas, card.firstChild);
  document.body.classList.add("glass");

  var VS = "#version 300 es\nin vec2 p; out vec2 uv; void main(){ uv = p*.5+.5; gl_Position = vec4(p,0.,1.); }";
  var COPY = "#version 300 es\nprecision mediump float; uniform sampler2D s; in vec2 uv; out vec4 o; void main(){ o = texture(s, uv); }";
  var BLUR = "#version 300 es\nprecision mediump float; uniform sampler2D s; uniform vec2 dir; in vec2 uv; out vec4 o;\n" +
    "void main(){ vec4 c = texture(s, uv) * .2270270270; vec2 d1 = dir * 1.3846153846, d2 = dir * 3.2307692308;\n" +
    "c += (texture(s, uv + d1) + texture(s, uv - d1)) * .3162162162; c += (texture(s, uv + d2) + texture(s, uv - d2)) * .0702702703; o = c; }";
  var GLASS_FS = "#version 300 es\nprecision highp float;\n" +
    "uniform sampler2D vid, blr, wd; uniform vec2 size, origin, voff, vscale; uniform float radius, rim, bend, tint, shade, viewH; uniform vec3 tintColor; uniform vec2 light;\n" +
    "in vec2 uv; out vec4 o;\n" +
    "float sd(vec2 p){ vec2 h = size*.5; vec2 q = abs(p-h)-h+radius; return min(max(q.x,q.y),0.)+length(max(q,0.))-radius; }\n" +
    "vec2 vuv(vec2 s){ return (s - voff) / vscale; }\n" +
    "vec3 wideAt(vec2 u){ vec2 r = vec2(textureSize(wd, 0)); vec2 x = u*r - .5; vec2 f = fract(x); u = (floor(x) + f*f*(3.-2.*f) + .5)/r; return texture(wd, u).rgb; }\n" +
    "vec3 sat(vec3 c, float k){ float l = dot(c, vec3(.2126,.7152,.0722)); return mix(vec3(l), c, k); }\n" +
    "void main(){\n" +
    "  vec2 p = vec2(uv.x, 1.-uv.y) * size;\n" +                       // CSS px inside the card, y down
    "  float d = sd(p);\n" +
    "  vec2 n = vec2(sd(p+vec2(.75,0.))-sd(p-vec2(.75,0.)), sd(p+vec2(0.,.75))-sd(p-vec2(0.,.75))); n = normalize(n + 1e-5);\n" +
    "  float t = clamp(1. + d/rim, 0., 1.);\n" +                      // 0 in the body, 1 at the edge
    "  float prof = t*t*t;\n" +                                        // the bevel: flat, then curving away
    "  vec2 disp = -n * bend * prof;\n" +                              // bend samples toward the centre: the rim magnifies
    "  vec2 s = origin + p;\n" +
    "  vec3 sharp = mix(vec3(.42), texture(vid, vuv(s + disp)).rgb, .78);\n" +   // the rim in the same tonal range as the body
    "  vec3 wide = wideAt(vuv(s));\n" +
    "  vec3 soft = mix(wide, texture(blr, vuv(s + disp*.5)).rgb, .3);\n" +   // mostly the broad field: one even pane
    "  soft = sat(mix(vec3(.42), soft, .8), 1.2);\n" +                        // squeeze light and dark patches toward a mid tone
    "  float clear = smoothstep(.35, .95, t) * .7;\n" +
    "  vec3 col = mix(soft, sharp, clear);\n" +
    "  if (shade > 0.) { float sh = mix(.1, .55, clamp(s.y / viewH / .4, 0., 1.)); col = mix(col, vec3(16.,17.,20.)/255., sh); }\n" +
    "  col = mix(col, tintColor, tint * (1. - .5*clear));\n" +
    "  float ndl = dot(n, normalize(light)); float band = smoothstep(.5, 1., t);\n" +
    "  float spec = pow(max(ndl, 0.), 2.2) * band * .36 + pow(max(-ndl, 0.), 3.) * band * .10;\n" +
    "  float line = (1. - smoothstep(0., 1.5, abs(d + .9))) * .2;\n" +
    "  col += spec + line;\n" +
    "  float a = 1. - smoothstep(-.6, .9, d);\n" +
    "  o = vec4(col, a);\n}";

  function prog(fs) {
    function sh(type, src) { var s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s);
      if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s)); return s; }
    var p = gl.createProgram(); gl.attachShader(p, sh(gl.VERTEX_SHADER, VS)); gl.attachShader(p, sh(gl.FRAGMENT_SHADER, fs)); gl.linkProgram(p);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(p));
    var u = {}, k = gl.getProgramParameter(p, gl.ACTIVE_UNIFORMS);
    for (var i = 0; i < k; i++) { var info = gl.getActiveUniform(p, i); u[info.name] = gl.getUniformLocation(p, info.name); }
    return { p: p, u: u };
  }
  function tex(w, h) {
    var t = gl.createTexture(); gl.bindTexture(gl.TEXTURE_2D, t);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR); gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE); gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
    if (w) gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, w, h, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
    return t;
  }
  function fbo(t) { var f = gl.createFramebuffer(); gl.bindFramebuffer(gl.FRAMEBUFFER, f); gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, t, 0); return f; }

  var copy, blur, glass;
  try { copy = prog(COPY); blur = prog(BLUR); glass = prog(GLASS_FS); } catch (e) { document.body.classList.remove("glass"); canvas.remove(); return; }
  var quad = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, quad);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, 1, 1]), gl.STATIC_DRAW);
  var vao = gl.createVertexArray(); gl.bindVertexArray(vao); gl.enableVertexAttribArray(0); gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
  var BW = 192, BH = 108;
  var WW = 32, WH = 18;
  var vidTex = tex(), small = [tex(BW, BH), tex(BW, BH)], fbos = [fbo(small[0]), fbo(small[1])];
  var wide = [tex(WW, WH), tex(WW, WH)], wfbos = [fbo(wide[0]), fbo(wide[1])];
  var dpr = Math.min(devicePixelRatio || 1, 2), haveFrame = false, pending = false;

  function uploadVideo() {
    if (sky.readyState < 2 || !sky.videoWidth) return false;
    gl.bindTexture(gl.TEXTURE_2D, vidTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, sky);
    // downsample, then three separable gaussian passes: the frosted body
    gl.bindVertexArray(vao);
    gl.viewport(0, 0, BW, BH);
    gl.useProgram(copy.p); gl.bindFramebuffer(gl.FRAMEBUFFER, fbos[0]); gl.bindTexture(gl.TEXTURE_2D, vidTex); gl.uniform1i(copy.u.s, 0); gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    gl.useProgram(blur.p); gl.uniform1i(blur.u.s, 0);
    for (var i = 0; i < 3; i++) {
      gl.bindFramebuffer(gl.FRAMEBUFFER, fbos[1]); gl.bindTexture(gl.TEXTURE_2D, small[0]); gl.uniform2f(blur.u.dir, 1 / BW, 0); gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      gl.bindFramebuffer(gl.FRAMEBUFFER, fbos[0]); gl.bindTexture(gl.TEXTURE_2D, small[1]); gl.uniform2f(blur.u.dir, 0, 1 / BH); gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    }
    // then a much broader level for the body of the pane
    gl.viewport(0, 0, WW, WH);
    gl.useProgram(copy.p); gl.bindFramebuffer(gl.FRAMEBUFFER, wfbos[0]); gl.bindTexture(gl.TEXTURE_2D, small[0]); gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    gl.useProgram(blur.p);
    for (i = 0; i < 2; i++) {
      gl.bindFramebuffer(gl.FRAMEBUFFER, wfbos[1]); gl.bindTexture(gl.TEXTURE_2D, wide[0]); gl.uniform2f(blur.u.dir, 1 / WW, 0); gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
      gl.bindFramebuffer(gl.FRAMEBUFFER, wfbos[0]); gl.bindTexture(gl.TEXTURE_2D, wide[1]); gl.uniform2f(blur.u.dir, 0, 1 / WH); gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    }
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    return true;
  }

  function draw() {
    pending = false;
    if (!haveFrame && !uploadVideo()) return;
    haveFrame = true;
    var r = card.getBoundingClientRect(), w = r.width + 2, h = r.height + 2;   // the canvas sits 1px outside the padding box
    var pw = Math.round(w * dpr), ph = Math.round(h * dpr);
    if (canvas.width !== pw || canvas.height !== ph) { canvas.width = pw; canvas.height = ph; }
    // how object-fit: cover; object-position: 50% 45% places the video on screen
    var vw = innerWidth, vh = innerHeight, sc = Math.max(vw / sky.videoWidth, vh / sky.videoHeight);
    var dw = sky.videoWidth * sc, dh = sky.videoHeight * sc, ox = (vw - dw) * 0.5, oy = (vh - dh) * 0.45;
    gl.viewport(0, 0, pw, ph);
    gl.useProgram(glass.p); gl.bindVertexArray(vao);
    gl.activeTexture(gl.TEXTURE0); gl.bindTexture(gl.TEXTURE_2D, vidTex); gl.uniform1i(glass.u.vid, 0);
    gl.activeTexture(gl.TEXTURE1); gl.bindTexture(gl.TEXTURE_2D, small[0]); gl.uniform1i(glass.u.blr, 1);
    gl.activeTexture(gl.TEXTURE2); gl.bindTexture(gl.TEXTURE_2D, wide[0]); gl.uniform1i(glass.u.wd, 2);
    gl.activeTexture(gl.TEXTURE0);
    gl.uniform2f(glass.u.size, w, h); gl.uniform2f(glass.u.origin, r.left - 1, r.top - 1);
    gl.uniform2f(glass.u.voff, ox, oy); gl.uniform2f(glass.u.vscale, dw, dh);
    var mobile = innerWidth <= 900;
    gl.uniform1f(glass.u.radius, 18); gl.uniform1f(glass.u.rim, mobile ? 24 : GLASS.rim); gl.uniform1f(glass.u.bend, mobile ? 16 : GLASS.bend);
    gl.uniform1f(glass.u.tint, GLASS.tint); gl.uniform3f(glass.u.tintColor, GLASS.tintColor[0] / 255, GLASS.tintColor[1] / 255, GLASS.tintColor[2] / 255);
    gl.uniform1f(glass.u.shade, mobile ? 1 : 0); gl.uniform1f(glass.u.viewH, vh); gl.uniform2f(glass.u.light, GLASS.light[0], GLASS.light[1]);
    gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4);
    window.__glassInfo = { w: pw, h: ph, frame: haveFrame };
  }
  function request() { if (!pending) { pending = true; requestAnimationFrame(draw); } }
  function newFrame() { haveFrame = false; request(); }

  // Redraw only when there is something new: a presented video frame, a scroll, a resize.
  if (sky.requestVideoFrameCallback) {
    (function loop() { sky.requestVideoFrameCallback(function () { newFrame(); loop(); }); })();
  }
  sky.addEventListener("seeked", newFrame); sky.addEventListener("loadeddata", newFrame);
  addEventListener("scroll", request, { passive: true });
  addEventListener("resize", function () { dpr = Math.min(devicePixelRatio || 1, 2); newFrame(); });
  new ResizeObserver(request).observe(card);
  canvas.addEventListener("webglcontextlost", function (e) { e.preventDefault(); document.body.classList.remove("glass"); canvas.remove(); });
  newFrame();
})();
