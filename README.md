# 微拾 · 微信媒体采集工具

桌面窗口和本机页面均支持视频号作品、公众号正文配图及贴图相册。命令行保留原视频号功能。

- 粘贴一条或多条作品链接，点「预览」去重，勾选后点「开始采集」。按顺序保存，单条失败继续下一条。关闭窗口会中断未完成的队列。
- 「导入链接清单」支持含完整分享 URL 的 TXT、CSV、JSON 文件（最多 850 KB）。可使用已有公众号导出工具生成的文章链接清单。
- 「采集作者作品」只需粘贴一条作品分享链接。此模式使用第三方 [JustOneAPI](https://docs.justoneapi.com/zh/api/wechat-channels/)，需要自己的服务密钥，接口可能按次收费。指定作品采集无需此服务。密钥只在窗口内使用，不写入项目或登录配置。
- 提交后向该服务发送作品链接，调用作者识别和首屏列表两个接口。视频号按作者 ID 查询作品，绑定的公众号可加载「文章」「贴图」。公众号从文章查询发布账号和已绑定的视频号。仅接受接口返回的绑定，不按昵称合并。可点击分类按钮逐页加载，按需勾选。分页或补取视频分享链接可能再次计费。请勿提交私密链接或含访问凭据的链接。
- 如遇服务未开通、接口无数据或内容受限，将无法获取相应列表。作者模式需要有效服务账号完成实测。元宝扫码不能替代作者服务授权。
- 公众号图片不需要元宝登录。每篇最多读取 500 个图片候选，支持微信图片 CDN 的 JPEG、PNG、GIF 和 WebP，按文章分目录保存。只采集有权保存的内容。

公开预览页现在通常只有作者和封面，不给视频文件。工具会用你自己的腾讯元宝登录态，向元宝的解析接口换一个临时凭据，再向视频号预览接口要可播放的 MP4，然后下载。登录态只放在你这台电脑上。

## 准备登录态

在网页上用微信扫码：

```bash
python3 sph.py serve
```

打开 http://127.0.0.1:8765 。点「微信扫码登录」显示腾讯元宝的微信登录二维码，用手机微信扫这个页面上的码，并在手机上确认。登录态自动写入 `~/.config/sph-dl/yuanbao.cookie`，权限是 `600`。页面不显示 Cookie。大约三分钟内没确认就过期，点「刷新二维码」。需要已安装 Google Chrome，也可以用环境变量 `CHROME_BIN` 指定浏览器。页面只监听本机。

手动粘贴仍然可用。浏览器登录 yuanbao.tencent.com 后，从 Cookie 复制 `hy_user` 和 `hy_token`，合成一行 `hy_user=…; hy_token=…`，然后：

```bash
python3 sph.py login --paste
python3 sph.py login --file 已有的cookie文件
```

也可以写成环境变量 `SPH_YUANBAO_COOKIE`。不要把这个文件发给别人，也不要提交到 git。过期后回到网页，点「刷新二维码」。

## 直接打开

源码和安装包在 https://github.com/billowssun/sph-downloader 。安装包在 [Releases](https://github.com/billowssun/sph-downloader/releases)。

两个安装包都是软件自己的窗口，不会跳进浏览器。

- macOS：解压 `Weishi-macOS.zip`，双击 `微拾.app`。关掉窗口或按 Command-Q 即退出。视频在 `~/Movies/视频号下载`。
- Windows：解压 `Weishi-Windows.zip`，双击 `微拾.exe`。关掉窗口即退出。视频在「视频」文件夹里的「视频号下载」。需要已安装 [WebView2 运行库](https://developer.microsoft.com/microsoft-edge/webview2/)（Windows 11 的 Edge 一般已经带了）。

两边都需要本机的 Python 3 和 Google Chrome。登录态和下载的视频只留在你的电脑上，不会进这个仓库。

自己打包：

```bash
bash scripts/build_mac_app.sh
```

```powershell
pwsh -File scripts/build_windows.ps1
```

## 下载

```bash
python3 sph.py 'https://weixin.qq.com/sph/这里换成真实短码'
python3 sph.py download -f links.txt -o downloads
python3 sph.py meta '一段包含链接的分享文字'
python3 sph.py serve
```

`serve` 打开 http://127.0.0.1:8765 ，只监听本机。网页里可以扫码登录、粘贴链接、下载。文件默认在当前目录的 `downloads/`。

也支持预览页长链 `channels.weixin.qq.com/finder-preview/pages/sph?id=...`，以及分享文字里夹着的短链。图文会保存图片。有 H.265 时可用 `--quality h265`。

## 限制

- 私密、已删除、直播链接不能下。
- 播放地址有时效，解析后会马上下载，不要把地址存起来以后再用。
- 单个文件默认不超过 2048 MB，可用 `--max-mb` 调整。
- 如果保存出来的文件头不是 MP4，多半是地址过期了，重新解析一次。
