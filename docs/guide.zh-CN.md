# Peek 使用指南

以下命令安装 **Peek Web 和命令行工具**。如果要安装桌面应用，请使用[桌面版下载入口](../README.zh-CN.md)。

## 安装

在你自己的电脑上（macOS、Linux 或 Windows 的 WSL），不需要 sudo：

```bash
curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/v2/install.sh | bash
```

**Windows**（在 PowerShell 里运行，不需要管理员权限）：

```powershell
irm https://raw.githubusercontent.com/liuxiaZzz/peek/v2/install.ps1 | iex
```

装好后开一个新窗口，在 PowerShell 或 cmd 里用法完全一样。它用 Windows 10/11 自带的 ssh（如果没有：设置 → 系统 → 可选功能 → 添加 *OpenSSH 客户端*），读取 `C:\Users\你的用户名\.ssh\config`。卸载：`irm https://raw.githubusercontent.com/liuxiaZzz/peek/v2/uninstall.ps1 | iex`。

## 使用

在「连接服务器」中可以直接输入 `user@host`，再单独填写 SSH 端口。即使取消保存到 SSH 配置，最近工作区和固定的工作区也会保留端口。旧版丢失的端口需要重新输入一次。如果名称冲突，请另取一个别名。只接受密钥的服务器需要先在 SSH 配置中指定私钥，或将密钥加载到 SSH 代理。

```bash
peek                                                   # 打开已固定的默认目录，或从列表选服务器并逐级点选目录
peek --pin                                             # 交互选择（或传入）切片+标注目录，并固定为默认工作区
peek -l                                                # 直接重开最近一次的切片目录与标注配置
peek gpu-server                                        # 直接在 gpu-server 上逐级浏览选择目录
peek 'user@host#2222:/data/slides'                    # 指定远程端口
peek gpu-server:/data/slides -a /data/annotations      # 浏览服务器切片并将标注自动保存到外部目录
peek ~/Pictures/big.png                                # 本机文件夹或图片
```

- **终端命令同样保留：** 输入 `peek` 打开 Peek Web，`peek --cli` 使用终端菜单，`peek --pin` / `peek --unpin` 固定或解除默认工作区。

浏览器里的操作：
- 滚轮缩放，拖动平移
- ← / → 上一张 / 下一张，Esc 回文件夹
- `0` 适应窗口，`f` 全屏
- `r` / `Shift-R` 顺时针 / 逆时针旋转 90°（`[` / `]` 微调 ±5°，`{` / `}` ±1°，`Shift-0` 复位方向）
- `x` / `y` 左右翻转（⇄）/ 上下翻转（⇅）
- `b` 打开显示与旋转面板（◐），`i` 反色（◑）
- ⌘+点击缩略图在新标签页打开，方便并排对比

**显示、旋转与翻转**（和 QuPath 的视图控制一样）：◐ 按钮（`b`）里可以调亮度、对比度、Gamma、饱和度、**反色**（`i`）以及**自动**拉伸当前画面；下方可以 90° 旋转、`-180°…180°` 任意角度旋转、左右翻转（`x`）和上下翻转（`y`）。只改显示，不改原文件：反色时叠加层颜色保持不变；旋转或翻转后，GeoJSON 叠加层始终对齐组织，在此状态下新画或修改的注释也照常按原图真实像素坐标保存。

终端里按 Ctrl-C 结束，关掉终端也会自动清理。

## 参考层（`◇`）与工作标注层（`✎`）

`peek` v2 将**只读参考叠加层（`◇`）**与**单一工作标注层（`✎`）**彻底分离：查看模型推理/细胞检测结果时绝不会误改原文件，同时彻底告别 `.annotations.geojson` 与 `.geojson.bak` 散落各处的文件混乱。

### 1. 只读参考层（`◇ 参考层`，快捷键 `o` / `h`）

用于叠加展示外部参考数据（QuPath 导出的 GeoJSON、CellViT / HoVer-Net / StarDist 细胞检测结果等）：
- **同名自动载入：** 切片同目录下以切片名开头的 `.geojson`（如 `a_cells.geojson`）或同名子目录（如 CellViT 的 `a/cell_detection/cells.geojson`）会自动载入，文件夹视图显示 **◇ GeoJSON**。
- **拖拽或面板选择：** 直接把 `.geojson` 拖到网页上，或在 **◇ 参考层** 面板（`o`）中选择服务器/本机文件。
- **分类筛选与只读查看：** 支持筛选分类、自动分组、`⌥+点击` 独显、调节透明度与填充浓度。点击任意对象即可黄色高亮并查看分类与测量属性表；参考层**严格只读**（按 `1–9` 或删除键绝不会改动参考文件）。

### 2. 单一工作标注层（`✎ 标注`，快捷键 `e` / `v`）

启动时通过 `-a` / `--annotations` 指定独立的标注目录（如果启动时没加 `-a`，也可以直接在网页右侧 **✎ 标注** 面板里一键选择或新建标注目录）：

```bash
peek gpu-server:/data/slides -a /data/annotations/round1 --classes "Tumor,Not tumor,Stroma,Necrosis"
```

- **干净纯粹的目录结构：** 每张切片的标注统一保存在 `标注目录/<切片名>.geojson`（标准 QuPath `FeatureCollection` 格式，原始像素坐标），绝不向切片图像目录写入任何文件。文件夹视图中已勾画的切片会醒目标出 **✎ 已标注**；若某张切片上的标注被全部删除或撤销至空，空 `.geojson` 文件会自动清理，不留空壳文件。
- **隐藏 `.peek/` 元数据与备份：** 分类名称与配色方案（`标注目录/.peek/project.json`）以及修改前自动留存的原始备份（`标注目录/.peek/backups/<切片名>.geojson.bak`）全部收纳在隐藏的 `.peek/` 子目录中。首次设置好分类后，后续打开该标注目录会自动读取 `project.json`，无需每次手输 `--classes`。
- **无感自动保存 + 跨保存撤销/重做：** 画完一笔、布尔修改、删除或按 `1–9` 改分类都会在后台**自动保存**（切换切片、关闭标签页或按 `⌘S` 时立即落盘），无需纠结保存目标或手动点保存；同时 **`⌘Z` 撤销与 `⇧⌘Z` 重做在自动保存之后依然全程有效**。

按 `e`（或点击 ✎）打开左上角标注工具条：
- **↖ 选择**（`m`）：点击选中工作标注（或点击只读参考对象查看属性）。
- **⬠ 多边形**（`p`）：逐点点击，点起点、双击或 Enter 结束；拖动仍是平移。
- **〰 手绘**（`l`）：按住拖动画出轮廓，松开即完成并自动保存（空格+拖动平移）。
- **⊕ 加上 / ⊖ 挖掉 / ✂ 分割 / 🗑 删除**：对选中的工作标注做布尔合并、挖洞/裁边、划线分割或删除。
- **分类按钮（`1`–`9`）与 `＋`**：未选中标注时切换画笔分类；**选中工作标注时按 `1`–`9` 直接修改其分类并自动保存**。点 `＋` 新增的分类或修改的分类颜色会自动同步到 `.peek/project.json`。

环境变量 `PEEK_ANNOTATIONS`（兼容 `PEEK_OUTLINES`）和 `PEEK_CLASSES` 可用于设置默认目录与分类。

常用快捷键：
- `o` 打开右侧面板（`◇ 参考层` / `✎ 标注`）
- `e` 打开/关闭左上角标注工具条
- `h` / `v` 显示或隐藏参考层（`◇`）/ 工作标注层（`✎`）
- `1`–`9` 切换分类 / 修改选中标注的分类
- `⌘Z` / `⇧⌘Z` 撤销 / 重做
- `Esc` 取消选中 / 返回文件夹

这些设置（填充、不透明度、亮度等）下次运行 `peek` 时还在。

图形在服务器上画成透明瓦片再传过来，上百万个细胞也不卡。载入大约每 3 万个细胞 1 秒。叠加层需要服务器上有 `numpy`（装了 `tifffile` 的环境都有），装上 `orjson` 大文件载入更快。

## 内网 HTTPS 免登录沙箱共享（派发学生 / 协作者标注）

如果你想让没有服务器 Linux 账号的学生或合作者直接用浏览器看图或勾画，同时**不安装 Nginx、不需要 `root` 权限、也不允许对方接触服务器其他任何目录**：

- **在桌面端 / Peek Web 界面一键开启：** 选好「切片文件夹」和「标注文件夹」（或选择「仅查看」）后，点击 **生成 HTTPS 共享链接…**（或在「最近打开」列表右侧点击 🔗 图标）。服务会在服务器后台常驻运行（关闭你自己的客户端或断开 SSH 后依然在线，平时零 CPU 占用），随时可在界面中一键复制链接、更换端口、重置密钥或停止共享。
- **命令行同样支持：**
  ```bash
  peek --share gpu-server:/data/slides -a /data/annotations --classes "Tumor,Stroma"
  peek --shares gpu-server               # 查看正在运行的后台 HTTPS 共享链接
  peek --unshare all gpu-server          # 停止共享并立即失效链接
  ```
- **严格沙箱与免登录密钥保护：** 生成的链接形如 `https://<服务器内网IP>:8843/s/<随机密钥>`。学生点开链接即进入阅片器（无需输入账号密码），但无密钥的端口扫描请求直接返回 `403`；原图目录严格只读，标注保存路径在服务端与界面双重锁死，且不会暴露服务器的真实绝对路径。

## 服务器需要什么

只需要 Python 和几个常见的包：PNG/JPEG 需要 `pillow`；OME-TIFF 需要 `tifffile` `zarr` `imagecodecs`；`.svs` `.ndpi` 等需要 `openslide-python` `openslide-bin`；GeoJSON 叠加层需要 `numpy`。peek 会自动在你的 conda 环境里挑装得最全的那个（CLAM、TRIDENT、CellViT 这类环境一般都有）。缺的话会问你要不要装，或者手动运行 `peek --setup gpu-server`。

受系统管理的 Python 会使用独立的 Peek 虚拟环境。Linux 和 macOS 上的路径为 `~/.local/share/peek/venv`，Windows 上为 `%LOCALAPPDATA%\Peek\venv`。如果 Debian 或 Ubuntu 提示缺少 `venv`，请安装对应版本的 `python3-venv` 后重试。已有虚拟环境会直接使用自己的 pip。

单层 TIFF 的长边超过 20,000 像素时，Peek 会停止读取整图和缩略图。请先将原图转换为多层金字塔 TIFF。

## 原理

peek 通过 ssh 把一个小 Python 程序临时传到服务器上运行（不安装），它只监听服务器本机的 127.0.0.1，再经 ssh 隧道转到你的电脑。多分辨率文件（OME-TIFF、.svs 等）每块瓦片都从最接近的那一层读取，缩小时不会去解码全分辨率图像，所以几 GB 的切片也流畅。

## 许可证

Apache-2.0
