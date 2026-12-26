// viewer.js: a layer-by-layer G-code toolpath viewer that runs in the phone's
// browser. The Pi only sends the G-code file it already made; all the parsing
// and drawing happen here (WebGL), so previewing costs the Pi nothing.
//
// Use: GcodeViewer.open({ url, title, bed }) shows a full-screen viewer.
//   - drag with one finger (or the mouse) to turn the view
//   - pinch (or the mouse wheel) to zoom; two-finger drag moves the view
//   - the slider picks how many layers to show; the top one is drawn bright
//   - "Top" switches to looking straight down at the chosen layer
// GcodeViewer.parse(text) is also exported for the tests (run under Node).
(function (root) {
  "use strict";

  // Colours by feature type, close to OrcaSlicer's own preview, so the view
  // reads the same as the desktop slicer. Matched on lower-case substrings.
  const TYPE_COLOURS = [
    ["outer wall", [255, 128, 56]], ["external perimeter", [255, 128, 56]],
    ["inner wall", [255, 220, 120]], ["perimeter", [255, 220, 120]],
    ["overhang", [40, 90, 255]], ["bridge", [77, 128, 186]],
    ["internal solid", [160, 90, 210]], ["solid infill", [160, 90, 210]],
    ["sparse infill", [176, 48, 41]], ["infill", [176, 48, 41]],
    ["top surface", [240, 60, 60]], ["top solid", [240, 60, 60]],
    ["bottom surface", [100, 110, 220]], ["ironing", [255, 140, 105]],
    ["gap fill", [230, 230, 230]], ["gap infill", [230, 230, 230]],
    ["support interface", [30, 120, 40]], ["support", [60, 200, 60]],
    ["skirt", [0, 150, 120]], ["brim", [0, 150, 120]],
    ["prime tower", [170, 170, 170]], ["wipe tower", [170, 170, 170]],
  ];
  const OTHER = [200, 200, 200];

  function colourFor(type) {
    const t = type.toLowerCase();
    for (const [k, c] of TYPE_COLOURS) if (t.includes(k)) return c;
    return OTHER;
  }

  // A Float32Array/Uint8Array that grows as segments are added (doubling), so
  // a big file doesn't need millions of plain JS numbers.
  function grow(arr, need) {
    if (need <= arr.length) return arr;
    let n = arr.length * 2;
    while (n < need) n *= 2;
    const out = new arr.constructor(n);
    out.set(arr);
    return out;
  }

  // -------------------------------------------------------------------
  // Parsing: extruding moves only, two vertices per segment, split by layer.
  // Handles G90/G91, M82/M83, G92 E, and G2/G3 arcs (Orca's arc fitting).
  // A new layer starts when something is extruded at a higher Z than the
  // current layer; travel and Z-hops don't count, so they don't make layers.
  // -------------------------------------------------------------------
  function parse(text) {
    let pos = new Float32Array(1 << 16), col = new Uint8Array(1 << 16);
    let nv = 0;                                    // vertices so far
    const layerEnd = [], layerZ = [];
    let x = 0, y = 0, z = 0, e = 0, absXYZ = true, absE = true;
    let curZ = -Infinity, colour = OTHER, type = "";
    const seen = {};
    const bb = [Infinity, Infinity, Infinity, -Infinity, -Infinity, -Infinity];

    function addSeg(ax, ay, bx, by, sz) {
      if (sz > curZ + 1e-4) {                     // first extrusion at a new height
        if (nv) layerEnd.push(nv);
        layerZ.push(sz);
        curZ = sz;
      }
      pos = grow(pos, (nv + 2) * 3);
      col = grow(col, (nv + 2) * 3);
      pos.set([ax, ay, sz, bx, by, sz], nv * 3);
      col.set([colour[0], colour[1], colour[2], colour[0], colour[1], colour[2]], nv * 3);
      nv += 2;
      if (ax < bb[0]) bb[0] = ax; if (bx < bb[0]) bb[0] = bx;
      if (ay < bb[1]) bb[1] = ay; if (by < bb[1]) bb[1] = by;
      if (sz < bb[2]) bb[2] = sz;
      if (ax > bb[3]) bb[3] = ax; if (bx > bb[3]) bb[3] = bx;
      if (ay > bb[4]) bb[4] = ay; if (by > bb[4]) bb[4] = by;
      if (sz > bb[5]) bb[5] = sz;
    }

    const lines = text.split("\n");
    for (let li = 0; li < lines.length; li++) {
      const line = lines[li];
      if (line.charCodeAt(0) === 59) {           // ';' comment line
        const low = line.toLowerCase();
        if (low.startsWith(";type:") || low.startsWith("; feature:")) {
          type = line.slice(line.indexOf(":") + 1).trim();
          colour = colourFor(type);
          seen[type] = colour;
        }
        continue;
      }
      const semi = line.indexOf(";");
      const code = (semi >= 0 ? line.slice(0, semi) : line).trim();
      if (!code) continue;
      const words = code.split(/\s+/);
      const cmd = words[0].toUpperCase();
      if (cmd === "G0" || cmd === "G1" || cmd === "G2" || cmd === "G3") {
        let nx = x, ny = y, nz = z, ne = null, i = 0, j = 0;
        for (let k = 1; k < words.length; k++) {
          const w = words[k], key = w[0].toUpperCase(), v = parseFloat(w.slice(1));
          if (Number.isNaN(v)) continue;
          if (key === "X") nx = absXYZ ? v : x + v;
          else if (key === "Y") ny = absXYZ ? v : y + v;
          else if (key === "Z") nz = absXYZ ? v : z + v;
          else if (key === "E") ne = absE ? v : e + v;
          else if (key === "I") i = v;
          else if (key === "J") j = v;
        }
        if (ne !== null && ne > e + 1e-6 && (nx !== x || ny !== y)) {
          if ((cmd === "G2" || cmd === "G3") && (i || j)) {
            const pts = arcPoints(x, y, nx, ny, i, j, cmd === "G2");
            for (let k = 1; k < pts.length; k++) addSeg(pts[k - 1][0], pts[k - 1][1], pts[k][0], pts[k][1], nz);
          } else addSeg(x, y, nx, ny, nz);
        }
        x = nx; y = ny; z = nz;
        if (ne !== null) e = ne;
      } else if (cmd === "G90") absXYZ = true;
      else if (cmd === "G91") absXYZ = false;
      else if (cmd === "M82") absE = true;
      else if (cmd === "M83") absE = false;
      else if (cmd === "G92") {
        for (const w of words.slice(1)) if (w[0].toUpperCase() === "E") e = parseFloat(w.slice(1)) || 0;
      }
    }
    if (nv) layerEnd.push(nv);
    return {
      pos: pos.subarray(0, nv * 3), col: col.subarray(0, nv * 3), vertices: nv,
      layerEnd, layerZ, bbox: bb, types: seen,
    };
  }

  // A G2 (clockwise) or G3 arc, as short straight pieces of about 10 degrees.
  function arcPoints(x0, y0, x1, y1, i, j, cw) {
    const cx = x0 + i, cy = y0 + j, r = Math.hypot(i, j);
    let a0 = Math.atan2(y0 - cy, x0 - cx), a1 = Math.atan2(y1 - cy, x1 - cx);
    if (cw) { while (a1 >= a0) a1 -= 2 * Math.PI; } else { while (a1 <= a0) a1 += 2 * Math.PI; }
    const n = Math.max(2, Math.floor(Math.abs(a1 - a0) / (Math.PI / 18)) + 1);
    const pts = [];
    for (let k = 0; k < n; k++) {
      const a = a0 + (a1 - a0) * k / n;
      pts.push([cx + r * Math.cos(a), cy + r * Math.sin(a)]);
    }
    pts.push([x1, y1]);
    return pts;
  }

  // -------------------------------------------------------------------
  // Small 4x4 matrix helpers (column-major, like WebGL expects).
  // -------------------------------------------------------------------
  function perspective(fov, aspect, near, far) {
    const f = 1 / Math.tan(fov / 2), nf = 1 / (near - far);
    return [f / aspect, 0, 0, 0, 0, f, 0, 0, 0, 0, (far + near) * nf, -1, 0, 0, 2 * far * near * nf, 0];
  }
  function lookAt(eye, at, up) {
    const sub = (a, b) => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
    const norm = (a) => { const l = Math.hypot(...a) || 1; return [a[0] / l, a[1] / l, a[2] / l]; };
    const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
    const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];
    const zz = norm(sub(eye, at)), xx = norm(cross(up, zz)), yy = cross(zz, xx);
    return [xx[0], yy[0], zz[0], 0, xx[1], yy[1], zz[1], 0, xx[2], yy[2], zz[2], 0,
            -dot(xx, eye), -dot(yy, eye), -dot(zz, eye), 1];
  }
  function mul(a, b) {
    const o = new Array(16).fill(0);
    for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++)
      for (let k = 0; k < 4; k++) o[c * 4 + r] += a[k * 4 + r] * b[c * 4 + k];
    return o;
  }

  // -------------------------------------------------------------------
  // The viewer screen.
  // -------------------------------------------------------------------
  const VS = `attribute vec3 p; attribute vec3 c; uniform mat4 m; uniform float dim;
    uniform vec2 zr; varying vec3 vc;
    void main() { gl_Position = m * vec4(p, 1.0);
      float h = 0.75 + 0.25 * clamp((p.z - zr.x) / max(zr.y - zr.x, 0.001), 0.0, 1.0);
      vc = c * h * dim; }`;
  const FS = `precision mediump float; varying vec3 vc; void main() { gl_FragColor = vec4(vc, 1.0); }`;

  function esc(s) { return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

  function open(opts) {
    const wrap = document.createElement("div");
    wrap.className = "gv";
    wrap.innerHTML = `
      <div class="gv-bar"><b class="gv-title">${esc(opts.title || "Preview")}</b>
        <button class="btn sm" data-gv="top">Top</button>
        <button class="btn sm" data-gv="close" aria-label="Close">✕</button></div>
      <canvas class="gv-canvas"></canvas>
      <div class="gv-msg">Loading the G-code…</div>
      <div class="gv-foot">
        <div class="gv-info muted small"></div>
        <div class="gv-row"><button class="btn sm" data-gv="down">−</button>
          <input type="range" class="gv-slider" min="1" max="1" value="1">
          <button class="btn sm" data-gv="up">+</button></div>
        <div class="gv-legend small"></div></div>`;
    document.body.appendChild(wrap);
    document.body.style.overflow = "hidden";
    const canvas = wrap.querySelector("canvas"), msg = wrap.querySelector(".gv-msg");
    const slider = wrap.querySelector(".gv-slider"), info = wrap.querySelector(".gv-info");
    let closed = false;
    const close = () => { closed = true; wrap.remove(); document.body.style.overflow = ""; };
    wrap.querySelector('[data-gv="close"]').onclick = close;

    const gl = canvas.getContext("webgl", { antialias: true });
    if (!gl) { msg.textContent = "This browser can't show 3D previews (no WebGL)."; return; }

    fetch(opts.url).then((r) => {
      if (!r.ok) throw new Error(`The Pi answered ${r.status}`);
      return r.text();
    }).then((text) => {
      if (closed) return;
      msg.textContent = "Reading the toolpaths…";
      // Let the message paint before the (synchronous) parse runs.
      setTimeout(() => { if (!closed) start(parse(text)); }, 30);
    }).catch((e) => { msg.textContent = `Couldn't load the G-code: ${e.message}`; });

    function start(g) {
      if (!g.vertices) { msg.textContent = "No extrusion moves found in this G-code."; return; }
      msg.remove();
      const prog = program(gl);
      const buf = (data) => { const b = gl.createBuffer(); gl.bindBuffer(gl.ARRAY_BUFFER, b); gl.bufferData(gl.ARRAY_BUFFER, data, gl.STATIC_DRAW); return b; };
      const pBuf = buf(g.pos), cBuf = buf(g.col);

      // The bed outline and a 10 mm grid, from the printer profile when known.
      const bed = opts.bed || [Math.min(0, g.bbox[0]), Math.min(0, g.bbox[1]), Math.max(250, g.bbox[3]), Math.max(250, g.bbox[4])];
      const grid = [];
      for (let gx = Math.ceil(bed[0] / 10) * 10; gx <= bed[2]; gx += 10) grid.push(gx, bed[1], 0, gx, bed[3], 0);
      for (let gy = Math.ceil(bed[1] / 10) * 10; gy <= bed[3]; gy += 10) grid.push(bed[0], gy, 0, bed[2], gy, 0);
      grid.push(bed[0], bed[1], 0, bed[2], bed[1], 0, bed[2], bed[1], 0, bed[2], bed[3], 0,
                bed[2], bed[3], 0, bed[0], bed[3], 0, bed[0], bed[3], 0, bed[0], bed[1], 0);
      const gBuf = buf(new Float32Array(grid));
      const gCol = buf(new Uint8Array(grid.length).fill(70));
      const gridVerts = grid.length / 3;

      const layers = g.layerEnd.length;
      slider.max = layers; slider.value = layers;
      const target = [(g.bbox[0] + g.bbox[3]) / 2, (g.bbox[1] + g.bbox[4]) / 2, (g.bbox[2] + g.bbox[5]) / 3];
      const size = Math.max(g.bbox[3] - g.bbox[0], g.bbox[4] - g.bbox[1], g.bbox[5] - g.bbox[2], 10);
      const cam = { az: -Math.PI / 4, el: 0.6,   // from the front right, like the printer picture
                    dist: size * 2.2, pan: [0, 0] };

      wrap.querySelector(".gv-legend").innerHTML = Object.entries(g.types).map(([t, c]) =>
        `<span><i style="background:rgb(${c.join(",")})"></i>${esc(t)}</span>`).join("");

      function draw() {
        const dpr = window.devicePixelRatio || 1;
        const w = canvas.clientWidth, h = canvas.clientHeight;
        if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) {
          canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
        }
        gl.viewport(0, 0, canvas.width, canvas.height);
        gl.clearColor(0.09, 0.09, 0.1, 1);
        gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
        gl.enable(gl.DEPTH_TEST);

        const t = [target[0] + cam.pan[0], target[1] + cam.pan[1], target[2]];
        const eye = [t[0] + cam.dist * Math.cos(cam.el) * Math.cos(cam.az),
                     t[1] + cam.dist * Math.cos(cam.el) * Math.sin(cam.az),
                     t[2] + cam.dist * Math.sin(cam.el)];
        // Straight down needs a different "up", or the view flips.
        const up = cam.el > 1.5 ? [Math.cos(cam.az + Math.PI), Math.sin(cam.az + Math.PI), 0] : [0, 0, 1];
        const m = mul(perspective(0.7, canvas.width / canvas.height, size * 0.02, size * 50), lookAt(eye, t, up));
        gl.useProgram(prog.p);
        gl.uniformMatrix4fv(prog.m, false, new Float32Array(m));
        gl.uniform2f(prog.zr, g.bbox[2], g.bbox[5]);

        const bind = (pb, cb) => {
          gl.bindBuffer(gl.ARRAY_BUFFER, pb); gl.vertexAttribPointer(prog.pa, 3, gl.FLOAT, false, 0, 0);
          gl.bindBuffer(gl.ARRAY_BUFFER, cb); gl.vertexAttribPointer(prog.ca, 3, gl.UNSIGNED_BYTE, true, 0, 0);
        };
        gl.enableVertexAttribArray(prog.pa); gl.enableVertexAttribArray(prog.ca);
        bind(gBuf, gCol); gl.uniform1f(prog.dim, 1.0); gl.drawArrays(gl.LINES, 0, gridVerts);

        const L = +slider.value;
        const end = g.layerEnd[L - 1], start = L > 1 ? g.layerEnd[L - 2] : 0;
        bind(pBuf, cBuf);
        if (start) { gl.uniform1f(prog.dim, 0.55); gl.drawArrays(gl.LINES, 0, start); }  // layers below, dimmed
        gl.uniform1f(prog.dim, 1.15); gl.drawArrays(gl.LINES, start, end - start);         // the chosen layer
        info.textContent = `Layer ${L} of ${layers} · Z ${g.layerZ[L - 1].toFixed(2)} mm`;
      }
      let pending = false;
      const redraw = () => { if (!pending) { pending = true; requestAnimationFrame(() => { pending = false; if (!closed) draw(); }); } };

      slider.oninput = redraw;
      wrap.querySelector('[data-gv="down"]').onclick = () => { slider.value = Math.max(1, +slider.value - 1); redraw(); };
      wrap.querySelector('[data-gv="up"]').onclick = () => { slider.value = Math.min(layers, +slider.value + 1); redraw(); };
      const topBtn = wrap.querySelector('[data-gv="top"]');
      topBtn.onclick = () => {
        const top = cam.el > 1.5;
        cam.el = top ? 0.6 : 1.5707;
        topBtn.textContent = top ? "Top" : "3D";
        redraw();
      };
      window.addEventListener("resize", redraw);

      // Touch and mouse: one pointer turns, two pointers pinch-zoom and pan.
      const pts = new Map();
      let last = null;
      canvas.addEventListener("pointerdown", (ev) => { canvas.setPointerCapture(ev.pointerId); pts.set(ev.pointerId, [ev.clientX, ev.clientY]); last = null; });
      const lift = (ev) => { pts.delete(ev.pointerId); last = null; };
      canvas.addEventListener("pointerup", lift);
      canvas.addEventListener("pointercancel", lift);
      canvas.addEventListener("pointermove", (ev) => {
        if (!pts.has(ev.pointerId)) return;
        const prev = pts.get(ev.pointerId);
        pts.set(ev.pointerId, [ev.clientX, ev.clientY]);
        if (pts.size === 1) {
          cam.az -= (ev.clientX - prev[0]) * 0.01;
          cam.el = Math.min(1.5707, Math.max(-0.2, cam.el + (ev.clientY - prev[1]) * 0.01));
          topBtn.textContent = cam.el > 1.5 ? "3D" : "Top";
        } else if (pts.size === 2) {
          const [a, b] = [...pts.values()];
          const d = Math.hypot(a[0] - b[0], a[1] - b[1]), mid = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2];
          if (last) {
            cam.dist = Math.min(size * 20, Math.max(size * 0.2, cam.dist * last.d / d));
            const s = cam.dist / canvas.clientHeight;      // pan in the view's own directions
            const dx = (mid[0] - last.mid[0]) * s, dy = (mid[1] - last.mid[1]) * s;
            // The part follows the fingers: move the view centre the other way.
            cam.pan[0] += dx * Math.sin(cam.az) - dy * Math.cos(cam.az);
            cam.pan[1] += -dx * Math.cos(cam.az) - dy * Math.sin(cam.az);
          }
          last = { d, mid };
        }
        redraw();
      });
      canvas.addEventListener("wheel", (ev) => {
        ev.preventDefault();
        cam.dist = Math.min(size * 20, Math.max(size * 0.2, cam.dist * (ev.deltaY > 0 ? 1.1 : 0.9)));
        redraw();
      }, { passive: false });
      draw();
    }
  }

  function program(gl) {
    const sh = (type, src) => { const s = gl.createShader(type); gl.shaderSource(s, src); gl.compileShader(s); return s; };
    const p = gl.createProgram();
    gl.attachShader(p, sh(gl.VERTEX_SHADER, VS));
    gl.attachShader(p, sh(gl.FRAGMENT_SHADER, FS));
    gl.linkProgram(p);
    return { p, pa: gl.getAttribLocation(p, "p"), ca: gl.getAttribLocation(p, "c"),
             m: gl.getUniformLocation(p, "m"), dim: gl.getUniformLocation(p, "dim"),
             zr: gl.getUniformLocation(p, "zr") };
  }

  const api = { open, parse };
  if (typeof module !== "undefined" && module.exports) module.exports = api;   // Node, for the tests
  else root.GcodeViewer = api;
})(typeof window !== "undefined" ? window : this);
