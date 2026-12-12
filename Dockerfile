# FOS-RAG — 用例 12（Engineering RAG Knowledge Base）
# 平台规则：无 GPU（规则 10）→ 不装 torch/本地模型，全走共享 AIGAME_* API。
FROM python:3.13-slim

# 工作站在上海：apt 走阿里镜像。trixie 没有 /etc/apt/sources.list，
# 源在 deb822 文件里（平台规则 7）。
RUN sed -i 's|deb.debian.org|mirrors.aliyun.com|g' /etc/apt/sources.list.d/debian.sources

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    XDG_CACHE_HOME=/tmp/cache \
    MPLCONFIGDIR=/tmp/mpl

WORKDIR /app

# 先装依赖（单独一层，代码改动不重装）。
# 阿里云镜像对单个连接限速（2026-11-25 实测工作站 ~23 kB/s），pip 串行下载装不完
# 平台 45 分钟的构建时限：构建时现量各镜像的速度，从最快的开始装，装不上换下一个。
COPY requirements-docker.txt /app/requirements-docker.txt
COPY scripts/pip_mirror.py /tmp/pip_mirror.py
RUN ok=0; for index in $(python /tmp/pip_mirror.py /tmp/pip-mirror-probe.json); do \
    echo "pip index: $index"; \
    pip install --no-cache-dir --index-url "$index" -r /app/requirements-docker.txt && ok=1 && break; \
done; [ "$ok" = 1 ]

# 浏览器型数据源（如 SHDR 官网的运营时间）要一个真实浏览器；Playwright 的 pip 包里不带浏览器，
# 用 Debian 自带的 Chromium（包本身 90 MB，连依赖和中文字体约下载 200 MB、占 400 多 MB）。
# apt 镜像同样现量速度、从最快的装（scripts/apt_mirror.py），装不上换下一个。
# 放在 pip 之后：这一层单独缓存，不改代码和依赖时 pip 那层照旧复用。
COPY scripts/apt_mirror.py scripts/browser_smoke.py /tmp/
RUN codename=$(. /etc/os-release && echo "$VERSION_CODENAME"); \
    ok=0; for host in $(python /tmp/apt_mirror.py /tmp/apt-mirror-probe.json "$codename"); do \
        echo "apt mirror: $host"; \
        sed -i "s|mirrors.aliyun.com|$host|g" /etc/apt/sources.list.d/debian.sources && \
        apt-get update && \
        DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends chromium fonts-wqy-zenhei && ok=1 && break; \
    done; [ "$ok" = 1 ] && rm -rf /var/lib/apt/lists/*
# 容器以 root 运行，Chromium 不肯带沙箱启动（kb/browser_runtime.py 的 launch_options）。
ENV FOS_BROWSER_EXECUTABLE=/usr/bin/chromium \
    FOS_BROWSER_NO_SANDBOX=1
# 中文字体给截图用：设计连接器时截图要给模型和人看，没有字体中文渲染成空白。
# 装完点一次浏览器（scripts/browser_smoke.py）：起不来就让构建失败，别等数据源定时采集时才发现。
RUN python /tmp/browser_smoke.py /usr/bin/chromium /usr/share/fonts/truetype/wqy/wqy-zenhei.ttc

# Teams 机器人（python manage.py run_teams_bot）用的可选依赖，单独一层，放在依赖和浏览器之后：
# 这一层变了，上面两层照旧复用缓存。主依赖层已经装好的版本全部钉住（-c pip freeze），这一层只会新增包；
# 装不上也不挡网页部署，机器人进程启动时会写明缺这组依赖。
COPY requirements-teams.txt /app/requirements-teams.txt
RUN pip freeze --all > /tmp/pinned.txt; \
    ok=0; for index in $(python /tmp/pip_mirror.py /tmp/pip-teams-mirror-probe.json); do \
    echo "pip index: $index"; \
    pip install --no-cache-dir --index-url "$index" -c /tmp/pinned.txt -r /app/requirements-teams.txt && ok=1 && break; \
done; [ "$ok" = 1 ] || echo "WARNING: the Teams SDK (requirements-teams.txt) was not installed; the Teams bot cannot start"

# Teams「本人账号」通道（python manage.py run_teams_owner，平台 skills/teams 的接法）用 AIX 的 teams 命令行收发消息：
# 从公司 Artifactory 取固定版本，按 checksums.txt 核对 sha256 后装到 /usr/local/bin。单独一层，放在依赖和浏览器之后。
# 装不上也不挡网页部署：通道进程启动时会写明缺它，站点的 Teams 页面上也看得到。
COPY scripts/install_teams_cli.py /tmp/install_teams_cli.py
RUN python /tmp/install_teams_cli.py \
    || echo "WARNING: the teams CLI was not installed; the owner-identity Teams channel cannot start"

# 代码
COPY . /app
RUN python manage.py collectstatic --noinput
# 平台规则 11：COPY 保留源权限，限制性 umask 下文件会 root-only，
# 非 root 容器读不了自己的代码
RUN chmod -R a+rX /app

# SQLite/媒体/向量库全部落在 /data（FOS_DATA_DIR，由 compose 注入）；
# 容器内绑定 0.0.0.0:8080（平台规则 4）。
# 启动顺序和后台的定时调度器见 scripts/docker_start.sh（用 sh 调用，不依赖可执行位）。
EXPOSE 8080
CMD ["sh", "/app/scripts/docker_start.sh"]
