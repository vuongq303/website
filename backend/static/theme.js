try {
  const saved = localStorage.getItem('vietdub-theme') || 'dark';
  const preference = saved === 'system'
    ? (matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark')
    : saved;
  document.documentElement.dataset.theme = preference === 'light' ? 'light' : 'dark';
} catch {
  // The stylesheet defaults to dark when browser storage is unavailable.
}
