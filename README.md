# vivo-y93-desk

把旧 Android 手机（vivo Y93）当作常亮桌面副屏：主机采集状态生成 `status.js`，经 ADB 推送到手机本地目录，Via 浏览器打开页面轮询展示。

## 组件

- `server.py`：采集主机指标并每 5s 生成 `status.js` 推送到手机；本地 `http://127.0.0.1:8090` 调试端点
- `index.html`：副屏页面（深色仪表盘，横竖屏自适应）
- `connect.sh`：无线 ADB 维护、推页面、屏幕常亮/横屏/沉浸、拉起 Via
- `sleep.conf`：睡觉时段熄屏窗口；`holidays.txt`：中国法定节假日表

## 运行

- 依赖：Python 3 标准库、adb（默认 `~/.local/bin/adb`）、手机开发者选项 USB 调试并首次授权
- 可选环境变量：`DASH_PORT`（默认 8090）、`PHONE_IP`、`PHONE_ADB_PORT`、`Y93_ROTATION`
- 常驻：user systemd unit `vivo-y93-dashboard.service`、`vivo-y93-connect.service` + `vivo-y93-connect.timer`（60s）
- 桌面预览：`http://127.0.0.1:8090/`

运行时文件 `phone.ip`、`phone.device`、`status.js` 不入库（见 `.gitignore`）。
