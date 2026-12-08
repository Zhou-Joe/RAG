# EnGenie 桌面客户端

从 EnGenie 主页下载对应系统的安装包。Windows 双击 EXE，选择目录后即可从开始菜单打开 EnGenie，安装使用当前用户权限。macOS 解压 ZIP 后打开 EnGenie.app。首次打开会显示「设置」，可先选择界面语言，再填入团队提供的 EnGenie 网站地址（含部署子路径），点「保存地址」后登录。以后可单击或右键头像打开「设置」。Windows 1.8 系列恢复使用 Electron，安装包已包含 Chromium。升级前请退出旧版，安装时沿用原目录。站点地址、语言、上传队列和报告进度会保留。升级后第一次打开站点需要重新登录，只有原账号能继续自己的上传。双击头像即可打开聊天。

- 单击或右键悬浮精灵可打开主页、聊天、上传面板、投递收件箱或设置。主页复用当前站点和登录身份，双击精灵仍可直接聊天。
- 上传选库时，左侧按类型排列，右侧展开该类型下有上传权限的知识库。方向键可以切换类型，选中具体知识库后即可确认上传。
- 在「设置」或右键菜单选择「检查更新」。桌面端会从当前站点获取与系统和芯片匹配的版本。点击「下载更新」并选择保存位置，校验完成后退出 App。Windows 运行下载的 EXE，macOS 解压并替换旧版。Windows 旧客户端仍会下载兼容 ZIP，解压后运行其中的 EnGenie-Setup.exe。
- 定时报告和满足触发条件的提醒会投递给计划创建者。登录桌面 App 后可收到系统通知，从「投递收件箱」下载本次生成的 Excel 和 HTML 报告。文件保留 7 天，离线期间的投递会在重新连接时提醒。计划选用邮件或 Teams 时，桌面收件箱也会收到一份。
- Windows 安装程序会在当前用户的开始菜单创建 EnGenie Desktop 快捷方式，运行中的应用也可从系统托盘打开。也可以在悬浮头像的快捷操作里查看新报告数量。
- 在「设置」点击「退出登录」，再点击「登录其他账号」。退出后重启会保留退出状态，使用原账号登录可继续查看其上传任务和报告。尚未关联账号的待选文件需重新选择。
- 在「设置 → 语言」选择 English 或简体中文，立即生效。桌面端会记住选择，已打开的登录页、聊天窗口和上传进度也会切换语言。
- 将文件拖到头像上，或在「上传文件」中点击「添加文件」。待上传文件和上传进度在同一个面板，可继续追加或移除待传文件。
- 点击「选择知识库」。如果多份文件属于同一条记录，选中已启用文档追踪表的知识库，勾选「将所选文件合为一条记录」，填写记录名称后点「确认上传」。记录会保留每份原文件。配置了追踪字段时，所有材料入库后会一起提取字段。分次拖入的文件也可以一起登记。一份 ZIP 默认按压缩包文件名登记为一条记录。
- 一个 PDF 合订了多份报告时，选好文档库后，在「合订 PDF，每份报告一条记录」下勾选对应文件。EnGenie 会从 OCR 样页识别结构，给每份报告建立一条带来源页码的追踪记录。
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

Windows x64 和 Apple 芯片 Mac 使用同一个 Electron 客户端。Windows 安装程序自带 Chromium，安装时无需下载浏览器，也无需预装 Edge、WebView2 或 .NET。使用聊天、上传和报告时需要能连接团队的 EnGenie 站点。

构建 Windows 安装程序需要 NSIS 3 和 bsdtar（Windows 自带 tar.exe）。在 macOS 上可通过 Homebrew 安装 `makensis`，在 Windows 上安装 NSIS。如不在 PATH，可设置 `MAKENSIS` 指向可执行文件。

在 macOS 上可构建以下发行包：

```sh
npm run build -- darwin-arm64 win32-x64
```

在 Windows 上运行 `npm run build -- win32-x64`。默认产物位于 `desktop/release/<版本>/`。两个平台均可用 `ELECTRON_ZIP_DIR` 指向已下载的对应平台和架构的官方 Electron ZIP。Mac 开发包使用本地 ad-hoc 签名，Windows 开发包未作发布者签名。

分发给同事的构建可设置 `ENGENIE_SERVER`（如 `http://<工作站>:8080/uc12/`）：两个平台的包都会内置站点地址（`defaults.json`），新同事首次启动直接打开登录页；已保存的地址和开发时的 `ENGENIE_SERVER` 仍然优先。

### 通过内网站点发布更新

将 Windows 的 `EnGenie-<平台>.exe` 和同名 `.zip`、macOS 的 `.zip` 复制到站点的 `<发布根目录>/<版本>/`，最后复制各平台包含大小和 SHA-256 的同名 `.json`。例如 Windows x64 的三个文件可放在 `/data/desktop-releases/1.8.1/`。主页和客户端会自动读取每个平台最新的完整版本。

服务端发布根目录由 `ENGENIE_DESKTOP_RELEASE_DIR` 指定。设置了 `FOS_DATA_DIR` 的部署默认读取其下的 `desktop-releases/`，本地开发默认读取仓库的 `desktop/release/`。公司签名构建也使用这个发布流程。

构建当前平台的发行包后，运行 `npm run test:native` 可以验证双击聊天、分两次拖放、账号登录、选库入库、重启恢复。该测试使用项目的 Python 虚拟环境和 Playwright，在临时数据库中创建测试账号与文件。装有 7-Zip 的构建机还可运行 `python tests/verify_windows_package.py`，解开 Windows 安装程序，核对 x64 主程序、内置 Chromium、更新 ZIP 和发布文件哈希。

### 公司签名发行

在 macOS 的签名机器上设置 `ENGENIE_MAC_IDENTITY`（Developer ID Application 身份）和 `ENGENIE_NOTARY_PROFILE`（已配置的 notarytool 钥匙串配置名），运行 `npm run build -- --signed darwin-arm64`。在 Windows 签名机器上设置 `ENGENIE_WINDOWS_CERT_SHA1`（系统证书库内发布者证书的指纹），运行 `npm run build -- --signed win32-x64`。签名发行包保存在 `release/signed/`。macOS 构建会公证并验证票据，Windows 构建会校验发布者签名。两个平台都由员工在首次启动时填写团队提供的网站地址。
