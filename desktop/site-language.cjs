'use strict';
const {ipcRenderer, webFrame} = require('electron');

// Isolated preload for site windows. The page receives regular DOM/storage events only.
let languageStyle;
ipcRenderer.on('companion:site-language', (_event, base, language) => {
  if (!process.isMainFrame || !location.href.startsWith(base) || !['zh-hans','en'].includes(language)) return;
  // Desktop Settings owns this preference. The website keeps its own control in browsers.
  languageStyle ||= webFrame.insertCSS('[data-language-toggle] { display: none !important; }');
  // EnGenie already listens to fos-language storage events. A real storage change
  // notifies other windows; this window needs its own event to update in place.
  try { localStorage.setItem('fos-language',language); } catch {}
  if (!document.cookie.split(';').some(c => c.trim() === 'fos_language='+language)) {
    document.cookie = 'fos_language='+language+'; Path=/; Max-Age=31536000; SameSite=Lax'+(location.protocol === 'https:' ? '; Secure' : '');
  }
  if (document.documentElement.dataset.language !== language)
    window.dispatchEvent(new StorageEvent('storage',{key:'fos-language',newValue:language}));
});
