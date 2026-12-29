# 微拾 2.0 · 微信媒体采集工作台

开源、免费、零第三方付费接口的微信媒体采集桌面工具，提供 macOS 与 Windows 双平台独立窗口版本。

## 核心功能

| 模块 | 单篇采集 | 批量采集 | 技术路径（零第三方费用） |
|---|---|---|---|
| **快捷采集** | 视频号视频/图文、公众号正文配图/贴图相册 | 混合多链接粘贴 & 清单导入（TXT/CSV/JSON） | 视频号走本机元宝微信扫码态；公众号免登录直采原图，支持单张勾选 |
| **视频号主页捕获** | 单个捕获下载 | 博主主页滑动实时捕获 + 按作者分组批量下载 | 内置本地代理仅拦截 `channels.weixin.qq.com`，其余流量直通；内置纯 Python ISAAC-64 128KB 视频自动解密 |
| **公众号整号采集** | 任意文章单篇采图 | 贴 1 篇文章链接（或搜公众号名）拉取整号历史文章与贴图相册 | 扫码登录微信公众号后台（任意免费个人订阅号即可），调用官方 `appmsgpublish` 分页拉取 |
| **任务中心 & 素材库** | — | 后台并发队列、实时进度、失败重试 | 本地素材画廊、内置视频播放与图片预览、一键在访达/资源管理器中定位 |

## 本地运行

```bash
python3 sph.py serve
```

浏览器打开 `http://127.0.0.1:8765`，或直接双击打包好的桌面软件：

- **macOS**：解压 `dist/Weishi-macOS.zip`，双击 `微拾.app`
- **Windows**：解压 `dist/Weishi-Windows.zip`，双击 `微拾.exe`（需已安装 WebView2 运行库与 Python 3）

## 自己打包

macOS：
```bash
bash scripts/build_mac_app.sh
```

Windows：
```powershell
pwsh -File scripts/build_windows.ps1
```

## 隐私与安全说明

- 所有登录态（`~/.config/sph-dl/yuanbao.cookie` 与 `mp.cookie.json`，权限 `600`）和本地 CA 证书均只保存在你的电脑本地。
- 视频号主页捕获代理仅针对 `channels.weixin.qq.com` 进行解析，其他所有 HTTPS 网站均采用纯 TCP 隧道直通转发；停止捕获或退出软件时自动恢复系统代理设置。
- 请仅采集有权保存的内容用于个人学习与离线备份。
