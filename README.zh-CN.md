<p align="center"><img src="peek.png" alt="" width="94"></p>
<h1 align="center">Peek</h1>
<p align="center"><strong>在 Mac 和 Windows 上浏览与标注数字病理切片。</strong><br>
打开本机文件夹，或通过 SSH 按需查看服务器上的局部图像。</p>

<p align="center">
  <a href="https://github.com/liuxiaZzz/peek/releases/download/v2.1.0-preview.3/Peek-macOS-arm64.dmg"><img src="docs/download-mac.svg" alt="下载 macOS Apple silicon" width="176"></a>
  <a href="https://github.com/liuxiaZzz/peek/releases/download/v2.1.0-preview.3/Peek-macOS-x86_64.dmg"><img src="docs/download-intel.svg" alt="下载 macOS Intel" width="176"></a>
  <a href="https://github.com/liuxiaZzz/peek/releases/download/v2.1.0-preview.3/Peek-Windows-x64.exe"><img src="docs/download-windows.svg" alt="下载 Windows x64" width="176"></a>
</p>
<p align="center"><a href="https://github.com/liuxiaZzz/peek/releases/tag/v2.1.0-preview.3">2.1.0 预览版 3 与校验值</a>　·　<a href="README.md">English</a>　·　<a href="https://github.com/liuxiaZzz/peek/tree/v2">桌面版源码</a></p>

![浅色图库和深色阅片界面](docs/desktop.zh-CN.jpg)

## 第一次打开

1. **安装 Peek**　Mac 用户打开磁盘映像，把 Peek 拖到「应用程序」。Windows 用户运行安装包，从桌面或开始菜单启动 Peek。
2. **选择切片目录**　点「打开本机文件夹」，或按 **⌘O** / **Ctrl+O**。进入切片所在目录，点「选择此文件夹」。
3. **打开工作区**　只想看图时选「仅查看」。需要勾画时，选一个单独的标注文件夹，Peek 会自动保存 GeoJSON。下次双击 Peek 就能看到最近打开的工作区。

桌面版使用独立窗口，内置本地图像引擎，离线也能看图。需要 macOS 13 或更新版本，或装有 [WebView2 运行时](https://developer.microsoft.com/microsoft-edge/webview2/) 的 Windows x64。预览版尚无发行商签名和 Apple 公证，系统可能提示风险或阻止启动。

## 常用操作

| 操作 | 快捷方式 |
| --- | --- |
| 跳转目录 | 在图库或阅片窗口按 **⌘L** / **Ctrl+L**，输入本机或当前服务器上的目录，按回车。 |
| 调整侧栏 | 拖动边缘改变宽度，双击还原。工作区、图库和图层面板会分别记住宽度。 |
| 找切片 | 按 **/** 搜索，或从侧栏筛选切片、图片和已标注文件。 |
| 看细节 | 滚轮缩放，拖动平移，按 **0** 适应窗口。 |
| 连续阅片 | 用 **←** 和 **→** 切换图片，按 **Esc** 返回目录。 |
| 勾画区域 | 按 **E** 打开工具栏，按 **P** 画多边形，按 **Enter** 完成。 |
| 对比图层 | 按 **H** 切换参考层，按 **V** 切换自己的标注。 |

支持 SVS、NDPI、MRXS、OME-TIFF 等切片及常见图片格式。连接远程工作区时，服务器按需读取切片，经 SSH 传输当前视野的图块。参考 GeoJSON 保持只读，自己的标注保存在选定的标注目录。

<details>
<summary>查看工作区、图库与阅片界面大图</summary>

![最近打开的工作区](docs/workspaces.zh-CN.png)
![图库](docs/folder.zh-CN.jpg)
![阅片界面](docs/viewer.zh-CN.jpg)

截图使用合成切片和示例标注。
</details>

---

[标注与 SSH 指南](https://github.com/liuxiaZzz/peek/blob/v2/docs/guide.zh-CN.md) · [从源码构建](https://github.com/liuxiaZzz/peek/blob/v2/desktop/README.md) · [旧版命令行 1.7](https://github.com/liuxiaZzz/peek/blob/main/docs/legacy.zh-CN.md) · [Apache 2.0](LICENSE)
