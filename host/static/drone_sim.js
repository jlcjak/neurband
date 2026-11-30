/* neurband — Realistic 3rd-Person WebGL FPV Quadcopter Flight Simulator (zero external deps, 60+ FPS).
 * Features:
 *   - Procedural atmospheric daylight sky dome + sun disc + horizon scattering + animated reflective water
 *   - 112x112 smooth-normal alpine/canyon terrain with shader micro-detail (grass/rock/snow/water ripples)
 *   - Detailed FPV quadcopter (carbon X-frame, standoffs, FPV camera, brushless motors, antenna, LEDs, blur discs)
 *   - Rich obstacles: multi-tier pine forest, boulders, steel radio towers, canyon bridge, helipad, 10 FPV gates
 *   - True differential-thrust Pitch + Roll physics with strong progressive edge-boost speed curve
 *   - 3D fireball/smoke/shrapnel crash explosion + WebAudio boom + 2.0s GAME OVER overlay -> auto-reset
 */
"use strict";

window.NBDroneSim = (() => {
  /* ---------------------------------------------------------------- 3D Math */
  const V3 = {
    sub: (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]],
    cross: (a, b) => [a[1]*b[2] - a[2]*b[1], a[2]*b[0] - a[0]*b[2], a[0]*b[1] - a[1]*b[0]],
    dot: (a, b) => a[0]*b[0] + a[1]*b[1] + a[2]*b[2],
    norm: (a) => { const l = Math.hypot(a[0], a[1], a[2]) || 1; return [a[0]/l, a[1]/l, a[2]/l]; },
  };

  function mat4Mul(a, b) {
    const o = new Float32Array(16);
    for (let c = 0; c < 4; c++) {
      for (let r = 0; r < 4; r++) {
        o[c*4 + r] = a[r]*b[c*4] + a[4+r]*b[c*4+1] + a[8+r]*b[c*4+2] + a[12+r]*b[c*4+3];
      }
    }
    return o;
  }

  function mat4Persp(fovy, aspect, near, far) {
    const f = 1 / Math.tan(fovy * 0.5), nf = 1 / (near - far);
    const o = new Float32Array(16);
    o[0] = f / aspect; o[5] = f; o[10] = (far + near) * nf; o[11] = -1; o[14] = 2 * far * near * nf;
    return o;
  }

  function mat4LookAt(eye, tgt, up) {
    const z = V3.norm(V3.sub(eye, tgt));
    const x = V3.norm(V3.cross(up, z));
    const y = V3.cross(z, x);
    return new Float32Array([
      x[0], y[0], z[0], 0,
      x[1], y[1], z[1], 0,
      x[2], y[2], z[2], 0,
      -V3.dot(x, eye), -V3.dot(y, eye), -V3.dot(z, eye), 1,
    ]);
  }

  function mat4TRSEuler(tx, ty, tz, yaw, pitch, roll, sx = 1, sy = 1, sz = 1) {
    const cy = Math.cos(yaw), sy_ = Math.sin(yaw);
    const cp = Math.cos(pitch), sp = Math.sin(pitch);
    const cr = Math.cos(roll), sr = Math.sin(roll);
    const r00 = cy*cr + sy_*sp*sr, r01 = -cy*sr + sy_*sp*cr, r02 = sy_*cp;
    const r10 = cp*sr,             r11 = cp*cr,              r12 = -sp;
    const r20 = -sy_*cr + cy*sp*sr, r21 = sy_*sr + cy*sp*cr, r22 = cy*cp;
    return new Float32Array([
      r00*sx, r10*sx, r20*sx, 0,
      r01*sy, r11*sy, r21*sy, 0,
      r02*sz, r12*sz, r22*sz, 0,
      tx, ty, tz, 1,
    ]);
  }

  /* ---------------------------------------------------------------- WebAudio Explosion & Gate SFX */
  function playExplosionSfx() {
    try {
      const AC = window.AudioContext || window.webkitAudioContext;
      if (!AC) return;
      const ctx = (window.NB && NB.audio && NB.audio.ctx) || new AC();
      if (ctx.state === "suspended") ctx.resume();
      const now = ctx.currentTime;
      // Low sub-bass punch
      const osc = ctx.createOscillator();
      const og = ctx.createGain();
      osc.type = "sawtooth";
      osc.frequency.setValueAtTime(135, now);
      osc.frequency.exponentialRampToValueAtTime(24, now + 0.55);
      og.gain.setValueAtTime(0.45, now);
      og.gain.exponentialRampToValueAtTime(0.001, now + 0.65);
      osc.connect(og).connect(ctx.destination);
      osc.start(now); osc.stop(now + 0.68);
      // Filtered broadband noise blast
      const len = Math.floor(ctx.sampleRate * 0.9);
      const buf = ctx.createBuffer(1, len, ctx.sampleRate);
      const ch = buf.getChannelData(0);
      for (let i = 0; i < len; i++) ch[i] = (Math.random() * 2 - 1) * Math.exp(-i / (ctx.sampleRate * 0.24));
      const src = ctx.createBufferSource();
      src.buffer = buf;
      const flt = ctx.createBiquadFilter();
      flt.type = "lowpass";
      flt.frequency.setValueAtTime(1400, now);
      flt.frequency.exponentialRampToValueAtTime(140, now + 0.8);
      const ng = ctx.createGain();
      ng.gain.setValueAtTime(0.55, now);
      ng.gain.exponentialRampToValueAtTime(0.001, now + 0.85);
      src.connect(flt).connect(ng).connect(ctx.destination);
      src.start(now);
    } catch {}
  }

  /* ---------------------------------------------------------------- Procedural Alpine Canyon Terrain */
  const WATER_LEVEL = -0.55;

  function terrainHeight(x, z) {
    const r = Math.hypot(x, z);
    const padFlat = Math.min(1, Math.max(0, (r - 12) / 22));
    // Winding scenic river channel
    const riverX = Math.sin(z * 0.028) * 32 + Math.cos(z * 0.013) * 14;
    const riverD = Math.abs(x - riverX);
    const riverCarve = Math.exp(-Math.pow(riverD / 10.5, 2.2)) * 3.1 * Math.min(1, r / 18);
    // Multi-octave alpine ridges + rolling hills
    const h =
      Math.sin(x * 0.028) * Math.cos(z * 0.025) * 9.5 +
      Math.sin(x * 0.062 + z * 0.048) * 3.4 +
      Math.cos(x * 0.115 - z * 0.095) * 1.15 +
      Math.sin(x * 0.22 + z * 0.19) * 0.32 +
      Math.max(0, (r - 92) * 0.36);
    return h * padFlat - riverCarve;
  }

  function terrainNormal(x, z) {
    const e = 0.6;
    const hL = terrainHeight(x - e, z), hR = terrainHeight(x + e, z);
    const hD = terrainHeight(x, z - e), hU = terrainHeight(x, z + e);
    return V3.norm([hL - hR, 2 * e, hD - hU]);
  }

  /* ---------------------------------------------------------------- Mesh Builder (pos+norm+col+mat) */
  // Vertex stride: 10 floats = pos(3) + norm(3) + col(3) + mat(1)
  // mat: 0 = terrain/rock/matte, 1 = glossy/metallic/carbon, 2 = water, 3 = emissive/LED/fire
  class MeshBuilder {
    constructor() { this.v = []; }
    vtx(p, n, col, mat = 0) {
      this.v.push(p[0], p[1], p[2], n[0], n[1], n[2], col[0], col[1], col[2], mat);
    }
    tri(a, b, c, col, mat = 0) {
      const n = V3.norm(V3.cross(V3.sub(b, a), V3.sub(c, a)));
      this.vtx(a, n, col, mat); this.vtx(b, n, col, mat); this.vtx(c, n, col, mat);
    }
    triSmooth(a, na, ca, b, nb, cb, c, nc, cc, mat = 0) {
      this.vtx(a, na, ca, mat); this.vtx(b, nb, cb, mat); this.vtx(c, nc, cc, mat);
    }
    quad(a, b, c, d, col, mat = 0) { this.tri(a, b, c, col, mat); this.tri(a, c, d, col, mat); }
    box(cx, cy, cz, sx, sy, sz, col, rotY = 0, mat = 0) {
      const hx = sx * 0.5, hy = sy * 0.5, hz = sz * 0.5;
      const co = Math.cos(rotY), si = Math.sin(rotY);
      const pt = (x, y, z) => [cx + x*co + z*si, cy + y, cz - x*si + z*co];
      const p000 = pt(-hx,-hy,-hz), p100 = pt(hx,-hy,-hz), p110 = pt(hx,hy,-hz), p010 = pt(-hx,hy,-hz);
      const p001 = pt(-hx,-hy,hz),  p101 = pt(hx,-hy,hz),  p111 = pt(hx,hy,hz),  p011 = pt(-hx,hy,hz);
      this.quad(p001, p101, p111, p011, col, mat);
      this.quad(p100, p000, p010, p110, col, mat);
      this.quad(p101, p100, p110, p111, col, mat);
      this.quad(p000, p001, p011, p010, col, mat);
      this.quad(p011, p111, p110, p010, col, mat);
      this.quad(p000, p100, p101, p001, col, mat);
    }
    cyl(cx, y0, cz, rBot, rTop, h, segs, col, mat = 0) {
      for (let i = 0; i < segs; i++) {
        const a0 = (i / segs) * Math.PI * 2, a1 = ((i + 1) / segs) * Math.PI * 2;
        const c0 = Math.cos(a0), s0 = Math.sin(a0), c1 = Math.cos(a1), s1 = Math.sin(a1);
        const b0 = [cx + c0*rBot, y0, cz + s0*rBot], b1 = [cx + c1*rBot, y0, cz + s1*rBot];
        const t0 = [cx + c0*rTop, y0 + h, cz + s0*rTop], t1 = [cx + c1*rTop, y0 + h, cz + s1*rTop];
        this.quad(b1, b0, t0, t1, col, mat);
      }
      if (rTop > 1e-4) this.disc(cx, y0 + h, cz, rTop, segs, col, mat);
    }
    cone(cx, y0, cz, r, h, segs, col, mat = 0) {
      const tip = [cx, y0 + h, cz];
      for (let i = 0; i < segs; i++) {
        const a0 = (i / segs) * Math.PI * 2, a1 = ((i + 1) / segs) * Math.PI * 2;
        this.tri([cx + Math.cos(a1)*r, y0, cz + Math.sin(a1)*r], [cx + Math.cos(a0)*r, y0, cz + Math.sin(a0)*r], tip, col, mat);
      }
    }
    disc(cx, cy, cz, r, segs, col, mat = 0) {
      const c = [cx, cy, cz];
      for (let i = 0; i < segs; i++) {
        const a0 = (i / segs) * Math.PI * 2, a1 = ((i + 1) / segs) * Math.PI * 2;
        this.tri(c, [cx + Math.cos(a1)*r, cy, cz + Math.sin(a1)*r], [cx + Math.cos(a0)*r, cy, cz + Math.sin(a0)*r], col, mat);
      }
    }
    build(gl) {
      const arr = new Float32Array(this.v);
      const buf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, buf);
      gl.bufferData(gl.ARRAY_BUFFER, arr, gl.STATIC_DRAW);
      return { buf, count: arr.length / 10 };
    }
  }

  /* ---------------------------------------------------------------- Shaders */
  // 1. Atmospheric Daylight Sky Dome Shader
  const SKY_VS = `
    attribute vec2 aQuad;
    varying vec2 vUV;
    void main() { vUV = aQuad; gl_Position = vec4(aQuad, 0.999, 1.0); }
  `;
  const SKY_FS = `
    precision mediump float;
    varying vec2 vUV;
    uniform mat4 uInvVP;
    uniform vec3 uSunDir;
    uniform float uFlash;
    void main() {
      vec4 pNear = uInvVP * vec4(vUV, -1.0, 1.0);
      vec4 pFar  = uInvVP * vec4(vUV,  1.0, 1.0);
      vec3 dir = normalize(pFar.xyz / pFar.w - pNear.xyz / pNear.w);
      float h = clamp(dir.y, -0.2, 1.0);
      // Realistic Rayleigh daylight gradient
      vec3 zenith  = vec3(0.14, 0.36, 0.72);
      vec3 midSky  = vec3(0.38, 0.62, 0.88);
      vec3 horizon = vec3(0.76, 0.84, 0.92);
      vec3 col = mix(horizon, midSky, smoothstep(0.0, 0.28, max(h, 0.0)));
      col = mix(col, zenith, smoothstep(0.22, 0.85, max(h, 0.0)));
      // Subtle cloud wisps
      float cy = max(0.05, dir.y);
      vec2 cuv = dir.xz / cy * 0.45;
      float cl = sin(cuv.x * 2.1 + cos(cuv.y * 1.7)) * cos(cuv.y * 2.4 - sin(cuv.x * 1.3));
      float cloud = smoothstep(0.35, 0.85, cl * 0.5 + 0.5) * smoothstep(0.04, 0.25, h) * 0.28;
      col = mix(col, vec3(0.98, 0.98, 0.99), cloud);
      // Warm sun glow + crisp solar disc
      float sunCos = max(dot(dir, normalize(uSunDir)), 0.0);
      col += vec3(1.0, 0.85, 0.58) * pow(sunCos, 10.0) * 0.38;
      col += vec3(1.0, 0.96, 0.86) * pow(sunCos, 280.0) * 1.35;
      col = mix(col, vec3(1.0, 0.45, 0.15), uFlash * 0.45);
      gl_FragColor = vec4(col, 1.0);
    }
  `;

  // 2. Main World & Drone PBR-lite Shader (smooth normals, specular, procedural micro-detail, water ripples)
  const WORLD_VS = `
    attribute vec3 aPos;
    attribute vec3 aNorm;
    attribute vec3 aCol;
    attribute float aMat;
    uniform mat4 uMVP;
    uniform mat4 uModel;
    varying vec3 vCol;
    varying vec3 vWorldPos;
    varying vec3 vNorm;
    varying float vMat;
    void main() {
      vec4 wp = uModel * vec4(aPos, 1.0);
      vWorldPos = wp.xyz;
      vNorm = normalize(mat3(uModel) * aNorm);
      vCol = aCol;
      vMat = aMat;
      gl_Position = uMVP * vec4(aPos, 1.0);
    }
  `;
  const WORLD_FS = `
    precision mediump float;
    varying vec3 vCol;
    varying vec3 vWorldPos;
    varying vec3 vNorm;
    varying float vMat;
    uniform vec3 uCamPos;
    uniform vec3 uSunDir;
    uniform vec3 uTint;
    uniform float uTime;
    uniform float uAlpha;

    float hash2(vec2 p) {
      return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453);
    }
    float vnoise(vec2 p) {
      vec2 i = floor(p), f = fract(p);
      f = f * f * (3.0 - 2.0 * f);
      return mix(mix(hash2(i), hash2(i + vec2(1.0, 0.0)), f.x),
                 mix(hash2(i + vec2(0.0, 1.0)), hash2(i + vec2(1.0, 1.0)), f.x), f.y);
    }

    void main() {
      vec3 N = normalize(vNorm);
      vec3 V = normalize(uCamPos - vWorldPos);
      vec3 L = normalize(uSunDir);
      vec3 base = vCol * uTint;

      if (vMat > 2.5) {
        // Emissive LEDs, gate neon, explosion fireball
        gl_FragColor = vec4(base, uAlpha);
        return;
      }

      if (vMat > 1.5 && vMat < 2.5) {
        // Animated canyon water with ripples & Fresnel sky/sun reflection
        vec2 wp = vWorldPos.xz;
        float w1 = sin(wp.x * 1.4 + uTime * 2.4) * cos(wp.y * 1.1 - uTime * 1.8);
        float w2 = sin((wp.x - wp.y) * 2.3 + uTime * 3.1);
        N = normalize(vec3((w1 + w2) * 0.06, 1.0, (w1 - w2) * 0.06));
        float fres = pow(1.0 - max(dot(N, V), 0.0), 3.0);
        vec3 skyRefl = vec3(0.55, 0.76, 0.96);
        vec3 deepCol = vec3(0.06, 0.24, 0.40);
        vec3 col = mix(deepCol, skyRefl, clamp(0.18 + fres * 0.78, 0.0, 1.0));
        vec3 H = normalize(L + V);
        float spec = pow(max(dot(N, H), 0.0), 96.0);
        col += vec3(1.0, 0.94, 0.80) * spec * 1.15;
        float dist = length(vWorldPos - uCamPos);
        float fog = clamp((dist - 75.0) / 185.0, 0.0, 0.88);
        gl_FragColor = vec4(mix(col, vec3(0.74, 0.83, 0.91), fog), 0.92);
        return;
      }

      // Procedural micro-detail grain on terrain/rock (mat ~ 0)
      if (vMat < 0.5) {
        float g1 = vnoise(vWorldPos.xz * 0.75);
        float g2 = vnoise(vWorldPos.xz * 3.2);
        base *= (0.86 + 0.18 * g1 + 0.10 * g2);
      }

      // Blinn-Phong sunlit + sky/ground hemisphere ambient lighting
      float diff = max(dot(N, L), 0.0);
      vec3 skyAmb = vec3(0.46, 0.62, 0.84) * (0.5 + 0.5 * N.y);
      vec3 gndAmb = vec3(0.24, 0.22, 0.18) * (0.5 - 0.5 * N.y);
      vec3 sunCol = vec3(1.06, 0.99, 0.88) * diff * 0.95;
      vec3 lit = base * (0.48 * (skyAmb + gndAmb) + sunCol);

      // Glossy specular highlight on drone carbon/metal/camera (mat ~ 1)
      if (vMat > 0.5) {
        vec3 H = normalize(L + V);
        float spec = pow(max(dot(N, H), 0.0), 42.0);
        float rim = pow(1.0 - max(dot(N, V), 0.0), 2.5);
        lit += vec3(1.0, 0.97, 0.92) * spec * 0.55 + vec3(0.45, 0.65, 0.90) * rim * 0.18;
      }

      // Daylight atmospheric horizon haze
      float dist = length(vWorldPos - uCamPos);
      float fog = clamp((dist - 75.0) / 185.0, 0.0, 0.88);
      vec3 fogCol = vec3(0.74, 0.83, 0.91);
      gl_FragColor = vec4(mix(lit, fogCol, fog), uAlpha);
    }
  `;

  function compile(gl, type, src) {
    const sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(sh));
    return sh;
  }

  function mat4Invert(m) {
    // General 4x4 matrix inverse for sky ray reconstruction
    const inv = new Float32Array(16);
    inv[0] = m[5]*m[10]*m[15] - m[5]*m[11]*m[14] - m[9]*m[6]*m[15] + m[9]*m[7]*m[14] + m[13]*m[6]*m[11] - m[13]*m[7]*m[10];
    inv[4] = -m[4]*m[10]*m[15] + m[4]*m[11]*m[14] + m[8]*m[6]*m[15] - m[8]*m[7]*m[14] - m[12]*m[6]*m[11] + m[12]*m[7]*m[10];
    inv[8] = m[4]*m[9]*m[15] - m[4]*m[11]*m[13] - m[8]*m[5]*m[15] + m[8]*m[7]*m[13] + m[12]*m[5]*m[11] - m[12]*m[7]*m[9];
    inv[12] = -m[4]*m[9]*m[14] + m[4]*m[10]*m[13] + m[8]*m[5]*m[14] - m[8]*m[6]*m[13] - m[12]*m[5]*m[10] + m[12]*m[6]*m[9];
    inv[1] = -m[1]*m[10]*m[15] + m[1]*m[11]*m[14] + m[9]*m[2]*m[15] - m[9]*m[3]*m[14] - m[13]*m[2]*m[11] + m[13]*m[3]*m[10];
    inv[5] = m[0]*m[10]*m[15] - m[0]*m[11]*m[14] - m[8]*m[2]*m[15] + m[8]*m[3]*m[14] + m[12]*m[2]*m[11] - m[12]*m[3]*m[10];
    inv[9] = -m[0]*m[9]*m[15] + m[0]*m[11]*m[13] + m[8]*m[1]*m[15] - m[8]*m[3]*m[13] - m[12]*m[1]*m[11] + m[12]*m[3]*m[9];
    inv[13] = m[0]*m[9]*m[14] - m[0]*m[10]*m[13] - m[8]*m[1]*m[14] + m[8]*m[2]*m[13] + m[12]*m[1]*m[10] - m[12]*m[2]*m[9];
    inv[2] = m[1]*m[6]*m[15] - m[1]*m[7]*m[14] - m[5]*m[2]*m[15] + m[5]*m[3]*m[14] + m[13]*m[2]*m[7] - m[13]*m[3]*m[6];
    inv[6] = -m[0]*m[6]*m[15] + m[0]*m[7]*m[14] + m[4]*m[2]*m[15] - m[4]*m[3]*m[14] - m[12]*m[2]*m[7] + m[12]*m[3]*m[6];
    inv[10] = m[0]*m[5]*m[15] - m[0]*m[7]*m[13] - m[4]*m[1]*m[15] + m[4]*m[3]*m[13] + m[12]*m[1]*m[7] - m[12]*m[3]*m[5];
    inv[14] = -m[0]*m[5]*m[14] + m[0]*m[6]*m[13] + m[4]*m[1]*m[14] - m[4]*m[2]*m[13] - m[12]*m[1]*m[6] + m[12]*m[2]*m[5];
    inv[3] = -m[1]*m[6]*m[11] + m[1]*m[7]*m[10] + m[5]*m[2]*m[11] - m[5]*m[3]*m[10] - m[9]*m[2]*m[7] + m[9]*m[3]*m[6];
    inv[7] = m[0]*m[6]*m[11] - m[0]*m[7]*m[10] - m[4]*m[2]*m[11] + m[4]*m[3]*m[10] + m[8]*m[2]*m[7] - m[8]*m[3]*m[6];
    inv[11] = -m[0]*m[5]*m[11] + m[0]*m[7]*m[9] + m[4]*m[1]*m[11] - m[4]*m[3]*m[9] - m[8]*m[1]*m[7] + m[8]*m[3]*m[5];
    inv[15] = m[0]*m[5]*m[10] - m[0]*m[6]*m[9] - m[4]*m[1]*m[10] + m[4]*m[2]*m[9] + m[8]*m[1]*m[6] - m[8]*m[2]*m[5];
    let det = m[0]*inv[0] + m[1]*inv[4] + m[2]*inv[8] + m[3]*inv[12];
    if (Math.abs(det) < 1e-8) return new Float32Array(16);
    det = 1 / det;
    for (let i = 0; i < 16; i++) inv[i] *= det;
    return inv;
  }

  /* ---------------------------------------------------------------- Simulator Class */
  class DroneSim {
    constructor(glCanvas, hudCanvas) {
      this.cv = glCanvas;
      this.hud = hudCanvas;
      this.gl = glCanvas.getContext("webgl", { antialias: true, alpha: false });
      this.running = false;
      this.rafId = 0;
      this.lastT = 0;
      this.simTime = 0;
      this.keys = {};
      this.useEmg = true;
      this.altHold = true;
      this.showEmgOverlay = true;
      this._emgScaleSmooth = 200;
      this.deadzone = 6;
      this.emgIn = { pitch: 0, yaw: 0, roll: 0 };
      this.sunDir = V3.norm([0.52, 0.58, -0.62]);

      this.obstacles = [];   // { x, z, r, yMin, yMax, label }
      this.boxColliders = [];// { x0, x1, y0, y1, z0, z1, label }
      this.gates = [];
      this.particles = [];   // 3D explosion fire/smoke/shrapnel

      this.crashed = false;
      this.crashTimer = 0;
      this.crashReason = "";
      this.crashFlash = 0;
      this.camShake = 0;
      this.gateFlash = 0;
      this.nextGate = 0;
      this.gatesPassed = 0;
      this.propAngles = [0, 0, 0, 0];

      this.initGL();
      this.buildWorld();
      this.buildDrone();
      this.reset();
    }

    initGL() {
      const gl = this.gl;
      if (!gl) return;
      // Sky program
      this.skyProg = gl.createProgram();
      gl.attachShader(this.skyProg, compile(gl, gl.VERTEX_SHADER, SKY_VS));
      gl.attachShader(this.skyProg, compile(gl, gl.FRAGMENT_SHADER, SKY_FS));
      gl.linkProgram(this.skyProg);
      this.skyLoc = {
        aQuad: gl.getAttribLocation(this.skyProg, "aQuad"),
        uInvVP: gl.getUniformLocation(this.skyProg, "uInvVP"),
        uSunDir: gl.getUniformLocation(this.skyProg, "uSunDir"),
        uFlash: gl.getUniformLocation(this.skyProg, "uFlash"),
      };
      this.skyBuf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, this.skyBuf);
      gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1, 1,-1, -1,1, -1,1, 1,-1, 1,1]), gl.STATIC_DRAW);

      // World program
      this.prog = gl.createProgram();
      gl.attachShader(this.prog, compile(gl, gl.VERTEX_SHADER, WORLD_VS));
      gl.attachShader(this.prog, compile(gl, gl.FRAGMENT_SHADER, WORLD_FS));
      gl.linkProgram(this.prog);
      this.loc = {
        aPos: gl.getAttribLocation(this.prog, "aPos"),
        aNorm: gl.getAttribLocation(this.prog, "aNorm"),
        aCol: gl.getAttribLocation(this.prog, "aCol"),
        aMat: gl.getAttribLocation(this.prog, "aMat"),
        uMVP: gl.getUniformLocation(this.prog, "uMVP"),
        uModel: gl.getUniformLocation(this.prog, "uModel"),
        uCamPos: gl.getUniformLocation(this.prog, "uCamPos"),
        uSunDir: gl.getUniformLocation(this.prog, "uSunDir"),
        uTint: gl.getUniformLocation(this.prog, "uTint"),
        uTime: gl.getUniformLocation(this.prog, "uTime"),
        uAlpha: gl.getUniformLocation(this.prog, "uAlpha"),
      };
      gl.enable(gl.DEPTH_TEST);
      gl.enable(gl.CULL_FACE);
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
    }

    buildWorld() {
      const gl = this.gl;
      if (!gl) return;
      const mb = new MeshBuilder();
      this.obstacles = [];
      this.boxColliders = [];

      // 1. High-res smooth-normal alpine/canyon terrain (112x112 = 25,088 tris)
      const N = 112, SIZE = 320, step = SIZE / N, half = SIZE * 0.5;
      const posGrid = new Array((N + 1) * (N + 1));
      const nrmGrid = new Array((N + 1) * (N + 1));
      const colGrid = new Array((N + 1) * (N + 1));

      const biomeCol = (y, ny) => {
        const slope = 1.0 - ny; // 0 = flat, >0.25 = steep cliff
        if (y < WATER_LEVEL + 0.35) return [0.64, 0.58, 0.44]; // river gravel/sand bank
        if (slope > 0.24) return [0.46, 0.44, 0.41];          // exposed alpine granite cliff
        if (y < 2.2) return [0.24, 0.46, 0.22];               // lush valley meadow
        if (y < 6.8) return [0.20, 0.39, 0.20];               // pine hillside
        if (y < 11.5) return [0.44, 0.42, 0.39];              // scree / mountain rock
        return [0.90, 0.93, 0.97];                            // alpine snow crest
      };

      for (let iz = 0; iz <= N; iz++) {
        const z = -half + iz * step;
        for (let ix = 0; ix <= N; ix++) {
          const x = -half + ix * step;
          const y = terrainHeight(x, z);
          const n = terrainNormal(x, z);
          const idx = iz * (N + 1) + ix;
          posGrid[idx] = [x, y, z];
          nrmGrid[idx] = n;
          colGrid[idx] = biomeCol(y, n[1]);
        }
      }
      for (let iz = 0; iz < N; iz++) {
        for (let ix = 0; ix < N; ix++) {
          const i00 = iz * (N + 1) + ix, i10 = i00 + 1, i01 = i00 + (N + 1), i11 = i01 + 1;
          mb.triSmooth(posGrid[i00], nrmGrid[i00], colGrid[i00], posGrid[i01], nrmGrid[i01], colGrid[i01], posGrid[i10], nrmGrid[i10], colGrid[i10], 0);
          mb.triSmooth(posGrid[i10], nrmGrid[i10], colGrid[i10], posGrid[i01], nrmGrid[i01], colGrid[i01], posGrid[i11], nrmGrid[i11], colGrid[i11], 0);
        }
      }

      // 2. Concrete Helipad + perimeter warning lights at (0, 0)
      const hy0 = terrainHeight(0, 0);
      mb.box(0, hy0 + 0.10, 0, 7.2, 0.20, 7.2, [0.34, 0.36, 0.39], 0, 0);
      mb.box(0, hy0 + 0.21, 0, 6.2, 0.03, 6.2, [0.22, 0.24, 0.27], 0, 0);
      // Painted yellow "H"
      mb.box(-0.95, hy0 + 0.23, 0, 0.36, 0.03, 2.8, [0.95, 0.78, 0.14], 0, 0);
      mb.box( 0.95, hy0 + 0.23, 0, 0.36, 0.03, 2.8, [0.95, 0.78, 0.14], 0, 0);
      mb.box( 0.00, hy0 + 0.23, 0, 2.20, 0.03, 0.36, [0.95, 0.78, 0.14], 0, 0);
      for (const sx of [-3.3, 3.3]) for (const sz of [-3.3, 3.3]) {
        mb.box(sx, hy0 + 0.30, sz, 0.22, 0.20, 0.22, [0.2, 0.95, 0.45], 0, 3);
      }

      // 3. Scenic FPV Racing Course (10 gates — spaced for fast Pitch + Roll flying!)
      const gateDefs = [
        [  0, -24, 4.5, 0],
        [ 14, -48, 5.5, -0.25],
        [ 32, -68, 6.8, -0.55],
        [ 44, -42, 6.0, -2.5],
        [ 34, -14, 5.2, -3.0],
        [ 22,  16, 5.8, -3.5],
        [  4,  38, 6.5, -4.4],
        [-22,  34, 5.8, -4.9],
        [-34,  10, 5.0, -5.8],
        [-18, -12, 4.6, -6.1],
      ];
      this.gates = gateDefs.map(([x, z, alt, rotY]) => ({
        x, y: Math.max(2.8, terrainHeight(x, z) + alt), z, rotY, r: 3.6, halfW: 3.9, halfH: 2.8,
      }));
      // Gate frame mesh (realistic carbon-truss FPV air-gate with LED strips)
      const gmb = new MeshBuilder();
      gmb.box(-3.9, 0, 0, 0.50, 5.8, 0.50, [0.16, 0.18, 0.22], 0, 1);
      gmb.box( 3.9, 0, 0, 0.50, 5.8, 0.50, [0.16, 0.18, 0.22], 0, 1);
      gmb.box(0,  2.9, 0, 8.3, 0.52, 0.52, [0.16, 0.18, 0.22], 0, 1);
      // Inner glowing LED trim
      gmb.box(-3.55, 0, 0, 0.16, 5.3, 0.26, [1, 1, 1], 0, 3);
      gmb.box( 3.55, 0, 0, 0.16, 5.3, 0.26, [1, 1, 1], 0, 3);
      gmb.box(0,  2.55, 0, 7.2, 0.16, 0.26, [1, 1, 1], 0, 3);
      this.gateMesh = gmb.build(gl);

      // Register gate side posts & top crossbar as real crash colliders!
      for (const g of this.gates) {
        const co = Math.cos(g.rotY), si = Math.sin(g.rotY);
        for (const side of [-3.9, 3.9]) {
          const px = g.x + side * co, pz = g.z - side * si;
          this.obstacles.push({ x: px, z: pz, r: 0.42, yMin: g.y - 3.2, yMax: g.y + 3.2, label: "GATE POST" });
        }
        for (let sx = -3.0; sx <= 3.0; sx += 1.5) {
          const px = g.x + sx * co, pz = g.z - sx * si;
          this.obstacles.push({ x: px, z: pz, r: 0.45, yMin: g.y + 2.55, yMax: g.y + 3.30, label: "GATE CROSSBAR" });
        }
      }

      // 4. Concrete & Steel Truss Canyon Bridge at z = -36
      const bx = 0, bz = -36, bty = Math.max(WATER_LEVEL, terrainHeight(bx, bz));
      mb.box(bx - 11.5, bty + 6.5, bz, 2.4, 15, 3.2, [0.56, 0.55, 0.52], 0, 0);
      mb.box(bx + 11.5, bty + 6.5, bz, 2.4, 15, 3.2, [0.56, 0.55, 0.52], 0, 0);
      mb.box(bx, bty + 11.5, bz, 28, 1.3, 4.4, [0.36, 0.38, 0.41], 0, 0); // road deck
      mb.box(bx, bty + 12.6, bz - 2.0, 28, 0.35, 0.22, [0.76, 0.24, 0.18], 0, 1); // steel guardrails
      mb.box(bx, bty + 12.6, bz + 2.0, 28, 0.35, 0.22, [0.76, 0.24, 0.18], 0, 1);
      for (let tx = -10; tx <= 10; tx += 4) {
        mb.box(bx + tx, bty + 13.8, bz - 2.0, 0.24, 2.6, 0.24, [0.76, 0.24, 0.18], 0, 1);
        mb.box(bx + tx, bty + 13.8, bz + 2.0, 0.24, 2.6, 0.24, [0.76, 0.24, 0.18], 0, 1);
      }
      mb.box(bx, bty + 15.1, bz - 2.0, 22, 0.30, 0.26, [0.76, 0.24, 0.18], 0, 1);
      mb.box(bx, bty + 15.1, bz + 2.0, 22, 0.30, 0.26, [0.76, 0.24, 0.18], 0, 1);
      this.obstacles.push({ x: bx - 11.5, z: bz, r: 1.6, yMin: -5, yMax: bty + 15.5, label: "BRIDGE PILLAR" });
      this.obstacles.push({ x: bx + 11.5, z: bz, r: 1.6, yMin: -5, yMax: bty + 15.5, label: "BRIDGE PILLAR" });
      this.boxColliders.push({ x0: bx - 14, x1: bx + 14, y0: bty + 10.6, y1: bty + 15.4, z0: bz - 2.5, z1: bz + 2.5, label: "BRIDGE DECK" });

      // 5. Realistic Multi-Tier Pine & Spruce Forest + Alpine Boulders
      let seed = 4207;
      const rand = () => { seed = (seed * 16807) % 2147483647; return (seed - 1) / 2147483646; };
      const clearOfCourse = (x, z, minD) => {
        if (Math.hypot(x, z) < minD + 8) return false;
        if (Math.abs(z - bz) < 8 && Math.abs(x) < 18) return false;
        for (const g of this.gates) if (Math.hypot(x - g.x, z - g.z) < minD + 7.5) return false;
        return true;
      };

      for (let i = 0; i < 120; i++) {
        const x = (rand() - 0.5) * 230, z = (rand() - 0.5) * 230;
        const ty = terrainHeight(x, z);
        if (ty < WATER_LEVEL + 0.6 || ty > 9.5 || !clearOfCourse(x, z, 4.5)) continue;
        const s = 0.85 + rand() * 1.25;
        const gVar = 0.86 + rand() * 0.28;
        mb.cyl(x, ty - 0.3, z, 0.28*s, 0.16*s, 2.4*s, 6, [0.32, 0.21, 0.13], 0);
        mb.cone(x, ty + 1.5*s, z, 2.1*s, 3.2*s, 7, [0.09*gVar, 0.28*gVar, 0.14*gVar], 0);
        mb.cone(x, ty + 3.1*s, z, 1.7*s, 2.9*s, 7, [0.11*gVar, 0.34*gVar, 0.16*gVar], 0);
        mb.cone(x, ty + 4.6*s, z, 1.25*s, 2.5*s, 7, [0.13*gVar, 0.40*gVar, 0.19*gVar], 0);
        mb.cone(x, ty + 6.0*s, z, 0.72*s, 1.8*s, 6, [0.16*gVar, 0.46*gVar, 0.22*gVar], 0);
        this.obstacles.push({ x, z, r: 1.05 * s, yMin: ty - 1, yMax: ty + 7.5 * s, label: "PINE TREE" });
      }

      // Craggy alpine boulders
      for (let i = 0; i < 38; i++) {
        const x = (rand() - 0.5) * 200, z = (rand() - 0.5) * 200;
        const ty = terrainHeight(x, z);
        if (ty < WATER_LEVEL + 0.2 || !clearOfCourse(x, z, 5)) continue;
        const rx = 1.4 + rand() * 2.2, ry = 1.1 + rand() * 2.0, rz = 1.4 + rand() * 2.2;
        const shade = 0.36 + rand() * 0.14;
        mb.box(x, ty + ry * 0.4, z, rx, ry, rz, [shade, shade * 0.97, shade * 0.93], rand() * 3.14, 0);
        mb.box(x + rx*0.2, ty + ry * 0.85, z - rz*0.15, rx*0.65, ry*0.55, rz*0.65, [shade*1.08, shade*1.05, shade], rand() * 3.14, 0);
        this.obstacles.push({ x, z, r: Math.max(rx, rz) * 0.55, yMin: ty - 1, yMax: ty + ry * 1.1, label: "ROCK BOULDER" });
      }

      // 6. Industrial Red/White Radio & Wind Towers with Blinking Aircraft Beacons
      const towers = [
        [24, -26, 20], [-22, -32, 18], [40, -24, 22], [28, 6, 17],
        [-12, 22, 16], [-42, -8, 22], [58, -32, 24], [8, 52, 20],
      ];
      for (const [x, z, h] of towers) {
        if (!clearOfCourse(x, z, 3.5)) continue;
        const ty = terrainHeight(x, z);
        const segs = 5, sh = h / segs;
        for (let s = 0; s < segs; s++) {
          const w0 = 1.8 * (1 - s * 0.13);
          const col = (s % 2 === 0) ? [0.85, 0.22, 0.18] : [0.90, 0.92, 0.94];
          mb.box(x, ty + s * sh + sh * 0.5, z, w0, sh, w0, col, 0, 1);
        }
        // Top antenna mast + glowing red aviation strobe
        mb.cyl(x, ty + h, z, 0.16, 0.06, 3.2, 6, [0.75, 0.78, 0.82], 1);
        mb.box(x, ty + h + 3.3, z, 0.45, 0.45, 0.45, [1.0, 0.15, 0.12], 0, 3);
        this.obstacles.push({ x, z, r: 1.15, yMin: ty - 1, yMax: ty + h + 3.5, label: "RADIO TOWER" });
      }

      this.worldMesh = mb.build(gl);

      // 7. Animated Reflective Water Plane (separate mesh drawn with mat=2)
      const wmb = new MeshBuilder();
      const ws = 160;
      wmb.quad([-ws, WATER_LEVEL, -ws], [-ws, WATER_LEVEL, ws], [ws, WATER_LEVEL, ws], [ws, WATER_LEVEL, -ws], [0.1, 0.35, 0.55], 2);
      this.waterMesh = wmb.build(gl);
    }

    buildDrone() {
      const gl = this.gl;
      if (!gl) return;
      const mb = new MeshBuilder();
      // Sculpted carbon-fiber bottom & top deck plates (glossy mat=1)
      mb.box(0, -0.04, 0, 0.38, 0.045, 0.82, [0.11, 0.13, 0.16], 0, 1);
      mb.box(0,  0.10, 0.02, 0.34, 0.035, 0.72, [0.14, 0.16, 0.20], 0, 1);
      // 4 anodized red aluminum standoffs between plates
      for (const sx of [-0.14, 0.14]) for (const sz of [-0.26, 0.26]) {
        mb.cyl(sx, -0.02, sz, 0.022, 0.022, 0.12, 6, [0.88, 0.18, 0.18], 1);
      }
      // 6S LiPo battery pack + strap on top deck
      mb.box(0, 0.18, 0.06, 0.25, 0.13, 0.46, [0.15, 0.48, 0.88], 0, 1);
      mb.box(0, 0.185, 0.06, 0.27, 0.14, 0.09, [0.10, 0.10, 0.12], 0, 0);
      // Tilted HD Action / FPV Camera pod on nose (-Z forward!) + dark glass lens
      mb.box(0, 0.05, -0.42, 0.20, 0.15, 0.18, [0.18, 0.20, 0.24], 0, 1);
      mb.box(0, 0.055, -0.51, 0.11, 0.11, 0.04, [0.05, 0.09, 0.16], 0, 1);
      mb.box(0, 0.055, -0.53, 0.06, 0.06, 0.02, [0.20, 0.65, 0.95], 0, 3);
      // Rear VTX antenna mast + pagoda cap
      mb.cyl(0, 0.11, 0.38, 0.015, 0.015, 0.24, 6, [0.22, 0.24, 0.28], 1);
      mb.cyl(0, 0.34, 0.38, 0.055, 0.045, 0.05, 8, [0.92, 0.25, 0.15], 1);
      // Swept carbon X arms
      mb.box(0, -0.03, 0, 1.56, 0.042, 0.085, [0.13, 0.15, 0.19],  Math.PI * 0.25, 1);
      mb.box(0, -0.03, 0, 1.56, 0.042, 0.085, [0.13, 0.15, 0.19], -Math.PI * 0.25, 1);
      // 4 Brushless motors (titanium bell + copper stator + prop nut + nav LEDs)
      const arms = [
        [-0.54, -0.54, [0.15, 1.0, 0.45]], [0.54, -0.54, [0.15, 1.0, 0.45]],
        [-0.54,  0.54, [1.0, 0.20, 0.18]], [0.54,  0.54, [1.0, 0.20, 0.18]],
      ];
      for (const [ax, az, led] of arms) {
        mb.cyl(ax, -0.01, az, 0.085, 0.085, 0.045, 10, [0.78, 0.42, 0.18], 1); // copper stator
        mb.cyl(ax,  0.035, az, 0.092, 0.088, 0.065, 10, [0.24, 0.28, 0.34], 1); // motor bell
        mb.cyl(ax,  0.10, az, 0.032, 0.018, 0.045, 8,  [0.85, 0.88, 0.92], 1); // spinner nut
        mb.box(ax, -0.075, az, 0.11, 0.045, 0.11, led, 0, 3);                   // glowing LED pod
      }
      this.droneMesh = mb.build(gl);

      // Tri-blade carbon propeller mesh
      const pmb = new MeshBuilder();
      for (let k = 0; k < 3; k++) {
        pmb.box(0, 0, 0, 0.68, 0.012, 0.055, [0.14, 0.16, 0.20], (k * Math.PI) / 3, 1);
      }
      this.propMesh = pmb.build(gl);

      // Translucent high-RPM rotor blur disc
      const bmb = new MeshBuilder();
      bmb.disc(0, 0, 0, 0.36, 18, [0.75, 0.85, 0.96], 3);
      this.blurMesh = bmb.build(gl);

      // Soft ground shadow disc
      const smb = new MeshBuilder();
      smb.disc(0, 0, 0, 1.05, 18, [0.02, 0.03, 0.05], 3);
      this.shadowMesh = smb.build(gl);

      // Reusable cube for 3D explosion fire/smoke/shrapnel particles
      const cbm = new MeshBuilder();
      cbm.box(0, 0, 0, 1, 1, 1, [1, 1, 1], 0, 3);
      this.partMesh = cbm.build(gl);
    }

    reset() {
      const y0 = Math.max(WATER_LEVEL + 1.5, terrainHeight(0, 0)) + 3.4;
      this.pos = [0, y0, 0];
      this.vel = [0, 0, 0];
      this.yaw = 0;
      this.pitchVis = 0;
      this.rollVis = 0;
      this.targetAlt = y0;
      this.camPos = [0, y0 + 2.3, 5.6];
      this.camLook = [0, y0, -5];
      this.nextGate = 0;
      this.gatesPassed = 0;
      this.crashed = false;
      this.crashTimer = 0;
      this.crashReason = "";
      this.crashFlash = 0;
      this.camShake = 0;
      this.gateFlash = 0;
      this.particles = [];
    }

    triggerCrash(reason) {
      if (this.crashed) return;
      this.crashed = true;
      this.crashTimer = 2.0; // exact 2.0s GAME OVER before auto-reset
      this.crashReason = reason || "IMPACT";
      this.crashFlash = 1.0;
      this.camShake = 1.0;
      playExplosionSfx();

      // Spawn 68 3D explosion particles: bright core fireballs + orange sparks + dark smoke + carbon debris
      this.particles = [];
      const [px, py, pz] = this.pos;
      for (let i = 0; i < 68; i++) {
        const ang = Math.random() * Math.PI * 2;
        const elev = (Math.random() - 0.15) * Math.PI * 0.7;
        const spd = 4 + Math.random() * 20;
        const vx = Math.cos(ang) * Math.cos(elev) * spd + this.vel[0] * 0.25;
        const vy = Math.abs(Math.sin(elev)) * spd + 3 + Math.random() * 6;
        const vz = Math.sin(ang) * Math.cos(elev) * spd + this.vel[2] * 0.25;
        let kind, col, sz, life;
        if (i < 18) {
          kind = "fire"; col = [1.0, 0.85, 0.25]; sz = 0.55 + Math.random() * 0.65; life = 0.55 + Math.random() * 0.45;
        } else if (i < 40) {
          kind = "ember"; col = [1.0, 0.35 + Math.random() * 0.35, 0.08]; sz = 0.16 + Math.random() * 0.22; life = 0.9 + Math.random() * 0.9;
        } else if (i < 56) {
          kind = "smoke"; col = [0.18, 0.18, 0.20]; sz = 0.70 + Math.random() * 0.90; life = 1.3 + Math.random() * 0.8;
        } else {
          kind = "debris"; col = [0.12, 0.14, 0.18]; sz = 0.22 + Math.random() * 0.20; life = 1.8 + Math.random() * 0.4;
        }
        this.particles.push({
          x: px + (Math.random() - 0.5) * 0.4,
          y: py + (Math.random() - 0.5) * 0.3,
          z: pz + (Math.random() - 0.5) * 0.4,
          vx, vy, vz,
          rx: Math.random() * 6, ry: Math.random() * 6, rz: Math.random() * 6,
          vr: (Math.random() - 0.5) * 14,
          col, sz, age: 0, life, kind,
        });
      }
      this.vel = [0, 0, 0];
    }

    setEmgInput(pitch, yaw, roll) {
      this.emgIn.pitch = Number(pitch) || 0;
      this.emgIn.yaw = Number(yaw) || 0;
      this.emgIn.roll = Number(roll) || 0;
    }

    // Progressive edge-boost response: fine control near center, massive acceleration near full wrist tilt!
    shapeAxis(valPct) {
      const dz = this.deadzone;
      const a = Math.abs(valPct);
      if (a <= dz) return 0;
      const norm = Math.min(1, (a - dz) / (100 - dz));
      // Blend linear precision (0.22) + steep edge boost (0.78 * norm^2.6)
      return Math.sign(valPct) * (0.22 * norm + 0.78 * Math.pow(norm, 2.6));
    }

    getControls(emgActive) {
      let pitch = 0, yaw = 0, roll = 0, altRate = 0;
      if (this.useEmg && emgActive) {
        pitch = this.shapeAxis(this.emgIn.pitch);
        yaw   = this.shapeAxis(this.emgIn.yaw);
        roll  = this.shapeAxis(this.emgIn.roll);
      }
      if (this.keys["KeyW"] || this.keys["ArrowUp"])    pitch = Math.max(-1, Math.min(1, pitch + 1));
      if (this.keys["KeyS"] || this.keys["ArrowDown"])  pitch = Math.max(-1, Math.min(1, pitch - 1));
      if (this.keys["KeyA"] || this.keys["ArrowLeft"])  yaw   = Math.max(-1, Math.min(1, yaw - 1));
      if (this.keys["KeyD"] || this.keys["ArrowRight"]) yaw   = Math.max(-1, Math.min(1, yaw + 1));
      if (this.keys["KeyQ"]) roll = Math.max(-1, Math.min(1, roll - 1));
      if (this.keys["KeyE"]) roll = Math.max(-1, Math.min(1, roll + 1));
      if (this.keys["ShiftLeft"] || this.keys["ShiftRight"]) altRate += 1;
      if (this.keys["ControlLeft"] || this.keys["KeyC"])     altRate -= 1;
      return { pitch, yaw, roll, altRate };
    }

    step(dt, emgActive) {
      this.simTime += dt;
      this.crashFlash = Math.max(0, this.crashFlash - dt * 2.8);
      this.camShake = Math.max(0, this.camShake - dt * 1.6);
      this.gateFlash = Math.max(0, this.gateFlash - dt * 1.8);

      // Update explosion particles if crashed
      if (this.crashed) {
        this.crashTimer -= dt;
        for (const p of this.particles) {
          p.age += dt;
          if (p.kind === "smoke") {
            p.vy += 2.2 * dt;
            p.vx *= (1 - 1.5 * dt); p.vz *= (1 - 1.5 * dt);
            p.sz += 1.6 * dt;
          } else if (p.kind === "fire") {
            p.vy += 1.5 * dt;
            p.vx *= (1 - 2.2 * dt); p.vz *= (1 - 2.2 * dt);
            p.sz += 1.9 * dt;
          } else {
            p.vy -= 18.0 * dt;
            p.vx *= (1 - 0.5 * dt); p.vz *= (1 - 0.5 * dt);
          }
          p.x += p.vx * dt; p.y += p.vy * dt; p.z += p.vz * dt;
          p.rx += p.vr * dt; p.ry += p.vr * 0.7 * dt;
          const gy = Math.max(WATER_LEVEL, terrainHeight(p.x, p.z)) + 0.1;
          if (p.y < gy) { p.y = gy; p.vy *= -0.35; p.vx *= 0.6; p.vz *= 0.6; }
        }
        if (this.crashTimer <= 0) {
          this.reset();
        }
        return;
      }

      const u = this.getControls(emgActive);
      this.lastU = u;

      // 1. Z-axis Yaw ONLY from explicit yaw input (A/D keys) — Roll NEVER spins Z-yaw
      this.yaw -= u.yaw * 2.5 * dt;

      // 2. True quadcopter differential-thrust Pitch & Roll attitude
      const tgtPitch = -u.pitch * 0.68; // ~39 deg nose tilt at max
      const tgtRoll  = -u.roll  * 0.76; // ~43 deg bank angle at max
      const kTilt = 1 - Math.exp(-19 * dt);
      this.pitchVis += (tgtPitch - this.pitchVis) * kTilt;
      this.rollVis  += (tgtRoll  - this.rollVis)  * kTilt;

      // 3. Progressive edge-boost thrust: calm near center, explosive FPV acceleration near extremes!
      const fwdX = -Math.sin(this.yaw), fwdZ = -Math.cos(this.yaw);
      const rgtX =  Math.cos(this.yaw), rgtZ = -Math.sin(this.yaw);
      const boostP = 1.0 + 1.45 * Math.pow(Math.abs(u.pitch), 2.2);
      const boostR = 1.0 + 1.45 * Math.pow(Math.abs(u.roll),  2.2);
      const baseThrust = 68.0;
      const aFwd = -Math.sin(this.pitchVis) * baseThrust * boostP;
      const aRgt = -Math.sin(this.rollVis)  * baseThrust * boostR;
      const ax = fwdX * aFwd + rgtX * aRgt;
      const az = fwdZ * aFwd + rgtZ * aRgt;

      const spdH = Math.hypot(this.vel[0], this.vel[2]);
      const drag = 1.65 + 0.032 * spdH;
      this.vel[0] += (ax - this.vel[0] * drag) * dt;
      this.vel[2] += (az - this.vel[2] * drag) * dt;

      // 4. Altitude hold (user can manually descend into terrain with C/Ctrl, or climb hills fast enough to crash!)
      const groundY = terrainHeight(this.pos[0], this.pos[2]);
      if (u.altRate !== 0) {
        this.targetAlt = Math.max(-2.0, Math.min(42, this.targetAlt + u.altRate * 10.5 * dt));
      } else if (this.altHold) {
        // Gentle terrain following — fast low runs into steep hills still require care!
        const desired = Math.max(WATER_LEVEL + 2.6, groundY + 2.6);
        if (this.targetAlt < desired) this.targetAlt += (desired - this.targetAlt) * Math.min(1, 1.4 * dt);
      }
      const altErr = this.targetAlt - this.pos[1];
      this.vel[1] += (altErr * 6.5 - this.vel[1] * 4.2) * dt;

      this.pos[0] += this.vel[0] * dt;
      this.pos[1] += this.vel[1] * dt;
      this.pos[2] += this.vel[2] * dt;

      // World boundary crash
      const LIM = 148;
      if (Math.abs(this.pos[0]) > LIM || Math.abs(this.pos[2]) > LIM) {
        this.triggerCrash("OUT OF BOUNDS");
        return;
      }

      // Water / Terrain crash!
      if (this.pos[1] <= WATER_LEVEL + 0.35) {
        this.pos[1] = WATER_LEVEL + 0.35;
        this.triggerCrash("WATER IMPACT");
        return;
      }
      if (this.pos[1] <= terrainHeight(this.pos[0], this.pos[2]) + 0.42) {
        this.pos[1] = terrainHeight(this.pos[0], this.pos[2]) + 0.42;
        this.triggerCrash("TERRAIN IMPACT");
        return;
      }

      // Cylindrical obstacles (trees, boulders, towers, bridge pillars, gate posts) -> EXPLODE!
      for (const ob of this.obstacles) {
        if (this.pos[1] < ob.yMin || this.pos[1] > ob.yMax) continue;
        const d = Math.hypot(this.pos[0] - ob.x, this.pos[2] - ob.z);
        if (d < ob.r + 0.52) {
          this.triggerCrash(`COLLISION: ${ob.label}`);
          return;
        }
      }
      // Box colliders (bridge deck) -> EXPLODE!
      for (const b of this.boxColliders) {
        if (this.pos[0] > b.x0 - 0.5 && this.pos[0] < b.x1 + 0.5 &&
            this.pos[1] > b.y0 - 0.35 && this.pos[1] < b.y1 + 0.35 &&
            this.pos[2] > b.z0 - 0.5 && this.pos[2] < b.z1 + 0.5) {
          this.triggerCrash(`COLLISION: ${b.label}`);
          return;
        }
      }

      // Gate scoring (fly cleanly through the opening!)
      const g = this.gates[this.nextGate];
      if (g) {
        const d = Math.hypot(this.pos[0] - g.x, this.pos[1] - g.y, this.pos[2] - g.z);
        if (d < g.r) {
          this.gatesPassed++;
          this.nextGate = (this.nextGate + 1) % this.gates.length;
          this.gateFlash = 0.7;
          if (window.NB && NB.audio) NB.audio.chime("up");
        }
      }

      // 5. Tight 3rd-person chase cam with speed pullback
      const camDist = 4.9 + Math.min(2.8, spdH * 0.085);
      const camX = this.pos[0] - fwdX * camDist;
      const camZ = this.pos[2] - fwdZ * camDist;
      const tgtCam = [camX, Math.max(Math.max(WATER_LEVEL, terrainHeight(camX, camZ)) + 1.3, this.pos[1] + 2.05), camZ];
      const tgtLook = [this.pos[0] + fwdX * 6.0, this.pos[1] + 0.2, this.pos[2] + fwdZ * 6.0];
      const kc = 1 - Math.exp(-12.5 * dt);
      for (let i = 0; i < 3; i++) {
        this.camPos[i]  += (tgtCam[i]  - this.camPos[i])  * kc;
        this.camLook[i] += (tgtLook[i] - this.camLook[i]) * kc;
      }

      // Differential motor speeds (FL, FR, RL, RR)
      const baseW = 32 + spdH * 1.9;
      this.propAngles[0] += (baseW + u.roll * 18 - u.pitch * 14) * dt;
      this.propAngles[1] -= (baseW - u.roll * 18 - u.pitch * 14) * dt;
      this.propAngles[2] -= (baseW + u.roll * 18 + u.pitch * 14) * dt;
      this.propAngles[3] += (baseW - u.roll * 18 + u.pitch * 14) * dt;
    }

    drawMesh(mesh, model, vp, tint = [1, 1, 1], alpha = 1.0) {
      const gl = this.gl, L = this.loc;
      gl.bindBuffer(gl.ARRAY_BUFFER, mesh.buf);
      gl.vertexAttribPointer(L.aPos,  3, gl.FLOAT, false, 40, 0);
      gl.vertexAttribPointer(L.aNorm, 3, gl.FLOAT, false, 40, 12);
      gl.vertexAttribPointer(L.aCol,  3, gl.FLOAT, false, 40, 24);
      gl.vertexAttribPointer(L.aMat,  1, gl.FLOAT, false, 40, 36);
      gl.uniformMatrix4fv(L.uModel, false, model);
      gl.uniformMatrix4fv(L.uMVP,   false, mat4Mul(vp, model));
      gl.uniform3fv(L.uTint, tint);
      gl.uniform1f(L.uAlpha, alpha);
      gl.drawArrays(gl.TRIANGLES, 0, mesh.count);
    }

    render(emgActive) {
      const gl = this.gl;
      if (!gl) return;
      const rect = this.cv.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const W = Math.round(rect.width * dpr), H = Math.round(rect.height * dpr);
      if (this.cv.width !== W || this.cv.height !== H) { this.cv.width = W; this.cv.height = H; }
      gl.viewport(0, 0, W, H);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);

      const spd = Math.hypot(this.vel[0], this.vel[2]);
      // Dynamic FOV widens at high edge-boost speed (62 deg -> 82 deg!)
      const fovDeg = 62 + Math.min(20, spd * 0.55);
      const proj = mat4Persp(fovDeg * Math.PI / 180, W / H, 0.2, 340);

      // Camera shake on explosion
      const shk = this.camShake * 0.45;
      const camEye = [
        this.camPos[0] + (Math.random() - 0.5) * shk,
        this.camPos[1] + (Math.random() - 0.5) * shk,
        this.camPos[2] + (Math.random() - 0.5) * shk,
      ];
      const view = mat4LookAt(camEye, this.camLook, [0, 1, 0]);
      const vp = mat4Mul(proj, view);

      // 1. Atmospheric Daylight Sky Dome (depth write off)
      gl.depthMask(false);
      gl.disable(gl.CULL_FACE);
      gl.useProgram(this.skyProg);
      gl.disableVertexAttribArray(this.loc.aNorm);
      gl.disableVertexAttribArray(this.loc.aCol);
      gl.disableVertexAttribArray(this.loc.aMat);
      gl.bindBuffer(gl.ARRAY_BUFFER, this.skyBuf);
      gl.enableVertexAttribArray(this.skyLoc.aQuad);
      gl.vertexAttribPointer(this.skyLoc.aQuad, 2, gl.FLOAT, false, 0, 0);
      gl.uniformMatrix4fv(this.skyLoc.uInvVP, false, mat4Invert(vp));
      gl.uniform3fv(this.skyLoc.uSunDir, this.sunDir);
      gl.uniform1f(this.skyLoc.uFlash, this.crashFlash);
      gl.drawArrays(gl.TRIANGLES, 0, 6);
      gl.depthMask(true);
      gl.enable(gl.CULL_FACE);

      // 2. World, Water, Gates, Drone, Explosion
      gl.useProgram(this.prog);
      gl.enableVertexAttribArray(this.loc.aPos);
      gl.enableVertexAttribArray(this.loc.aNorm);
      gl.enableVertexAttribArray(this.loc.aCol);
      gl.enableVertexAttribArray(this.loc.aMat);
      gl.uniform3fv(this.loc.uCamPos, camEye);
      gl.uniform3fv(this.loc.uSunDir, this.sunDir);
      gl.uniform1f(this.loc.uTime, this.simTime);

      const I = new Float32Array([1,0,0,0, 0,1,0,0, 0,0,1,0, 0,0,0,1]);
      this.drawMesh(this.worldMesh, I, vp);

      // Animated reflective water
      gl.disable(gl.CULL_FACE);
      this.drawMesh(this.waterMesh, I, vp, [1, 1, 1], 0.92);
      gl.enable(gl.CULL_FACE);

      // Racing gates
      const pulse = 0.78 + 0.22 * Math.sin(this.simTime * 7.0);
      for (let i = 0; i < this.gates.length; i++) {
        const g = this.gates[i];
        const m = mat4TRSEuler(g.x, g.y, g.z, g.rotY, 0, 0);
        if (i === this.nextGate) {
          this.drawMesh(this.gateMesh, m, vp, [0.15, 0.98 * pulse, 1.0]);
        } else {
          this.drawMesh(this.gateMesh, m, vp, [0.65, 0.70, 0.78]);
        }
      }

      if (!this.crashed) {
        // Soft ground shadow directly below drone
        const sy = Math.max(WATER_LEVEL, terrainHeight(this.pos[0], this.pos[2])) + 0.08;
        const alt = Math.max(0.1, this.pos[1] - sy);
        const sScale = Math.max(0.32, 1.15 - alt * 0.045);
        gl.depthMask(false);
        this.drawMesh(this.shadowMesh, mat4TRSEuler(this.pos[0], sy, this.pos[2], 0, 0, 0, sScale, 1, sScale), vp, [1, 1, 1], Math.max(0.15, 0.52 - alt * 0.025));
        gl.depthMask(true);

        // Detailed FPV Quadcopter + spinning blades + translucent blur discs
        const droneM = mat4TRSEuler(this.pos[0], this.pos[1], this.pos[2], this.yaw, this.pitchVis, this.rollVis);
        this.drawMesh(this.droneMesh, droneM, vp);
        const motorOffsets = [[-0.54, 0.115, -0.54, 0], [0.54, 0.115, -0.54, 1], [-0.54, 0.115, 0.54, 2], [0.54, 0.115, 0.54, 3]];
        for (const [mx, my, mz, idx] of motorOffsets) {
          const pm = mat4Mul(droneM, mat4TRSEuler(mx, my, mz, this.propAngles[idx], 0, 0));
          this.drawMesh(this.propMesh, pm, vp);
        }
        gl.depthMask(false);
        gl.disable(gl.CULL_FACE);
        for (const [mx, my, mz] of motorOffsets) {
          const bm = mat4Mul(droneM, mat4TRSEuler(mx, my + 0.008, mz, 0, 0, 0));
          this.drawMesh(this.blurMesh, bm, vp, [0.85, 0.92, 1.0], 0.24);
        }
        gl.enable(gl.CULL_FACE);
        gl.depthMask(true);
      } else {
        // 3D Fireball + Smoke + Shrapnel Explosion Particles
        gl.depthMask(false);
        for (const p of this.particles) {
          if (p.age >= p.life) continue;
          const t = p.age / p.life;
          const alpha = p.kind === "debris" ? 1.0 : Math.max(0, 1.0 - t);
          const col = p.kind === "fire"
            ? [1.0, Math.max(0.12, 0.90 - t * 0.95), Math.max(0.0, 0.35 - t * 0.6)]
            : p.col;
          const pm = mat4TRSEuler(p.x, p.y, p.z, p.rx, p.ry, p.rz, p.sz, p.sz, p.sz);
          this.drawMesh(this.partMesh, pm, vp, col, alpha);
        }
        gl.depthMask(true);
      }

      this.renderHUD(rect.width, rect.height, dpr, emgActive);
    }

    renderHUD(w, h, dpr, emgActive) {
      const cv = this.hud;
      if (!cv) return;
      const W = Math.round(w * dpr), H = Math.round(h * dpr);
      if (cv.width !== W || cv.height !== H) { cv.width = W; cv.height = H; }
      const ctx = cv.getContext("2d");
      ctx.save();
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, w, h);

      const spd = Math.hypot(this.vel[0], this.vel[2]);
      const alt = Math.max(0, this.pos[1] - Math.max(WATER_LEVEL, terrainHeight(this.pos[0], this.pos[2])));
      const g = this.gates[this.nextGate];
      const distG = g ? Math.hypot(g.x - this.pos[0], g.z - this.pos[2]) : 0;

      // Top-left FPV telemetry HUD
      ctx.fillStyle = "rgba(7, 11, 18, 0.65)";
      ctx.fillRect(10, 10, 232, 62);
      ctx.strokeStyle = "rgba(56, 189, 248, 0.45)";
      ctx.strokeRect(10, 10, 232, 62);
      ctx.fillStyle = "#f8fafc";
      ctx.font = "700 12px ui-monospace, monospace";
      ctx.fillText(`SPD ${(spd * 3.6).toFixed(0)} km/h   ALT ${alt.toFixed(1)} m`, 20, 30);
      ctx.fillStyle = "#38bdf8";
      ctx.fillText(`GATE ${this.nextGate + 1}/${this.gates.length} (${distG.toFixed(0)}m) · SCORE ${this.gatesPassed}`, 20, 48);
      ctx.fillStyle = emgActive && this.useEmg ? "#4ade80" : "#cbd5e1";
      ctx.font = "600 10.5px ui-monospace, monospace";
      ctx.fillText(emgActive && this.useEmg ? "CTRL: PITCH+ROLL · Z zero roll · R reset" : "CTRL: WASD+QE · Z zero roll · R reset", 20, 64);

      // Gate directional chevron
      if (g && !this.crashed) {
        const dx = g.x - this.pos[0], dz = g.z - this.pos[2];
        const fwdX = -Math.sin(this.yaw), fwdZ = -Math.cos(this.yaw);
        const rgtX =  Math.cos(this.yaw), rgtZ = -Math.sin(this.yaw);
        const relAng = Math.atan2(dx * rgtX + dz * rgtZ, dx * fwdX + dz * fwdZ);
        ctx.save();
        ctx.translate(w * 0.5, 28);
        ctx.rotate(relAng);
        ctx.fillStyle = "#38bdf8";
        ctx.beginPath();
        ctx.moveTo(0, -13); ctx.lineTo(9, 8); ctx.lineTo(0, 3); ctx.lineTo(-9, 8);
        ctx.closePath(); ctx.fill();
        ctx.restore();
      }

      // Bottom-right stick + bank horizon indicator
      const u = this.lastU || { pitch: 0, yaw: 0, roll: 0 };
      const bx = w - 62, by = h - 62, br = 42;
      ctx.fillStyle = "rgba(7, 11, 18, 0.62)";
      ctx.beginPath(); ctx.arc(bx, by, br, 0, Math.PI * 2); ctx.fill();
      ctx.strokeStyle = "rgba(148, 163, 184, 0.45)";
      ctx.lineWidth = 1.2; ctx.stroke();
      ctx.save();
      ctx.translate(bx, by);
      ctx.rotate(u.roll * 0.78);
      ctx.strokeStyle = "#f59e0b"; ctx.lineWidth = 2.5;
      ctx.beginPath(); ctx.moveTo(-28, 0); ctx.lineTo(28, 0); ctx.stroke();
      ctx.restore();
      ctx.fillStyle = "#4ade80";
      ctx.beginPath();
      ctx.arc(bx + u.roll * (br - 8), by - u.pitch * (br - 8), 5.5, 0, Math.PI * 2);
      ctx.fill();

      // Optional bold 8-Channel Live EMG Oscilloscope Overlay (top-right, ~1/6 of sim area)
      if (this.showEmgOverlay) {
        this.renderEmgOverlay(ctx, w, h);
      }

      // Dramatic 2-second GAME OVER crash overlay!
      if (this.crashed) {
        ctx.fillStyle = `rgba(127, 29, 29, ${0.28 + this.crashFlash * 0.35})`;
        ctx.fillRect(0, 0, w, h);

        const cw = Math.min(380, w - 40), ch = 126;
        const cx = (w - cw) * 0.5, cy = (h - ch) * 0.5;
        ctx.fillStyle = "rgba(7, 11, 18, 0.86)";
        ctx.fillRect(cx, cy, cw, ch);
        ctx.strokeStyle = "#ef4444";
        ctx.lineWidth = 2.5;
        ctx.strokeRect(cx, cy, cw, ch);

        ctx.fillStyle = "#f87171";
        ctx.font = "900 34px ui-monospace, monospace";
        ctx.textAlign = "center";
        ctx.fillText("GAME OVER", w * 0.5, cy + 48);

        ctx.fillStyle = "#fde68a";
        ctx.font = "700 13px ui-monospace, monospace";
        ctx.fillText(`${this.crashReason} · GATES CLEARED: ${this.gatesPassed}`, w * 0.5, cy + 74);

        // 2-second reset progress bar
        const rem = Math.max(0, this.crashTimer);
        ctx.fillStyle = "#94a3b8";
        ctx.font = "600 11px ui-monospace, monospace";
        ctx.fillText(`Resetting in ${rem.toFixed(1)}s…`, w * 0.5, cy + 96);
        const bw = cw - 48;
        ctx.fillStyle = "#1e293b";
        ctx.fillRect(cx + 24, cy + 106, bw, 6);
        ctx.fillStyle = "#ef4444";
        ctx.fillRect(cx + 24, cy + 106, bw * (rem / 2.0), 6);
      }

      ctx.restore();
    }

    renderEmgOverlay(ctx, w, h) {
      const NB = window.NB;
      const R = NB && NB.rings;
      const COLORS = (NB && NB.COLORS) || ["#38bdf8", "#34d399", "#fbbf24", "#fb7185", "#a78bfa", "#2dd4bf", "#fb923c", "#e879f9"];

      // ~1/6 of simulator viewport area (0.40 * 0.42 = 16.8%) with safe clearance above bottom-right stick
      const pw = Math.round(Math.max(220, Math.min(480, w * 0.40)));
      const ph = Math.round(Math.max(168, Math.min(350, Math.min(h * 0.42, h - 122))));
      if (pw < 180 || ph < 140) return;
      const px = w - pw - 10;
      const py = 10;
      const hdrH = 24;

      ctx.save();

      // High-contrast tactical glass backdrop + bright neon cyan frame
      ctx.fillStyle = "rgba(5, 10, 20, 0.88)";
      ctx.fillRect(px, py, pw, ph);

      // Header bar gradient
      const hg = ctx.createLinearGradient(px, py, px + pw, py);
      hg.addColorStop(0, "rgba(14, 165, 233, 0.34)");
      hg.addColorStop(0.6, "rgba(99, 102, 241, 0.24)");
      hg.addColorStop(1, "rgba(14, 165, 233, 0.14)");
      ctx.fillStyle = hg;
      ctx.fillRect(px, py, pw, hdrH);

      // Outer border + crisp HUD corner brackets
      ctx.strokeStyle = "rgba(56, 189, 248, 0.85)";
      ctx.lineWidth = 1.5;
      ctx.strokeRect(px + 0.5, py + 0.5, pw - 1, ph - 1);

      const brk = 10;
      ctx.strokeStyle = "#7dd3fc";
      ctx.lineWidth = 2.5;
      ctx.beginPath();
      // Top-left & top-right
      ctx.moveTo(px, py + brk); ctx.lineTo(px, py); ctx.lineTo(px + brk, py);
      ctx.moveTo(px + pw - brk, py); ctx.lineTo(px + pw, py); ctx.lineTo(px + pw, py + brk);
      // Bottom-left & bottom-right
      ctx.moveTo(px, py + ph - brk); ctx.lineTo(px, py + ph); ctx.lineTo(px + brk, py + ph);
      ctx.moveTo(px + pw - brk, py + ph); ctx.lineTo(px + pw, py + ph); ctx.lineTo(px + pw, py + ph - brk);
      ctx.stroke();

      // Header separator
      ctx.strokeStyle = "rgba(56, 189, 248, 0.45)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(px, py + hdrH); ctx.lineTo(px + pw, py + hdrH);
      ctx.stroke();

      const rate = (R && R.rate) || 2000;
      const winSec = 1.2;
      const nWin = Math.min((R && R.EMG_N) || 40000, Math.round(winSec * rate));
      const avail = R ? Math.min(R.count, nWin) : 0;
      const isLive = !!(NB && (performance.now() - (NB.lastDataT || 0)) < 1200 && avail > 4);

      // Adaptive smooth amplitude scale so resting noise is readable & contractions pop boldly
      let peakAbs = 140;
      if (avail > 16) {
        const startIdx = (R.head - avail + R.EMG_N) % R.EMG_N;
        const step = Math.max(1, (avail / 220) | 0);
        for (let c = 0; c < 8; c++) {
          const buf = R.emg[c];
          for (let i = 0; i < avail; i += step) {
            const v = Math.abs(buf[(startIdx + i) % R.EMG_N]);
            if (v === v && v < 4000 && v > peakAbs) peakAbs = v;
          }
        }
      }
      const tgtScale = Math.max(150, Math.min(900, peakAbs * 1.15));
      this._emgScaleSmooth += (tgtScale - this._emgScaleSmooth) * (tgtScale > this._emgScaleSmooth ? 0.22 : 0.05);
      const yScale = this._emgScaleSmooth;

      // Header pulsing dot + title + scale readout
      const pulse = 0.55 + 0.45 * Math.sin(this.simTime * 7.5);
      ctx.fillStyle = isLive ? `rgba(52, 211, 153, ${pulse})` : "#f59e0b";
      ctx.beginPath();
      ctx.arc(px + 11, py + hdrH * 0.5, 4, 0, Math.PI * 2);
      ctx.fill();

      ctx.fillStyle = "#f0f9ff";
      ctx.font = "800 11px ui-monospace, monospace";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText("8-CH EMG TELEMETRY", px + 20, py + hdrH * 0.5 + 0.5);

      ctx.fillStyle = "#7dd3fc";
      ctx.font = "700 10px ui-monospace, monospace";
      ctx.textAlign = "right";
      ctx.fillText(`${(rate / 1000).toFixed(1)}kHz · ±${Math.round(yScale)}µV [M]`, px + pw - 8, py + hdrH * 0.5 + 0.5);

      // Layout inside body
      const bodyY = py + hdrH + 4;
      const bodyH = ph - hdrH - 8;
      const laneH = bodyH / 8;
      const leftW = 34;
      const rightW = pw >= 310 ? 78 : 54;
      const plotX = px + leftW;
      const plotW = Math.max(60, pw - leftW - rightW - 6);

      // Vertical time gridlines across all 8 lanes
      ctx.strokeStyle = "rgba(148, 163, 184, 0.15)";
      ctx.lineWidth = 1;
      for (let g = 1; g < 4; g++) {
        const gx = plotX + (plotW * g) / 4;
        ctx.beginPath();
        ctx.moveTo(gx, bodyY); ctx.lineTo(gx, bodyY + bodyH);
        ctx.stroke();
      }

      const rmsArr = (NB && NB.telem && NB.telem.rms_uv) || null;
      const contactPods = (NB && NB.contact && NB.contact.pods) || null;
      const startIdx = avail > 1 ? (R.head - avail + R.EMG_N) % R.EMG_N : 0;

      for (let c = 0; c < 8; c++) {
        const ly = bodyY + c * laneH;
        const midY = ly + laneH * 0.5;
        const col = COLORS[c % COLORS.length];

        // Subtle alternating lane tint
        if (c % 2 === 1) {
          ctx.fillStyle = "rgba(255, 255, 255, 0.025)";
          ctx.fillRect(px + 2, ly, pw - 4, laneH);
        }

        // Center baseline
        ctx.strokeStyle = "rgba(148, 163, 184, 0.22)";
        ctx.lineWidth = 0.8;
        ctx.beginPath();
        ctx.moveTo(plotX, midY); ctx.lineTo(plotX + plotW, midY);
        ctx.stroke();

        // Contact status dot + bold colored Pod label
        const podSt = contactPods && contactPods[c] ? contactPods[c].status : null;
        const stCol = podSt && NB.CONTACT[podSt] ? NB.CONTACT[podSt] : col;
        ctx.fillStyle = stCol;
        ctx.fillRect(px + 5, ly + 3, 3, Math.max(4, laneH - 6));

        ctx.fillStyle = col;
        ctx.font = "800 10.5px ui-monospace, monospace";
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText(`P${c + 1}`, px + 11, midY + 0.5);

        // Live peak-preserving waveform strip
        let localRms = rmsArr && rmsArr[c] != null ? rmsArr[c] : 0;
        if (avail > 2) {
          const buf = R.emg[c];
          const cols = Math.min(plotW | 0, 220);
          const halfAmp = laneH * 0.45;
          let sumSq = 0, cntSq = 0;

          // Build min-max vertical peak envelope path so every motor-unit spike pops sharply
          ctx.beginPath();
          let started = false;
          for (let x = 0; x < cols; x++) {
            const i0 = Math.floor((x / cols) * avail);
            const i1 = Math.max(i0 + 1, Math.floor(((x + 1) / cols) * avail));
            let vmin = Infinity, vmax = -Infinity;
            const stride = Math.max(1, ((i1 - i0) / 16) | 0);
            for (let i = i0; i < i1; i += stride) {
              const v = buf[(startIdx + i) % R.EMG_N];
              if (v === v) {
                if (v < vmin) vmin = v;
                if (v > vmax) vmax = v;
                if (x >= cols - 28) { sumSq += v * v; cntSq++; }
              }
            }
            if (vmin === Infinity) { started = false; continue; }
            const sx = plotX + (x / (cols - 1)) * plotW;
            const yTop = midY - Math.max(-1, Math.min(1, vmax / yScale)) * halfAmp;
            const yBot = midY - Math.max(-1, Math.min(1, vmin / yScale)) * halfAmp;
            if (!started) { ctx.moveTo(sx, yTop); started = true; }
            else ctx.lineTo(sx, yTop);
            if (Math.abs(yBot - yTop) > 0.6) ctx.lineTo(sx, yBot);
          }

          // Pass 1: Vibrant neon glow halo
          ctx.strokeStyle = col;
          ctx.globalAlpha = 0.34;
          ctx.lineWidth = 4.0;
          ctx.stroke();
          // Pass 2: Crisp bright waveform core
          ctx.globalAlpha = 0.98;
          ctx.lineWidth = 1.45;
          ctx.stroke();
          ctx.globalAlpha = 1.0;

          if (cntSq > 0 && !rmsArr) localRms = Math.sqrt(sumSq / cntSq);
          else if (cntSq > 0) localRms = Math.sqrt(sumSq / cntSq); // instant 120ms local RMS is snappier than 2Hz telem
        }

        // Right gutter: bold glowing activity bar + µV readout
        const rx = plotX + plotW + 5;
        const barW = rightW - 6;
        const frac = Math.max(0, Math.min(1, Math.log10(Math.max(1, localRms)) / 2.55));
        const barY = midY - 3;
        if (pw >= 310) {
          // Bar + numeric µV
          const meterW = 34;
          ctx.fillStyle = "rgba(30, 41, 59, 0.9)";
          ctx.fillRect(rx, barY, meterW, 6);
          ctx.fillStyle = col;
          ctx.fillRect(rx, barY, meterW * frac, 6);
          ctx.fillStyle = "#e2e8f0";
          ctx.font = "700 9.5px ui-monospace, monospace";
          ctx.textAlign = "right";
          ctx.fillText(localRms >= 1000 ? `${(localRms / 1000).toFixed(1)}m` : `${Math.round(localRms)}µ`, px + pw - 5, midY + 0.5);
        } else {
          ctx.fillStyle = "rgba(30, 41, 59, 0.9)";
          ctx.fillRect(rx, ly + laneH * 0.55, barW, 4);
          ctx.fillStyle = col;
          ctx.fillRect(rx, ly + laneH * 0.55, barW * frac, 4);
          ctx.fillStyle = "#e2e8f0";
          ctx.font = "700 9px ui-monospace, monospace";
          ctx.textAlign = "right";
          ctx.fillText(`${Math.round(localRms)}µV`, px + pw - 5, ly + laneH * 0.30);
        }
      }

      if (avail <= 2) {
        ctx.fillStyle = "rgba(15, 23, 42, 0.72)";
        ctx.fillRect(plotX + 8, bodyY + bodyH * 0.5 - 15, plotW - 16, 30);
        ctx.strokeStyle = "rgba(56, 189, 248, 0.5)";
        ctx.strokeRect(plotX + 8, bodyY + bodyH * 0.5 - 15, plotW - 16, 30);
        ctx.fillStyle = "#7dd3fc";
        ctx.font = "700 11px ui-monospace, monospace";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText("WAITING FOR 8-CH EMG STREAM…", plotX + plotW * 0.5, bodyY + bodyH * 0.5);
      }

      ctx.restore();
    }

    start(getEmgActive) {
      if (this.running) return;
      this.running = true;
      this.lastT = performance.now();
      const loop = (now) => {
        if (!this.running) return;
        const dt = Math.min(0.05, Math.max(0.001, (now - this.lastT) / 1000));
        this.lastT = now;
        const emgOn = !!(getEmgActive && getEmgActive());
        this.step(dt, emgOn);
        this.render(emgOn);
        this.rafId = requestAnimationFrame(loop);
      };
      this.rafId = requestAnimationFrame(loop);
    }

    stop() {
      this.running = false;
      if (this.rafId) cancelAnimationFrame(this.rafId);
      this.rafId = 0;
    }

    onKey(e, down) {
      this.keys[e.code] = down;
      if (down && e.code === "KeyR") this.reset();
    }
  }

  return { DroneSim };
})();
