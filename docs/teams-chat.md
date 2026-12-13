# 在 Teams 中使用 EnGenie

## 用本人账号发送 Hi EnGenie

1. 打开 **个人设置 → Teams 本人账号**，点「登录 Teams」，在 Microsoft 页面用自己的工作账号完成登录。普通用户即可操作，无需机器人、绑定码或站点共用账号。
2. 点「读取最近聊天」，选中允许使用的私聊或群聊，点「保存选择」。也可手动添加聊天 ID。只处理保存之后的新消息。
3. 在选中的聊天里发送 `Hi EnGenie 下个月有哪些合同到期？`。发送 `Hi EnGenie /new` 开始新对话。同一群里的其他人要使用自己的 EnGenie，需各自登录并选择该群。

回复以你的 Teams 账号发送，带「EnGenie：」署名。私聊和群聊都按提问者的知识库权限、字段权限和个人记忆生成回答。**聊天中的所有成员都能看到回复**，请只选择适合分享这些信息的聊天。取消勾选并保存可停止监听，退出 Teams 会清除本次连接和聊天选择。

容器完成数据库迁移且安装了公司版 `teams` 命令行后会自动运行个人账号进程。非容器部署请先运行 `python manage.py migrate`，然后在与网页相同的数据目录和环境中运行 `python manage.py run_teams_personal`。用 `--check-config` 可仅检查命令行是否可用。默认每 5 秒检查一次，可用 `FOS_TEAMS_OWNER_POLL` 调整。个人登录凭据保存在数据目录 `microsoft/personal/` 下的独立目录里，需限制访问。账号关联、聊天清单和读取位置保存在数据库中。

## 可选的 Teams 机器人

私聊直接提问。群聊中从 Teams 的提及菜单选择 **@EnGenie** 再提问。普通群消息、手打的 @EnGenie、提到其他人和频道消息均不触发。机器人没有申请读取群历史、消息全文或 Microsoft Graph 的权限。每次收到的提问都用 EnGenie 站点配置的模型处理，过程中不显示模型思考、工具结果或报错原文。

### 连接机器人

1. 在 [Teams 开发者门户的机器人管理](https://dev.teams.microsoft.com/tools/bots) 新建 Teams 托管的机器人 EnGenie。在 Configure 中选择 **Socket mode** 并保存。Channels 中只启用 Microsoft Teams。记录机器人应用 ID 及公司 Entra 目录的租户 ID。
2. 在 Client secrets 为该机器人创建密钥。把密钥值保存在仅机器人进程可读的文件中。请勿将密钥写入安装包、仓库、日志或聊天。机器人使用独立身份，和 SharePoint、邮件采集互不影响。
3. 在 Web 服务和机器人进程中配置相同的 `FOS_TEAMS_APP_ID`、`FOS_TEAMS_TENANT_ID`，然后重启 Web 服务。只在机器人进程设置 `FOS_TEAMS_CLIENT_SECRET_FILE` 指向密钥文件。也支持由部署平台直接注入 `FOS_TEAMS_CLIENT_SECRET`，后者优先。
4. 在已有 EnGenie 运行环境中执行数据库迁移。为机器人安装可选依赖，确保它使用同一个 EnGenie 数据目录、数据库和推理服务。单独运行一个机器人进程。

```sh
python manage.py migrate
python -m pip install -r requirements-teams.txt
python manage.py run_teams_bot --check-config
python manage.py run_teams_bot
```

容器部署（用例 12）不用手动装依赖和起进程：镜像已经带上这组依赖，`scripts/docker_start.sh` 会在后台拉起机器人进程。配置有两种写法，任选其一，保存后都要重新部署一次（环境变量在容器创建时固定）：

- 在站点设置页（`/uc12/_settings/`）加上 `FOS_TEAMS_APP_ID`、`FOS_TEAMS_TENANT_ID` 和 `FOS_TEAMS_CLIENT_SECRET`，第三项直接填密钥值。这个页面会把已保存的值原样显示出来，只给站点管理员用。
- 把密钥值写进数据卷上的 `secrets/teams-client-secret.txt`（放在 `data/` 之外，不随备份包走），在设置页加上前两项和 `FOS_TEAMS_CLIENT_SECRET_FILE=/data/secrets/teams-client-secret.txt`。两种写法同时存在时以前一种为准。

三项缺任何一项都不启动；进程退出后 30 秒重启，容器日志里出现「Teams Socket Mode 区域已连接」才算连上。

本地检查只验证配置与 SDK。看到「Teams Socket Mode 区域已连接」后再用 Teams 测试。机器人通过出站 HTTPS 和 WSS 连接，不需要开放新的入站端口、创建 Power Automate 工作流或运行采集调度器。微软将 [Socket Mode](https://learn.microsoft.com/en-us/microsoftteams/platform/agents-in-teams/agent-connectivity) 标为公开预览，适合开发和试用。该接入方式要求新建的机器人，租户须支持，离线时不保证补发。微软建议生产使用 HTTPS，Teams 商店发布要求 HTTPS。当前进程只支持 Socket Mode。详见[微软配置说明](https://learn.microsoft.com/en-us/microsoftteams/platform/agents-in-teams/configure-delivery-methods-for-agents)。

## 可选的站点共用账号

当提问者已经用本人账号选择了同一个聊天，共用账号会跳过这个人的提问，避免重复回答。

站点所有者用自己的 Teams 账号登录一次，EnGenie 用这个账号在指定的几个聊天里收发消息。不需要机器人应用、密钥和应用审批，也不需要 WSS 长连接，只要有出站网络即可。回答以这个账号的名义发出，带「EnGenie：」文字署名，不显示进度，也不点表情；也只有清单里的聊天会被读取。它可以和上面的机器人通道同时启用，也可以单独使用。

谁提问，就按提问者本人在 EnGenie 里的权限和记忆回答，一对一和群聊一样：同一个聊天窗口里，你提问用的是你的，对方提问用的是对方的。有别人的聊天里回答大家都看得到，提问者能读到的内容可能出现在回答里，所以只把成员可以看到这些内容的聊天放进清单。

### 启用

1. 在站点设置页（`/uc12/_settings/`）加上 `FOS_TEAMS_OWNER_EMAIL`，值是登录用的那个账号的邮箱，然后保存并重新部署。镜像构建时会把公司 Artifactory 上的 `teams` 命令行装进镜像；没装上时构建日志里有一行 `WARNING: the teams CLI was not installed`，这时通道用不了，其余功能不受影响。想换触发词，再加上 `FOS_TEAMS_OWNER_NAME`（默认 `EnGenie`）。
2. 打开 **站点配置 → Teams 共用账号**（仅站点管理员）。点「登录」，在打开的微软页面输入页面上的登录码，用第 1 步的账号登录。登录码 5 分钟内有效，只能在公司网络内完成。登录的不是配置的账号时会被立刻退出。
3. 点「列出最近的聊天」，把要监听的聊天加入清单并保存。也可以直接粘贴聊天 ID，每行一个，最多 50 个。列表最多请求最近 50 个会话，一对一会话不显示名字。保存后点「检查清单」，确认清单里的聊天都读得到，读不到的从清单里删掉。
4. 提问的人在 EnGenie **个人设置 → Teams 聊天** 生成绑定码，把页面上的命令（`Hi EnGenie link 绑定码`）发到自己与这个账号的 Teams 私聊里。这条私聊也要在监听清单中。同一个命令对机器人通道同样有效。

进程已启动时，容器日志里是「Teams owner channel: configured, starting」。还没登录时进程空等，日志里是「等待在「站点配置 → Teams 共用账号」页登录」。

### 使用

- 监听的任何聊天里，包括私聊，都要以「Hi EnGenie」开头才会触发，例如 `Hi EnGenie 这台设备的保养周期是多久？`。私聊也一样，因为那是账号主人自己的对话，不能来一条答一条。
- 回答以登录账号的名义发出，带「EnGenie：」署名，准备好才发出来，复杂问题可能要等几十秒。
- 谁提问就按提问者本人的知识库权限和记忆回答，群聊也一样。提问的人必须先绑定，没绑定的人只会收到绑定提示。
- `Hi EnGenie /new` 清除上下文，`Hi EnGenie /help` 查看说明。
- 这个账号自己发的「Hi EnGenie …」也会回答，同样要先绑定：在「Teams 共用账号」页点「把我的 EnGenie 账号绑定到这个 Teams 账号」。之后在清单里的任何聊天中提问，用的都是你本人的知识库权限和记忆。
- 只读取新消息，不补读聊天记录。每 5 秒检查一次，可用 `FOS_TEAMS_OWNER_POLL` 调整。

### 保存了什么

登录会话保存在数据目录的 `microsoft/` 文件夹里，等同于这个账号的登录凭据，请像对待密码一样对待数据目录。不需要时在页面上点「退出登录」即可作废。轮询进度保存在 `teams-owner/`。通道的日志只写固定的提示和异常类型，不写消息内容、登录码或令牌。

`python manage.py run_teams_owner --check-config` 可以在不发消息的情况下检查登录账号、命令行、登录状态和监听清单。

## 回答的篇幅和引用

Teams 里的回答按聊天消息来写：不写开场白和收尾总结，要步骤或对比时用短列表。篇幅以答准、答全为准，不为简短省掉依据：事实必须来自本轮读到的原文，查不到就明说。需要逐项列出的问题会逐项列全，所以不一定比网页短很多。

模型和网页走同一套流程：每条结论都要对上读过的原文并标出依据编号，回答前先检索、读原文、选定依据。编号只在内部使用。默认发出时带引用：正文里有 `[n]` 编号，末尾列出对应来源。不想要引用时，在站点设置页把 `FOS_TEAMS_SHOW_SOURCES` 设为 `0` 并重新部署：发出前去掉正文里的编号，末尾也不列来源。检索、权限核对和模型这边的约束都不变。

## 个人记忆

EnGenie 读写提问者本人在网页里用的同一份个人记忆：回答时参考其中已有的知识和回答偏好，让它在 Teams 里「记住」的内容存进同一处，可以在网页的个人记忆页查看、修改和删除。Teams 的消息本身不保存，所以存下的条目只有内容，没有对应的原话。

本人账号和共用账号里一对一和群聊一样，谁提问就用谁自己的记忆，让它在群里记住的内容也存进提问者自己的记忆。群里的回答大家都看得到，提问者记忆里的内容可能出现在其中；提示里要求只回答当前问题、不顺带说出别的记忆，但这是对模型的要求，不是保证。

机器人通道的群聊不带任何记忆：让它在群里记住什么时，它会用一句话说明这里不能保存，到私聊或网页里说一次即可。

## 安装应用与绑定

EnGenie 已提供 Teams 需要的三个页面。它们与现有网站共用端口，不需要在 SharePoint 建页。本机运行时可通过 [使用指南](http://127.0.0.1:8000/teams/)、[隐私说明](http://127.0.0.1:8000/teams/privacy/) 和 [使用条款](http://127.0.0.1:8000/teams/terms/) 预览。页面支持中英文，站点的反向代理和单点登录策略仍然有效。

隐私说明和使用条款是内部评审草案。正式分发前，请按实际部署和公司要求审核中英文内容，更新 `templates/teams/privacy.html` 和 `templates/teams/terms.html`，定稿后再移除 `templates/teams/_page.html` 的草案标识。

[微软应用清单](https://learn.microsoft.com/en-us/microsoft-365/extensibility/schema/root-developer?view=m365-app-1.19) 要求提供这三个链接。EnGenie 的打包工具只接受 HTTPS 地址。部署后，用同事能访问的 EnGenie 根地址设置 `ENGENIE_HTTPS_URL`。例如，网站在 `https://intranet.example.org/uc12/` 时需保留 `/uc12`。先用同事使用的网络和身份确认三个页面都可访问。本机预览地址不能用于分发。

```sh
python scripts/build_teams_app.py --app-id "$FOS_TEAMS_APP_ID" \
  --base-url "$ENGENIE_HTTPS_URL" --output EnGenie.zip
```

打包工具会在根地址后分别加上 `/teams/`、`/teams/privacy/` 和 `/teams/terms/`。如果公司已有三个独立链接，可以把 `--base-url "$ENGENIE_HTTPS_URL"` 换成 `--website "$WEBSITE_URL" --privacy "$PRIVACY_URL" --terms "$TERMS_URL"`。命令仅在本机生成 ZIP，默认使用机器人应用 ID 作为 Teams 应用 ID，已有独立应用 ID 可通过 `--manifest-id` 指定。

1. 按公司 Teams 应用策略上传或请管理员批准自定义应用，安装到个人聊天和需要的群聊。安装包仅声明 `personal` 和 `groupChat` 两种范围。
2. 在 EnGenie **个人设置 → Teams 聊天** 生成一次性命令，私聊机器人发送。命令 10 分钟内有效。绑定只匹配当前租户、机器人、用户的 Entra 对象 ID 与登录的 EnGenie 账号。绑定后可在原处解除。误把命令发进群聊时请立即作废或重新生成。
3. 私聊询问自己有权查看的文档或追踪表。先在群聊输入普通消息确认没有触发，再通过提及菜单选择机器人并提问。可发送 `/new` 清除当前聊天内自己的上下文。

## 群聊可见范围

群聊里的所有成员都能看到回答，可能包括来宾。默认群聊只做普通问答。若允许使用指定资料，在机器人进程中把 `FOS_TEAMS_GROUP_KBS` 设为以英文逗号分隔的顶层知识库标识，例如 `public-manual,visitor-guide`，然后重启进程。此设置对所有安装该机器人的群聊生效。只加入可向这些群全体成员公开的内容。

- 只会使用显式开放、部门为「通用」的共享库及其可见子库，仍须提问者有权阅读。个人库和部门专用库即使填入也会被排除。
- 机器人通道：私聊使用绑定人的知识库权限，并读写提问者本人的个人记忆；群聊只做普通问答，不带记忆。
- 本人账号和共用账号：谁提问就按提问者本人的知识库权限，读写提问者本人的记忆，一对一和群聊一样，见上面「个人记忆」。以上入口都不读取网页聊天历史，不会创建自动任务。站点启用答案核对时，缺少可核实来源可能无法回答。
- 上下文按租户、账号、聊天和私聊或群聊范围隔离。每人每个会话保留最近六轮文字，闲置 30 分钟后不再使用，进程重启会丢失。权限变化、账号解绑或引用失效时不沿用旧上下文。Teams 自身的聊天记录仍由公司策略管理。
