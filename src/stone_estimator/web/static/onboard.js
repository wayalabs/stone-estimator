(() => {
  const root = document.querySelector("[data-welcome]");
  if (!root) return;

  const track = root.querySelector("[data-deck-track]");
  const slides = [...root.querySelectorAll("[data-deck-slide]")];
  const dots = [...root.querySelectorAll("[data-deck-dot]")];
  const prev = root.querySelector("[data-deck-prev]");
  const next = root.querySelector("[data-deck-next]");
  const skip = root.querySelector("[data-deck-skip]");
  const status = root.querySelector("[data-deck-status]");
  if (!track || slides.length === 0) return;

  const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const reduced = () => motion.matches;

  let target = 0;
  let lock = false;

  const clamp = (index) => Math.max(0, Math.min(slides.length - 1, index));

  const width = () => track.clientWidth || 1;

  const indexFromScroll = () => clamp(Math.round(track.scrollLeft / width()));

  const sync = (index) => {
    target = index;
    root.dataset.deckIndex = String(index);
    dots.forEach((dot, dotIndex) => {
      const on = dotIndex === index;
      dot.classList.toggle("is-active", on);
      dot.setAttribute("aria-selected", on ? "true" : "false");
      dot.tabIndex = on ? 0 : -1;
    });
    slides.forEach((slide, slideIndex) => {
      slide.setAttribute("aria-hidden", slideIndex === index ? "false" : "true");
    });
    if (prev) prev.disabled = index === 0;
    if (next) next.disabled = index === slides.length - 1;
    if (status) status.textContent = `Slide ${index + 1} of ${slides.length}`;
  };

  const go = (index) => {
    const nextIndex = clamp(index);
    const left = nextIndex * width();
    if (Math.abs(track.scrollLeft - left) < 2) {
      lock = false;
      sync(nextIndex);
      return;
    }
    lock = true;
    sync(nextIndex);
    track.scrollTo({ left, behavior: reduced() ? "auto" : "smooth" });
  };

  let frame = 0;
  track.addEventListener(
    "scroll",
    () => {
      if (frame) return;
      frame = window.requestAnimationFrame(() => {
        frame = 0;
        if (lock) {
          if (Math.abs(track.scrollLeft - target * width()) < 3) lock = false;
          return;
        }
        const seen = indexFromScroll();
        if (seen !== target) sync(seen);
      });
    },
    { passive: true },
  );

  track.addEventListener("scrollend", () => {
    lock = false;
    sync(indexFromScroll());
  });

  track.addEventListener("pointerdown", () => {
    lock = false;
  });

  dots.forEach((dot) => {
    dot.addEventListener("click", () => {
      const index = Number(dot.getAttribute("data-deck-dot"));
      if (Number.isFinite(index)) go(index);
    });
  });

  prev?.addEventListener("click", () => go(target - 1));
  next?.addEventListener("click", () => go(target + 1));
  skip?.addEventListener("click", (event) => {
    event.preventDefault();
    go(slides.length - 1);
  });

  document.addEventListener("keydown", (event) => {
    if (event.altKey || event.ctrlKey || event.metaKey) return;
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    const focused = event.target;
    if (focused instanceof HTMLElement) {
      const tag = focused.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || focused.isContentEditable) {
        return;
      }
    }
    if (document.body.classList.contains("nav-open")) return;
    event.preventDefault();
    go(target + (event.key === "ArrowRight" ? 1 : -1));
  });

  window.addEventListener("resize", () => {
    track.scrollTo({ left: target * width(), behavior: "auto" });
  });

  const hashed = slides.findIndex((slide) => slide.id && slide.id === location.hash.slice(1));
  if (hashed > 0) go(hashed);
  else sync(indexFromScroll());
})();
