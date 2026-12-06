'use strict';

const {ReportMonitor} = require('./companion-core.js');
const fs = require('node:fs');
const path = require('node:path');

// Fill in the notification identity on our own shortcut, including one created by NSIS.
function registerWindowsNotifications(app, shell, executable) {
  const appId = 'com.engenie.companion';
  const clsid = '5b627edf-353a-4d60-b97e-28689147d743';
  app.setAppUserModelId(appId);
  app.setToastActivatorCLSID(clsid);
  const programs = path.join(app.getPath('appData'),'Microsoft','Windows','Start Menu','Programs');
  const shortcut = path.join(programs,'EnGenie Desktop.lnk');
  try {
    fs.mkdirSync(programs,{recursive:true});
    if (fs.existsSync(shortcut)) {
      const existing = shell.readShortcutLink(shortcut);
      const sameTarget = existing.target.toLowerCase() === executable.toLowerCase();
      if (existing.appUserModelId !== appId && (existing.appUserModelId || !sameTarget)) return;
      if (sameTarget && existing.appUserModelId === appId &&
          existing.toastActivatorClsid?.replace(/[{}]/g,'').toLowerCase() === clsid) return;
    }
    shell.writeShortcutLink(shortcut,'create',{target:executable,icon:executable,iconIndex:0,
      appUserModelId:appId,toastActivatorClsid:clsid});
  } catch { /* Managed desktops may restrict Start menu changes. The dock still shows arrivals. */ }
}

module.exports = {ReportMonitor, registerWindowsNotifications};
