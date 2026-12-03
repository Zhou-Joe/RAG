'use strict';

const fs = require('node:fs');
const path = require('node:path');

// The portable Windows build has no installer to register its Start menu shortcut.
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
      if (existing.appUserModelId !== appId) return;
      if (existing.target.toLowerCase() === executable.toLowerCase() &&
          existing.toastActivatorClsid?.replace(/[{}]/g,'').toLowerCase() === clsid) return;
    }
    shell.writeShortcutLink(shortcut,'create',{target:executable,icon:executable,iconIndex:0,
      appUserModelId:appId,toastActivatorClsid:clsid});
  } catch { /* Managed desktops may restrict Start menu changes. The dock still shows arrivals. */ }
}

// Each installation tracks its own position for each server and signed-in user.
// Only counters are saved locally. Files and report titles stay on the server.
class ReportMonitor {
  constructor(server, positions, persist, onReports, onIdentity) {
    Object.assign(this, {server, positions, persist, onReports, onIdentity});
    this.user = '';
    this.generation = 0;
  }
  identify(user) {
    if (this.user === user) return;
    const previous = this.user;
    this.user = user;
    this.generation++;
    this.onIdentity(previous);
  }
  stop() { this.identify(''); this.generation++; }
  get unseen() { return (this.user && this.positions[this.user]?.unseen) || 0; }
  opened() {
    const position = this.positions[this.user];
    if (position?.unseen) { position.unseen = 0; this.persist(); }
  }
  async poll() {
    let generation = this.generation;
    const fetchPage = () => this.server.reportUpdates(this.user, this.positions[this.user]?.cursor || 0);
    let page = await fetchPage();
    if (generation !== this.generation) return;
    if (page.identify) {
      if (!/^\d+$/.test(page.user)) return;
      this.identify(page.user);
      generation = this.generation;
      page = await fetchPage();
    }
    if (generation !== this.generation || page.identify || !this.user || page.user !== this.user ||
        !Array.isArray(page.items) || !Number.isSafeInteger(page.cursor)) return;
    const position = this.positions[this.user] || {cursor:0, unseen:0};
    if (page.cursor < position.cursor) return;
    const items = page.items.filter(item => Number.isSafeInteger(item.id) && item.id > position.cursor &&
      item.id <= page.cursor && typeof item.title === 'string');
    if (page.cursor > position.cursor) {
      this.positions[this.user] = {cursor:page.cursor, unseen:position.unseen + items.length};
      this.persist();
      if (items.length) this.onReports(items, this.user);
    }
    return page.more === true;
  }
}
module.exports = {ReportMonitor, registerWindowsNotifications};
