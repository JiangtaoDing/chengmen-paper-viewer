# Chengmen Paper Viewer — 多人实时 & 异步协同服务端 (v0.6.0)

零外部 npm 依赖的自托管多人论文协同服务，内置：
- **实时同屏协同编辑（OT + Presence）**：基于经典 Jupiter/TextOp 字符级操作变换（TP1 严格收敛），支持多人同时修改同一 `.tex` 文件、实时显示协作者在线状态与光标行号，并实时广播批注新增与 PDF 重编译刷新。
- **TeXPage 风格异步个人草稿 + 三路合并**：每位作者可在隔离的个人草稿区自由改写、独立编译个人预览 PDF（绝不污染公共 PDF），最后通过纯 JS 三路合并引擎一键合入公共稿（重叠行自动标出 `<<<<<<< / ======= / >>>>>>>` 冲突块）。
- **四级房间权限（RBAC）**：每个论文房间自动生成独立的 `owner` / `editor` / `commenter` / `viewer` 加密邀请链接，所有路径参数严格限制在对应论文目录内。
- **编译安全沙箱**：强制开启 `-no-shell-escape`、`openin_any=p`、`openout_any=p`、超时强杀，并支持 `--sandbox docker` 容器级无网资源限额编译。

---

## 方式一：局域网 / Tailscale 一行命令直接开房（零 `npm install`）

确保本机已安装 Node.js 18+、Python 3（含 `pymupdf`）和 LaTeX 发行版（TeX Live / MiKTeX）：

```bash
node collab_server/server.mjs \
  --pdf "/path/to/your/paper/main.pdf" \
  --host 0.0.0.0 \
  --port 8790
```

启动后控制台会打印 4 条带角色权限的邀请链接：
- `Owner`：完整权限（Git 同步、历史回滚、段落锁、房间邀请）
- `Editor`：实时协同编辑、异步个人草稿、编译 PDF、文件管理、审稿批注
- `Commenter`：只读源码/PDF + 审稿批注 + 生成审阅 Diff PDF
- `Viewer`：纯只读阅读 PDF、中文对照与版本 Diff

把对应链接发给合作者（局域网 IP 或 Tailscale IP），对方用浏览器直接打开即可加入同屏协同；也可以在本机 Antigravity 侧栏的 **`🌐 协同`** 面板中填入房间地址接入。

---

## 方式二：实验室 Linux 服务器 / 公网 VPS 一键 Docker 部署

```bash
# 在插件根目录构建并启动
export PAPERS_DIR="/srv/papers"
export CHENGMEN_ADMIN_TOKEN="$(openssl rand -hex 24)"
docker compose -f collab_server/docker-compose.yml up -d --build
```

查看日志获取自动为 `/papers` 下各论文创建的房间邀请链接：

```bash
docker compose -f collab_server/docker-compose.yml logs -f
```

如需绑定域名和 HTTPS/WSS，参考 `collab_server/Caddyfile.example` 使用 Caddy 自动签发证书并反代至 `127.0.0.1:8790`。

---

## 管理 API（新增多论文房间）

```bash
curl -X POST http://127.0.0.1:8790/api/rooms \
  -H "Content-Type: application/json" \
  -H "X-Admin-Token: $CHENGMEN_ADMIN_TOKEN" \
  -d '{"pdfPath": "/papers/icml2027/main.pdf", "roomId": "icml2027", "title": "ICML 2027 Draft"}'
```
