# EnGenie 桌面客户端

解压对应系统的发行包。macOS 打开 EnGenie.app，Windows 保留解压目录内的所有文件，打开 EnGenie.exe。首次打开会显示「设置」，可先选择界面语言，再填入团队提供的 EnGenie 网站地址（含部署子路径），点「保存地址」后登录。以后可单击或右键头像打开「设置」。已有安装会沿用保存的地址和语言。双击头像即可打开聊天。

- 单击悬浮精灵，可选择「打开聊天」「上传文件」或「设置」。双击直接聊天。头像随拖入文件、选库、入库、成功及异常切换透明 GIF，系统启用减少动态效果时使用静态图。
- 在「设置 → 语言」选择 English 或简体中文，立即生效。桌面端会记住选择，已打开的登录页、聊天窗口和上传进度也会切换语言。
- 将文件拖到头像上，或在「上传文件」中点击「添加文件」。待上传文件和上传进度在同一个面板，可继续追加或移除待传文件。
- 点击「选择知识库」。如果多份文件属于同一条记录，选中已启用文档追踪表的知识库，勾选「将所选文件合为一条记录」，填写记录名称后点「确认上传」。记录会保留每份原文件。配置了追踪字段时，所有材料入库后会一起提取字段。分次拖入的文件也可以一起登记。一份 ZIP 默认按压缩包文件名登记为一条记录。
- 气泡跟踪文件传输、排队、OCR 和索引。点击「查看进度」直接定位到面板中的上传记录，处理失败时可在对应文件旁重试。成功表示文件已完成入库，Tracker 的字段抽取按知识库设置在后台执行。
- 右键头像也可访问「上传文件」。退出后再次打开，会从本机保存的队列继续。已确认的任务绑定到确认时的服务器和账号。

## 运行和打包

服务端需要包含本目录配套的 Django 接口和迁移，部署后运行 `python manage.py migrate`。桌面端复用该服务的登录和对话，不需要在用户电脑安装 OCR、嵌入或 LLM。

在 desktop 目录用 Node.js 22.12 或更高版本运行：

```sh
npm ci
npm start
npm test
```

在 macOS 上可构建三个便携包：

```sh
npm run build -- darwin-arm64 darwin-x64 win32-x64
```

在 Windows 上运行 `npm run build -- win32-x64`。产物在 desktop/release 目录。若已下载官方 Electron ZIP，可用 ELECTRON_ZIP_DIR 指向存放这些压缩包的目录。Mac 开发包使用本地 ad-hoc 签名，Windows 开发包未作发布者签名。

构建当前平台的发行包后，运行 `npm run test:native` 可以验证双击聊天、分两次拖放、账号登录、选库入库、重启恢复。该测试使用项目的 Python 虚拟环境和 Playwright，在临时数据库中创建测试账号与文件。

### 公司签名发行

在 macOS 的签名机器上设置 `ENGENIE_MAC_IDENTITY`（Developer ID Application 身份）和 `ENGENIE_NOTARY_PROFILE`（已配置的 notarytool 钥匙串配置名），运行 `npm run build -- --signed darwin-arm64 darwin-x64`。在 Windows 签名机器上设置 `ENGENIE_WINDOWS_CERT_SHA1`（系统证书库内发布者证书的指纹），运行 `npm run build -- --signed win32-x64`。签名发行包保存在 `release/signed/`。macOS 构建会公证并验证票据，Windows 构建会校验发布者签名。两个平台都由员工在首次启动时填写团队提供的网站地址。
