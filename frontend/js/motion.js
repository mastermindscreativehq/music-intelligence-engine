/* Motion layer: ambient background, number count-up and view transitions.
 *
 * Everything here is decorative and dependency-free. It honours
 * prefers-reduced-motion (live: switching the OS setting takes effect without
 * a reload), animates only transform/opacity or canvas pixels, pauses when the
 * tab is hidden, and caps the canvas resolution and frame rate so an idle
 * console stays cheap on battery and GPU. No data is produced here: count-up
 * only animates towards a number the caller already has from the API. */

const reducedQuery = window.matchMedia
  ? window.matchMedia("(prefers-reduced-motion: reduce)")
  : { matches: false, addEventListener() {} };

export function prefersReducedMotion() {
  return Boolean(reducedQuery.matches);
}

/* -- Ambient sound-wave + particle field ---------------------------------- */

const WAVES = [
  // amplitude (px), wavelength (px), speed (rad/s), vertical position (0-1), hue
  { amp: 26, len: 520, speed: 0.22, y: 0.62, color: [86, 214, 255], alpha: 0.16 },
  { amp: 18, len: 340, speed: -0.31, y: 0.66, color: [167, 110, 255], alpha: 0.14 },
  { amp: 34, len: 760, speed: 0.14, y: 0.70, color: [255, 92, 196], alpha: 0.09 },
];
const MAX_PARTICLES = 42;
const FRAME_MS = 1000 / 30;

export function startAmbient(canvas) {
  if (!canvas || !canvas.getContext) return () => {};
  const ctx = canvas.getContext("2d", { alpha: true });
  if (!ctx) return () => {};
  let width = 0;
  let height = 0;
  let particles = [];
  let raf = 0;
  let last = 0;
  let t = 0;

  function seed() {
    const count = Math.min(MAX_PARTICLES, Math.round((width * height) / 42000));
    particles = Array.from({ length: count }, () => ({
      x: Math.random() * width,
      y: Math.random() * height,
      r: 0.6 + Math.random() * 1.4,
      vx: (Math.random() - 0.5) * 6,
      vy: -2 - Math.random() * 6,
      a: 0.15 + Math.random() * 0.35,
      tint: Math.random() < 0.5 ? [120, 220, 255] : [210, 150, 255],
    }));
  }

  function resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 1.5);
    width = window.innerWidth;
    height = window.innerHeight;
    canvas.width = Math.round(width * dpr);
    canvas.height = Math.round(height * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    seed();
    draw(0);
  }

  function draw(dt) {
    t += dt;
    ctx.clearRect(0, 0, width, height);
    for (const wave of WAVES) {
      const [r, g, b] = wave.color;
      const base = height * wave.y;
      for (let band = 0; band < 3; band += 1) {
        ctx.beginPath();
        const offset = band * 9;
        for (let x = 0; x <= width + 8; x += 8) {
          const phase = (x / wave.len) * Math.PI * 2 + t * wave.speed + band * 0.5;
          const envelope = 0.55 + 0.45 * Math.sin(x / (wave.len * 1.7) + t * 0.05);
          const y = base + offset + Math.sin(phase) * wave.amp * envelope;
          if (x === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        }
        ctx.strokeStyle = `rgba(${r}, ${g}, ${b}, ${wave.alpha / (band + 1)})`;
        ctx.lineWidth = band === 0 ? 1.4 : 1;
        ctx.stroke();
      }
    }
    for (const p of particles) {
      p.x += p.vx * dt;
      p.y += p.vy * dt;
      if (p.y < -4) { p.y = height + 4; p.x = Math.random() * width; }
      if (p.x < -4) p.x = width + 4; else if (p.x > width + 4) p.x = -4;
      const twinkle = 0.6 + 0.4 * Math.sin(t * 1.3 + p.x * 0.01);
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
      ctx.fillStyle = `rgba(${p.tint[0]}, ${p.tint[1]}, ${p.tint[2]}, ${p.a * twinkle})`;
      ctx.fill();
    }
  }

  function frame(now) {
    raf = requestAnimationFrame(frame);
    if (now - last < FRAME_MS) return;
    const dt = last ? Math.min(0.1, (now - last) / 1000) : 0;
    last = now;
    draw(dt);
  }

  function play() {
    if (raf || document.hidden || prefersReducedMotion()) return;
    last = 0;
    raf = requestAnimationFrame(frame);
  }
  function pause() {
    if (raf) cancelAnimationFrame(raf);
    raf = 0;
  }

  let resizeTimer = 0;
  const onResize = () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(resize, 150);
  };
  const onVisibility = () => (document.hidden ? pause() : play());
  const onMotionPref = () => {
    if (prefersReducedMotion()) { pause(); draw(0); } else play();
  };

  window.addEventListener("resize", onResize);
  document.addEventListener("visibilitychange", onVisibility);
  reducedQuery.addEventListener("change", onMotionPref);
  resize();
  play();

  return () => {
    pause();
    window.removeEventListener("resize", onResize);
    document.removeEventListener("visibilitychange", onVisibility);
    reducedQuery.removeEventListener("change", onMotionPref);
  };
}

/* -- Count-up for metrics ------------------------------------------------- */

const easeOutCubic = (x) => 1 - (1 - x) ** 3;

/* Animate node's text from 0 to `value`. Non-numbers (e.g. "—") are set
 * immediately. `format` turns the running number into display text. */
export function countUp(node, value, { duration = 900, format } = {}) {
  const fmt = format || ((n) => Math.round(n).toLocaleString());
  const target = Number(value);
  if (value === null || value === undefined || value === "" || !Number.isFinite(target)) {
    node.textContent = value === null || value === undefined || value === "" ? "—" : String(value);
    return;
  }
  if (prefersReducedMotion() || target === 0) {
    node.textContent = fmt(target);
    return;
  }
  // Reserve the final width up front so the counting never shifts layout.
  node.textContent = fmt(target);
  node.style.minWidth = `${node.textContent.length}ch`;
  const start = performance.now();
  const step = (now) => {
    if (!node.isConnected) return;
    const p = Math.min(1, (now - start) / duration);
    node.textContent = fmt(target * easeOutCubic(p));
    if (p < 1) requestAnimationFrame(step);
  };
  node.textContent = fmt(0);
  requestAnimationFrame(step);
}

/* -- View transitions ----------------------------------------------------- */

/* Replay the entrance animation on the view container (CSS does the work;
 * the reduced-motion media query disables it there). */
export function playViewEnter(node) {
  if (!node) return;
  node.classList.remove("view-enter");
  // Force a style flush so re-adding the class restarts the animation.
  void node.offsetWidth;
  node.classList.add("view-enter");
}
