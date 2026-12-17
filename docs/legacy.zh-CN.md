# Peek 使用指南

本页介绍 **Peek 1.7 浏览器版和命令行工具**。[Peek 桌面版 2.1](../README.zh-CN.md) 使用独立的工作标注目录。

## 安装

> 此安装脚本会替换已有的 `peek` 命令。如果你在使用 2.x 的 Peek Web 或旧版桌面启动器，请直接下载独立桌面版，避免覆盖启动器。

在你自己的电脑上（macOS、Linux 或 Windows 的 WSL），不需要 sudo：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/main/install.sh | bash
```

**Windows**（在 PowerShell 里运行，不需要管理员权限）：

```powershell
irm https://raw.githubusercontent.com/liuxiaZzz/peek/main/install.ps1 | iex
```

装好后开一个新窗口，在 PowerShell 或 cmd 里用法完全一样。它用 Windows 10/11 自带的 ssh（如果没有：设置 → 系统 → 可选功能 → 添加 *OpenSSH 客户端*），读取 `C:\Users\你的用户名\.ssh\config`。卸载：`irm https://raw.githubusercontent.com/liuxiaZzz/peek/main/uninstall.ps1 | iex`。

## 使用

```bash
peek gpu-server:/data/slides            # 浏览服务器上的文件夹（缩略图网格）
peek gpu-server:/data/slides/a.ome.tif  # 直接打开一张
peek ~/Pictures/big.png                 # 本机的图
```

`gpu-server` 是 ssh 能连的任何名字：`~/.ssh/config` 里的名字，或 `user@host`。

侧栏可筛选当前目录中的普通图片、数字切片或带有匹配 GeoJSON 的图片，也会列出当前标签页最近打开的 8 张图。网格适合看缩略图，列表方便查看长文件名。视图、排序和深浅色偏好会在下次启动时保留。

常用操作

- 按 `/` 搜索文件名，按 `?` 查看快捷键
- 按 `+` 或 `-` 缩放，点击底部百分比切换到 100% 原始大小
- 滚轮缩放，拖动平移
- ← / → 按当前筛选和排序切换图片，Esc 回文件夹
- `0` 适应窗口，`f` 全屏
- `r` / `Shift-R` 顺时针 / 逆时针旋转 90°（`[` / `]` 微调 ±5°，`{` / `}` ±1°，`Shift-0` 复位方向）
- `x` / `y` 左右翻转（⇄）/ 上下翻转（⇅）
- `b` 打开「图像显示」面板，`i` 反色（◑）
- ⌘+点击缩略图在新标签页打开，方便并排对比

在「图像显示」中可以调整亮度、对比度、Gamma 和饱和度。点击「自动」可按当前画面的亮度范围拉伸对比度，双击滑块可单独复位。「旋转与翻转」支持微调角度和水平、垂直翻转。这些操作保留原始图像文件。反色时叠加层颜色保持不变，旋转或翻转后新画的注释依然按原图像素坐标保存。

终端里按 Ctrl-C 结束，关掉终端也会自动清理。

## GeoJSON 叠加层

可以像 QuPath 那样，把注释、细胞检测结果或模型输出叠在图上看。支持的来源：
- QuPath 的 *Export objects as GeoJSON*
- CellViT / HoVer-Net / StarDist 的结果
- 任何以图像像素为坐标的 GeoJSON

```bash
peek gpu-server:/data/slides/a.svs cells.geojson   # 打开图时带上（和图同目录的文件名，或完整路径）
```

还有三种更省事的方式：
- **按名字自动载入：** 图旁边以图片名开头的 `.geojson`（`a.geojson`、`a.svs.geojson`、`a_cells.geojson`）会自动叠上。和图片同名的文件夹里的 `.geojson` 也会，比如 CellViT 的 `a/cell_detection/cells.geojson`。有叠加层的图片在文件夹视图里会标着 **GeoJSON**。
- **拖进网页：** 把本机的 `.geojson` 直接拖到图上。
- 点击**叠加层**或按 `o`，选择服务器或本机上的文件。

面板里可以：
- 开关注释和检测
- 填充，并调填充浓度（*填充浓度* 调到 0 就只画轮廓）
- 调不透明度
- 按分类隐藏或改颜色

分类很多时（比如按分数分档、`Tumor: Positive` 这类派生分类）有几个帮手：
- **筛选框：** 输入文字缩小列表。
- **全选 / 全不选 / 反选：** 只作用于筛出来的分类。
- **自动分组：** 只差一个数字或后缀的分类会归成一组，一个勾选框管整组。
- **Shift+点击：** 连选一段。
- **⌥+点击：** 只看这个分类或这一组，再点一次恢复全部。
- **排序：** 按名称（数字按大小排）或按数量。

点一个对象会用黄色描边，并显示它的分类和测量值。

### 修改注释

点击**标注**或按 `e` 打开左上角的工具栏。

- **↖ 选择**（`m`）：点一个注释选中它。
- **⬠ 多边形**（`p`）：画新注释，逐点点击，点起点、双击或 Enter 结束；拖动仍然是平移。
- **〰 手绘**（`l`）：画新注释，按住拖动画一圈，松开就完成（按住空格拖动可平移）。
- **⊕ 加上 / ⊖ 挖掉：** 画一块区域，并进选中的注释，或者从里面挖掉（挖洞、切掉边角都行）。
- **✂ 分割：** 画一条完整穿过选中注释的线，切成几个独立的注释。
- **🗑**（Delete）：删除选中的注释。
- **分类按钮**（`1`–`9`）：新注释用这个分类；选中注释时点它就改分类。**＋** 加自己的分类。
- **↶ ↷**（⌘Z、⇧⌘Z）撤销、重做，**保存**（⌘S）。

工具选上后一直有效，可以一个接一个地画；Esc 回到选择。面板里的 **注释** 页列出所有注释，带分类和面积，取消勾选就隐藏这一个，点一下就跳过去。**保存** 直接写回 GeoJSON 文件本身；第一次保存时，原文件会留一份 `.geojson.bak` 在旁边。文件里其他对象原样保留。从本机拖进来的文件改完后会下载回你的电脑；没有 GeoJSON 的图会新建一个 `图片名.annotations.geojson`。

要连着给很多张图勾画时，可以把注释单独放一个文件夹，并给出分类：

```bash
peek gpu-server:/data/slides --outlines /data/annotations/round1 --classes "Tumor,Not tumor,Stroma,Necrosis"
```

- `--outlines 文件夹`：每张图的注释存在 `文件夹/<图片名去掉扩展名>.geojson`（QuPath 格式）。打开图时自动载入，新画的注释存进去，第一次保存时自动新建这个文件。文件夹视图里，已经有勾画的图会标出来。切到别的图时自动保存，⌘S 随时保存。
- `--classes A,B,…`：这些分类会变成按钮，数字键 1–9 依次对应。选中的分类用于新注释；选中一个注释时按数字键，就把它改成这个分类。

环境变量 `PEEK_OUTLINES`、`PEEK_CLASSES` 和这两个选项作用一样。

快捷键：
- `o` 面板
- `e` 勾画工具条
- `h` 显示 / 隐藏全部叠加层
- `a` / `d` 注释 / 检测
- `Shift-F` 填充检测
- Esc 取消选中

这些设置（填充、不透明度、亮度等）下次运行 `peek` 时还在。

图形在服务器上画成透明瓦片再传过来，上百万个细胞也不卡。载入大约每 3 万个细胞 1 秒。叠加层需要服务器上有 `numpy`（装了 `tifffile` 的环境都有），装上 `orjson` 大文件载入更快。

## 服务器需要什么

只需要 Python 和几个常见的包：PNG/JPEG 需要 `pillow`；OME-TIFF 需要 `tifffile` `zarr` `imagecodecs`；`.svs` `.ndpi` 等需要 `openslide-python` `openslide-bin`；GeoJSON 叠加层需要 `numpy`。peek 会自动在你的 conda 环境里挑装得最全的那个（CLAM、TRIDENT、CellViT 这类环境一般都有）。缺的话会问你要不要装，或者手动运行 `peek --setup gpu-server`。

受系统管理的 Python 会使用独立的 Peek 虚拟环境。Linux 和 macOS 上的路径为 `~/.local/share/peek/venv`，Windows 上为 `%LOCALAPPDATA%\Peek\venv`。如果 Debian 或 Ubuntu 提示缺少 `venv`，请安装对应版本的 `python3-venv` 后重试。已有虚拟环境会直接使用自己的 pip。

单层 TIFF 的长边超过 20,000 像素时，Peek 会停止读取整图和缩略图。请先将原图转换为多层金字塔 TIFF。

## 原理

peek 通过 ssh 把一个小 Python 程序临时传到服务器上运行（不安装），它只监听服务器本机的 127.0.0.1，再经 ssh 隧道转到你的电脑。多分辨率文件（OME-TIFF、.svs 等）每块瓦片都从最接近的那一层读取，缩小时不会去解码全分辨率图像，所以几 GB 的切片也流畅。

## 许可证

Apache-2.0
