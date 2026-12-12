(() => {
  'use strict';
  const panel = document.getElementById('printPreview');
  const status = document.getElementById('printPreviewStatus');
  const canvas = document.getElementById('printPreviewCanvas');
  const controls = document.getElementById('printPreviewControls');
  const messages = {
    unregistered: '造形の参照3MFが登録されていません。',
    mismatch: '登録3MFと現在のジョブ・プレート・積層情報が一致していません。',
    legacy: '3D表示には元の3MFを設定から再登録してください。',
    unsupported: 'このプレートには表示できるメッシュや造形経路がありません。',
    error: '造形データを読み込めませんでした。閉じて開き直してください。'
  };
  let key, request, loaded = false, renderer;

  function startRequest() {
    if (!panel.open || !key || request || loaded) return;
    const operation = new AbortController();
    request = operation;
    status.textContent = '造形データを読み込み中…';
    load(operation, key);
  }

  function update(nextKey) {
    if (key === nextKey) {
      startRequest();
      return;
    }
    key = nextKey;
    clear();
    if (key) startRequest();
    else status.textContent = '監視サービスに接続しています…';
  }

  function clear() {
    request?.abort();
    request = null;
    loaded = false;
    renderer?.clear();
    canvas.hidden = controls.hidden = true;
  }

  async function load(operation, expectedKey) {
    try {
      const response = await fetch('./reference/preview', {signal: operation.signal});
      if (response.status === 409) {
        if (request === operation) status.textContent = '現在のジョブを確認しています…';
        return;
      }
      if (!response.ok) throw Error('Preview request failed');
      const data = await response.json();
      if (request !== operation) return;
      if (data.key !== expectedKey) {
        status.textContent = '現在のジョブを確認しています…';
        return;
      }
      const {preview} = data;
      loaded = true;
      if (preview.state !== 'ready') {
        status.textContent = preview.message || messages[preview.state] || messages.error;
        return;
      }
      if (!renderer) renderer = makeRenderer();
      if (!renderer) {
        status.textContent = 'このブラウザーでは3D描画を利用できません。';
        return;
      }
      const dimensions = renderer.show(preview);
      const label = preview.kind === 'mesh' ? '登録3MFのメッシュ' :
        '造形経路（G-codeの予定押出）' + (preview.truncated ? ' · 上限までの一部を表示' : '');
      status.textContent = label + ' · XYZ ' + dimensions.map(n => n.toFixed(2)).join(' × ') + ' mm';
      canvas.hidden = controls.hidden = false;
    } catch {
      if (request === operation) {
        loaded = true;
        status.textContent = messages.error;
      }
    } finally {
      if (request === operation) request = null;
    }
  }

  panel.addEventListener('toggle', () => {
    if (panel.open) startRequest();
    else clear();
  });
  window.printPreview = {update};

  function bytes(value) {
    if (Uint8Array.fromBase64) return Uint8Array.fromBase64(value).buffer;
    const binary = atob(value);
    const array = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) array[i] = binary.charCodeAt(i);
    return array.buffer;
  }

  function makeRenderer() {
    const gl = canvas.getContext('webgl2', {alpha: false, antialias: true});
    if (!gl) return null;
    const program = gl.createProgram();
    function attach(type, source) {
      const shader = gl.createShader(type);
      gl.shaderSource(shader, '#version 300 es\n' + source);
      gl.compileShader(shader);
      if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) throw Error(gl.getShaderInfoLog(shader));
      gl.attachShader(program, shader);
      gl.deleteShader(shader);
    }
    attach(gl.VERTEX_SHADER, `
      in vec3 vertex;
      uniform vec3 center;
      uniform mat3 view;
      uniform vec3 scale;
      uniform vec2 pan;
      out vec3 position;
      void main() {
        position = view * (vertex - center);
        gl_Position = vec4(position * scale + vec3(pan, 0), 1);
      }`);
    attach(gl.FRAGMENT_SHADER, `
      precision highp float;
      in vec3 position;
      uniform bool mesh;
      out vec4 pixel;
      void main() {
        vec3 tint = vec3(0.04, 0.42, 0.36);
        if (mesh) {
          vec3 normal = normalize(cross(dFdx(position), dFdy(position)));
          float shade = 0.48 + 0.52 * abs(dot(normal, normalize(vec3(-0.35, 0.6, 1.0))));
          tint = mix(vec3(0.10, 0.28, 0.25), vec3(0.29, 0.74, 0.63), shade);
        }
        pixel = vec4(tint, 1.0);
      }`);
    gl.linkProgram(program);
    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw Error(gl.getProgramInfoLog(program));
    gl.useProgram(program);
    const vertex = gl.getAttribLocation(program, 'vertex');
    const uniforms = Object.fromEntries(['center', 'view', 'scale', 'pan', 'mesh'].map(
      name => [name, gl.getUniformLocation(program, name)]
    ));
    const vertexBuffer = gl.createBuffer(), indexBuffer = gl.createBuffer();
    gl.enable(gl.DEPTH_TEST);
    gl.clearColor(0.9, 0.94, 0.92, 1);

    let count = 0, mesh, center, radius;
    let yaw, pitch, zoom, panX, panY, frame;
    const pointers = new Map();

    function draw() {
      frame = null;
      if (!count || canvas.hidden || !panel.open || gl.isContextLost()) return;
      const width = canvas.clientWidth, height = canvas.clientHeight;
      if (!width || !height) return;
      const density = Math.min(window.devicePixelRatio || 1, 2, 1600 / Math.max(width, height));
      const pixelWidth = Math.round(width * density), pixelHeight = Math.round(height * density);
      if (canvas.width !== pixelWidth) canvas.width = pixelWidth;
      if (canvas.height !== pixelHeight) canvas.height = pixelHeight;
      gl.viewport(0, 0, pixelWidth, pixelHeight);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
      const cy = Math.cos(yaw), sy = Math.sin(yaw);
      const cp = Math.cos(pitch), sp = Math.sin(pitch);
      const ratio = 0.82 * zoom / radius * Math.min(width, height);
      gl.uniformMatrix3fv(uniforms.view, false, [
        cy, -sy * sp, -sy * cp, sy, cy * sp, cy * cp, 0, cp, -sp
      ]);
      gl.uniform3fv(uniforms.center, center);
      gl.uniform3f(uniforms.scale, ratio / width, ratio / height, 0.9 / radius);
      gl.uniform2f(uniforms.pan, 2 * panX / width, -2 * panY / height);
      gl.uniform1i(uniforms.mesh, Number(mesh));
      if (mesh) gl.drawElements(gl.TRIANGLES, count, gl.UNSIGNED_INT, 0);
      else gl.drawArrays(gl.LINES, 0, count);
    }

    function schedule() {
      if (frame == null) frame = requestAnimationFrame(draw);
    }

    function reset() {
      yaw = -0.35;
      pitch = 0.66;
      zoom = 1;
      panX = panY = 0;
      schedule();
    }

    function clearGeometry() {
      count = 0;
      for (const id of pointers.keys()) {
        if (canvas.hasPointerCapture(id)) canvas.releasePointerCapture(id);
      }
      pointers.clear();
      gl.bindBuffer(gl.ARRAY_BUFFER, vertexBuffer);
      gl.bufferData(gl.ARRAY_BUFFER, 0, gl.STATIC_DRAW);
      gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, indexBuffer);
      gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, 0, gl.STATIC_DRAW);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    }

    function show(preview) {
      if (gl.isContextLost()) throw Error('WebGL context lost');
      if (!['mesh', 'path'].includes(preview.kind)) throw Error('Unknown preview format');
      const vertices = new Float32Array(bytes(preview.vertices));
      mesh = preview.kind === 'mesh';
      const indices = mesh ? new Uint32Array(bytes(preview.indices)) : null;
      if (!vertices.length || vertices.length % (mesh ? 3 : 6) ||
          (mesh && (!indices.length || indices.length % 3))) throw Error('Invalid preview geometry');
      const min = [Infinity, Infinity, Infinity], max = [-Infinity, -Infinity, -Infinity];
      for (let i = 0; i < vertices.length; i++) {
        const axis = i % 3, value = vertices[i];
        min[axis] = Math.min(min[axis], value);
        max[axis] = Math.max(max[axis], value);
      }
      const size = min.map((n, axis) => max[axis] - n);
      center = min.map((n, axis) => n + size[axis] / 2);
      radius = Math.max(0.01, Math.hypot(...size) / 2);
      gl.bindBuffer(gl.ARRAY_BUFFER, vertexBuffer);
      gl.bufferData(gl.ARRAY_BUFFER, vertices, gl.STATIC_DRAW);
      gl.vertexAttribPointer(vertex, 3, gl.FLOAT, false, 0, 0);
      gl.enableVertexAttribArray(vertex);
      if (mesh) {
        gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, indexBuffer);
        gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, indices, gl.STATIC_DRAW);
      }
      count = mesh ? indices.length : vertices.length / 3;
      reset();
      return size;
    }

    function scale(factor) {
      zoom = Math.max(0.15, Math.min(24, zoom * factor));
      schedule();
    }

    canvas.addEventListener('wheel', event => {
      event.preventDefault();
      const unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? canvas.clientHeight : 1;
      scale(Math.exp(-event.deltaY * unit * 0.0015));
    }, {passive: false});
    canvas.addEventListener('pointerdown', event => {
      if (![0, 1].includes(event.button) || pointers.size >= 2) return;
      event.preventDefault();
      canvas.setPointerCapture(event.pointerId);
      pointers.set(event.pointerId, [event.clientX, event.clientY, event.button === 1]);
    });
    canvas.addEventListener('pointermove', event => {
      const previous = pointers.get(event.pointerId);
      if (!previous) return;
      const [x, y, middle] = previous;
      const dx = event.clientX - x, dy = event.clientY - y;
      if (pointers.size === 2) {
        const [otherX, otherY] = [...pointers.values()].find(point => point !== previous);
        const before = Math.hypot(x - otherX, y - otherY);
        const after = Math.hypot(event.clientX - otherX, event.clientY - otherY);
        if (before > 1 && after > 1) scale(after / before);
      } else if (middle || event.shiftKey) {
        panX += dx;
        panY += dy;
      } else {
        yaw -= dx * 0.009;
        pitch = Math.max(-Math.PI / 2, Math.min(Math.PI / 2, pitch + dy * 0.009));
      }
      pointers.set(event.pointerId, [event.clientX, event.clientY, middle]);
      schedule();
    });
    for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) {
      canvas.addEventListener(name, event => pointers.delete(event.pointerId));
    }
    document.getElementById('printPreviewReset').addEventListener('click', reset);
    new ResizeObserver(schedule).observe(canvas);
    canvas.addEventListener('webglcontextlost', event => {
      event.preventDefault();
      count = 0;
      pointers.clear();
      canvas.hidden = controls.hidden = true;
      status.textContent = '3D描画が中断されました。画面を再読み込みしてください。';
    });
    return {show, clear: clearGeometry};
  }
})();
