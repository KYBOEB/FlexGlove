/* События подтверждает сервер. Снимки состояния только продвигают курсор. */
(function () {
  const EMOJI = {none: [], attention: ["❤️", "💖"], talk: ["⭐", "✨"], together: ["🙂", "😊"]};
  class EventCursor {
    reset() { this.session = null; this.sequence = null; this.source = null; }
    constructor() { this.reset(); }
    accept(state) {
      const gs = state.gesture_system || {}, event = gs.triggered;
      const sequence = event?.sequence || 0;
      const source = JSON.stringify([state.source?.kind, !!state.source?.connected]);
      const baseline = this.session !== gs.session || this.sequence === null || source !== this.source;
      const fresh = !baseline && sequence > this.sequence;
      this.session = gs.session;
      // Запоздалый/повторный снимок не откатывает уже потреблённую последовательность.
      this.sequence = baseline ? sequence : Math.max(this.sequence, sequence);
      this.source = source;
      return fresh && state.source?.connected ? event : null;
    }
  }
  class GestureEffects {
    constructor(host) {
      this.host = host; this.cursor = new EventCursor(); this.particles = new Map();
      this.motion = matchMedia("(prefers-reduced-motion: reduce)");
      this.motion.addEventListener("change", () => this.clear());
      document.addEventListener("visibilitychange", () => { this.clear(); this.cursor.reset(); });
    }
    clear() {
      for (const [node, timer] of this.particles) { clearTimeout(timer); node.remove(); }
      this.particles.clear();
    }
    reset() { this.clear(); this.cursor.reset(); }
    update(state) {
      const event = this.cursor.accept(state);
      if (state.source?.reference_view || state.source?.relative_view || !state.effects_enabled || this.motion.matches || document.hidden) { this.clear(); return; }
      const emoji = EMOJI[event?.effect] || [];
      if (!emoji.length) return;
      for (let i = 0; i < 6 && this.particles.size < 18; i++) {
        const node = document.createElement("span");
        node.className = "emoji-particle"; node.textContent = emoji[i % emoji.length];
        node.style.left = `${15 + Math.random() * 70}%`;
        node.style.setProperty("--drift", `${(Math.random() - .5) * 100}px`);
        this.host.append(node);
        const remove = () => { clearTimeout(this.particles.get(node)); this.particles.delete(node); node.remove(); };
        node.addEventListener("animationend", remove, {once: true});
        this.particles.set(node, setTimeout(remove, 2600));
      }
    }
  }
  window.GestureEventCursor = EventCursor;
  window.GestureEffects = GestureEffects;
})();
