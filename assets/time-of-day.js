(() => {
  const NIGHT_FROM = 21;
  const NIGHT_TO = 6;
  const root = document.documentElement;
  const apply = () => {
    const hour = new Date().getHours();
    const night = hour >= NIGHT_FROM || hour < NIGHT_TO;
    if (night) root.setAttribute('data-night', 'true');
    else root.removeAttribute('data-night');
  };
  apply();
  window.addEventListener('focus', apply);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) apply();
  });
  window.setInterval(apply, 60000);
})();
