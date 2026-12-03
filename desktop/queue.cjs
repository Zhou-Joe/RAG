'use strict';
const {stat} = require('node:fs/promises');
const path = require('node:path');
const {Queue: UploadQueue,activeStates} = require('./companion-core.js');

class Queue extends UploadQueue {
  async stage(paths) {
    const files = [], skipped = [];
    for (const name of paths) {
      const info = await stat(name).catch(() => null);
      if (info?.isFile()) files.push({path:name,name:path.basename(name),size:info.size,mtime:info.mtimeMs});
      else skipped.push(path.basename(name));
    }
    this.stageFiles(files);
    return skipped;
  }
}
module.exports = {Queue,activeStates};
