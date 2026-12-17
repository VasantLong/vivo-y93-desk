# vivo-y93-desk

把旧 Android 手机（vivo Y93）当作常亮桌面副屏：主机采集状态生成 `status.js`，经 ADB 推送到手机本地目录，Via 浏览器打开页面轮询展示。

<p>
  <img src="preview-portrait.png" width="270" alt="竖屏预览（720×1520）">
  <img src="preview-landscape.png" width="540" alt="横屏预览（1520×720）">
</p>

## 组件

- `server.py`：采集主机指标并每 5s 生成 `status.js` 推送到手机；本地 `http://127.0.0.1:8090` 调试与事件端点（`POST /api/event`、`POST /api/clear`、`GET /api/scene`）；事件场景状态机与配置热重载；事件触发立即写盘推送
- `index.html`：副屏页面（深色仪表盘 + 全屏通知场景，横竖屏自适应；`?scene=info|warn|critical` 预览）
- `connect.sh`：无线 ADB 维护、推页面、屏幕常亮/横屏/沉浸、拉起 Via；`--wake`/`--sleep` 单次亮灭屏；睡觉时段有 active critical 场景不熄屏
- `y93-notify`：CLI 通知入口（`--level`、`--ttl`、`--clear`），软链到 `~/.local/bin/y93-notify`
- `config.json`：服务探针、告警阈值、事件 TTL、发布与轮询间隔（按 mtime 热重载）
- `tests/`：标准库 `unittest` 契约测试
- `sleep.conf`：睡觉时段熄屏窗口；`holidays.txt`：中国法定节假日表

## 运行

- 依赖：Python 3 标准库、adb（默认 `~/.local/bin/adb`）、手机开发者选项 USB 调试并首次授权
- 可选环境变量：`DASH_PORT`（默认 8090）、`PHONE_IP`、`PHONE_ADB_PORT`、`Y93_ROTATION`
- 常驻：user systemd unit `vivo-y93-dashboard.service`、`vivo-y93-connect.service` + `vivo-y93-connect.timer`（60s）
- 桌面预览：`http://127.0.0.1:8090/`，`http://127.0.0.1:8090/?scene=critical` 看告警场景
- 手工通知：`y93-notify --level warn --ttl 15 "标题" "正文"`；`y93-notify --clear`
- 测试：`python3 -m unittest`
- CI：`.github/workflows/test.yml` 在 push/PR 跑 `python3 -m unittest -v` + `bash -n connect.sh y93-notify` + `python3 -m py_compile server.py`

运行时文件 `phone.ip`、`phone.device`、`status.js` 不入库（见 `.gitignore`）。
