'use strict';
// The dock is available offline. Share the same labels with the native menus.
(() => {
  const english = {
    '退出登录': 'Sign out',
    '登录其他账号': 'Sign in with another account',
    '已退出本机，站点未确认退出。': 'Signed out on this device. The site could not confirm sign-out.',
    '快捷操作': 'Quick actions',
    '打开主页': 'Open home',
    '知识库类型': 'Library types',
    '云文件夹': 'Cloud folders',
    '其他知识库': 'Other libraries',
    '桌面版本': 'Desktop version',
    '检查更新': 'Check for updates',
    '正在检查更新…': 'Checking for updates…',
    '已是最新版本。': 'You’re up to date.',
    '本机版本高于站点提供的版本。': 'Your version is newer than the release on this site.',
    '此站点尚未发布适用于本机的安装包。': 'No package for this device has been published on this site.',
    '此站点尚未提供更新服务。': 'This site does not offer desktop updates yet.',
    '暂时无法检查更新，请稍后重试。': 'Could not check for updates. Try again.',
    '发现新版本 v{version}。': 'Version {version} is available.',
    '请选择安装包的保存位置。': 'Choose where to save the package.',
    '正在下载 v{version}…': 'Downloading version {version}…',
    '下载完成。退出 EnGenie，解压安装包并替换旧版即可。': 'Download complete. Quit EnGenie, then extract the package and replace the old app.',
    '下载完成。退出 EnGenie，解压 ZIP 并运行 EnGenie-Setup.exe。': 'Download complete. Quit EnGenie, extract the ZIP and run EnGenie-Setup.exe.',
    '下载完成。退出 EnGenie 后运行安装程序。': 'Download complete. Quit EnGenie and run the installer.',
    '安装包下载或校验失败，请重试。': 'Could not download or verify the package. Try again.',
    '下载更新': 'Download update',
    '重新下载': 'Retry download',
    '下载进度': 'Download progress',
    '取消下载': 'Cancel download',
    '在文件夹中显示': 'Show in folder',
    '打开聊天': 'Open chat',
    '投递收件箱': 'Report inbox',
    'EnGenie · 报告投递': 'EnGenie · Report delivery',
    '有 {count} 份新报告': '{count} new reports',
    '上传文件': 'Upload files',
    '将所选文件合为一条记录': 'Group selected files into one record',
    '合订 PDF，每份报告一条记录': 'Combined PDFs · one record per report',
    '按报告分别登记仅适用于文档知识库中的 PDF。': 'Per-report tracking requires a PDF in a document library.',
    '记录名称': 'Record name',
    '一条记录 · {count} 份材料': '1 record · {count} files',
    '收到的文件数量与确认的记录不一致，请重新上传。': 'The file count does not match the confirmed record. Upload it again.',
    '待上传文件已变化，请重新选择。': 'The pending files changed. Choose the files again.',
    '此知识库无法将所选文件合为一条记录。': 'This library cannot group these files into one record.',
    '请先启用文档追踪表并配置字段。': 'Enable the document tracker and add at least one field to group files.',
    '在此版本的服务上，已配置追踪字段的记录库可将一个 ZIP 登记为一条记录。': 'On this server version, upload one ZIP to a configured document tracker to create one record.',
    '请输入记录名称，最多 200 个字符。': 'Enter a record name of up to 200 characters.',
    '待上传文件': 'Pending files',
    '上传进度': 'Upload progress',
    '设置': 'Settings',
    '语言': 'Language',
    '选择知识库': 'Choose a library',
    '收起': 'Minimize',
    '添加文件': 'Add files',
    '确认上传': 'Upload',
    '目标知识库': 'Destination library',
    '当前账号没有可上传的知识库。': 'This account has no writable libraries.',
    '返回': 'Back',
    '登录': 'Sign in',
    'EnGenie 网站地址': 'EnGenie website address',
    '打开登录 / 聊天': 'Open chat / sign in',
    '保存地址': 'Save address',
    '入库进度': 'Indexing progress',
    '登录继续': 'Sign in to continue',
    '查看进度': 'View progress',
    '单击快捷操作 · 双击聊天 · 拖入文件上传': 'Click for actions · Double-click to chat · Drop files to upload',
    'EnGenie，单击快捷操作，双击聊天，拖入文件上传': 'EnGenie. Click for quick actions, double-click to chat, or drop files to upload.',
    '退出 EnGenie': 'Quit EnGenie',
    'EnGenie · 聊天': 'EnGenie · Chat',
    '重试': 'Retry',
    '移除 {name}': 'Remove {name}',
    '从上传记录移除 {name}': 'Remove {name} from upload history',
    '把文件拖到头像上，或点击「添加文件」。': 'Drop files on EnGenie or click “Add files”.',
    '手册文档': 'Documents',
    '记录追踪': 'Records',
    '电子表格': 'Spreadsheets',
    '照片图库': 'Gallery',
    '文档库': 'Documents',
    '个人': 'Personal',
    '共享': 'Shared',
    '正在获取知识库…': 'Loading libraries…',
    '需要关注': 'Attention needed',
    '需要处理': 'Action needed',
    '正在入库': 'Indexing files',
    '入库完成': 'Indexing complete',
    '正在检查上传进度…': 'Checking progress…',
    '已入库 {done}/{total}': 'Indexed {done}/{total}',
    '已选 {count} 个文件': ({count}) => count === 1 ? '1 file selected' : '{count} files selected',
    '{count} 个文件已成功入库': ({count}) => count === 1 ? '1 file indexed' : '{count} files indexed',
    '已入库 {done} 个，{failed} 个文件需要处理。': ({failed}) => failed === 1
      ? '{done} indexed · 1 file needs attention.' : '{done} indexed · {failed} files need attention.',
    '等待上传': 'Waiting to upload',
    '正在发送文件': 'Sending file',
    '已上传，等待入库': 'Uploaded, waiting to be indexed',
    '正在重试': 'Retrying',
    '已入库': 'Indexed',
    '待处理': 'Pending',
    'OCR 中': 'Running OCR',
    '向量化中': 'Creating embeddings',
    '正在切块 + 向量化…': 'Splitting text and creating embeddings…',
    '正在读取文本文件…': 'Reading text…',
    '正在处理图片…': 'Processing image…',
    '开始 OCR…': 'Starting OCR…',
    '开始处理': 'Starting processing',
    '服务重启，等待从保存进度继续': 'Server restarted. Waiting to resume.',
    '文档处理异常，可点击重试继续': 'The file could not be processed. Click Retry to continue.',
    '请选择当前账号可上传的知识库。': 'Choose a library you can upload to.',
    '记录已移除或无权访问。': 'This record was removed or is no longer accessible.',
    '文件已移除或无法访问。': 'This file was removed or is no longer accessible.',
    '这个地址没有桌面接口，请检查服务地址和服务器版本。': 'Desktop API unavailable. Check the server address and version.',
    '登录会话需要刷新。': 'Your session has expired. Sign in again.',
    '请登录 EnGenie 后继续。': 'Sign in to EnGenie to continue.',
    '请先登录 EnGenie。': 'Please sign in to EnGenie.',
    '找不到原文件，请重新拖入。': 'The source file was not found. Drop it again.',
    '文件在确认后已修改，请重新拖入。': 'The file changed after confirmation. Drop it again.',
    '上传连接超时。': 'The upload timed out.',
    '服务器响应过大。': 'The server response is too large.',
    '请输入完整的 HTTP 或 HTTPS 服务地址，可包含部署路径。': 'Enter a full HTTP or HTTPS server URL, including any deployment path.',
    '服务已切换，请重新选库。': 'The server changed. Choose a library again.',
    '服务地址没有返回 EnGenie 知识库列表。': 'This server did not return an EnGenie library list.',
    '暂时无法连接 EnGenie，请检查服务地址和网络。': 'Cannot reach EnGenie. Check the server address and your connection.',
    '无法打开页面，请检查服务地址和网络。': 'Cannot open the page. Check the server address and your connection.',
    '登录账号已变更，请重新选择知识库。': 'Your account changed. Choose a library again.',
    '请等当前请求完成后再切换服务。': 'Wait for the current request to finish before switching servers.',
    '登录账号已变更，请使用确认上传时的账号。': 'Sign in with the account that confirmed this upload.',
    '知识库不存在或已失去上传权限。': 'The library no longer exists or you no longer have upload permission.',
    '上传标识已使用。': 'This upload ID is already in use.',
    '请选择要上传的文件。': 'Choose a file to upload.',
    '无法重试这次上传。': 'This upload cannot be retried.',
    '进度查询参数无效。': 'Invalid progress request.',
    '未知操作。': 'Unknown action.',
    '无效窗口。': 'Invalid window.',
    '不支持的界面语言。': 'Unsupported interface language.'
  };

  function supports(language) { return language === 'zh-hans' || language === 'en'; }

  function text(language, source, values = {}) {
    let result = language === 'en' && Object.hasOwn(english,source) ? english[source] : source;
    if (typeof result === 'function') result = result(values);
    return result.replace(/\{(\w+)\}/g, (match,key) => Object.hasOwn(values,key) ? values[key] : match);
  }

  // Apply patterns only to service messages. Filenames, usernames and library names are displayed verbatim.
  const progressPatterns = [
    [/^仅支持文件，已跳过：([\s\S]+)$/, 'Only files are supported. Skipped: $1'],
    [/^服务请求失败（(\d+)）。$/, 'Server request failed (HTTP $1).'],
    [/^(OvisOCR3|PaddleOCR-VL-1\.8)：并行解析 (\d+) 页，最多 (\d+) 个请求…$/, '$1: processing $2 pages with up to $3 concurrent requests…'],
    [/^(OvisOCR3|PaddleOCR-VL-1\.8)：批量解析第 ([\d–-]+)\/(\d+) 页…$/, '$1: processing pages $2/$3…'],
    [/^(OvisOCR3|PaddleOCR-VL-1\.8)：正在解析第 (\d+)\/(\d+) 页…$/, '$1: processing page $2/$3…'],
    [/^(OvisOCR3|PaddleOCR-VL-1\.8)：已解析 (\d+)\/(\d+) 页$/, '$1: processed $2/$3 pages'],
    [/^正在向量化 (\d+)\/(\d+) 个片段；已完成片段可续传$/, 'Embedding passages $1/$2. Progress is saved.'],
    [/^已导入 (\d+) 行表格数据$/, 'Imported rows: $1'],
    [/^已完成 · (\d+) 个片段$/, 'Indexed passages: $1'],
    [/^ZIP 内含不支持的文件：([\s\S]+)$/, 'Unsupported file in ZIP: $1']
  ];
  function detail(language, source, siteMessages, failed = false) {
    if (!source || language !== 'en') return source;
    if (Object.hasOwn(english,source)) return text(language,source);
    if (siteMessages && Object.hasOwn(siteMessages,source)) return siteMessages[source];
    for (const [pattern, replacement] of progressPatterns)
      if (pattern.test(source)) return source.replace(pattern,replacement);
    const at = failed ? source.lastIndexOf(' · ') : -1;
    if (at >= 0) return source.slice(0,at+3) + detail(language,source.slice(at+3),siteMessages);
    return source;
  }

  const api = {supports,text,detail};
  if (typeof module === 'object' && module.exports) module.exports = api;
  else window.companionI18n = api;
})();
