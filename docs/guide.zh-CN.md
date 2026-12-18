# Peek 2.2.1 使用指南

[English](guide.md) · [桌面版下载](../README.zh-CN.md) · [HTTPS 共享](#https-共享) · [Peek Web 和命令行工具](#peek-web-和命令行工具)

## 打开工作区

[下载 Peek 桌面版](../README.zh-CN.md)。macOS 用户将 **Peek** 拖入「应用程序」，Windows 用户运行安装程序后从「开始」菜单打开 **Peek**。桌面版内置本机阅片和 HTTPS 共享功能，无需另装 Peek Web 或命令行工具。

1. 选择 **打开本机文件夹** 或 **连接服务器**。使用 SSH 时可输入 `user@host`，端口填在单独的输入框里。
2. 浏览文件夹，或粘贴所选机器上的切片目录路径，点击 **选择此文件夹**。
3. 选择 **仅查看**，或指定独立的标注目录用于自动保存，然后点击 **打开工作区**。

即使不写入 SSH 配置，最近工作区和默认工作区也会记住自定义端口。如果旧记录缺少端口，请重新填写并连接一次。别名冲突时请换一个名称。仅支持密钥登录的服务器需要先在 SSH 配置中指定私钥，或将密钥添加到 SSH 代理。

## 新建窗口与并排对比

在首页、选目录、浏览图库或阅片时，都可以点右上角的 **＋ 新建窗口**，在新窗口中独立选择工作区。Mac 上按 **⌘N**，或右键点 Dock 中的 Peek，选择 **新建窗口**。Windows 上按 **Ctrl+N**。

- **对比两张切片**　打开第一张，点 **对比**，在旁边的新窗口中选择另一张。
- **对比同一张切片的两个区域**　按住 **Shift** 点 **对比**，两边可以独立缩放和平移。
- **从图库直接打开**　按住 **⌘**（Mac）或 **Ctrl**（Windows）点缩略图，切片会在图库旁打开。

按 **⌘W** 或 **Ctrl+W** 可关闭当前窗口，其他窗口会保持打开。在 Mac 上，选择 **窗口 → 并排显示** 可以让两个已有窗口并排排列。

## 浏览切片

| 操作 | 方法 |
|---|---|
| 查找切片或跳转目录 | 按 `/` 搜索，在桌面版按 `⌘L` 或 `Ctrl+L` 输入路径 |
| 调整侧栏宽度 | 拖动分隔线，双击恢复默认宽度 |
| 缩放和平移 | 滚动和拖动 |
| 上一张 / 下一张 | `←` / `→` |
| 取消勾画、取消选择或返回文件夹 | `Esc` |
| 适应窗口 / 全屏 | `0` / `f` |
| 旋转 | `r` / `Shift+R` 旋转 ±90°，`[` / `]` 微调 ±5°，`{` / `}` 微调 ±1° |
| 左右 / 上下翻转 | `x` / `y`，按 `Shift+0` 复位方向 |
| 显示设置 / 反色 | `b` / `i` |
| 在浏览器中对比切片 | 按住 ⌘ 或 Ctrl 点击缩略图，在新标签页中打开 |

小地图标出当前位置。有物理尺寸信息的切片还会显示每像素对应的微米数和比例尺。显示设置可调节亮度、对比度、伽马、饱和度和旋转角度，**自动** 会根据当前画面拉伸显示范围。反色时参考层颜色保持不变。旋转和翻转只影响显示，标注仍按原图最高分辨率的像素坐标保存。

## 参考层与标注

按 `o` 打开侧栏。**参考层** 用于查看只读参考对象，**标注** 显示可编辑的区域和保存状态。按 `h` 切换全部参考层的显隐，按 `v` 切换工作标注的显隐。

### 定位区域

在 **参考层** 中点击分类名称或右侧靶心，切片会居中并高亮目标。再点一次查看同类下一个目标，按住 Shift 点击查看上一个。在 **标注** 中直接点击某个区域即可定位。左侧复选框单独控制显隐，定位隐藏对象时也会保留勾选状态。

展开 **区域排行** 可按得分、面积或名称排列可见的参考对象。列表最多显示 500 个区域。检测对象过多时，请直接点击切片上的目标查看。

两栏会在底部显示选中对象的 **面积** 和 **得分**。例如，`#4 Tumor | 91.4k um2 | score 0.997` 会分开显示为 **#4 Tumor**、**91,400 µm²** 和 **0.997**。展开 **详情** 可查看原始标签、文件名和其他测量值。

- Peek 优先读取 GeoJSON 测量记录，其次读取对象属性、标签中明确标注的数值。缺少得分时留空，零分显示为 `0.000`。
- 多边形缺少实测面积时，Peek 根据轮廓和切片标定计算面积。没有标定信息时显示 px²。
- 如需编辑参考区域，选择 **复制到标注**，按提示指定保存目录。修改只作用于副本。只读 HTTPS 链接会隐藏这个操作。

### 载入参考层

参考文件应使用图像像素坐标。支持 QuPath 导出的 GeoJSON，以及 CellViT、HoVer-Net、StarDist 等工具生成的相应文件。

- 对于 `a.svs`，将 `a.geojson`、`a.svs.geojson` 或 `a_cells.geojson` 放在切片旁即可自动载入。Peek 也会查找同名子目录中的文件，如 `a/cell_detection/cells.geojson`。
- 可将 GeoJSON 拖到图像上，或在 **参考层** 的 **来源** 中选择本机或服务器上的文件。
- 在 **样式** 中调整不透明度、填充和显隐。按 `a`、`d`、`Shift+F` 分别切换区域、检测对象和检测填充。可以筛选分类、点击色块换色，或按住 Option / Alt 点击复选框，单独显示某一分类或分组。

### 绘制与保存

在工作区或 **标注** 面板中选择标注目录。按 `e` 打开标注工具栏。

| 工具 | 用法 |
|---|---|
| 选择（`m`） | 点击工作标注将其选中，或点击参考对象查看详情。 |
| 多边形（`p`） | 逐点点击添加顶点。点击起点、双击或按 Enter 结束。拖动可平移。 |
| 手绘（`l`） | 按住拖动画轮廓，松开结束。按住空格拖动可平移。 |
| 加上 / 挖掉 / 分割 | 扩展选中区域、裁去局部，或划线将其分成多个标注。 |
| 删除 | 按 Delete 或 Backspace 删除选中的工作标注。 |
| 分类（`1`–`9`） | 切换画笔分类。选中工作标注时直接修改其分类。点 **+** 新增分类。 |
| 撤销 / 重做 | macOS 使用 `⌘Z` / `⇧⌘Z`，Windows 和 Linux 使用 `Ctrl+Z` / `Ctrl+Shift+Z`。 |

Peek 会自动保存修改。保存后仍可在当前切片中撤销和重做。按 `⌘S` 或 `Ctrl+S` 可立即保存。关闭阅片窗口前请确认保存状态。

如果其他人也修改了同一个文件，**重新载入** 会读取磁盘版本并放弃本地未保存的修改，**覆盖磁盘** 会用当前内容替换对方的版本。请先与协作者确认。

| 标注目录内的文件 | 内容 |
|---|---|
| `<切片名>.geojson` | 兼容 QuPath 的 FeatureCollection。删除全部对象后，Peek 会移除空文件。 |
| `.peek/project.json` | 分类名称和颜色，后续打开时自动载入 |
| `.peek/backups/<切片名>.geojson.bak` | 本次会话首次修改已有文件前的备份 |

## HTTPS 共享

1. 选择 **HTTPS 共享**，指定本机或 SSH 服务器，输入切片目录。也可以从最近工作区或当前阅片窗口发起共享。
2. 仅供阅片时，点击 **创建只读链接**。需要协作勾画时，点击 **允许标注…**，选择标注目录，再点击 **创建可标注链接**。
3. 核对权限，展开 **更多设置** 确认目录路径。共享范围包括切片目录下的子目录。点击 **复制链接**，私下发送给指定接收人。接收方用浏览器打开即可。

**校园网使用场景下，校外用户请先连接学校 VPN。** 接收方设备需要能访问链接中的主机和端口。可在 **更多设置** 中选择备用地址（如有）或更改端口。共享服务运行在存放切片的机器上，访问时需要直接连接这台机器，与你的 SSH 阅片连接相互独立。

Peek 默认监听所有 IPv4 网络接口，不会自动检查访客是否使用校园网或 VPN。若只允许校内访问，请联系管理员将共享端口限制在获准的校园网和学校 VPN 网段。Peek 默认使用自签名证书。若浏览器提示证书异常，请先向管理员核实证书。

**请妥善保管链接。** 能访问服务且持有链接的人无需登录即可使用相应权限。可标注链接允许修改已保存的标注。链接泄露时，选择 **更多设置 → 重置链接**。要结束共享，请在首页 **共享** 中找到对应条目，点击 **停止共享**。关闭窗口后，共享可能仍在运行。

## Peek Web 和命令行工具

以下可选工具通过浏览器阅片，安装在当前用户账户下。使用 macOS、Linux 或 WSL 时，在终端执行以下命令。

```bash
curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/main/install.sh | PEEK_BRANCH=main bash
```

如已克隆仓库，可在仓库根目录运行 `PEEK_BRANCH=main bash install.sh`。Windows 用户请在 PowerShell 中执行以下命令。

```powershell
$env:PEEK_BRANCH = 'main'
Invoke-RestMethod https://raw.githubusercontent.com/liuxiaZzz/peek/main/install.ps1 | Invoke-Expression
```

安装后重新打开终端。Windows 可在 PowerShell 或命令提示符中运行 `peek`。若缺少 SSH，请在 Windows 的「可选功能」中安装「OpenSSH 客户端」。Peek 会读取 `%USERPROFILE%\.ssh\config`。

```bash
peek                                          # 在图形桌面上打开 Peek Web
peek --cli                                    # 使用终端菜单
peek --pin                                    # 选择并固定默认工作区
peek --unpin                                  # 解除固定
peek -l                                       # 重开最近一次的工作区
peek gpu-server                               # 浏览服务器目录
peek 'user@host#2222:/data/slides'            # 指定 SSH 端口
peek ~/Pictures/big.png                       # 打开本机图片
peek gpu-server:/data/slides/a.svs cells.geojson
peek gpu-server:/data/slides -a /data/annotations --classes "Tumor,Not tumor,Stroma,Necrosis"
```

用 `-a` 或 `--annotations` 指定标注目录。按 Ctrl+C 停止前台阅片会话。可以同时在不同端口打开多个阅片窗口。

命令行工具会从环境变量 `PEEK_ANNOTATIONS`（兼容 `PEEK_OUTLINES`）和 `PEEK_CLASSES` 读取默认目录和分类。**共享前请核对这些设置。** 如果设过默认标注目录，`peek --share DIR` 可能授予写入权限。`--share --last` 只在显式指定 `-a` 时启用标注。

```bash
peek --share --last                             # 只读共享最近的切片路径
peek --share gpu-server:/data/slides -a /data/annotations
peek --shares gpu-server                        # 列出共享链接与 ID
peek --unshare ID gpu-server                    # 将 ID 替换为要停止的共享编号
```

## 运行环境

桌面版本机阅片和生成共享证书无需额外安装软件。SSH 服务器及运行 Peek Web 或命令行工具的电脑需要安装 Python 3 和与文件类型对应的包。

| 文件或功能 | 依赖 |
|---|---|
| PNG、JPEG、普通 TIFF | `pillow` |
| OME-TIFF、金字塔 TIFF | `pillow` `tifffile` `zarr` `imagecodecs` |
| SVS、NDPI、MRXS、SCN | `pillow` `openslide-python` `openslide-bin` |
| GeoJSON 参考层 | `numpy`，可选装 `orjson` 加快解析 |
| 远程服务器或独立命令行工具生成 HTTPS 证书 | OpenSSL 或 Python 的 `cryptography` 包 |

Peek 会检查可用的 Python 和 Conda 环境。若缺少图像处理包，可按提示安装或执行 `peek --setup gpu-server`。如需指定解释器，运行 `peek --python ~/miniconda3/envs/myenv/bin/python gpu-server:/data`。

对于受系统管理的 Python，Peek 会创建独立虚拟环境。Linux 和 macOS 的路径为 `~/.local/share/peek/venv`，Windows 为 `%LOCALAPPDATA%\Peek\venv`。若 Debian 或 Ubuntu 提示缺少 venv 支持，请安装对应版本的 `python3-venv` 后重试。

单层 TIFF 的长边超过 20,000 像素时，Peek 会跳过整图和缩略图解码。请先转换为多层金字塔 TIFF 再查看。

## SSH 阅片原理

普通 SSH 阅片时，Peek 将 [Python 阅片程序](../peek_server.py) 传到服务器，监听服务器本机的 `127.0.0.1`，经 SSH 将该端口转发到你的电脑。请在用于阅片的电脑上运行 `peek`。HTTPS 共享会在存放切片的机器上另行启动后台服务。

[OpenSeadragon](https://openseadragon.github.io/) 显示最接近当前缩放比例的金字塔层中的瓦片。Peek 将参考层绘制成透明瓦片，将图像瓦片编码为 JPEG。

## 卸载 Peek Web 和命令行工具

请先停止正在运行的共享。以下卸载脚本会保留已安装的 Python 包。

```bash
curl -fsSL https://raw.githubusercontent.com/liuxiaZzz/peek/main/uninstall.sh | bash
```

```powershell
Invoke-RestMethod https://raw.githubusercontent.com/liuxiaZzz/peek/main/uninstall.ps1 | Invoke-Expression
```

## 许可证

[Apache-2.0](../LICENSE)
