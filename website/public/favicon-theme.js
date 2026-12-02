(() => {
  const root = document.documentElement;
  const systemLight = window.matchMedia('(prefers-color-scheme: light)');
  const themeColors = {
    light: '#ffffff',
    dark: '#0a0a0a',
  };

  const getTheme = () => {
    const documentTheme = root.dataset.theme;
    if (documentTheme === 'light' || documentTheme === 'dark') {
      return documentTheme;
    }

    try {
      const storedTheme = localStorage.getItem('starlight-theme');
      if (storedTheme === 'light' || storedTheme === 'dark') {
        return storedTheme;
      }
    } catch {
      // Storage can be unavailable in privacy-restricted browser contexts.
    }

    return systemLight.matches ? 'light' : 'dark';
  };

  const syncThemeChrome = () => {
    const theme = getTheme();
    for (const icon of document.querySelectorAll('[data-favicon-theme]')) {
      icon.media = icon.dataset.faviconTheme === theme ? 'all' : 'not all';
    }

    const themeColorMetas = document.querySelectorAll('meta[name="theme-color"]');
    if (themeColorMetas.length > 0) {
      const primary = themeColorMetas[0];
      primary.removeAttribute('media');
      primary.setAttribute('content', themeColors[theme]);
      for (let i = 1; i < themeColorMetas.length; i += 1) {
        themeColorMetas[i].remove();
      }
    }
  };

  syncThemeChrome();
  new MutationObserver(syncThemeChrome).observe(root, {
    attributes: true,
    attributeFilter: ['data-theme'],
  });
  systemLight.addEventListener('change', syncThemeChrome);
})();
