const {contextBridge, ipcRenderer, webUtils} = require('electron');
const actions = new Set(['state','signOut','language','home','chat','reports','checkUpdate','downloadUpdate','cancelUpdate','revealUpdate','menu','panel','pick','remove','choose','fitPicker','confirm','retry','server','dragStart','dragMove','dragEnd']);
contextBridge.exposeInMainWorld('companion',{
  command: (action,data) => { if (actions.has(action)) return ipcRenderer.invoke('dock:command',action,data); },
  drop: files => ipcRenderer.invoke('dock:command','stage',files.map(file => webUtils.getPathForFile(file)).filter(Boolean)),
  onState: callback => ipcRenderer.on('dock:state', (_event,state) => callback(state))
});
