# 监测前端

本目录包含独立的 React 和 TypeScript 监测界面。[src](src/README.md) 处理只读事件，构建结果交给本地监测服务提供。

在本目录使用 Node.js 24 和 npm，执行 `npm ci` 安装锁定依赖，`npm run check` 检查严格类型，`npm test` 运行 Node 原生测试，`npm run build` 再次检查类型并用 Vite 生成 `dist/`。构建目录和依赖目录不提交。启动方式见[监测台说明](../README.md)。

复用 React Flow 的画布、连线、缩放和视口适配，节点只用于查看。窄屏和工具较多的请求默认使用时间线。浏览器用原生 EventSource 连接[同源事件接口](../backend/README.md)，本地存储只保留明暗主题偏好。
