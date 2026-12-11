// Ambient background particle animation
// Lazily creates the canvas so performance mode never allocates a render loop.

(function () {
  const UI_MODE_KEY = 'cr-ui-mode';
  const COUNT = 35;
  const dots = [];

  let canvas = null;
  let ctx = null;
  let w = 0;
  let h = 0;
  let rafId = 0;
  let running = false;
  let resizeBound = false;

  function prefersPerf() {
    if (window.__crUiMode === 'perf') return true;
    if (window.__crUiMode === 'default') return false;
    try {
      var saved = localStorage.getItem(UI_MODE_KEY);
      if (saved === 'perf' || saved === 'default') return saved === 'perf';
    } catch (e) {}
    return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function ensureCanvas() {
    if (canvas) return;
    canvas = document.createElement('canvas');
    canvas.id = 'particles';
    canvas.style.cssText = 'position:fixed;top:0;left:0;width:100%;height:100%;z-index:-1;pointer-events:none';
    ctx = canvas.getContext('2d');
    if (!resizeBound) {
      window.addEventListener('resize', resize);
      resizeBound = true;
    }
  }

  function resize() {
    if (!canvas) return;
    w = canvas.width = window.innerWidth;
    h = canvas.height = window.innerHeight;
  }

  function seed() {
    resize();
    dots.length = 0;
    for (let i = 0; i < COUNT; i++) {
      dots.push({
        x: Math.random() * w,
        y: Math.random() * h,
        r: Math.random() * 1.5 + 0.5,
        dx: (Math.random() - 0.5) * 0.15,
        dy: (Math.random() - 0.5) * 0.15,
        opacity: Math.random() * 0.25 + 0.05,
        pulse: Math.random() * Math.PI * 2,
      });
    }
  }

  function draw() {
    if (!running) return;
    ctx.clearRect(0, 0, w, h);

    for (const d of dots) {
      // slow drift
      d.x += d.dx;
      d.y += d.dy;

      // wrap around edges
      if (d.x < -10) d.x = w + 10;
      if (d.x > w + 10) d.x = -10;
      if (d.y < -10) d.y = h + 10;
      if (d.y > h + 10) d.y = -10;

      // gentle breathing effect
      d.pulse += 0.008;
      const alpha = d.opacity + Math.sin(d.pulse) * 0.06;

      // the glow
      ctx.beginPath();
      ctx.arc(d.x, d.y, d.r + 4, 0, Math.PI * 2);
      ctx.fillStyle = `rgba(255, 255, 255, ${alpha * 0.15})`;
      ctx.fill();

      // the dot
      ctx.beginPath();
      ctx.arc(d.x, d.y, d.r, 0, Math.PI * 2);
      ctx.fillStyle = `rgba(255, 255, 255, ${alpha})`;
      ctx.fill();
    }

    rafId = requestAnimationFrame(draw);
  }

  function start() {
    if (running) return;
    ensureCanvas();
    if (!canvas.isConnected) document.body.prepend(canvas);
    seed();
    running = true;
    draw();
  }

  function stop() {
    running = false;
    if (rafId) {
      cancelAnimationFrame(rafId);
      rafId = 0;
    }
    if (canvas) {
      canvas.remove();
      canvas = null;
      ctx = null;
    }
  }

  window.CrParticles = { start, stop };

  if (!prefersPerf()) start();
})();
