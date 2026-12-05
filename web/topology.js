import * as THREE from "./vendor/three/three.module.min.js";

// 网页传入节点状态与实际查询路由。这里只负责画立体机箱、存储块和连线。
export function mountTopology(stage) {
  const canvas = stage.querySelector("canvas");
  const renderer = new THREE.WebGLRenderer({ canvas, alpha: true, antialias: true });
  const scene = new THREE.Scene();
  const camera = new THREE.OrthographicCamera(-1, 1, 1, -1, 0.2, 50);
  camera.position.z = 12;
  const board = new THREE.Group();
  board.rotation.order = "YXZ";
  scene.add(board);

  const style = getComputedStyle(stage);
  const palette = Object.fromEntries(
    ["rack", "ready", "active", "takeover", "standby", "sync", "offline"].map((name) =>
      [name, new THREE.Color(style.getPropertyValue(`--topology-${name}`).trim())])
  );
  const lightByFace = [0.78, 0.64, 1.12, 0.56, 0.93, 0.65];
  function paintBox(mesh, color) {
    mesh.material.forEach((side, i) => side.color.copy(color).multiplyScalar(lightByFace[i]));
  }
  function box(width, height, depth, x, y, z, color = palette.rack) {
    const sides = lightByFace.map(() => new THREE.MeshBasicMaterial());
    const mesh = new THREE.Mesh(new THREE.BoxGeometry(width, height, depth), sides);
    mesh.position.set(x, y, z);
    paintBox(mesh, color);
    board.add(mesh);
    return mesh;
  }
  function led(x, y, z) {
    const mesh = new THREE.Mesh(new THREE.SphereGeometry(0.066, 12, 8), new THREE.MeshBasicMaterial());
    mesh.position.set(x, y, z);
    board.add(mesh);
    return mesh;
  }

  // 每台机箱的两个存储块按分片编号排列。颜色随主副本的实际状态切换。
  const anchors = { router: new THREE.Vector3(0, 1.72, -0.54) };
  const copies = new Map();
  const nodeLights = new Map();
  box(1.84, 0.36, 0.9, 0, 1.21, -0.66);
  box(0.98, 0.075, 0.07, 0, 1.17, -0.18, palette.active);
  for (const [node, x] of [[1, -2.23], [2, 2.23]]) {
    box(2.88, 0.22, 1.74, x, -1.04, 0);
    box(2.79, 0.09, 1.60, x, -0.88, 0);
    nodeLights.set(node, led(x - 1.08, -1.04, 0.89));
    anchors[`node-${node}`] = new THREE.Vector3(x, -1.42, 0.96);
    for (const [shard, offset] of [[0, -0.66], [1, 0.66]]) {
      const key = `${node}-${shard}`;
      const center = x + offset;
      copies.set(key, {
        body: box(1.18, 0.62, 1.18, center, -0.51, 0.05),
        stripe: box(0.94, 0.05, 0.04, center, -0.72, 0.65),
        port: new THREE.Vector3(center, -0.19, 0.02),
      });
      anchors[key] = new THREE.Vector3(center, -0.49, 0.66);
    }
  }
  const labels = [...stage.querySelectorAll("[data-object]")].map((label) =>
    [label, anchors[label.dataset.object]]
  );
  const links = [0, 1].map(() => {
    const tube = new THREE.Mesh(new THREE.BufferGeometry(), new THREE.MeshBasicMaterial());
    const pulse = led(0, 0, 0);
    tube.visible = pulse.visible = false;
    board.add(tube);
    return { tube, pulse, curve: null };
  });
  const cursor = new THREE.Vector3();
  const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
  const angle = { pitch: 0.38, yaw: -0.26 };
  let width = 0;
  let height = 0;
  let pixelRatio = 0;
  let drag = null;
  let animation = 0;
  let routeKey = "";
  let lost = false;

  function draw() {
    if (stage.hidden || lost) return;
    const w = stage.clientWidth;
    const h = stage.clientHeight;
    const ratio = Math.min(devicePixelRatio || 1, 2);
    if (!w || !h) return;
    if (w !== width || h !== height || ratio !== pixelRatio) {
      width = w;
      height = h;
      pixelRatio = ratio;
      renderer.setPixelRatio(ratio);
      renderer.setSize(w, h, false);
      const aspect = w / h;
      const span = Math.max(4.25, 7.9 / aspect);
      camera.left = -span * aspect / 2;
      camera.right = -camera.left;
      camera.top = span / 2;
      camera.bottom = -camera.top;
      camera.updateProjectionMatrix();
    }
    board.rotation.set(angle.pitch, angle.yaw, 0);
    renderer.render(scene, camera);
    for (const [label, anchor] of labels) {
      cursor.copy(anchor).applyMatrix4(board.matrixWorld).project(camera);
      label.style.left = `${(cursor.x + 1) * w / 2}px`;
      label.style.top = `${(1 - cursor.y) * h / 2}px`;
    }
  }

  function drawRoutes(routes) {
    const nextKey = routes.map(({ shard, node }) => `${shard}:${node}`).join("|");
    if (nextKey === routeKey) return;
    routeKey = nextKey;
    cancelAnimationFrame(animation);
    for (const { tube, pulse } of links) tube.visible = pulse.visible = false;
    for (const route of routes) {
      const link = links[route.shard];
      const start = new THREE.Vector3(route.shard ? 0.42 : -0.42, 1.03, -0.4);
      const end = copies.get(`${route.node}-${route.shard}`).port;
      link.curve = new THREE.CubicBezierCurve3(start,
        new THREE.Vector3(start.x, 0.61, 0.18), new THREE.Vector3(end.x, 0.66, 0.07), end);
      link.tube.geometry.dispose();
      link.tube.geometry = new THREE.TubeGeometry(link.curve, 24, 0.021, 6, false);
      const color = route.replica ? palette.takeover : palette.active;
      link.tube.material.color.copy(color);
      link.pulse.material.color.copy(color).multiplyScalar(1.35);
      link.tube.visible = true;
    }
    if (!routes.length || reducedMotion.matches) return;
    const started = performance.now();
    function tick(now) {
      const elapsed = (now - started) / 590;
      for (const { shard } of routes) {
        const { pulse, curve } = links[shard];
        const progress = elapsed - shard * 0.1;
        pulse.visible = progress >= 0 && progress < 1;
        if (pulse.visible) curve.getPointAt(progress, pulse.position);
      }
      draw();
      if (elapsed < 1.1) animation = requestAnimationFrame(tick);
    }
    animation = requestAnimationFrame(tick);
  }

  function rotate(horizontal, vertical = 0) {
    angle.yaw = THREE.MathUtils.clamp(angle.yaw + horizontal, -0.61, 0.61);
    angle.pitch = THREE.MathUtils.clamp(angle.pitch + vertical, 0.18, 0.61);
    draw();
  }
  stage.querySelectorAll("[data-turn]").forEach((button) => {
    button.addEventListener("click", () => rotate(Number(button.dataset.turn) * 0.26));
  });
  canvas.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    drag = [event.clientX, event.clientY];
    canvas.setPointerCapture(event.pointerId);
  });
  canvas.addEventListener("pointermove", (event) => {
    if (!drag) return;
    rotate((event.clientX - drag[0]) * 0.008, (event.clientY - drag[1]) * 0.005);
    drag = [event.clientX, event.clientY];
  });
  canvas.addEventListener("lostpointercapture", () => { drag = null; });
  canvas.addEventListener("webglcontextlost", () => {
    lost = true;
    stage.hidden = true;
    cancelAnimationFrame(animation);
  });
  new ResizeObserver(draw).observe(stage);

  return {
    update(nodes, routes) {
      if (lost) return;
      stage.hidden = !nodes.length;
      for (const node of nodes) {
        nodeLights.get(node.id).material.color.copy(palette[node.health]);
        for (const { shard, state } of node.copies) {
          const { body, stripe } = copies.get(`${node.id}-${shard}`);
          paintBox(body, palette[state].clone().lerp(palette.rack, 0.26));
          paintBox(stripe, palette[state]);
        }
      }
      drawRoutes(routes);
      draw();
    },
  };
}
