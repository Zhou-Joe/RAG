'use strict';
const fs = require('node:fs');
const path = require('node:path');

// Both Windows hosts used companion.json. Keep its existing location and account-scoped queues.
function windowsProfileDirectory(roaming) {
  const primary = path.join(roaming,'EnGenie');
  const legacy = path.join(roaming,'engenie-desktop');
  return !fs.existsSync(path.join(primary,'companion.json')) && fs.existsSync(path.join(legacy,'companion.json'))
    ? legacy : primary;
}

function cookiePartition(platform, identity) {
  // Old Electron cookies may belong to an account that signed out in WebView2.
  return (platform === 'win32' ? 'persist:engenie-windows-' : 'persist:engenie-') + identity;
}

module.exports = {windowsProfileDirectory,cookiePartition};
