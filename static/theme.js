// Theme settings: mode (dark / light / system), accent color, density.
// Loaded in <head> so the saved theme applies before first paint (no flash).
// Preferences are saved in this browser's localStorage.
(() => {
  const KEY = 'tradefolio.theme';
  const DEFAULTS = { mode: 'dark', accent: 'blue', density: 'comfortable' };
  const ACCENTS = { blue: '#397de9', teal: '#0f9f8f', violet: '#7c5ce6', amber: '#b7791f' };
  const media = window.matchMedia('(prefers-color-scheme: light)');

  const load = () => {
    try { return { ...DEFAULTS, ...JSON.parse(localStorage.getItem(KEY) || '{}') }; }
    catch { return { ...DEFAULTS }; }
  };
  let prefs = load();

  const resolvedMode = () => (prefs.mode === 'system' ? (media.matches ? 'light' : 'dark') : prefs.mode);

  function apply() {
    const root = document.documentElement;
    root.dataset.theme = resolvedMode();
    root.dataset.accent = ACCENTS[prefs.accent] ? prefs.accent : DEFAULTS.accent;
    root.dataset.density = prefs.density;
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = resolvedMode() === 'light' ? '#ffffff' : '#101723';
  }

  function set(patch) {
    prefs = { ...prefs, ...patch };
    localStorage.setItem(KEY, JSON.stringify(prefs));
    apply();
    syncControls();
  }

  media.addEventListener('change', () => prefs.mode === 'system' && (apply(), syncControls()));
  apply();

  // ---------- UI ----------
  const seg = (name, value, label) =>
    `<button type="button" data-theme-${name}="${value}" aria-pressed="false">${label}</button>`;

  function cardHtml() {
    return `<section class="card" id="appearance" style="margin-top:15px">
      <div class="cardhead"><div><h2>Appearance</h2><p>Saved in this browser</p></div>
        <button class="mini" type="button" data-theme-reset>Reset to default</button></div>
      <div class="pad stack">
        <div class="theme-row"><div><b>Theme</b><p>System follows your device setting.</p></div>
          <div class="tabs" role="group" aria-label="Theme">
            ${seg('mode', 'dark', '☾ Dark')}${seg('mode', 'light', '☀ Light')}${seg('mode', 'system', '◐ System')}
          </div></div>
        <div class="theme-row"><div><b>Accent color</b><p>Buttons, links, highlights and chart EMA line.</p></div>
          <div class="swatches" role="group" aria-label="Accent color">
            ${Object.entries(ACCENTS).map(([k, c]) =>
              `<button type="button" class="swatch" data-theme-accent="${k}" aria-pressed="false"
                 title="${k[0].toUpperCase() + k.slice(1)}" aria-label="${k} accent" style="background:${c}"></button>`).join('')}
          </div></div>
        <div class="theme-row"><div><b>Density</b><p>Compact fits more rows and cards on screen.</p></div>
          <div class="tabs" role="group" aria-label="Density">
            ${seg('density', 'comfortable', 'Comfortable')}${seg('density', 'compact', 'Compact')}
          </div></div>
        <div class="theme-preview" aria-hidden="true">
          <div style="background:var(--bg)"></div><div style="background:var(--panel)"></div>
          <div style="background:var(--primary)"></div>
        </div>
      </div></section>`;
  }

  function syncControls() {
    document.querySelectorAll('[data-theme-mode]').forEach((b) => {
      const on = b.dataset.themeMode === prefs.mode;
      b.classList.toggle('on', on); b.setAttribute('aria-pressed', on);
    });
    document.querySelectorAll('[data-theme-density]').forEach((b) => {
      const on = b.dataset.themeDensity === prefs.density;
      b.classList.toggle('on', on); b.setAttribute('aria-pressed', on);
    });
    document.querySelectorAll('[data-theme-accent]').forEach((b) =>
      b.setAttribute('aria-pressed', b.dataset.themeAccent === prefs.accent));
    const t = document.querySelector('.theme-toggle');
    if (t) {
      const light = resolvedMode() === 'light';
      t.textContent = light ? '☾' : '☀';
      t.title = t.ariaLabel = light ? 'Switch to dark theme' : 'Switch to light theme';
    }
  }

  function inject() {
    // The mockup re-renders #content on navigation, so re-add the card when it's missing.
    const alerts = document.getElementById('alerts');
    if (alerts && !document.getElementById('appearance')) {
      const footer = alerts.querySelector('.footer');
      footer.insertAdjacentHTML('beforebegin', cardHtml());
    }
    syncControls();
  }

  document.addEventListener('click', (e) => {
    const b = e.target.closest('[data-theme-mode],[data-theme-accent],[data-theme-density],[data-theme-reset],.theme-toggle');
    if (!b) return;
    if (b.dataset.themeMode) set({ mode: b.dataset.themeMode });
    else if (b.dataset.themeAccent) set({ accent: b.dataset.themeAccent });
    else if (b.dataset.themeDensity) set({ density: b.dataset.themeDensity });
    else if (b.hasAttribute('data-theme-reset')) set({ ...DEFAULTS });
    else set({ mode: resolvedMode() === 'light' ? 'dark' : 'light' });
  });

  document.addEventListener('DOMContentLoaded', () => {
    // Quick toggle in the top bar, next to the avatar.
    const right = document.querySelector('.top .right');
    if (right) {
      right.insertAdjacentHTML('afterbegin', '<button type="button" class="theme-toggle"></button>');
    }
    if (typeof window.render === 'function') {
      const original = window.render;
      window.render = function (...args) { const r = original.apply(this, args); inject(); return r; };
    }
    inject();
  });

  window.tradefolioTheme = { get: () => ({ ...prefs }), set };
})();
