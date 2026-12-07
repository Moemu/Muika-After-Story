# Muika WebUI

在浏览器中查看 MAS 状态、会话、日记、模型用量和插件市场。生产模式由当前 Core 读取数据和执行管理操作。mock 模式使用同一 API 契约，在进程内保存演练数据。

## 启动面板

源码部署需要 Node.js 22.18 或更新版本。先在 `webui` 目录构建面板。

```sh
npm ci
npm run build
```

回到仓库根目录，按部署方式启动。下列托管入口默认使用生产后端。可设置 `MUIKA_WEBUI_BACKEND=mock` 启动演练面板。

| 部署方式 | 入口 |
| --- | --- |
| 单机 | 启动 `core_main.py`。Core supervisor 在 Core 就绪后启动 WebUI。 |
| 多设备 | 启动 `python -m muika.ipc.gateway`。Gateway 启动 WebUI。 |
| Docker Compose | 使用 `deploy/multi-device.compose.yml`。镜像构建阶段打包 WebUI，Gateway 启动时开放面板。 |

多设备部署时，在 Gateway 和每个需要接入面板的 Core 上配置相同的 `MUIKA_WEBUI_PEER_TOKEN`。此凭证用于面板通道。Core 沿用出站连接，浏览器通过 Gateway 访问面板。

打开 [本机面板](http://127.0.0.1:4197/)。首次启动时，从服务控制台或 Gateway 容器日志读取临时密码。登录后按页面提示设置新密码，即可进入面板。新密码至少 8 个字符，须包含字母和数字，可使用特殊字符。

`MUIKA_WEBUI_ENABLED=0` 关闭自动启动。`MUIKA_WEBUI_PORT` 设置面板端口。Docker 下修改端口时，同时更新 Compose 的端口映射。发布构建产物所在目录可通过 `MUIKA_WEBUI_ROOT` 指定。

## 页面与数据

| 页面 | 数据与操作 |
| --- | --- |
| MAS 状态、内心状态 | 查看对话模型、会话占用、持续情绪和意图。 |
| 本机资源 | 查看 CPU、内存和磁盘占用。 |
| 会话与日记 | 查看消息、附件和会话摘要，阅读日记。 |
| 模型用量 | 按时段和模型查看 Token 用量。趋势图显示缓存命中、输入和输出。 |
| 机器人、设备 | 查看机器人连接和设备拓扑。机器人页提供部署指南。 |
| 模型服务 | 添加、编辑和删除模型配置。 |
| 人格模板 | 阅读、编辑、新建或删除用户模板，在浏览器内用自定义数据渲染并切换用途。 |
| 扩展、插件市场 | 在扩展页管理已安装插件。在市场页浏览项目，安装、更新或卸载插件，并查询原节点的操作回执。 |
| 设置、任务与审查、面板日志 | 管理实例配置和待生效值，处理人工审查，查看面板操作记录。 |

## 扩展配置与模板编辑

扩展页从插件现有的 `PluginMetadata.config` 读取配置声明。使用独立环境变量前缀的 `BaseSettings` 插件可以保存标量字段。插件配置在 Core 重启后生效。密钥控件只显示是否已设置，并支持替换和清除。

`SecretStr`、`SecretBytes`、`repr=False` 或 `json_schema_extra={"writeOnly": True}` 的字段只可写入。普通字符串默认显示为文本；需要在面板隐藏时，把字段声明为上述类型。

人格模板的渲染在浏览器内执行，数据由你在「编辑模板数据」弹窗中填写，不会读取 Core 的记忆或运行状态。Core 只负责用户模板的存储和 Jinja2 语法校验；浏览器使用 nunjucks 渲染，过滤器与少数语法和 Jinja2 不完全一致。模板字段和示例数据由 `GET /api/v1/templates/data-schema` 提供。

用户模板写入 `./templates`，只允许简单文件名；不覆盖内置模板，删除仍被使用的模板会失败。

## 登录与访问

WebUI 默认监听本机回环地址。在服务器的启动环境设置 `MUIKA_WEBUI_BIND=0.0.0.0` 后，可通过服务器 IP 的 4197 端口访问。Docker Compose 使用同一变量设置宿主机的端口绑定。使用反向代理时，将 `MUIKA_WEBUI_PUBLIC_ORIGIN` 设为实际的 HTTP 或 HTTPS 来源，并保留请求的 Host。HTTPS 会话使用 Secure Cookie。

密码以加盐哈希保存到固定位置 `data/webui/webui-admin.hash`。Docker 中对应 `/app/data/webui/webui-admin.hash`，由 Gateway 数据卷保存。可在「设置 → WebUI」修改密码。修改后旧会话失效。

会话有效期为一小时，服务重启后需要重新登录。登录限流按客户端 IP 单独计算。登录密码和 Bot 的 `IPC_SECRET` 分开管理。

## 选择后端

在 `webui` 目录运行 `npm ci`，再按用途选择命令。两个 mock 命令共用密码文件和登录流程。

| 命令 | 后端和入口 |
| --- | --- |
| `npm run dev:mock` | 使用 mock 和 Vite 热更新。打开开发面板 `http://127.0.0.1:5173/`。 |
| `npm run start:mock` | 使用 mock 和构建产物。先运行 `npm run build`，再打开面板 `http://127.0.0.1:4197/`。 |
| `npm run dev`、`npm run start` | 选择生产后端。托管部署会自动连接 Core 或 Gateway。手动启动时使用宿主提供的回环端口和内部凭证。 |

端点、请求和响应以 [openapi.json](api/openapi.json) 为准，前端类型由 [schema.d.ts](api/schema.d.ts) 提供。修改 Python 资源声明后，在仓库根目录运行 `python -m muika.dashboard.export_contract`，再在 `webui` 运行 `npm run api:generate`。

`MUIKA_WEBUI_DEV_PORT` 设置 Vite 端口。`MUIKA_MOCK_PORT` 设置开发模式的 mock API 端口，默认为 4198。
